"""Gate-log reconciliation: candidate query, confirmation and its effects.

The gate log only carries a record number and the minute the gate closed.  A
closing at minute ``t`` proves that *some* call was at berth at ``t``; a
handover can leave two calls both matching.  These tests pin down that each
candidate comes with a witness schedule for the whole day, that confirmation
is validated against committed data and is idempotent, and that confirmed
associations constrain every later query, correction and reset.
"""

from __future__ import annotations

B = {"berth_id": "P7", "utc_date": "2026-11-30"}
DAY = "/berth-days/P7/2026-11-30"


def make_day(client):
    assert client.post("/berth-days", json=B).status_code == 201


def add_call(client, call_id, seq, bf, bt, uf, ut):
    response = client.post(
        "/calls",
        json={
            **B,
            "call_id": call_id,
            "seq": seq,
            "berth_min_from": bf,
            "berth_min_to": bt,
            "unberth_min_from": uf,
            "unberth_min_to": ut,
        },
    )
    assert response.status_code == 201, response.text


def add_inventory(client, minute, present=None, empty=False):
    body = {**B, "berth_min": minute}
    if empty:
        body["empty"] = True
    else:
        body["present_call_ids"] = present
    return client.post("/inventory", json=body)


def query(client, record_no, gate_min):
    response = client.post(
        "/gate-log/query",
        json={**B, "record_no": record_no, "gate_min": gate_min},
    )
    assert response.status_code == 200, response.text
    return response.json()


def confirm(client, record_no, gate_min, call_id, *, expect=200):
    payload = {**B, "record_no": record_no, "gate_min": gate_min,
               "call_id": call_id}
    response = client.post("/gate-log/confirm", json=payload)
    assert response.status_code == expect, response.text
    return response.json()


def candidates(body):
    return [c["call_id"] for c in body["candidates"]]


def check_plan(body, candidate, gate_min):
    """The candidate's witness must satisfy every call and cover the minute."""
    entries = {e["call_id"]: e for e in candidate["plan"]["schedule"]}
    assert len(entries) == len(candidate["plan"]["schedule"])
    target = entries[candidate["call_id"]]
    assert target["berth_min"] <= gate_min <= target["unberth_min"]


# ---------------------------------------------------------------------------
# candidate query


def test_midnight_handover_yields_two_candidates(client):
    """A is gone at 720, B berths at 720: a gate closing at 720 fits both."""
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 720, 730, 800, 810)

    body = query(client, "G-1", 720)
    assert body["feasible"] is True
    assert body["record_no"] == "G-1"
    assert body["gate_min"] == 720
    assert body["version"] == 1
    assert candidates(body) == ["A", "B"]
    for candidate in body["candidates"]:
        check_plan(body, candidate, 720)


def test_gate_minute_only_fits_one_call(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 900, 910, 1000, 1010)

    assert candidates(query(client, "G-2", 650)) == ["A"]
    assert candidates(query(client, "G-3", 950)) == ["B"]
    # An idle gap fits no call at all.
    assert candidates(query(client, "G-4", 850)) == []


def test_query_respects_inventory(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 700, 710, 800, 810)
    assert add_inventory(client, 705, ["B"]).status_code == 201
    assert add_inventory(client, 850, empty=True).status_code == 201

    # At 705 the inventory says A has already left and B is in.
    assert candidates(query(client, "G-5", 705)) == ["B"]
    # The empty observation at 850 still leaves no call in the gap.
    assert candidates(query(client, "G-6", 850)) == []


def test_query_reports_infeasible_day_without_crashing(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    # This record is refused (A must cover 650), so the day stays feasible.
    assert add_inventory(client, 650, empty=True).status_code == 409
    body = query(client, "G-7", 650)
    assert body["feasible"] is True
    assert candidates(body) == ["A"]


def test_query_needs_existing_berth_day(client):
    response = client.post(
        "/gate-log/query",
        json={**B, "record_no": "G-0", "gate_min": 720},
    )
    assert response.status_code == 404


def test_query_is_also_path_scoped(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 720, 730, 800, 810)

    body = client.post(
        f"{DAY}/gate-log/query",
        json={"record_no": "G-1", "gate_min": 720},
    ).json()
    direct = query(client, "G-1", 720)
    assert body == direct
    assert candidates(body) == ["A", "B"]


# ---------------------------------------------------------------------------
# confirmation


def test_confirm_then_query_keeps_shared_minute_candidate(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 720, 730, 800, 810)

    assert candidates(query(client, "G-1", 720)) == ["A", "B"]

    body = confirm(client, "G-1", 720, "A")
    assert body["created"] is True
    assert body["version"] == 1
    assert body["association"] == {**B, "record_no": "G-1", "gate_min": 720,
                                   "call_id": "A"}
    assert [a["call_id"] for a in body["gate_associations"]] == ["A"]

    # A's interval must cover 720, and the handover minute may be shared, so
    # B remains admissible.  A is bound to G-1 itself, so it stays listed too.
    assert candidates(query(client, "G-1", 720)) == ["A", "B"]


def test_second_record_marks_the_consumed_call_unconfirmable(client):
    """A call already bound to another record is listed but not confirmable."""
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 720, 730, 800, 810)

    assert candidates(query(client, "G-1", 720)) == ["A", "B"]
    confirmed = confirm(client, "G-1", 720, "A")
    assert confirmed["created"] is True
    body = query(client, "G-2", 720)
    by_id = {c["call_id"]: c for c in body["candidates"]}
    assert set(by_id) == {"A", "B"}
    assert by_id["A"]["confirmable"] is False
    assert "already associated" in by_id["A"]["blocked_reason"]
    assert by_id["B"]["confirmable"] is True
    assert confirm(client, "G-2", 720, "A", expect=409)["detail"]
    assert confirm(client, "G-2", 720, "B")["created"] is True
    # Both records stay visible on the day and per call.
    assert len(client.get(f"{DAY}/gate-log").json()) == 2


def test_confirm_is_idempotent(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)

    first = confirm(client, "G-1", 720, "A")
    # A later correction bumps the version; the replay must not change it.
    batch = {"inventories": [{"berth_min": 620, "present_call_ids": ["A"]}]}
    assert client.post(f"{DAY}/corrections", json=batch).json()["applied"]
    assert client.get(f"{DAY}/extrema").json()["version"] == 2

    again = confirm(client, "G-1", 720, "A")
    assert again["created"] is False
    assert again["version"] == first["version"] == 1
    assert again["association"] == first["association"]
    assert again["gate_associations"] == first["gate_associations"]
    after = client.get(f"{DAY}/extrema").json()
    assert after["version"] == 2
    assert after["gate_associations"] == first["gate_associations"]


def test_confirm_rejects_conflicting_binding(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 720, 730, 800, 810)
    confirm(client, "G-1", 720, "A")

    # Same record, different call -> immutable association.
    conflict = confirm(client, "G-1", 720, "B", expect=409)
    assert "immutable" in conflict["detail"]
    # A different record for the same call -> the call is already bound.
    conflict = confirm(client, "G-2", 610, "A", expect=409)
    assert "already associated" in conflict["detail"]
    # A correction of the record's minute is equally refused.
    conflict = confirm(client, "G-1", 721, "A", expect=409)
    assert "immutable" in conflict["detail"]


def test_confirm_rejects_impossible_call(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 900, 910, 1000, 1010)

    # Minute 950 lies in B's span but A is nowhere near it.
    response = confirm(client, "G-1", 950, "A", expect=409)
    assert "cannot be at berth" in response["detail"]
    assert client.get(f"{DAY}/gate-log").json() == []
    # The day stays untouched and the query still answers.
    assert client.get(f"{DAY}/extrema").json()["feasible"] is True
    assert candidates(query(client, "G-1", 950)) == ["B"]


def test_confirm_rejects_unknown_call(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    response = confirm(client, "G-1", 650, "GHOST", expect=409)
    assert "not on berth" in response["detail"]


# ---------------------------------------------------------------------------
# effects on the rest of the API


def test_extrema_counts_gate_evidence(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    before = client.get(f"{DAY}/extrema").json()
    assert before["min_total_minutes"] == 91
    assert before["gate_associations"] == []

    confirm(client, "G-1", 715, "A")
    after = client.get(f"{DAY}/extrema").json()
    # 715 pinned inside A's unberth span: it can no longer leave at 700..714,
    # so the shortest stay is 610..715.
    assert after["min_total_minutes"] == 715 - 610 + 1  # 106
    assert after["max_total_minutes"] == 121
    assert after["min_plan"]["schedule"] == [
        {"call_id": "A", "seq": 1, "berth_min": 610, "unberth_min": 715}
    ]
    assert after["max_plan"]["schedule"] == [
        {"call_id": "A", "seq": 1, "berth_min": 600, "unberth_min": 720}
    ]
    assert after["gate_associations"] == [
        {**B, "record_no": "G-1", "gate_min": 715, "call_id": "A"}
    ]
    # Both stored witness schedules satisfy the association.
    for plan in (after["min_plan"], after["max_plan"]):
        entry = plan["schedule"][0]
        assert entry["berth_min"] <= 715 <= entry["unberth_min"]


def test_gate_by_call_lookup(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 720, 730, 800, 810)
    confirm(client, "G-1", 720, "A")

    body = client.get(f"{DAY}/calls/A/gate-log").json()
    assert body["call_id"] == "A"
    assert body["gate_minutes"] == [720]
    assert [r["record_no"] for r in body["records"]] == ["G-1"]

    # A call with no gate record is simply unsupported, not an error.
    empty = client.get(f"{DAY}/calls/B/gate-log").json()
    assert empty["gate_minutes"] == []
    assert client.get(f"{DAY}/calls/GHOST/gate-log").status_code == 404

    # A second record for the same call is refused: one association per call.
    conflict = confirm(client, "G-2", 610, "A", expect=409)
    assert "already associated" in conflict["detail"]


def test_correction_conflicting_with_association_is_rejected(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    confirm(client, "G-1", 650, "A")
    before = client.get(f"{DAY}/extrema").json()
    calls_before = client.get(f"{DAY}/calls").json()

    # Moving A's berth range after 650 would leave the association uncovered.
    batch = {"calls": [{"call_id": "A", "berth_min_from": 651, "berth_min_to": 655}]}
    body = client.post(f"{DAY}/corrections", json=batch).json()
    assert body["applied"] is False
    assert "cannot be at berth" in body["rejected_reason"]
    assert body["version"] == before["version"]
    assert body["extrema"] == before
    assert client.get(f"{DAY}/calls").json() == calls_before


def test_single_write_conflicting_with_association_is_rejected(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    confirm(client, "G-1", 650, "A")

    # An empty inventory at the associated minute contradicts the record.
    response = add_inventory(client, 650, empty=True)
    assert response.status_code == 409
    assert "infeasible" in response.json()["detail"]
    assert client.get(f"{DAY}/inventory").json() == []
    assert client.get(f"{DAY}/extrema").json()["feasible"] is True


def test_new_call_conflicting_with_association_is_rejected(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    confirm(client, "G-1", 650, "A")

    # B must berth after A's unberth, but A cannot leave before 651 because
    # of the association, so B berthing at 640 can never fit.
    response = client.post(
        "/calls",
        json={
            **B,
            "call_id": "B",
            "seq": 2,
            "berth_min_from": 640,
            "berth_min_to": 645,
            "unberth_min_from": 660,
            "unberth_min_to": 680,
        },
    )
    assert response.status_code == 409
    assert "infeasible" in response.json()["detail"]
    assert [c["call_id"] for c in client.get(f"{DAY}/calls").json()] == ["A"]
    assert client.get(f"{DAY}/extrema").json()["feasible"] is True


def test_reset_clears_associations(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    confirm(client, "G-1", 650, "A")
    assert client.get(f"{DAY}/gate-log").json() != []

    client.delete(f"{DAY}/records")
    assert client.get(f"{DAY}/gate-log").json() == []
    body = client.get(f"{DAY}/extrema").json()
    assert body["gate_associations"] == []
    assert body["min_total_minutes"] == 0
    # A fresh association is now allowed for the same record number.
    add_call(client, "A", 1, 600, 610, 700, 720)
    assert confirm(client, "G-1", 650, "A")["created"] is True


def test_query_uses_one_committed_snapshot(client):
    """The answer reports the exact version it was computed from."""
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    first = query(client, "G-1", 650)
    assert first["version"] == 1

    batch = {"inventories": [{"berth_min": 620, "present_call_ids": ["A"]}]}
    accepted = client.post(f"{DAY}/corrections", json=batch).json()
    assert accepted["applied"] is True

    second = query(client, "G-1", 650)
    assert second["version"] == accepted["version"]
    # The new inventory is visible in the same snapshot as the version.
    add_inventory(client, 650, ["A"])
    third = query(client, "G-1", 650)
    assert third["version"] >= second["version"]
    assert candidates(third) == ["A"]


def test_gate_query_validation(client):
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    # Minute outside the day is rejected by pydantic.
    response = client.post(
        "/gate-log/query", json={**B, "record_no": "G", "gate_min": 1440}
    )
    assert response.status_code == 422


def test_extrema_witness_always_satisfies_associations(client):
    """Mid-range gate evidence keeps min and max witnesses feasible."""
    make_day(client)
    add_call(client, "A", 1, 600, 610, 700, 720)
    add_call(client, "B", 2, 700, 710, 800, 810)
    confirm(client, "G-1", 705, "B")
    body = client.get(f"{DAY}/extrema").json()
    assert body["feasible"] is True
    entries = {e["call_id"]: e for e in body["max_plan"]["schedule"]}
    assert entries["B"]["berth_min"] <= 705 <= entries["B"]["unberth_min"]

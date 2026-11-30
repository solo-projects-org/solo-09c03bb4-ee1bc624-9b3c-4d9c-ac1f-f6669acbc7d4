"""API-level tests, including atomic batch-correction semantics."""

from __future__ import annotations

B = {"berth_id": "P7", "utc_date": "2026-11-30"}
DAY = "/berth-days/P7/2026-11-30"


def make_day(client, berth_id="P7", utc_date="2026-11-30"):
    response = client.post(
        "/berth-days", json={"berth_id": berth_id, "utc_date": utc_date}
    )
    assert response.status_code == 201
    return {"berth_id": berth_id, "utc_date": utc_date}


def add_call(client, day, call_id, seq, bf, bt, uf, ut):
    return client.post(
        "/calls",
        json={
            **day,
            "call_id": call_id,
            "seq": seq,
            "berth_min_from": bf,
            "berth_min_to": bt,
            "unberth_min_from": uf,
            "unberth_min_to": ut,
        },
    )


def add_inventory(client, day, minute, present=None, empty=False):
    body = {**day, "berth_min": minute}
    if empty:
        body["empty"] = True
    else:
        body["present_call_ids"] = present
    return client.post("/inventory", json=body)


def setup_two_calls(client):
    day = make_day(client)
    assert add_call(client, day, "A", 1, 600, 610, 700, 720).status_code == 201
    assert add_call(client, day, "B", 2, 700, 720, 800, 810).status_code == 201
    return day


def test_health_and_404(client):
    assert client.get("/health").json() == {"status": "ok"}
    response = client.get("/berth-days/NOPE/2026-11-30/extrema")
    assert response.status_code == 404


def test_single_call_extrema(client):
    day = make_day(client)
    assert add_call(client, day, "A", 1, 600, 610, 700, 720).status_code == 201
    body = client.get(f"{DAY}/extrema").json()
    assert body["feasible"] is True
    assert body["min_total_minutes"] == 91
    assert body["max_total_minutes"] == 121
    assert body["min_plan"]["schedule"] == [
        {"call_id": "A", "seq": 1, "berth_min": 610, "unberth_min": 700}
    ]
    assert body["max_plan"]["schedule"] == [
        {"call_id": "A", "seq": 1, "berth_min": 600, "unberth_min": 720}
    ]
    assert body["min_plan"]["total_minutes"] == 91
    assert body["max_plan"]["total_minutes"] == 121


def test_inventory_narrows_extrema(client):
    day = make_day(client)
    add_call(client, day, "A", 1, 600, 610, 700, 720)
    assert add_inventory(client, day, 650, ["A"]).status_code == 201
    body = client.get(f"{DAY}/extrema").json()
    # 650 pinned inside: b <= 650 <= u; min is b=610..650, u=700 -> 91.
    assert body["min_total_minutes"] == 91
    assert body["max_total_minutes"] == 121


def test_inventory_contradiction_rejected(client):
    day = make_day(client)
    add_call(client, day, "A", 1, 600, 610, 700, 720)
    assert add_inventory(client, day, 650, ["A"]).status_code == 201
    # Replacing that minute with an explicit empty observation is rejected:
    # A's berth range starts at 600 and its unberth range ends at 720, so A
    # must cover minute 650.
    response = add_inventory(client, day, 650, [], empty=True)
    assert response.status_code == 409
    assert "infeasible" in response.json()["detail"]
    rows = client.get(f"{DAY}/inventory").json()
    assert rows == [
        {
            "berth_id": "P7",
            "utc_date": "2026-11-30",
            "berth_min": 650,
            "present_call_ids": ["A"],
            "empty": False,
        }
    ]
    body = client.get(f"{DAY}/extrema").json()
    assert body["feasible"] is True


def test_duplicate_inventory_minute_replaces(client):
    day = make_day(client)
    add_call(client, day, "A", 1, 600, 610, 700, 720)
    assert add_inventory(client, day, 650, ["A"]).status_code == 201
    # A conflicting replacement at the same minute is refused.
    assert add_inventory(client, day, 650, [], empty=True).status_code == 409
    # A new, compatible minute is added.
    assert add_inventory(client, day, 660, ["A"]).status_code == 201
    rows = client.get(f"{DAY}/inventory").json()
    assert [r["berth_min"] for r in rows] == [650, 660]
    assert all(r["empty"] is False for r in rows)


def test_unknown_call_in_inventory_rejected(client):
    day = make_day(client)
    add_call(client, day, "A", 1, 600, 610, 700, 720)
    response = add_inventory(client, day, 650, ["GHOST"])
    assert response.status_code == 409


def test_call_outside_window_rejected(client):
    day = make_day(client)
    response = add_call(client, day, "A", 1, 600, 610, 1500, 1500)
    # pydantic rejects minute > 1439 outright
    assert response.status_code == 422


def test_berth_day_upsert_idempotent(client):
    day = make_day(client)
    again = client.post("/berth-days", json=day)
    assert again.status_code == 201
    assert again.json()["berth_id"] == day["berth_id"]


# ---------------------------------------------------------------------------
# batch corrections


def test_batch_correction_applies_and_bumps_version(client):
    setup_two_calls(client)
    before = client.get(f"{DAY}/extrema").json()
    assert before["version"] == 1

    batch = {
        "calls": [{"call_id": "A", "unberth_min_from": 690, "unberth_min_to": 700}],
        "inventories": [{"berth_min": 700, "present_call_ids": ["B"]}],
    }
    response = client.post(f"{DAY}/corrections", json=batch)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["applied"] is True
    assert body["version"] == 2
    assert body["extrema"]["version"] == 2
    assert body["extrema"]["feasible"] is True
    assert body["extrema"]["min_total_minutes"] == 182
    assert body["extrema"]["max_total_minutes"] == 211

    after = client.get(f"{DAY}/extrema").json()
    assert after["version"] == 2
    assert after["min_total_minutes"] == 182
    calls = {c["call_id"]: c for c in client.get(f"{DAY}/calls").json()}
    assert calls["A"]["unberth_min_from"] == 690
    assert calls["A"]["unberth_min_to"] == 700
    inventory = client.get(f"{DAY}/inventory").json()
    assert inventory == [
        {
            "berth_id": "P7",
            "utc_date": "2026-11-30",
            "berth_min": 700,
            "present_call_ids": ["B"],
            "empty": False,
        }
    ]


def test_rejected_batch_changes_nothing(client):
    setup_two_calls(client)
    before = client.get(f"{DAY}/extrema").json()
    calls_before = client.get(f"{DAY}/calls").json()

    # Pinning A's unberth to exactly 720 forces A to be at berth at minute
    # 715, but the empty inventory at 715 says the berth is unoccupied.  The
    # contradiction rejects the whole batch.
    batch = {
        "calls": [{"call_id": "A", "unberth_min_from": 720, "unberth_min_to": 720}],
        "inventories": [
            {"berth_min": 700, "present_call_ids": ["A"]},
            {"berth_min": 715, "empty": True},
        ],
    }
    response = client.post(f"{DAY}/corrections", json=batch)
    assert response.status_code == 200
    body = response.json()
    assert body["applied"] is False
    assert body["rejected_reason"]
    assert body["version"] == before["version"]
    assert body["extrema"] == before

    # Nothing was written.
    assert client.get(f"{DAY}/calls").json() == calls_before
    assert client.get(f"{DAY}/inventory").json() == []
    assert client.get(f"{DAY}/extrema").json() == before


def test_rejected_batch_keeps_working_state_for_retry(client):
    setup_two_calls(client)
    original = client.get(f"{DAY}/extrema").json()

    bad = {
        "inventories": [
            {"berth_min": 705, "present_call_ids": ["A"]},
            {"berth_min": 706, "empty": True},
            {"berth_min": 707, "present_call_ids": ["A"]},
        ]
    }
    rejected = client.post(f"{DAY}/corrections", json=bad).json()
    assert rejected["applied"] is False
    assert client.get(f"{DAY}/extrema").json()["max_total_minutes"] == (
        original["max_total_minutes"]
    )

    good = {"inventories": [{"berth_min": 705, "empty": True}]}
    accepted = client.post(f"{DAY}/corrections", json=good).json()
    assert accepted["applied"] is True
    assert accepted["version"] == original["version"] + 1


def test_batch_correction_of_unknown_call_rejected(client):
    setup_two_calls(client)
    response = client.post(
        f"{DAY}/corrections",
        json={"calls": [{"call_id": "NOPE", "berth_min_from": 1}]},
    )
    body = response.json()
    assert body["applied"] is False
    assert "does not belong" in body["rejected_reason"]


def test_batch_correction_of_unknown_inventory_call_rejected(client):
    setup_two_calls(client)
    response = client.post(
        f"{DAY}/corrections",
        json={"inventories": [{"berth_min": 650, "present_call_ids": ["GHOST"]}]},
    )
    body = response.json()
    assert body["applied"] is False


def test_empty_batch_rejected_by_validation(client):
    setup_two_calls(client)
    response = client.post(f"{DAY}/corrections", json={"calls": [], "inventories": []})
    assert response.status_code == 422


def test_duplicate_ids_in_batch_rejected(client):
    setup_two_calls(client)
    response = client.post(
        f"{DAY}/corrections",
        json={
            "calls": [
                {"call_id": "A", "berth_min_from": 601},
                {"call_id": "A", "berth_min_to": 609},
            ]
        },
    )
    assert response.status_code == 422


def test_inventory_empty_and_present_together_rejected(client):
    setup_two_calls(client)
    response = client.post(
        f"{DAY}/corrections",
        json={
            "inventories": [
                {"berth_min": 650, "present_call_ids": ["A"], "empty": True}
            ]
        },
    )
    assert response.status_code == 422


def test_single_record_write_keeps_day_feasible(client):
    day = make_day(client)
    add_call(client, day, "A", 1, 600, 610, 700, 720)
    add_call(client, day, "B", 2, 900, 910, 1000, 1010)
    assert add_inventory(client, day, 650, ["A"]).status_code == 201
    # B present at 660 is impossible: A must still be at berth at 660 (its
    # unberth range starts at 700) and two calls cannot share a minute.
    response = add_inventory(client, day, 660, ["B"])
    assert response.status_code == 409
    assert "infeasible" in response.json()["detail"]
    assert [r["berth_min"] for r in client.get(f"{DAY}/inventory").json()] == [650]
    assert client.get(f"{DAY}/extrema").json()["feasible"] is True


def test_single_call_that_cannot_be_scheduled_is_rejected(client):
    day = make_day(client)
    # seq 2 berths before seq 1 could ever unberth: no non-overlapping order.
    assert add_call(client, day, "A", 1, 600, 600, 900, 900).status_code == 201
    response = add_call(client, day, "B", 2, 100, 100, 200, 200)
    assert response.status_code == 409
    assert "infeasible" in response.json()["detail"]
    assert [c["call_id"] for c in client.get(f"{DAY}/calls").json()] == ["A"]

"""Gate-query candidates are exactly the calls a brute-force search allows.

For random berth-days (with random confirmed associations), the set of
candidates returned for a gate minute must equal the set of calls for which
*some* schedule satisfies calls, inventory and every association while
putting that call at berth at the gate minute.
"""

from __future__ import annotations

import itertools
import random

import pytest

DAY = "/berth-days/G{v}/{d}"


def make_day(client, slot):
    day = {"berth_id": f"G{slot}", "utc_date": "2026-12-02"}
    assert client.post("/berth-days", json=day).status_code == 201
    return day, f"/berth-days/{day['berth_id']}/{day['utc_date']}"


def add_call(client, day, call):
    return client.post("/calls", json={**day, **call})


def brute_candidates(calls, inventories, associations, gate_min):
    """Return ``(physically possible, confirmable)`` by full enumeration.

    A call is physically possible when some schedule satisfies calls, inventory
    and confirmed associations while putting it at berth at the gate minute.
    It is confirmable when it does not already own another gate record.
    """
    bound = {a["call_id"] for a in associations}
    ordered = sorted(calls, key=lambda c: c["seq"])
    allowed = {}
    for c in ordered:
        span = [
            (b, u)
            for b in range(c["berth_min_from"], c["berth_min_to"] + 1)
            for u in range(c["unberth_min_from"], c["unberth_min_to"] + 1)
            if b <= u
        ]
        allowed[c["call_id"]] = span
    found = set()
    everyone = [allowed[c["call_id"]] for c in ordered]
    for combo in itertools.product(*everyone):
        if any(combo[i][1] > combo[i + 1][0] for i in range(len(combo) - 1)):
            continue
        if any(combo[i][0] > combo[i + 1][0] for i in range(len(combo) - 1)):
            continue
        pairs = {c["call_id"]: p for c, p in zip(ordered, combo)}
        if any(
            (pairs[cid][0] <= minute <= pairs[cid][1]) != (cid in present)
            for minute, present in inventories.items()
            for cid in pairs
        ):
            continue
        if any(
            not (pairs[a["call_id"]][0] <= a["gate_min"] <= pairs[a["call_id"]][1])
            for a in associations
        ):
            continue
        for cid, (b, u) in pairs.items():
            if b <= gate_min <= u:
                found.add(cid)
    return found, {cid for cid in found if cid not in bound}


@pytest.mark.parametrize("seed", range(30))
def test_candidates_match_brute_force(client, seed):
    rng = random.Random(seed)
    day, base = make_day(client, seed)

    calls = []
    for i in range(rng.randint(1, 3)):
        b_lo = rng.randint(0, 20)
        b_hi = b_lo + rng.randint(0, 3)
        u_lo = rng.randint(b_hi, b_hi + 6)
        u_hi = u_lo + rng.randint(0, 4)
        call = {
            "call_id": f"V{i}",
            "seq": i + 1,
            "berth_min_from": b_lo,
            "berth_min_to": b_hi,
            "unberth_min_from": u_lo,
            "unberth_min_to": u_hi,
        }
        if add_call(client, day, call).status_code != 201:
            break
        calls.append(call)

    inventories = {}
    for minute in sorted(rng.sample(range(0, 30), rng.randint(0, 3))):
        present = [
            c["call_id"]
            for c in calls
            if c["berth_min_from"] <= minute <= c["unberth_min_to"]
            and rng.random() < 0.6
        ]
        body = {**day, "berth_min": minute}
        if present:
            body["present_call_ids"] = present
        else:
            body["empty"] = True
        if client.post("/inventory", json=body).status_code == 201:
            inventories[minute] = set(present)

    associations = []
    for candidate_call in calls:
        if rng.random() < 0.4 and not any(
            a["call_id"] == candidate_call["call_id"] for a in associations
        ):
            gate_min = rng.randint(
                candidate_call["berth_min_from"], candidate_call["unberth_min_to"]
            )
            payload = {
                **day,
                "record_no": f"R{candidate_call['call_id']}",
                "gate_min": gate_min,
                "call_id": candidate_call["call_id"],
            }
            if client.post("/gate-log/confirm", json=payload).status_code == 200:
                associations.append(payload)

    for gate_min in range(0, 30):
        possible, expected_confirmable = brute_candidates(
            calls, inventories, associations, gate_min
        )
        response = client.post(
            "/gate-log/query",
            json={**day, "record_no": "probe", "gate_min": gate_min},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["feasible"] is True, body
        got = {c["call_id"] for c in body["candidates"]}
        assert got == possible, (seed, gate_min, got, possible)
        got_confirmable = {
            c["call_id"] for c in body["candidates"] if c["confirmable"]
        }
        assert got_confirmable == expected_confirmable, (
            seed, gate_min, got_confirmable, expected_confirmable
        )
        # Every returned plan really satisfies every record.
        for candidate in body["candidates"]:
            entries = {
                e["call_id"]: e for e in candidate["plan"]["schedule"]
            }
            for call in calls:
                e = entries[call["call_id"]]
                assert call["berth_min_from"] <= e["berth_min"]
                assert e["berth_min"] <= call["berth_min_to"]
                assert call["unberth_min_from"] <= e["unberth_min"]
                assert e["unberth_min"] <= call["unberth_min_to"]
            for minute, present in inventories.items():
                for call in calls:
                    e = entries[call["call_id"]]
                    assert (e["berth_min"] <= minute <= e["unberth_min"]) == (
                        call["call_id"] in present
                    )
            for association in associations:
                e = entries[association["call_id"]]
                assert e["berth_min"] <= association["gate_min"] <= e["unberth_min"]
            target = entries[candidate["call_id"]]
            assert target["berth_min"] <= gate_min <= target["unberth_min"]

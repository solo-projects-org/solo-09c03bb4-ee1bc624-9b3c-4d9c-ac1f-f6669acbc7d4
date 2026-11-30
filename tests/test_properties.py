"""Randomised end-to-end checks through the HTTP API.

For every generated berth-day we assert that:

* the returned minimum and maximum are actually attained by the returned
  schedules, and each schedule satisfies every stored record;
* no other assignment beats them - checked against an independent brute-force
  enumeration over the same admissible minute ranges.
"""

from __future__ import annotations

import itertools
import random

import pytest

DAY = "/berth-days/P{r}/{d}"


def api_day(port, date):
    return {"berth_id": f"P{port}", "utc_date": date}


def brute(calls, inventories, window):
    ordered = sorted(calls, key=lambda c: c["seq"])
    choices = []
    for call in ordered:
        pairs = [
            (b, u)
            for b in range(call["berth_min_from"], call["berth_min_to"] + 1)
            for u in range(call["unberth_min_from"], call["unberth_min_to"] + 1)
            if b <= u
        ]
        if not pairs:
            return None
        choices.append(pairs)
    lo = hi = None
    for combo in itertools.product(*choices):
        if any(combo[i][1] > combo[i + 1][0] for i in range(len(combo) - 1)):
            continue
        ok = True
        for minute, present in inventories.items():
            for call, (b, u) in zip(ordered, combo):
                if (b <= minute <= u) != (call["call_id"] in present):
                    ok = False
                    break
            if not ok:
                break
        if not ok:
            continue
        total = len({m for b, u in combo for m in range(b, u + 1)})
        lo = total if lo is None else min(lo, total)
        hi = total if hi is None else max(hi, total)
    return None if lo is None else (lo, hi)


def check_schedule(calls, inventories, schedule):
    by_id = {c["call_id"]: c for c in calls}
    entries = {e["call_id"]: e for e in schedule}
    assert set(entries) == set(by_id)
    previous = None
    for call in sorted(calls, key=lambda c: c["seq"]):
        e = entries[call["call_id"]]
        assert call["berth_min_from"] <= e["berth_min"] <= call["berth_min_to"]
        assert call["unberth_min_from"] <= e["unberth_min"] <= call["unberth_min_to"]
        assert e["berth_min"] <= e["unberth_min"]
        if previous is not None:
            assert e["berth_min"] >= previous
        previous = e["unberth_min"]
    for minute, present in inventories.items():
        for call in calls:
            e = entries[call["call_id"]]
            assert (e["berth_min"] <= minute <= e["unberth_min"]) == (
                call["call_id"] in present
            )
    return len({m for e in entries.values()
                for m in range(e["berth_min"], e["unberth_min"] + 1)})


@pytest.mark.parametrize("seed", range(40))
def test_random_berth_day_matches_brute_force(client, seed):
    rng = random.Random(seed)
    day = {"berth_id": f"R{seed}", "utc_date": "2026-12-01"}
    base = f"/berth-days/{day['berth_id']}/{day['utc_date']}"
    assert client.post("/berth-days", json=day).status_code == 201

    calls = []
    for index in range(rng.randint(0, 3)):
        b_lo = rng.randint(0, 600)
        b_hi = b_lo + rng.randint(0, 30)
        u_lo = b_hi + rng.randint(0, 100)
        u_hi = u_lo + rng.randint(0, 60)
        calls.append(
            {
                "call_id": f"V{index}",
                "seq": index + 1,
                "berth_min_from": b_lo,
                "berth_min_to": b_hi,
                "unberth_min_from": u_lo,
                "unberth_min_to": u_hi,
            }
        )
        response = client.post("/calls", json={**day, **calls[-1]})
        # A feasible-prefix policy: later calls may force infeasibility only if
        # their ranges are incompatible, which the API then rejects.  Accept
        # either outcome and stop seeding on rejection.
        if response.status_code != 201:
            calls.pop()
            break

    feasible = client.get(f"{base}/extrema").json()
    assert feasible["feasible"] is True

    inventories = {}
    for minute in sorted(rng.sample(range(0, 900), rng.randint(0, 3))):
        present = tuple(
            c["call_id"]
            for c in calls
            if c["berth_min_from"] <= minute <= c["unberth_min_to"]
            and rng.random() < 0.6
        )
        body = {**day, "berth_min": minute}
        if present:
            body["present_call_ids"] = list(present)
        else:
            body["empty"] = True
        response = client.post("/inventory", json=body)
        if response.status_code == 201:
            inventories[minute] = set(present)

    expected = brute(calls, inventories, (0, 1440))
    assert expected is not None
    body = client.get(f"{base}/extrema").json()
    assert body["min_total_minutes"] == expected[0]
    assert body["max_total_minutes"] == expected[1]
    assert body["min_plan"]["total_minutes"] == expected[0]
    assert body["max_plan"]["total_minutes"] == expected[1]
    assert check_schedule(calls, inventories, body["min_plan"]["schedule"]) == (
        expected[0]
    )
    assert check_schedule(calls, inventories, body["max_plan"]["schedule"]) == (
        expected[1]
    )

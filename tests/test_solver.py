"""Solver correctness: brute-force cross-check on small random instances."""

from __future__ import annotations

import itertools
import random

import pytest

from app.solver import (
    CallRecord,
    InventoryRecord,
    ScheduleEntry,
    solve,
    union_minutes,
    validate_schedule,
)


def brute_force(calls, inventories, window_start, window_end):
    ordered = sorted(calls, key=lambda c: c.seq)
    if not ordered:
        if any(not inv.empty for inv in inventories):
            return None
        return (0, 0)
    choices = []
    for call in ordered:
        pairs = [
            (b, u)
            for b in range(max(call.berth_lo, window_start),
                           min(call.berth_hi, window_end - 1) + 1)
            for u in range(max(call.unberth_lo, window_start),
                           min(call.unberth_hi, window_end - 1) + 1)
            if b <= u
        ]
        if not pairs:
            return None
        choices.append(pairs)
    best_min = None
    best_max = None
    for combo in itertools.product(*choices):
        if any(combo[i][1] > combo[i + 1][0] for i in range(len(combo) - 1)):
            continue
        if any(combo[i][0] > combo[i + 1][0] for i in range(len(combo) - 1)):
            continue
        good = True
        for inv in inventories:
            present = set(inv.present_call_ids)
            for call, (b, u) in zip(ordered, combo):
                if (b <= inv.minute <= u) != (call.call_id in present):
                    good = False
                    break
            if not good:
                break
        if not good:
            continue
        total = len({m for b, u in combo for m in range(b, u + 1)})
        best_min = total if best_min is None else min(best_min, total)
        best_max = total if best_max is None else max(best_max, total)
    if best_min is None:
        return None
    return (best_min, best_max)


def random_instance(rng):
    window_start = 0
    window_end = rng.choice([10, 16, 24, 30])
    count = rng.randint(0, 3)
    calls = []
    for i in range(count):
        b_lo = rng.randint(window_start, window_end - 2)
        b_hi = rng.randint(b_lo, min(window_end - 2, b_lo + 3))
        u_lo = rng.randint(b_lo, window_end - 1)
        u_hi = rng.randint(u_lo, min(window_end - 1, u_lo + 3))
        calls.append(CallRecord(f"C{i}", i + 1, b_lo, b_hi, u_lo, u_hi))
    minutes = rng.sample(
        range(window_start, window_end), k=rng.randint(0, min(3, window_end))
    )
    inventories = []
    for minute in sorted(minutes):
        if rng.random() < 0.25:
            inventories.append(InventoryRecord(minute, (), True))
            continue
        present = tuple(
            c.call_id
            for c in calls
            if c.berth_lo <= minute <= c.unberth_hi and rng.random() < 0.6
        )
        if not present:
            inventories.append(InventoryRecord(minute, (), True))
        else:
            inventories.append(InventoryRecord(minute, present, False))
    return calls, inventories, window_start, window_end


@pytest.mark.parametrize("seed", range(300))
def test_matches_brute_force(seed):
    rng = random.Random(seed)
    calls, inventories, ws, we = random_instance(rng)
    expected = brute_force(calls, inventories, ws, we)
    result = solve(calls, inventories, ws, we)
    if expected is None:
        assert not result.feasible
        assert result.reason
        return
    assert result.feasible, result.reason
    assert result.min_schedule is not None and result.max_schedule is not None
    lo, hi = expected
    assert result.min_schedule.total_minutes == lo
    assert result.max_schedule.total_minutes == hi
    for schedule in (result.min_schedule, result.max_schedule):
        ok, message = validate_schedule(
            calls, inventories, ws, we, schedule.entries
        )
        assert ok, message
        assert union_minutes(schedule.entries) == schedule.total_minutes


def test_shared_unberth_minute_is_counted_once():
    # A occupies 10..20, B berths at A's unberth minute 20 and leaves at 25.
    calls = [
        CallRecord("A", 1, 10, 10, 20, 20),
        CallRecord("B", 2, 20, 20, 25, 25),
    ]
    result = solve(calls, [], 0, 1440)
    assert result.feasible
    # 10..25 inclusive is 16 minutes whether or not minute 20 is shared, but
    # the maximum dies not need to share and adds nothing extra; both are 16.
    assert result.min_schedule.total_minutes == 16
    assert result.max_schedule.total_minutes == 16


def test_minimum_avoids_idle_gap_maximises_span():
    calls = [
        CallRecord("A", 1, 10, 12, 20, 22),
        CallRecord("B", 2, 30, 32, 40, 42),
    ]
    result = solve(calls, [], 0, 1440)
    assert result.feasible
    assert result.min_schedule.total_minutes == 18  # (20-12+1)+(40-32+1)
    assert result.max_schedule.total_minutes == 26  # (22-10+1)+(42-30+1)
    assert result.min_schedule.entries == [
        ScheduleEntry("A", 1, 12, 20),
        ScheduleEntry("B", 2, 32, 40),
    ]
    assert result.max_schedule.entries == [
        ScheduleEntry("A", 1, 10, 22),
        ScheduleEntry("B", 2, 30, 42),
    ]


def test_inventory_contradiction_is_infeasible():
    calls = [CallRecord("A", 1, 0, 10, 20, 30)]
    inventories = [
        InventoryRecord(5, (), True),  # absent before berth: fine
        InventoryRecord(15, ("A",), False),  # must be present: forces b<=15
        InventoryRecord(25, (), True),  # absent after 15: forces u<25
        InventoryRecord(15, ("A",), False),
    ]
    # duplicate minute -> structural error
    result = solve(calls, inventories, 0, 1440)
    assert not result.feasible

    inventories = [
        InventoryRecord(15, ("A",), False),
        InventoryRecord(25, (), True),
    ]
    result = solve(calls, inventories, 0, 1440)
    # b <= 15, u < 25, b in 0..10, u in 20..30 => b in 0..10, u in 20..24
    assert result.feasible
    assert result.min_schedule.total_minutes == 20 - 10 + 1
    assert result.max_schedule.total_minutes == 24 - 0 + 1


def test_absent_only_inventory_forces_interval_into_a_gap():
    calls = [CallRecord("A", 1, 0, 5, 3, 12)]
    inventories = [InventoryRecord(7, (), True)]
    result = solve(calls, inventories, 0, 1440)
    # The whole interval must avoid minute 7.  Since berthing is at 0..5, the
    # only option is unberthing at most 6, so the interval ends before 7.
    assert result.feasible
    assert result.min_schedule.total_minutes == 1  # b = u = 5
    assert result.max_schedule.total_minutes == 7  # 0..6
    assert result.max_schedule.entries == [ScheduleEntry("A", 1, 0, 6)]


def test_absent_only_inventory_can_push_interval_after_gap():
    calls = [CallRecord("A", 1, 2, 9, 8, 14)]
    inventories = [InventoryRecord(7, (), True)]
    result = solve(calls, inventories, 0, 1440)
    # Unberthing at 8..14 means the interval cannot start before 7; it must
    # start after 7.
    assert result.feasible
    min_plan = result.min_schedule.entries[0]
    max_plan = result.max_schedule.entries[0]
    assert min_plan.berth_min >= 8
    assert max_plan.berth_min >= 8
    assert result.min_schedule.total_minutes == 1
    assert result.max_schedule.total_minutes == 7  # 8..14


def test_order_with_overlap_ranges_can_be_infeasible():
    # A's unberth cannot be later than B's berth, but ranges force the opposite.
    calls = [
        CallRecord("A", 1, 10, 10, 20, 30),
        CallRecord("B", 2, 5, 5, 6, 6),
    ]
    result = solve(calls, [], 0, 1440)
    assert not result.feasible
    assert result.reason


def test_single_call_one_minute():
    calls = [CallRecord("A", 1, 100, 100, 100, 100)]
    result = solve(calls, [], 0, 1440)
    assert result.feasible
    assert result.min_schedule.total_minutes == 1
    assert result.max_schedule.total_minutes == 1


def test_no_calls_and_empty_inventory():
    result = solve([], [InventoryRecord(5, (), True)], 0, 1440)
    assert result.feasible
    assert result.min_schedule.total_minutes == 0
    assert result.max_schedule.total_minutes == 0

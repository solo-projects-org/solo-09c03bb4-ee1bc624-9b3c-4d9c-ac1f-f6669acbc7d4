"""Exact reachable-extrema solver for a single berth-day.

Semantics
---------
* Time is whole UTC minutes ``0..1439``.  A berth-day window is
  ``[window_start, window_end)``; calls berth and unberth inside it.
* Each call is recorded as *ranges*: berth minute in ``[berth_lo, berth_hi]``
  and unberth minute in ``[unberth_lo, unberth_hi]`` (inclusive).  The recorded
  ``seq`` is the berth order.
* A call occupies every minute ``b..u`` inclusive, so ``b <= u`` (at least one
  minute).  Calls may not overlap, except that the unberth minute can be reused
  by the next call: ``u_i <= b_{i+1}``.
* An inventory record at minute ``t`` names exactly the calls at berth at
  ``t`` (``empty`` means none).  Therefore a listed call must satisfy
  ``b <= t <= u`` and an unlisted call must not.
* A *gate presence* record (a confirmed gate-log association) at minute
  ``t`` for call ``c`` proves only that ``c`` was at berth at ``t``:
  ``b_c <= t <= u_c``.  Unlike an inventory record it says nothing about
  other calls, so two calls sharing a handover minute can both be present.
* The day's **occupied total** is the number of distinct minutes in which at
  least one call is at berth (the union of the inclusive call intervals).
  Idle gaps between calls are not occupied minutes; sharing an unberth minute
  counts it once.  This is the quantity whose reachable minimum and maximum
  are computed.

Algorithm
---------
For every call the inventory records and the berth window carve its admissible
``(b, u)`` pairs into a union of axis-aligned rectangles.  A dynamic programme
then walks the calls in ``seq`` order.  Its state is the previous call's
unberth minute ``p``; a transition picks ``(b, u)`` with ``b >= p`` and adds

* ``u - b + 1`` occupied minutes when ``b > p`` (all of ``b..u`` are new), or
* ``u - p`` when ``b == p`` (minute ``p`` was already counted).

For a fixed ``(b, u)`` the best predecessor value is the max/min over
``p <= b`` of ``dp[p] + (1 if p < b else 0)``.  A prefix sweep plus a small
correction at ``p == b`` evaluates that in O(1).  Overall cost is
O(n * 1440 * rectangles), exact, with backpointers for witnesses.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

MINUTES_PER_DAY = 1440
LAST_MINUTE = MINUTES_PER_DAY - 1
NEG_INF = -10**18
POS_INF = 10**18


@dataclass(frozen=True)
class CallRecord:
    call_id: str
    seq: int
    berth_lo: int
    berth_hi: int
    unberth_lo: int
    unberth_hi: int


@dataclass(frozen=True)
class InventoryRecord:
    minute: int
    present_call_ids: Tuple[str, ...] = ()
    empty: bool = False


@dataclass(frozen=True)
class ScheduleEntry:
    call_id: str
    seq: int
    berth_min: int
    unberth_min: int


@dataclass(frozen=True)
class Schedule:
    total_minutes: int
    entries: List[ScheduleEntry]


@dataclass(frozen=True)
class SolveResult:
    feasible: bool
    reason: Optional[str] = None
    min_schedule: Optional[Schedule] = None
    max_schedule: Optional[Schedule] = None


# ---------------------------------------------------------------------------
# structural validation


def _structural_error(
    calls: Sequence[CallRecord],
    inventories: Sequence[InventoryRecord],
    window_start: int,
    window_end: int,
) -> Optional[str]:
    if not (0 <= window_start < window_end <= MINUTES_PER_DAY):
        return "berth window must satisfy 0 <= start_min < end_min <= 1440"
    call_ids: set[str] = set()
    seqs: set[int] = set()
    for c in calls:
        if not c.call_id:
            return "call_id must not be empty"
        if c.call_id in call_ids:
            return f"duplicate call_id {c.call_id}"
        call_ids.add(c.call_id)
        if c.seq in seqs:
            return f"duplicate call seq {c.seq}"
        seqs.add(c.seq)
        if not (
            0 <= c.berth_lo <= c.berth_hi <= LAST_MINUTE
            and 0 <= c.unberth_lo <= c.unberth_hi <= LAST_MINUTE
        ):
            return f"call {c.call_id} has an invalid minute range"
        if c.berth_lo > c.unberth_hi:
            return (
                f"call {c.call_id} cannot satisfy berth <= unberth: "
                f"berth range starts after unberth range ends"
            )
    minutes: set[int] = set()
    for inv in inventories:
        if not 0 <= inv.minute <= LAST_MINUTE:
            return f"inventory minute {inv.minute} is outside the day"
        if inv.minute in minutes:
            return f"duplicate inventory record at minute {inv.minute}"
        minutes.add(inv.minute)
        if inv.empty and inv.present_call_ids:
            return f"inventory at minute {inv.minute} is empty but names calls"
        if not inv.empty and not inv.present_call_ids:
            return (
                f"inventory at minute {inv.minute} names no calls and is not empty"
            )
        if len(set(inv.present_call_ids)) != len(inv.present_call_ids):
            return f"inventory at minute {inv.minute} repeats a call id"
        for cid in inv.present_call_ids:
            if cid not in call_ids:
                return (
                    f"inventory at minute {inv.minute} names unknown call {cid}"
                )
    return None


# ---------------------------------------------------------------------------
# admissible (berth, unberth) rectangles for one call


Rect = Tuple[int, int, int, int]  # b_lo, b_hi, u_lo, u_hi


def allowed_rects(
    call: CallRecord,
    inventories: Sequence[InventoryRecord],
    window_start: int,
    window_end: int,
) -> List[Rect]:
    """All (b, u) pairs for ``call`` that honour its ranges and inventories.

    Returned as a list of non-overlapping rectangles, one per free gap when the
    call is never observed present, or one rectangle when it is observed.
    ``b <= u`` is enforced by the caller/optimiser, not here.
    """
    b_lo = max(call.berth_lo, window_start)
    b_hi = min(call.berth_hi, window_end - 1)
    u_lo = max(call.unberth_lo, window_start)
    u_hi = min(call.unberth_hi, window_end - 1)
    if b_lo > b_hi or u_lo > u_hi:
        return []

    present: List[int] = []
    absent: List[int] = []
    for inv in inventories:
        if not inv.empty and call.call_id in inv.present_call_ids:
            present.append(inv.minute)
        else:
            absent.append(inv.minute)

    if present:
        p_min, p_max = min(present), max(present)
        if any(p_min <= a <= p_max for a in absent):
            # the interval would have to cover a minute at which the call is
            # recorded as absent
            return []
        below = [a for a in absent if a < p_min]
        above = [a for a in absent if a > p_max]
        if below:
            b_lo = max(b_lo, max(below) + 1)
        if above:
            u_hi = min(u_hi, min(above) - 1)
        b_hi = min(b_hi, p_min)  # must be present at p_min
        u_lo = max(u_lo, p_max)  # must be present at p_max
        if b_lo > b_hi or u_lo > u_hi:
            return []
        return [(b_lo, b_hi, u_lo, u_hi)]

    # The call is absent at every inventory minute: its whole interval must fit
    # inside one gap between consecutive inventory minutes (or the day edges).
    absent_sorted = sorted(set(absent))
    boundaries = [window_start - 1] + absent_sorted + [window_end]
    rects: List[Rect] = []
    for left, right in zip(boundaries, boundaries[1:]):
        gap_lo = left + 1
        gap_hi = right - 1
        nb_lo = max(b_lo, gap_lo)
        nb_hi = min(b_hi, gap_hi)
        nu_lo = max(u_lo, gap_lo)
        nu_hi = min(u_hi, gap_hi)
        if nb_lo <= nb_hi and nu_lo <= nu_hi:
            rects.append((nb_lo, nb_hi, nu_lo, nu_hi))
    return rects


# ---------------------------------------------------------------------------
# dynamic programme


def _better(candidate: int, current: int, maximize: bool) -> bool:
    return candidate > current if maximize else candidate < current


def optimize(
    calls: Sequence[CallRecord],
    rects_per_call: Sequence[Sequence[Rect]],
    maximize: bool,
) -> Optional[Tuple[int, List[Tuple[int, int]]]]:
    """Best total plus per-call (b, u) for calls in ``calls`` order.

    ``None`` means the constraints are infeasible.

    Transition value for a pair ``(b, u)`` is ``A(b) + (u - b)`` where
    ``A(b) = best(dp[b], 1 + prefix(b-1))`` is the best total carried into
    berth minute ``b``: either the previous call unberthed exactly at ``b``
    (sharing minute ``b``, so it is not counted twice), or it unberthed earlier
    and minute ``b`` is new.  For each unberth minute ``u`` the best
    ``A(b) - b`` over admissible ``b <= u`` is maintained with a sweep, so the
    whole call costs O(1440) rather than O(1440^2).
    """
    n = len(calls)
    if n == 0:
        return 0, []

    worst = NEG_INF if maximize else POS_INF
    # dp[u] = best total so far whose last unberth minute is exactly u.
    dp: List[int] = [worst] * MINUTES_PER_DAY
    # args[i][u] = (previous_unberth, berth_minute) for call i unberthing at u.
    args: List[List[Optional[Tuple[Optional[int], int]]]] = [
        [None] * MINUTES_PER_DAY for _ in range(n)
    ]

    for i in range(n):
        # ---- best value carried into each berth minute b -----------------
        a_val: List[Optional[int]] = [None] * MINUTES_PER_DAY
        a_prev: List[Optional[int]] = [None] * MINUTES_PER_DAY
        if i == 0:
            for b in range(MINUTES_PER_DAY):
                a_val[b] = 1  # first call: minute b is new, prev = none
                a_prev[b] = None
        else:
            prefix_best: List[int] = [worst] * MINUTES_PER_DAY
            prefix_arg: List[int] = [-1] * MINUTES_PER_DAY
            running = worst
            running_arg = -1
            for j in range(MINUTES_PER_DAY):
                if _better(dp[j], running, maximize):
                    running = dp[j]
                    running_arg = j
                prefix_best[j] = running
                prefix_arg[j] = running_arg
            for b in range(MINUTES_PER_DAY):
                share = dp[b] if dp[b] > NEG_INF // 2 else None
                share_prev: Optional[int] = b
                later: Optional[int] = None
                later_prev: Optional[int] = None
                if b > 0 and prefix_best[b - 1] > NEG_INF // 2:
                    later = prefix_best[b - 1] + 1
                    later_prev = prefix_arg[b - 1]
                if share is None and later is None:
                    continue
                if later is None or (
                    share is not None and not _better(later, share, maximize)
                ):
                    a_val[b] = share
                    a_prev[b] = share_prev
                else:
                    a_val[b] = later
                    a_prev[b] = later_prev

        new_dp: List[int] = [worst] * MINUTES_PER_DAY
        new_args: List[Optional[Tuple[Optional[int], int]]] = [None] * MINUTES_PER_DAY

        for b_lo, b_hi, u_lo, u_hi in rects_per_call[i]:
            running_val: Optional[int] = None
            running_b = -1
            b_ptr = b_lo
            for u in range(u_lo, u_hi + 1):
                stop = min(b_hi, u)
                while b_ptr <= stop:
                    av = a_val[b_ptr]
                    if av is not None:
                        cand = av - b_ptr
                        if running_val is None or _better(cand, running_val, maximize):
                            running_val = cand
                            running_b = b_ptr
                    b_ptr += 1
                if running_val is None:
                    continue
                value = running_val + u
                if _better(value, new_dp[u], maximize):
                    new_dp[u] = value
                    new_args[u] = (a_prev[running_b], running_b)
        dp = new_dp
        args[i] = new_args

    best_u = -1
    for u in range(MINUTES_PER_DAY):
        if best_u == -1 or _better(dp[u], dp[best_u], maximize):
            best_u = u
    if best_u == -1:
        return None
    best = dp[best_u]
    if (not maximize and best >= POS_INF // 2) or (maximize and best <= NEG_INF // 2):
        return None

    picks: List[Tuple[int, int]] = [(0, 0)] * n
    u = best_u
    for i in range(n - 1, -1, -1):
        entry = args[i][u]
        if entry is None:
            return None  # unreachable in practice
        prev, b = entry
        picks[i] = (b, u)
        if i > 0:
            if prev is None:
                return None
            u = prev
    return best, picks


def union_minutes(entries: Sequence[ScheduleEntry]) -> int:
    """Count distinct occupied minutes (inclusive intervals)."""
    if not entries:
        return 0
    occupied = [False] * MINUTES_PER_DAY
    for e in entries:
        for m in range(e.berth_min, e.unberth_min + 1):
            occupied[m] = True
    return sum(occupied)


def validate_schedule(
    calls: Sequence[CallRecord],
    inventories: Sequence[InventoryRecord],
    window_start: int,
    window_end: int,
    entries: Sequence[ScheduleEntry],
) -> Tuple[bool, Optional[str]]:
    """Independent checker used by tests and the demo."""
    by_id: Dict[str, ScheduleEntry] = {e.call_id: e for e in entries}
    if len(by_id) != len(entries) or set(by_id) != {c.call_id for c in calls}:
        return False, "schedule must name each call exactly once"
    ordered_calls = sorted(calls, key=lambda c: c.seq)
    previous_u: Optional[int] = None
    for c in ordered_calls:
        e = by_id[c.call_id]
        if not (
            window_start <= e.berth_min <= e.unberth_min <= window_end - 1
        ):
            return False, f"call {c.call_id} outside berth window"
        if not (c.berth_lo <= e.berth_min <= c.berth_hi):
            return False, f"call {c.call_id} berth minute outside recorded range"
        if not (c.unberth_lo <= e.unberth_min <= c.unberth_hi):
            return False, f"call {c.call_id} unberth minute outside recorded range"
        if previous_u is not None and e.berth_min < previous_u:
            return False, f"call {c.call_id} overlaps the previous call"
        previous_u = e.unberth_min
    for inv in inventories:
        present = set(inv.present_call_ids)
        for c in calls:
            e = by_id[c.call_id]
            on_berth = e.berth_min <= inv.minute <= e.unberth_min
            if on_berth != (c.call_id in present):
                return (
                    False,
                    f"inventory at minute {inv.minute} disagrees for call {c.call_id}",
                )
    return True, None


def solve(
    calls: Sequence[CallRecord],
    inventories: Sequence[InventoryRecord],
    window_start: int,
    window_end: int,
) -> SolveResult:
    """Compute reachable min/max occupied minutes and one witness each."""
    reason = _structural_error(calls, inventories, window_start, window_end)
    if reason is not None:
        return SolveResult(feasible=False, reason=reason)

    ordered = sorted(calls, key=lambda c: c.seq)
    if not ordered:
        if any(not inv.empty for inv in inventories):
            return SolveResult(
                feasible=False,
                reason="inventory records name calls but there are no calls",
            )
        empty = Schedule(total_minutes=0, entries=[])
        return SolveResult(feasible=True, min_schedule=empty, max_schedule=empty)

    rects_per_call = [
        allowed_rects(c, inventories, window_start, window_end) for c in ordered
    ]
    for call, rects in zip(ordered, rects_per_call, strict=True):
        if not rects:
            return SolveResult(
                feasible=False,
                reason=(
                    f"call {call.call_id} has no berth/unberth minute pair "
                    f"consistent with its ranges, the berth window and the "
                    f"inventory records"
                ),
            )

    def build(maximize: bool) -> Tuple[Optional[Schedule], Optional[str]]:
        outcome = optimize(ordered, rects_per_call, maximize)
        if outcome is None:
            return None, "the recorded order cannot be satisfied without overlap"
        total, picks = outcome
        entries = [
            ScheduleEntry(
                call_id=ordered[i].call_id,
                seq=ordered[i].seq,
                berth_min=picks[i][0],
                unberth_min=picks[i][1],
            )
            for i in range(len(ordered))
        ]
        real_total = union_minutes(entries)
        if real_total != total:
            return None, "internal error: DP total does not match witness"
        return Schedule(total_minutes=real_total, entries=entries), None

    min_schedule, min_reason = build(False)
    max_schedule, max_reason = build(True)
    if min_schedule is None or max_schedule is None:
        return SolveResult(
            feasible=False,
            reason=min_reason or max_reason or "no feasible assignment",
        )
    return SolveResult(
        feasible=True, min_schedule=min_schedule, max_schedule=max_schedule
    )

"""Service layer: reads, extrema queries, and atomic batch corrections."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

from .models import (
    BatchCorrection,
    BatchResult,
    BerthDayIn,
    BerthDayOut,
    CallIn,
    CallOut,
    ExtremaResponse,
    InventoryIn,
    InventoryOut,
    PlanEntry,
    PlanResponse,
)
from .solver import (
    CallRecord,
    InventoryRecord,
    Schedule,
    SolveResult,
    solve,
    validate_schedule,
)
from .store import Store


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


def _canonical(ids: Sequence[str]) -> Tuple[str, ...]:
    return tuple(sorted(set(ids)))


@dataclass(frozen=True)
class _LoadedDay:
    berth_id: str
    utc_date: str
    window_start: int
    window_end: int
    calls: List[CallRecord]
    inventories: List[InventoryRecord]

    def with_records(
        self,
        calls: Sequence[CallRecord],
        inventories: Sequence[InventoryRecord],
    ) -> "_LoadedDay":
        return _LoadedDay(
            berth_id=self.berth_id,
            utc_date=self.utc_date,
            window_start=self.window_start,
            window_end=self.window_end,
            calls=list(calls),
            inventories=list(inventories),
        )


class Service:
    def __init__(self, store: Store) -> None:
        self.store = store

    def init(self) -> None:
        self.store.init_schema()

    # -- berth-days ----------------------------------------------------------

    def create_berth_day(self, payload: BerthDayIn) -> BerthDayOut:
        with self.store.transaction() as conn:
            version = self.store.get_version(conn)
            self.store.get_or_create_berth(conn, payload.berth_id, payload.utc_date)
        return BerthDayOut(
            berth_id=payload.berth_id, utc_date=payload.utc_date, version=version
        )

    def get_berth_day(self, berth_id: str, utc_date: str) -> BerthDayOut:
        with self.store.connection() as conn:
            self._require_berth(conn, berth_id, utc_date)
            version = self.store.get_version(conn)
        return BerthDayOut(berth_id=berth_id, utc_date=utc_date, version=version)

    def reset_berth_day(self, berth_id: str, utc_date: str) -> BerthDayOut:
        """Delete all calls and inventory of a berth-day (idempotent).

        Exists so demos and re-seeding are repeatable; it does not touch other
        berth-days.
        """
        with self.store.transaction() as conn:
            self._require_berth(conn, berth_id, utc_date)
            self.store.delete_day_records(conn, berth_id, utc_date)
            version = self.store.get_version(conn)
        return BerthDayOut(berth_id=berth_id, utc_date=utc_date, version=version)

    # -- reads ---------------------------------------------------------------

    def list_calls(self, berth_id: str, utc_date: str) -> List[CallOut]:
        day = self._load(berth_id, utc_date)
        return [
            CallOut(
                berth_id=day.berth_id,
                utc_date=day.utc_date,
                call_id=c.call_id,
                seq=c.seq,
                berth_min_from=c.berth_lo,
                berth_min_to=c.berth_hi,
                unberth_min_from=c.unberth_lo,
                unberth_min_to=c.unberth_hi,
            )
            for c in sorted(day.calls, key=lambda c: c.seq)
        ]

    def list_inventories(self, berth_id: str, utc_date: str) -> List[InventoryOut]:
        with self.store.connection() as conn:
            self._require_berth(conn, berth_id, utc_date)
            rows = self.store.list_inventories(conn, berth_id, utc_date)
        return [self._inventory_out(berth_id, utc_date, r) for r in rows]

    @staticmethod
    def _inventory_out(berth_id: str, utc_date: str, row) -> InventoryOut:
        return InventoryOut(
            berth_id=berth_id,
            utc_date=utc_date,
            berth_min=row["berth_min"],
            present_call_ids=json.loads(row["present_json"]),
            empty=bool(row["empty"]),
        )

    # -- writes --------------------------------------------------------------

    def add_call(self, payload: CallIn) -> CallOut:
        with self.store.transaction() as conn:
            berth = self._require_berth(conn, payload.berth_id, payload.utc_date)
            if payload.berth_min_from < berth["window_start"] or (
                payload.unberth_min_to >= berth["window_end"]
            ):
                raise Conflict(
                    f"call {payload.call_id} must berth and unberth inside the "
                    f"berth window [{berth['window_start']}, "
                    f"{berth['window_end']})"
                )
            existing = self.store.get_call(conn, payload.call_id)
            if existing is not None:
                same = (
                    existing["berth_id"] == payload.berth_id
                    and existing["utc_date"] == payload.utc_date
                    and existing["seq"] == payload.seq
                    and existing["berth_lo"] == payload.berth_min_from
                    and existing["berth_hi"] == payload.berth_min_to
                    and existing["unberth_lo"] == payload.unberth_min_from
                    and existing["unberth_hi"] == payload.unberth_min_to
                )
                if same:
                    return self._call_out(payload.berth_id, payload.utc_date, existing)
                raise Conflict(f"call {payload.call_id} already exists")
            self.store.insert_call(
                conn,
                call_id=payload.call_id,
                berth_id=payload.berth_id,
                utc_date=payload.utc_date,
                seq=payload.seq,
                berth_lo=payload.berth_min_from,
                berth_hi=payload.berth_min_to,
                unberth_lo=payload.unberth_min_from,
                unberth_hi=payload.unberth_min_to,
            )
            self._ensure_feasible(conn, payload.berth_id, payload.utc_date)
            row = self.store.get_call(conn, payload.call_id)
        return self._call_out(payload.berth_id, payload.utc_date, row)

    @staticmethod
    def _call_out(berth_id: str, utc_date: str, row) -> CallOut:
        return CallOut(
            berth_id=berth_id,
            utc_date=utc_date,
            call_id=row["call_id"],
            seq=row["seq"],
            berth_min_from=row["berth_lo"],
            berth_min_to=row["berth_hi"],
            unberth_min_from=row["unberth_lo"],
            unberth_min_to=row["unberth_hi"],
        )

    def add_inventory(self, payload: InventoryIn) -> InventoryOut:
        with self.store.transaction() as conn:
            berth = self._require_berth(conn, payload.berth_id, payload.utc_date)
            if not (berth["window_start"] <= payload.berth_min < berth["window_end"]):
                raise Conflict(
                    f"inventory minute {payload.berth_min} is outside the berth "
                    f"window [{berth['window_start']}, {berth['window_end']})"
                )
            known = {
                r["call_id"]
                for r in self.store.list_calls(
                    conn, payload.berth_id, payload.utc_date
                )
            }
            unknown = sorted(set(payload.present_call_ids or []) - known)
            if unknown:
                raise Conflict(
                    f"inventory names calls not on this berth-day: {unknown}"
                )
            self.store.put_inventory(
                conn,
                berth_id=payload.berth_id,
                utc_date=payload.utc_date,
                minute=payload.berth_min,
                present_call_ids=payload.present_call_ids or [],
                empty=bool(payload.empty),
            )
            self._ensure_feasible(conn, payload.berth_id, payload.utc_date)
            row = self.store.get_inventory(
                conn, payload.berth_id, payload.utc_date, payload.berth_min
            )
        return self._inventory_out(payload.berth_id, payload.utc_date, row)

    # -- extrema -------------------------------------------------------------

    def extrema(self, berth_id: str, utc_date: str) -> ExtremaResponse:
        with self.store.connection() as conn:
            day = self._load_with(conn, berth_id, utc_date)
            version = self.store.get_version(conn)
        return self._solve(day, version)

    def _solve(self, day: _LoadedDay, version: int) -> ExtremaResponse:
        result: SolveResult = solve(
            day.calls, day.inventories, day.window_start, day.window_end
        )
        if not result.feasible:
            return ExtremaResponse(
                berth_id=day.berth_id,
                utc_date=day.utc_date,
                feasible=False,
                reason=result.reason,
                version=version,
            )
        assert result.min_schedule is not None and result.max_schedule is not None
        return ExtremaResponse(
            berth_id=day.berth_id,
            utc_date=day.utc_date,
            feasible=True,
            min_total_minutes=result.min_schedule.total_minutes,
            max_total_minutes=result.max_schedule.total_minutes,
            min_plan=self._plan(day, result.min_schedule),
            max_plan=self._plan(day, result.max_schedule),
            version=version,
        )

    @staticmethod
    def _plan(day: _LoadedDay, schedule: Schedule) -> PlanResponse:
        ok, message = validate_schedule(
            day.calls,
            day.inventories,
            day.window_start,
            day.window_end,
            schedule.entries,
        )
        if not ok:
            raise RuntimeError(f"internal error, invalid witness: {message}")
        ordered = sorted(schedule.entries, key=lambda e: e.seq)
        return PlanResponse(
            total_minutes=schedule.total_minutes,
            schedule=[
                PlanEntry(
                    call_id=e.call_id,
                    seq=e.seq,
                    berth_min=e.berth_min,
                    unberth_min=e.unberth_min,
                )
                for e in ordered
            ],
        )

    # -- batch correction ----------------------------------------------------

    def correct_batch(
        self, berth_id: str, utc_date: str, batch: BatchCorrection
    ) -> BatchResult:
        """Validate the whole batch, then commit it atomically.

        On rejection nothing is written, the version is unchanged, and
        ``extrema`` reports the still-current (original) results.
        """
        with self.store.transaction() as conn:
            version = self.store.get_version(conn)
            day = self._load_with(conn, berth_id, utc_date)

            try:
                candidate = self._apply_corrections(day, batch)
            except ValueError as exc:
                return BatchResult(
                    applied=False,
                    rejected_reason=str(exc),
                    version=version,
                    extrema=self._solve(day, version),
                )

            verdict = solve(
                candidate.calls,
                candidate.inventories,
                candidate.window_start,
                candidate.window_end,
            )
            if not verdict.feasible:
                return BatchResult(
                    applied=False,
                    rejected_reason=verdict.reason or "batch has no feasible schedule",
                    version=version,
                    extrema=self._solve(day, version),
                )

            for correction in batch.calls:
                original = next(
                    c for c in day.calls if c.call_id == correction.call_id
                )
                self.store.update_call_ranges(
                    conn,
                    call_id=correction.call_id,
                    berth_lo=_or(correction.berth_min_from, original.berth_lo),
                    berth_hi=_or(correction.berth_min_to, original.berth_hi),
                    unberth_lo=_or(
                        correction.unberth_min_from, original.unberth_lo
                    ),
                    unberth_hi=_or(
                        correction.unberth_min_to, original.unberth_hi
                    ),
                )
            for correction in batch.inventories:
                self.store.put_inventory(
                    conn,
                    berth_id=berth_id,
                    utc_date=utc_date,
                    minute=correction.berth_min,
                    present_call_ids=correction.present_call_ids or [],
                    empty=bool(correction.empty),
                )
            new_version = self.store.bump_version(conn)
            committed = self._load_with(conn, berth_id, utc_date)
            extrema = self._solve(committed, new_version)
        return BatchResult(
            applied=True,
            rejected_reason=None,
            version=new_version,
            extrema=extrema,
        )

    # -- internals -----------------------------------------------------------

    def _require_berth(self, conn, berth_id: str, utc_date: str):
        row = self.store.get_berth(conn, berth_id, utc_date)
        if row is None:
            raise NotFound(f"berth {berth_id} on {utc_date} not found")
        return row

    def _ensure_feasible(self, conn, berth_id: str, utc_date: str) -> None:
        """Abort the surrounding transaction unless the stored day is feasible.

        Single-record writes are rejected (rolled back) when they would leave
        the berth-day with no schedule satisfying all records, so the stored
        state always has a well-defined answer.  Batch corrections validate the
        candidate state before writing instead, and report ``applied=false``.
        """
        day = self._load_with(conn, berth_id, utc_date)
        verdict = solve(
            day.calls, day.inventories, day.window_start, day.window_end
        )
        if not verdict.feasible:
            raise Conflict(
                "record would make the berth-day infeasible: "
                + (verdict.reason or "no feasible schedule")
            )

    def _load(self, berth_id: str, utc_date: str) -> _LoadedDay:
        with self.store.connection() as conn:
            return self._load_with(conn, berth_id, utc_date)

    def _load_with(self, conn, berth_id: str, utc_date: str) -> _LoadedDay:
        berth = self._require_berth(conn, berth_id, utc_date)
        calls = [
            CallRecord(
                call_id=r["call_id"],
                seq=r["seq"],
                berth_lo=r["berth_lo"],
                berth_hi=r["berth_hi"],
                unberth_lo=r["unberth_lo"],
                unberth_hi=r["unberth_hi"],
            )
            for r in self.store.list_calls(conn, berth_id, utc_date)
        ]
        inventories = [
            InventoryRecord(
                minute=r["berth_min"],
                present_call_ids=_canonical(json.loads(r["present_json"])),
                empty=bool(r["empty"]),
            )
            for r in self.store.list_inventories(conn, berth_id, utc_date)
        ]
        return _LoadedDay(
            berth_id=berth_id,
            utc_date=utc_date,
            window_start=berth["window_start"],
            window_end=berth["window_end"],
            calls=calls,
            inventories=inventories,
        )

    def _apply_corrections(
        self, day: _LoadedDay, batch: BatchCorrection
    ) -> _LoadedDay:
        calls_by_id = {c.call_id: c for c in day.calls}
        for correction in batch.calls:
            if correction.call_id not in calls_by_id:
                raise ValueError(
                    f"call {correction.call_id} does not belong to berth "
                    f"{day.berth_id} on {day.utc_date}"
                )

        new_calls: Dict[str, CallRecord] = dict(calls_by_id)
        for correction in batch.calls:
            original = calls_by_id[correction.call_id]
            b_lo = _or(correction.berth_min_from, original.berth_lo)
            b_hi = _or(correction.berth_min_to, original.berth_hi)
            u_lo = _or(correction.unberth_min_from, original.unberth_lo)
            u_hi = _or(correction.unberth_min_to, original.unberth_hi)
            if b_lo > b_hi:
                raise ValueError(
                    f"call {correction.call_id}: berth_min_from must be <= "
                    f"berth_min_to"
                )
            if u_lo > u_hi:
                raise ValueError(
                    f"call {correction.call_id}: unberth_min_from must be <= "
                    f"unberth_min_to"
                )
            if b_lo > u_hi:
                raise ValueError(
                    f"call {correction.call_id}: berth range starts after the "
                    f"unberth range ends"
                )
            if b_lo < day.window_start or u_hi >= day.window_end:
                raise ValueError(
                    f"call {correction.call_id} would leave the berth window "
                    f"[{day.window_start}, {day.window_end})"
                )
            new_calls[correction.call_id] = CallRecord(
                call_id=original.call_id,
                seq=original.seq,
                berth_lo=b_lo,
                berth_hi=b_hi,
                unberth_lo=u_lo,
                unberth_hi=u_hi,
            )

        inv_by_minute: Dict[int, InventoryRecord] = {
            inv.minute: inv for inv in day.inventories
        }
        known = set(new_calls)
        for correction in batch.inventories:
            if not (day.window_start <= correction.berth_min < day.window_end):
                raise ValueError(
                    f"inventory minute {correction.berth_min} is outside the "
                    f"berth window [{day.window_start}, {day.window_end})"
                )
            if correction.empty and correction.present_call_ids:
                raise ValueError(
                    f"inventory at minute {correction.berth_min} is empty but "
                    f"names calls"
                )
            if not correction.empty and not correction.present_call_ids:
                raise ValueError(
                    f"inventory at minute {correction.berth_min} names no calls "
                    f"and is not marked empty"
                )
            unknown = sorted(set(correction.present_call_ids or []) - known)
            if unknown:
                raise ValueError(
                    f"inventory at minute {correction.berth_min} names calls not "
                    f"on this berth-day: {unknown}"
                )
            inv_by_minute[correction.berth_min] = InventoryRecord(
                minute=correction.berth_min,
                present_call_ids=_canonical(correction.present_call_ids or []),
                empty=bool(correction.empty),
            )

        return day.with_records(
            list(new_calls.values()),
            sorted(inv_by_minute.values(), key=lambda i: i.minute),
        )


def _or(value, fallback):
    return value if value is not None else fallback

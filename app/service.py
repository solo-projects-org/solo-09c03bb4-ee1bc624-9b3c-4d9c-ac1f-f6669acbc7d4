"""Service layer: reads, extrema queries, and atomic batch corrections."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Sequence, Tuple

from .models import (
    BatchCorrection,
    BatchResult,
    BerthDayIn,
    BerthDayOut,
    CallIn,
    CallOut,
    ExtremaResponse,
    GateAssociationOut,
    GateByCallOut,
    GateCandidateOut,
    GateConfirmIn,
    GateConfirmOut,
    GateQueryOut,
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
class _GateRecord:
    record_no: str
    gate_min: int
    call_id: str


@dataclass(frozen=True)
class _LoadedDay:
    berth_id: str
    utc_date: str
    window_start: int
    window_end: int
    calls: List[CallRecord]
    inventories: List[InventoryRecord]
    gates: List[_GateRecord]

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
            gates=list(self.gates),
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
        gates = [
            GateAssociationOut(
                berth_id=day.berth_id,
                utc_date=day.utc_date,
                record_no=g.record_no,
                gate_min=g.gate_min,
                call_id=g.call_id,
            )
            for g in sorted(day.gates, key=lambda g: (g.gate_min, g.record_no))
        ]
        pinned, pin_reason = _pin_calls(day.calls, day.gates)
        if pin_reason is not None:
            return ExtremaResponse(
                berth_id=day.berth_id,
                utc_date=day.utc_date,
                feasible=False,
                reason=pin_reason,
                version=version,
                gate_associations=gates,
            )
        result: SolveResult = solve(
            pinned, day.inventories, day.window_start, day.window_end
        )
        if not result.feasible:
            return ExtremaResponse(
                berth_id=day.berth_id,
                utc_date=day.utc_date,
                feasible=False,
                reason=result.reason,
                version=version,
                gate_associations=gates,
            )
        assert result.min_schedule is not None and result.max_schedule is not None
        return ExtremaResponse(
            berth_id=day.berth_id,
            utc_date=day.utc_date,
            feasible=True,
            min_total_minutes=result.min_schedule.total_minutes,
            max_total_minutes=result.max_schedule.total_minutes,
            min_plan=self._plan(
                pinned, day.inventories, day.window_start, day.window_end,
                result.min_schedule,
            ),
            max_plan=self._plan(
                pinned, day.inventories, day.window_start, day.window_end,
                result.max_schedule,
            ),
            version=version,
            gate_associations=gates,
        )

    @staticmethod
    def _plan(
        calls: Sequence[CallRecord],
        inventories: Sequence[InventoryRecord],
        window_start: int,
        window_end: int,
        schedule: Schedule,
    ) -> PlanResponse:
        ok, message = validate_schedule(
            calls,
            inventories,
            window_start,
            window_end,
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
            pinned, pin_reason = _pin_calls(candidate.calls, candidate.gates)
            if pin_reason is not None or not solve(
                pinned,
                candidate.inventories,
                candidate.window_start,
                candidate.window_end,
            ).feasible:
                return BatchResult(
                    applied=False,
                    rejected_reason=(
                        pin_reason
                        or "batch would break a confirmed gate-log association"
                    ),
                    version=version,
                    extrema=self._solve(day, version),
                )

            # Everything below runs inside the same IMMEDIATE transaction that
            # read ``version``, so the batch is applied against exactly the
            # data that was validated; nothing can interleave.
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

    # -- gate-log associations ---------------------------------------------

    def query_gate(
        self, berth_id: str, utc_date: str, record_no: str, gate_min: int
    ) -> GateQueryOut:
        """Calls that could own one gate-log record, from a single snapshot.

        The gate closing only proves that *some* call was at berth at that
        minute; two calls handing over at the same minute can both match.
        Each candidate is returned with a witness schedule for the whole day
        that keeps every call, inventory and confirmed association satisfied
        while placing the record's minute inside that call's berth interval.
        """
        # Read records, confirmed associations and the version inside one
        # read transaction so the answer cannot mix two committed states.
        with self.store.snapshot() as conn:
            day = self._load_with(conn, berth_id, utc_date)
            version = self.store.get_version(conn)

        if not (day.window_start <= gate_min < day.window_end):
            raise Conflict(
                f"gate minute {gate_min} is outside the berth window "
                f"[{day.window_start}, {day.window_end})"
            )

        base = dict(
            berth_id=berth_id,
            utc_date=utc_date,
            record_no=record_no,
            gate_min=gate_min,
            version=version,
        )
        pinned, pin_reason = _pin_calls(day.calls, day.gates)
        if pin_reason is not None:
            return GateQueryOut(
                **base, feasible=False, reason=pin_reason, candidates=[]
            )
        if not pinned:
            return GateQueryOut(**base, feasible=True, candidates=[])

        solved = solve(
            pinned, day.inventories, day.window_start, day.window_end
        )
        if not solved.feasible:
            return GateQueryOut(
                **base, feasible=False, reason=solved.reason, candidates=[]
            )

        # A call is bound to at most one gate record.  A call already bound to
        # this record stays its candidate; a call bound to another record is
        # still physically possible but cannot take this one.
        blocked: Dict[str, _GateRecord] = {}
        for gate in day.gates:
            if gate.record_no != record_no:
                blocked[gate.call_id] = gate

        candidates = []
        for call in sorted(pinned, key=lambda c: c.seq):
            # Force this call's interval to cover the gate minute; the rest of
            # the day is unchanged, so any schedule found satisfies every
            # other record as well.
            scoped, ok, _ = _require_at_gate(pinned, call.call_id, gate_min)
            if not ok:
                continue
            verdict = solve(
                scoped, day.inventories, day.window_start, day.window_end
            )
            if not verdict.feasible:
                continue
            schedule = _pick_covering(verdict, call.call_id, gate_min)
            if schedule is None:
                continue
            blocking = blocked.get(call.call_id)
            candidates.append(
                GateCandidateOut(
                    call_id=call.call_id,
                    seq=call.seq,
                    berth_min_from=call.berth_lo,
                    berth_min_to=call.berth_hi,
                    unberth_min_from=call.unberth_lo,
                    unberth_min_to=call.unberth_hi,
                    confirmable=blocking is None,
                    blocked_reason=(
                        None
                        if blocking is None
                        else (
                            f"call {call.call_id} is already associated with "
                            f"gate record {blocking.record_no}"
                        )
                    ),
                    plan=self._plan(
                        scoped, day.inventories, day.window_start,
                        day.window_end, schedule,
                    ),
                )
            )
        return GateQueryOut(**base, feasible=True, candidates=candidates)

    def gate_associations(
        self, berth_id: str, utc_date: str
    ) -> List[GateAssociationOut]:
        with self.store.connection() as conn:
            self._require_berth(conn, berth_id, utc_date)
            rows = self.store.list_gate_associations(conn, berth_id, utc_date)
        return [
            GateAssociationOut(
                berth_id=berth_id,
                utc_date=utc_date,
                record_no=r["record_no"],
                gate_min=r["gate_min"],
                call_id=r["call_id"],
            )
            for r in rows
        ]

    def gates_by_call(
        self, berth_id: str, utc_date: str, call_id: str
    ) -> GateByCallOut:
        """Confirmed gate-log records for one call.

        A call with no association is not an error: it is simply unsupported
        by the gate log, and the empty list says so.
        """
        with self.store.connection() as conn:
            self._require_berth(conn, berth_id, utc_date)
            calls = {
                r["call_id"]
                for r in self.store.list_calls(conn, berth_id, utc_date)
            }
            if call_id not in calls:
                raise NotFound(
                    f"call {call_id} is not on berth {berth_id} on {utc_date}"
                )
            rows = self.store.list_gate_associations_for_call(
                conn, berth_id, utc_date, call_id
            )
            version = self.store.get_version(conn)
        records = [
            GateAssociationOut(
                berth_id=berth_id,
                utc_date=utc_date,
                record_no=r["record_no"],
                gate_min=r["gate_min"],
                call_id=call_id,
            )
            for r in rows
        ]
        return GateByCallOut(
            berth_id=berth_id,
            utc_date=utc_date,
            call_id=call_id,
            version=version,
            gate_minutes=[r.gate_min for r in records],
            records=records,
        )

    def confirm_gate(self, payload: GateConfirmIn) -> GateConfirmOut:
        """Bind a gate record to a call, validated against current data.

        * Re-sending an identical confirmation returns the stored result with
          ``created=false``; nothing is written and the version is unchanged.
        * A berth-day holds at most one association per gate record and per
          call; conflicting bindings are refused with ``409``.
        * The candidate must keep the whole day feasible, i.e. the call's
          berth interval has to be able to cover the gate minute together
          with all calls, inventory and already-confirmed associations.
        """
        with self.store.transaction() as conn:
            version = self.store.get_version(conn)
            day = self._load_with(
                conn, payload.berth_id, payload.utc_date
            )
            existing = self.store.get_gate_association(
                conn, payload.berth_id, payload.utc_date, payload.record_no
            )
            if existing is not None:
                if (
                    existing["gate_min"] == payload.gate_min
                    and existing["call_id"] == payload.call_id
                ):
                    return self._replay_confirm_out(
                        payload,
                        version=int(existing["confirmed_version"]),
                        snapshot_json=existing["snapshot_json"],
                    )
                raise Conflict(
                    f"gate record {payload.record_no} is already associated with "
                    f"call {existing['call_id']} at minute "
                    f"{existing['gate_min']}; the association is immutable"
                )

            bound = self.store.get_gate_association_for_call(
                conn, payload.berth_id, payload.utc_date, payload.call_id
            )
            if bound is not None:
                raise Conflict(
                    f"call {payload.call_id} is already associated with gate "
                    f"record {bound['record_no']} at minute {bound['gate_min']}"
                )

            # A berth-day binds each call to at most one gate record (the
            # schema enforces the same rule).  Reachability of this minute
            # for this call is exactly "does the day stay feasible when that
            # call's interval is narrowed to cover the minute".
            if not (
                day.window_start <= payload.gate_min < day.window_end
            ):
                raise Conflict(
                    f"gate minute {payload.gate_min} is outside the berth "
                    f"window [{day.window_start}, {day.window_end})"
                )
            pinned, pin_reason = _pin_calls(day.calls, day.gates)
            if pin_reason is not None:
                raise Conflict(
                    "confirmed associations are already inconsistent: "
                    + pin_reason
                )
            if payload.call_id not in {c.call_id for c in day.calls}:
                raise Conflict(
                    f"call {payload.call_id} is not on berth {payload.berth_id} "
                    f"on {payload.utc_date}"
                )
            scoped, ok, why = _require_at_gate(
                pinned, payload.call_id, payload.gate_min
            )
            if not ok:
                raise Conflict(
                    f"call {payload.call_id} cannot be at berth at minute "
                    f"{payload.gate_min}: {why}"
                )
            verdict = solve(
                scoped, day.inventories, day.window_start, day.window_end
            )
            if not verdict.feasible or _pick_covering(
                verdict, payload.call_id, payload.gate_min
            ) is None:
                raise Conflict(
                    f"call {payload.call_id} cannot be at berth at minute "
                    f"{payload.gate_min} while the calls, inventory and "
                    f"confirmed associations keep a feasible schedule"
                )

            association = _GateRecord(
                record_no=payload.record_no,
                gate_min=payload.gate_min,
                call_id=payload.call_id,
            )
            self.store.insert_gate_association(
                conn,
                berth_id=payload.berth_id,
                utc_date=payload.utc_date,
                record_no=payload.record_no,
                gate_min=payload.gate_min,
                call_id=payload.call_id,
                version=version,
                snapshot_json=_snapshot_json(
                    replace(day, gates=list(day.gates) + [association])
                ),
            )
            return self._gate_confirm_out(
                conn, payload, created=True, version=version
            )

    def _replay_confirm_out(
        self, payload: GateConfirmIn, *, version: int, snapshot_json: str
    ) -> GateConfirmOut:
        """Reproduce an original confirmation response for an identical resend."""
        snapshot = json.loads(snapshot_json)
        association = GateAssociationOut(
            berth_id=payload.berth_id,
            utc_date=payload.utc_date,
            record_no=payload.record_no,
            gate_min=payload.gate_min,
            call_id=payload.call_id,
        )
        return GateConfirmOut(
            created=False,
            version=version,
            association=association,
            gate_associations=[
                GateAssociationOut(
                    berth_id=payload.berth_id,
                    utc_date=payload.utc_date,
                    record_no=g["record_no"],
                    gate_min=g["gate_min"],
                    call_id=g["call_id"],
                )
                for g in snapshot.get("gate_associations", [])
            ],
        )

    def _gate_confirm_out(
        self, conn, payload: GateConfirmIn, *, created: bool, version: int
    ) -> GateConfirmOut:
        day = self._load_with(conn, payload.berth_id, payload.utc_date)
        associations = [
            GateAssociationOut(
                berth_id=day.berth_id,
                utc_date=day.utc_date,
                record_no=g.record_no,
                gate_min=g.gate_min,
                call_id=g.call_id,
            )
            for g in sorted(day.gates, key=lambda g: (g.gate_min, g.record_no))
        ]
        return GateConfirmOut(
            created=created,
            version=version,
            association=GateAssociationOut(
                berth_id=payload.berth_id,
                utc_date=payload.utc_date,
                record_no=payload.record_no,
                gate_min=payload.gate_min,
                call_id=payload.call_id,
            ),
            gate_associations=associations,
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
        pinned, reason = _pin_calls(day.calls, day.gates)
        if reason is not None:
            raise Conflict(
                "record would make the berth-day infeasible: " + reason
            )
        verdict = solve(
            pinned, day.inventories, day.window_start, day.window_end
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
        gates = [
            _GateRecord(
                record_no=r["record_no"],
                gate_min=r["gate_min"],
                call_id=r["call_id"],
            )
            for r in self.store.list_gate_associations(conn, berth_id, utc_date)
        ]
        return _LoadedDay(
            berth_id=berth_id,
            utc_date=utc_date,
            window_start=berth["window_start"],
            window_end=berth["window_end"],
            calls=calls,
            inventories=inventories,
            gates=gates,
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


def _pin_calls(
    calls: Sequence[CallRecord], gates: Sequence[_GateRecord]
) -> Tuple[List[CallRecord], Optional[str]]:
    """Narrow calls so each confirmed association's minute must be covered.

    A confirmed gate record says only that its call was at berth at that
    minute, which is equivalent to ``berth_lo <= gate_min <= unberth_hi``:
    together with ``b >= berth_lo`` and ``u <= unberth_hi`` it forces
    ``b <= gate_min <= u`` for any admissible pair.  Narrowing the recorded
    ranges is therefore exact, not a heuristic.  The schema allows at most
    one association per call within a berth-day; if several ever exist the
    interval is required to cover their whole span.
    """
    by_call: Dict[str, List[int]] = {}
    for gate in gates:
        by_call.setdefault(gate.call_id, []).append(gate.gate_min)
    known = {c.call_id for c in calls}
    unknown = sorted(set(by_call) - known)
    if unknown:
        return [], f"confirmed associations name calls not on the day: {unknown}"

    pinned: List[CallRecord] = []
    for call in calls:
        minutes = by_call.get(call.call_id)
        if not minutes:
            pinned.append(call)
            continue
        lo, hi = min(minutes), max(minutes)
        new = replace(
            call,
            berth_hi=min(call.berth_hi, lo),
            unberth_lo=max(call.unberth_lo, hi),
        )
        if new.berth_lo > new.berth_hi or new.unberth_lo > new.unberth_hi:
            return [], (
                f"call {call.call_id} cannot be at berth at minutes "
                f"{sorted(set(minutes))} under its recorded ranges"
            )
        if new.berth_lo > new.unberth_hi:
            return [], (
                f"call {call.call_id} cannot be at berth at minutes "
                f"{sorted(set(minutes))} without breaking its berth/unberth order"
            )
        pinned.append(new)
    return pinned, None


def _require_at_gate(
    calls: Sequence[CallRecord], call_id: str, minute: int
) -> Tuple[List[CallRecord], bool, Optional[str]]:
    """Narrow ``call_id`` so any admissible pair must put it at berth at ``minute``.

    ``b >= berth_lo`` and ``u <= unberth_hi`` mean that covering ``minute`` is
    exactly ``berth_lo <= minute <= unberth_hi``; setting
    ``berth_hi = min(berth_hi, minute)`` and
    ``unberth_lo = max(unberth_lo, minute)`` enforces it.  This is exact, so a
    solve over the narrowed ranges decides reachability precisely, and the
    returned schedule can be used as the candidate's witness.
    """
    target = next((c for c in calls if c.call_id == call_id), None)
    if target is None:
        return [], False, f"call {call_id} is not part of the day"
    if not (target.berth_lo <= minute <= target.unberth_hi):
        return [], False, (
            f"minute {minute} is outside the call's feasible berth span "
            f"[{target.berth_lo}, {target.unberth_hi}]"
        )
    narrowed = replace(
        target,
        berth_hi=min(target.berth_hi, minute),
        unberth_lo=max(target.unberth_lo, minute),
    )
    scoped = [narrowed if c.call_id == call_id else c for c in calls]
    return scoped, True, None


def _pick_covering(
    result: SolveResult, call_id: str, minute: int
) -> Optional[Schedule]:
    """A witness from ``result`` whose schedule puts ``call_id`` at ``minute``."""
    for schedule in (result.min_schedule, result.max_schedule):
        if schedule is None:
            continue
        for entry in schedule.entries:
            if entry.call_id == call_id and entry.berth_min <= minute <= (
                entry.unberth_min
            ):
                return schedule
    return None


def _snapshot_json(day: _LoadedDay) -> str:
    """The committed data a confirmation was validated against (audit trail).

    Also records the resulting association list, so an exact replay can return
    the very same response even after later confirmations were added.
    """
    return json.dumps(
        {
            "calls": [
                {
                    "call_id": c.call_id,
                    "seq": c.seq,
                    "berth_lo": c.berth_lo,
                    "berth_hi": c.berth_hi,
                    "unberth_lo": c.unberth_lo,
                    "unberth_hi": c.unberth_hi,
                }
                for c in sorted(day.calls, key=lambda c: c.seq)
            ],
            "inventories": [
                {
                    "minute": i.minute,
                    "present_call_ids": list(i.present_call_ids),
                    "empty": i.empty,
                }
                for i in day.inventories
            ],
            "gate_associations": [
                {
                    "record_no": g.record_no,
                    "gate_min": g.gate_min,
                    "call_id": g.call_id,
                }
                for g in sorted(day.gates, key=lambda g: (g.gate_min, g.record_no))
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    )

"""Pydantic request/response models for the berth occupancy API.

A *berth-day* is the pair (berth_id, utc_date).  Records attached to it are:

* **calls** -- one per vessel call, carrying the recorded order ``seq`` and the
  minute *ranges* for berthing and unberthing.  Only calls that berth and
  unberth on the same UTC date are accepted.
* **inventory** -- a bed-check observation at one minute: either the set of
  calls at berth at that minute, or an explicit empty-berth record.
"""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field, model_validator

DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"


class BerthDayIn(BaseModel):
    berth_id: str = Field(min_length=1, max_length=64)
    utc_date: str = Field(pattern=DATE_PATTERN)


class BerthDayOut(BerthDayIn):
    version: int


class CallIn(BaseModel):
    """A same-day call with minute ranges for berthing and unberthing.

    Ranges are inclusive and lie inside ``0..1439`` (minutes after 00:00 UTC),
    which enforces "same-day berth and unberth".  ``seq`` is the recorded
    vessel order and is unique within the berth-day.
    """

    berth_id: str = Field(min_length=1, max_length=64)
    utc_date: str = Field(pattern=DATE_PATTERN)
    call_id: str = Field(min_length=1, max_length=64)
    seq: int = Field(ge=1, le=100_000)
    berth_min_from: int = Field(ge=0, le=1439)
    berth_min_to: int = Field(ge=0, le=1439)
    unberth_min_from: int = Field(ge=0, le=1439)
    unberth_min_to: int = Field(ge=0, le=1439)

    @model_validator(mode="after")
    def _check_ranges(self) -> "CallIn":
        if self.berth_min_from > self.berth_min_to:
            raise ValueError("berth_min_from must be <= berth_min_to")
        if self.unberth_min_from > self.unberth_min_to:
            raise ValueError("unberth_min_from must be <= unberth_min_to")
        if self.berth_min_from > self.unberth_min_to:
            raise ValueError(
                "berth_min_from must not be after unberth_min_to; a same-day "
                "call cannot berth after the latest possible unberth minute"
            )
        return self


class CallOut(CallIn):
    pass


class InventoryIn(BaseModel):
    """A bed-check record at ``berth_min``.

    Give ``present_call_ids`` (non-empty, unique) for an occupied berth, or
    ``empty=true`` for a confirmed empty berth.  An empty list is rejected so a
    deliberate empty observation must say so explicitly.
    """

    berth_id: str = Field(min_length=1, max_length=64)
    utc_date: str = Field(pattern=DATE_PATTERN)
    berth_min: int = Field(ge=0, le=1439)
    present_call_ids: Optional[List[str]] = None
    empty: Optional[bool] = None

    @model_validator(mode="after")
    def _check_shape(self) -> "InventoryIn":
        if self.empty is True and self.present_call_ids is not None:
            raise ValueError("give either present_call_ids or empty=true, not both")
        if self.empty is not True and self.present_call_ids is None:
            raise ValueError("give present_call_ids or empty=true")
        if self.present_call_ids is not None:
            if len(self.present_call_ids) == 0:
                raise ValueError(
                    "empty present_call_ids is not allowed; use empty=true"
                )
            if len(set(self.present_call_ids)) != len(self.present_call_ids):
                raise ValueError("present_call_ids contains duplicates")
            if any(not cid for cid in self.present_call_ids):
                raise ValueError("present_call_ids must not contain empty ids")
        return self


class InventoryOut(BaseModel):
    """Stored inventory observation.

    ``present_call_ids`` is an empty list exactly when ``empty`` is true.
    """

    berth_id: str
    utc_date: str
    berth_min: int
    present_call_ids: List[str]
    empty: bool


class CallCorrection(BaseModel):
    """Partial correction of one existing call's minute ranges.

    Identity (berth-day, call_id, seq) is immutable; at least one range field
    must be supplied.
    """

    call_id: str = Field(min_length=1, max_length=64)
    berth_min_from: Optional[int] = Field(default=None, ge=0, le=1439)
    berth_min_to: Optional[int] = Field(default=None, ge=0, le=1439)
    unberth_min_from: Optional[int] = Field(default=None, ge=0, le=1439)
    unberth_min_to: Optional[int] = Field(default=None, ge=0, le=1439)

    @model_validator(mode="after")
    def _check_any(self) -> "CallCorrection":
        if all(
            value is None
            for value in (
                self.berth_min_from,
                self.berth_min_to,
                self.unberth_min_from,
                self.unberth_min_to,
            )
        ):
            raise ValueError("correction must change at least one minute field")
        return self


class InventoryCorrection(BaseModel):
    """Add or replace the inventory observation at one minute."""
    berth_min: int = Field(ge=0, le=1439)
    present_call_ids: Optional[List[str]] = None
    empty: Optional[bool] = None

    @model_validator(mode="after")
    def _check_shape(self) -> "InventoryCorrection":
        if self.empty is True and self.present_call_ids is not None:
            raise ValueError("give either present_call_ids or empty=true, not both")
        if self.empty is not True and self.present_call_ids is None:
            raise ValueError("give present_call_ids or empty=true")
        if self.present_call_ids is not None:
            if len(self.present_call_ids) == 0:
                raise ValueError(
                    "empty present_call_ids is not allowed; use empty=true"
                )
            if len(set(self.present_call_ids)) != len(self.present_call_ids):
                raise ValueError("present_call_ids contains duplicates")
            if any(not cid for cid in self.present_call_ids):
                raise ValueError("present_call_ids must not contain empty ids")
        return self


class BatchCorrection(BaseModel):
    """A correction touching both record types in one atomic unit."""

    calls: List[CallCorrection] = Field(default_factory=list)
    inventories: List[InventoryCorrection] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_nonempty(self) -> "BatchCorrection":
        if not self.calls and not self.inventories:
            raise ValueError("batch correction must not be empty")
        return self

    @model_validator(mode="after")
    def _check_unique(self) -> "BatchCorrection":
        call_ids = [c.call_id for c in self.calls]
        if len(set(call_ids)) != len(call_ids):
            raise ValueError("batch correction repeats a call_id")
        minutes = [i.berth_min for i in self.inventories]
        if len(set(minutes)) != len(minutes):
            raise ValueError("batch correction repeats an inventory minute")
        return self


class PlanEntry(BaseModel):
    call_id: str
    seq: int
    berth_min: int
    unberth_min: int


class PlanResponse(BaseModel):
    total_minutes: int
    schedule: List[PlanEntry]


class ExtremaResponse(BaseModel):
    berth_id: str
    utc_date: str
    feasible: bool
    min_total_minutes: Optional[int] = None
    max_total_minutes: Optional[int] = None
    min_plan: Optional[PlanResponse] = None
    max_plan: Optional[PlanResponse] = None
    reason: Optional[str] = None
    version: int
    # Confirmed gate-log associations are part of the berth-day evidence, so
    # they participate in the extrema and in every witness schedule.
    gate_associations: List["GateAssociationOut"] = Field(default_factory=list)


class BatchResult(BaseModel):
    """Outcome of a batch correction.

    ``applied`` is true only when the whole batch was feasible and committed.
    On rejection nothing is written, ``version`` is unchanged, and ``extrema``
    is the unchanged day's current result.
    """

    applied: bool
    rejected_reason: Optional[str] = None
    version: int
    extrema: ExtremaResponse


# -- gate-log association ----------------------------------------------------


class GateQueryIn(BaseModel):
    """A gate-log record: its record number and the minute the gate closed.

    Used by the path-scoped query, where the berth and UTC date come from the
    URL.
    """

    record_no: str = Field(min_length=1, max_length=128)
    gate_min: int = Field(ge=0, le=1439)


class GateRecordIn(GateQueryIn):
    """The same two fields plus the berth-day, for the body-scoped query."""

    berth_id: str = Field(min_length=1, max_length=64)
    utc_date: str = Field(pattern=DATE_PATTERN)


class GateCandidateOut(BaseModel):
    """One call that could still be the vessel behind a gate-log record."""

    call_id: str
    seq: int
    berth_min_from: int
    berth_min_to: int
    unberth_min_from: int
    unberth_min_to: int
    # A witness schedule for the whole still-unconfirmed day in which this
    # record's minute lies inside this call's berth interval.  Every witness
    # satisfies the calls, inventory and *all* confirmed associations.
    plan: PlanResponse
    # False when the call already owns another gate record, so this record
    # cannot be confirmed to it (one record per call).  Such a call is still
    # listed because it could physically be the vessel behind this record.
    confirmable: bool = True
    blocked_reason: Optional[str] = None


class GateQueryOut(BaseModel):
    """Possible calls for one gate-log record, from one snapshot."""

    berth_id: str
    utc_date: str
    record_no: str
    gate_min: int
    # The committed version whose data this answer was computed from.  The
    # whole answer (candidates, plans, summary) comes from this one snapshot.
    version: int
    # True when at least one currently stored record makes the day
    # infeasible; candidates are then empty and ``reason`` explains why.
    feasible: bool
    reason: Optional[str] = None
    # Every call of the snapshot that could be at berth at ``gate_min`` while
    # the day keeps a feasible, confirmed-association-respecting schedule.
    candidates: List[GateCandidateOut] = Field(default_factory=list)


class GateConfirmIn(BaseModel):
    """Bind one gate-log record to one call and name the day it belongs to."""

    berth_id: str = Field(min_length=1, max_length=64)
    utc_date: str = Field(pattern=DATE_PATTERN)
    record_no: str = Field(min_length=1, max_length=128)
    gate_min: int = Field(ge=0, le=1439)
    call_id: str = Field(min_length=1, max_length=64)


class GateAssociationOut(BaseModel):
    berth_id: str
    utc_date: str
    record_no: str
    gate_min: int
    call_id: str


class GateConfirmOut(BaseModel):
    """Result of a confirmation; resending the same data returns it unchanged.

    ``created`` is true only for the request that actually wrote the
    association.  ``version`` is the version at confirmation time (and the
    version of the snapshot used to validate it); an exact replay keeps the
    originally returned ``version`` and ``gate_associations``.
    """

    created: bool
    version: int
    association: GateAssociationOut
    gate_associations: List[GateAssociationOut] = Field(default_factory=list)


class GateByCallOut(BaseModel):
    """Confirmed gate-log records of one call (reconciliation by call)."""

    berth_id: str
    utc_date: str
    call_id: str
    version: int
    gate_minutes: List[int] = Field(default_factory=list)
    records: List[GateAssociationOut] = Field(default_factory=list)

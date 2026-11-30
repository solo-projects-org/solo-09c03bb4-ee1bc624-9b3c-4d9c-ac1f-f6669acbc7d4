"""FastAPI application for berth occupancy bookkeeping."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Response, status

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
)
from .service import Conflict, NotFound, Service
from .store import DEFAULT_DB_PATH, Store

DB_PATH = os.environ.get("BERTH_DB_PATH", DEFAULT_DB_PATH)
store = Store(DB_PATH)
service = Service(store)


@asynccontextmanager
async def lifespan(_: FastAPI):
    service.init()
    yield


app = FastAPI(
    title="Berth Occupancy Extrema",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "Records per-berth-day call orders, berth/unberth minute ranges and "
        "minute inventory observations, and answers the reachable minimum and "
        "maximum occupied minutes for one berth-day, each with a witness "
        "schedule.  Batch corrections of calls and inventory records apply "
        "atomically and only when the whole batch is feasible."
    ),
)


# -- berth-days --------------------------------------------------------------


@app.post(
    "/berth-days",
    response_model=BerthDayOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create (or fetch) a berth-day",
)
def create_berth_day(payload: BerthDayIn) -> BerthDayOut:
    return service.create_berth_day(payload)


@app.get(
    "/berth-days/{berth_id}/{utc_date}",
    response_model=BerthDayOut,
    summary="Read a berth-day",
)
def get_berth_day(berth_id: str, utc_date: str) -> BerthDayOut:
    return _call(service.get_berth_day, berth_id, utc_date)


@app.delete(
    "/berth-days/{berth_id}/{utc_date}/records",
    response_model=BerthDayOut,
    summary="Delete all calls and inventory of a berth-day",
)
def reset_berth_day(berth_id: str, utc_date: str) -> BerthDayOut:
    return _call(service.reset_berth_day, berth_id, utc_date)


# -- calls -------------------------------------------------------------------


@app.post(
    "/calls",
    response_model=CallOut,
    status_code=status.HTTP_201_CREATED,
    summary="Record a same-day call with berth/unberth minute ranges",
)
def add_call(payload: CallIn) -> CallOut:
    return _call(service.add_call, payload)


@app.get(
    "/berth-days/{berth_id}/{utc_date}/calls",
    response_model=list[CallOut],
    summary="List calls of a berth-day in recorded order",
)
def list_calls(berth_id: str, utc_date: str) -> list[CallOut]:
    return _call(service.list_calls, berth_id, utc_date)


# -- inventory ---------------------------------------------------------------


@app.post(
    "/inventory",
    response_model=InventoryOut,
    status_code=status.HTTP_201_CREATED,
    summary="Record or replace a minute inventory observation",
)
def add_inventory(payload: InventoryIn) -> InventoryOut:
    return _call(service.add_inventory, payload)


@app.get(
    "/berth-days/{berth_id}/{utc_date}/inventory",
    response_model=list[InventoryOut],
    summary="List inventory observations of a berth-day",
)
def list_inventory(berth_id: str, utc_date: str) -> list[InventoryOut]:
    return _call(service.list_inventories, berth_id, utc_date)


# -- extrema -----------------------------------------------------------------


@app.get(
    "/berth-days/{berth_id}/{utc_date}/extrema",
    response_model=ExtremaResponse,
    summary="Reachable min/max occupied minutes and witness schedules",
)
def extrema(berth_id: str, utc_date: str) -> ExtremaResponse:
    return _call(service.extrema, berth_id, utc_date)


# -- batch correction --------------------------------------------------------


@app.post(
    "/berth-days/{berth_id}/{utc_date}/corrections",
    response_model=BatchResult,
    summary="Apply a whole batch of call and inventory corrections atomically",
)
def correct_batch(
    berth_id: str, utc_date: str, batch: BatchCorrection
) -> BatchResult:
    return _call(service.correct_batch, berth_id, utc_date, batch)


# -- errors ------------------------------------------------------------------


def _call(func, *args):
    try:
        return func(*args)
    except NotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except Conflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@app.get("/health", summary="Liveness probe")
def health() -> dict:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def root() -> Response:
    return Response(
        content='{"service": "berth-occupancy", "docs": "/docs"}',
        media_type="application/json",
    )

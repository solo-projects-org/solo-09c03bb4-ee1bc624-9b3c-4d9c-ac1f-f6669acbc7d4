#!/usr/bin/env python3
"""Runnable demo of the berth-occupancy API.

Usage (against a service started with `docker compose up`):

    python3 demo/demo.py                       # http://localhost:8000
    python3 demo/demo.py http://127.0.0.1:8000

It seeds one berth-day, prints the reachable min/max occupancy with both
witness schedules, then submits one accepted and one rejected batch
correction.  It also walks the gate-log reconciliation: a query whose answer
has two candidates (a handover minute), a confirmation, a conflicting
confirmation, and a correction that the confirmed association refuses.
It uses only the Python standard library so it can run without the service's
dependencies installed.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")
BERTH = "P7"
DATE = "2026-11-30"
DAY = f"/berth-days/{BERTH}/{DATE}"


def request(method: str, path: str, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def show(title: str, status: int, body) -> None:
    print(f"\n=== {title} (HTTP {status}) ===")
    print(json.dumps(body, indent=2, ensure_ascii=False))


def main() -> int:
    status, _ = request("GET", "/health")
    if status != 200:
        print(f"service not reachable at {BASE}", file=sys.stderr)
        return 1

    day = {"berth_id": BERTH, "utc_date": DATE}
    show("create berth-day", *request("POST", "/berth-days", day))
    show(
        "reset demo berth-day (makes reruns repeatable)",
        *request("DELETE", f"{DAY}/records"),
    )

    calls = [
        # (call_id, seq, berth range, unberth range)
        ("MV-LIANYUN", 1, (420, 430), (700, 715)),
        ("MV-HAIFENG", 2, (700, 710), (900, 910)),
        ("MV-QINGDAO", 3, (1200, 1205), (1300, 1310)),
    ]
    for call_id, seq, (bf, bt), (uf, ut) in calls:
        show(
            f"add call {call_id}",
            *request(
                "POST",
                "/calls",
                {
                    **day,
                    "call_id": call_id,
                    "seq": seq,
                    "berth_min_from": bf,
                    "berth_min_to": bt,
                    "unberth_min_from": uf,
                    "unberth_min_to": ut,
                },
            ),
        )

    show(
        "inventory: MV-LIANYUN present at 425",
        *request(
            "POST",
            "/inventory",
            {**day, "berth_min": 425, "present_call_ids": ["MV-LIANYUN"]},
        ),
    )
    show(
        "inventory: berth empty at 950",
        *request("POST", "/inventory", {**day, "berth_min": 950, "empty": True}),
    )

    show("extrema before correction", *request("GET", f"{DAY}/extrema"))

    accepted = {
        "calls": [
            {"call_id": "MV-LIANYUN", "berth_min_from": 421, "berth_min_to": 430},
            {"call_id": "MV-HAIFENG", "unberth_min_from": 900, "unberth_min_to": 905},
        ],
        "inventories": [
            {"berth_min": 880, "present_call_ids": ["MV-HAIFENG"]},
            {"berth_min": 1150, "empty": True},
        ],
    }
    show(
        "batch correction (accepted, calls + inventory together)",
        *request("POST", f"{DAY}/corrections", accepted),
    )

    rejected = {
        "calls": [
            {"call_id": "MV-QINGDAO", "unberth_min_from": 1300, "unberth_min_to": 1300}
        ],
        "inventories": [
            {"berth_min": 1300, "empty": True},
        ],
    }
    show(
        "batch correction (rejected, state unchanged)",
        *request("POST", f"{DAY}/corrections", rejected),
    )

    show("extrema after rejected batch", *request("GET", f"{DAY}/extrema"))
    show("calls after batch", *request("GET", f"{DAY}/calls"))
    show("inventory after batch", *request("GET", f"{DAY}/inventory"))

    # -- gate-log reconciliation -------------------------------------------
    # MV-LIANYUN leaves no later than 715 and MV-HAIFENG berths no earlier
    # than 700, so a gate closing at 705 fits both: a handover minute.
    show(
        "gate query at 705 (two candidates)",
        *request(
            "POST",
            "/gate-log/query",
            {**day, "record_no": "G-705", "gate_min": 705},
        ),
    )
    show(
        "confirm G-705 belongs to MV-LIANYUN",
        *request(
            "POST",
            "/gate-log/confirm",
            {**day, "record_no": "G-705", "gate_min": 705,
             "call_id": "MV-LIANYUN"},
        ),
    )
    show(
        "resend the same confirmation (created=false, same result)",
        *request(
            "POST",
            "/gate-log/confirm",
            {**day, "record_no": "G-705", "gate_min": 705,
             "call_id": "MV-LIANYUN"},
        ),
    )
    show(
        "conflicting confirmation (rejected)",
        *request(
            "POST",
            "/gate-log/confirm",
            {**day, "record_no": "G-705", "gate_min": 705,
             "call_id": "MV-HAIFENG"},
        ),
    )
    show(
        "extrema now counts the confirmed gate evidence",
        *request("GET", f"{DAY}/extrema"),
    )
    show(
        "gate records of MV-LIANYUN",
        *request("GET", f"{DAY}/calls/MV-LIANYUN/gate-log"),
    )
    show(
        "correction that would break the association (rejected)",
        *request(
            "POST",
            f"{DAY}/corrections",
            {"calls": [{"call_id": "MV-LIANYUN", "unberth_min_from": 700,
                        "unberth_min_to": 704}]},
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

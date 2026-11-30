"""SQLite persistence layer.

Every connection enables foreign keys, WAL journaling and a busy timeout.
Multi-record writes (batch corrections) run inside one ``BEGIN IMMEDIATE``
transaction so the whole batch commits or rolls back as one unit.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator, List, Optional, Sequence

DEFAULT_DB_PATH = os.environ.get("BERTH_DB_PATH", "/data/berth.sqlite3")

KIND_RANGE = "range"
KIND_INVENTORY = "inventory"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS berth_days (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    berth_id     TEXT NOT NULL,
    utc_date     TEXT NOT NULL,
    window_start INTEGER NOT NULL CHECK (window_start >= 0 AND window_start < 1440),
    window_end   INTEGER NOT NULL CHECK (window_end > window_start AND window_end <= 1440),
    UNIQUE (berth_id, utc_date)
);

CREATE TABLE IF NOT EXISTS calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id     TEXT NOT NULL UNIQUE,
    berth_id    TEXT NOT NULL,
    utc_date    TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    berth_lo    INTEGER NOT NULL CHECK (berth_lo >= 0 AND berth_lo <= 1439),
    berth_hi    INTEGER NOT NULL CHECK (berth_hi >= berth_lo AND berth_hi <= 1439),
    unberth_lo  INTEGER NOT NULL CHECK (unberth_lo >= 0 AND unberth_lo <= 1439),
    unberth_hi  INTEGER NOT NULL CHECK (unberth_hi >= unberth_lo AND unberth_hi <= 1439),
    UNIQUE (berth_id, utc_date, seq),
    FOREIGN KEY (berth_id, utc_date) REFERENCES berth_days (berth_id, utc_date)
);

CREATE TABLE IF NOT EXISTS inventories (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    berth_id     TEXT NOT NULL,
    utc_date     TEXT NOT NULL,
    berth_min    INTEGER NOT NULL CHECK (berth_min >= 0 AND berth_min <= 1439),
    present_json TEXT NOT NULL,
    empty        INTEGER NOT NULL CHECK (empty IN (0, 1)),
    UNIQUE (berth_id, utc_date, berth_min),
    FOREIGN KEY (berth_id, utc_date) REFERENCES berth_days (berth_id, utc_date)
);

CREATE TABLE IF NOT EXISTS gate_associations (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    berth_id          TEXT NOT NULL,
    utc_date          TEXT NOT NULL,
    record_no         TEXT NOT NULL,
    gate_min          INTEGER NOT NULL CHECK (gate_min >= 0 AND gate_min <= 1439),
    call_id           TEXT NOT NULL,
    confirmed_version INTEGER NOT NULL,
    snapshot_json     TEXT NOT NULL,
    UNIQUE (berth_id, utc_date, record_no),
    UNIQUE (berth_id, utc_date, call_id),
    FOREIGN KEY (berth_id, utc_date) REFERENCES berth_days (berth_id, utc_date)
);
"""


class Store:
    def __init__(self, path: str = DEFAULT_DB_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)

    # -- connections ---------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path, timeout=30.0, isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE ... COMMIT, rolling back on any exception."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """One consistent read view for a multi-statement query.

        WAL mode makes a read transaction see one committed state for all its
        statements, so a gate query cannot mix records written by two commits.
        """
        with self.connection() as conn:
            try:
                conn.execute("BEGIN")
                yield conn
            finally:
                try:
                    conn.execute("COMMIT")
                except sqlite3.Error:
                    pass

    def init_schema(self) -> None:
        with self.transaction() as conn:
            # ``executescript`` would issue an implicit COMMIT, so run each
            # statement individually to stay inside the transaction.
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('version', '1')"
            )

    # -- meta ----------------------------------------------------------------

    def get_version(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
        return int(row["value"]) if row else 1

    def bump_version(self, conn: sqlite3.Connection) -> int:
        conn.execute(
            "UPDATE meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
            "WHERE key = 'version'"
        )
        return self.get_version(conn)

    # -- berth-days ----------------------------------------------------------

    def get_berth(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str
    ) -> Optional[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM berth_days WHERE berth_id = ? AND utc_date = ?",
            (berth_id, utc_date),
        ).fetchone()

    def get_or_create_berth(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str
    ) -> sqlite3.Row:
        existing = self.get_berth(conn, berth_id, utc_date)
        if existing is not None:
            return existing
        conn.execute(
            "INSERT INTO berth_days (berth_id, utc_date, window_start, window_end) "
            "VALUES (?, ?, 0, 1440)",
            (berth_id, utc_date),
        )
        return self.get_berth(conn, berth_id, utc_date)  # type: ignore[return-value]

    # -- calls ---------------------------------------------------------------

    def list_calls(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str
    ) -> List[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM calls WHERE berth_id = ? AND utc_date = ? ORDER BY seq",
            (berth_id, utc_date),
        ).fetchall()

    def get_call(
        self, conn: sqlite3.Connection, call_id: str
    ) -> Optional[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM calls WHERE call_id = ?", (call_id,)
        ).fetchone()

    def insert_call(
        self, conn: sqlite3.Connection, *, call_id: str, berth_id: str,
        utc_date: str, seq: int, berth_lo: int, berth_hi: int,
        unberth_lo: int, unberth_hi: int,
    ) -> None:
        conn.execute(
            "INSERT INTO calls (call_id, berth_id, utc_date, seq, berth_lo, "
            "berth_hi, unberth_lo, unberth_hi) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (call_id, berth_id, utc_date, seq, berth_lo, berth_hi,
             unberth_lo, unberth_hi),
        )

    def update_call_ranges(
        self, conn: sqlite3.Connection, *, call_id: str,
        berth_lo: int, berth_hi: int, unberth_lo: int, unberth_hi: int,
    ) -> None:
        conn.execute(
            "UPDATE calls SET berth_lo = ?, berth_hi = ?, unberth_lo = ?, "
            "unberth_hi = ? WHERE call_id = ?",
            (berth_lo, berth_hi, unberth_lo, unberth_hi, call_id),
        )

    def delete_day_records(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str
    ) -> None:
        conn.execute(
            "DELETE FROM calls WHERE berth_id = ? AND utc_date = ?",
            (berth_id, utc_date),
        )
        conn.execute(
            "DELETE FROM inventories WHERE berth_id = ? AND utc_date = ?",
            (berth_id, utc_date),
        )
        conn.execute(
            "DELETE FROM gate_associations WHERE berth_id = ? AND utc_date = ?",
            (berth_id, utc_date),
        )

    # -- gate-log associations -----------------------------------------------

    def list_gate_associations(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str
    ) -> List[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM gate_associations WHERE berth_id = ? AND utc_date = ? "
            "ORDER BY gate_min, record_no",
            (berth_id, utc_date),
        ).fetchall()

    def list_gate_associations_for_call(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str,
        call_id: str,
    ) -> List[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM gate_associations WHERE berth_id = ? AND utc_date = ? "
            "AND call_id = ? ORDER BY gate_min",
            (berth_id, utc_date, call_id),
        ).fetchall()

    def get_gate_association(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str,
        record_no: str,
    ) -> Optional[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM gate_associations WHERE berth_id = ? AND utc_date = ? "
            "AND record_no = ?",
            (berth_id, utc_date, record_no),
        ).fetchone()

    def get_gate_association_for_call(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str,
        call_id: str,
    ) -> Optional[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM gate_associations WHERE berth_id = ? AND utc_date = ? "
            "AND call_id = ?",
            (berth_id, utc_date, call_id),
        ).fetchone()

    def insert_gate_association(
        self, conn: sqlite3.Connection, *, berth_id: str, utc_date: str,
        record_no: str, gate_min: int, call_id: str, version: int,
        snapshot_json: str,
    ) -> None:
        conn.execute(
            "INSERT INTO gate_associations (berth_id, utc_date, record_no, "
            "gate_min, call_id, confirmed_version, snapshot_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (berth_id, utc_date, record_no, gate_min, call_id, version,
             snapshot_json),
        )

    # -- inventories ---------------------------------------------------------

    def list_inventories(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str
    ) -> List[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM inventories WHERE berth_id = ? AND utc_date = ? "
            "ORDER BY berth_min",
            (berth_id, utc_date),
        ).fetchall()

    def get_inventory(
        self, conn: sqlite3.Connection, berth_id: str, utc_date: str,
        berth_min: int,
    ) -> Optional[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM inventories WHERE berth_id = ? AND utc_date = ? "
            "AND berth_min = ?",
            (berth_id, utc_date, berth_min),
        ).fetchone()

    def put_inventory(
        self, conn: sqlite3.Connection, *, berth_id: str, utc_date: str,
        minute: int, present_call_ids: Sequence[str], empty: bool,
    ) -> None:
        conn.execute(
            "INSERT INTO inventories (berth_id, utc_date, berth_min, "
            "present_json, empty) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (berth_id, utc_date, berth_min) DO UPDATE SET "
            "present_json = excluded.present_json, empty = excluded.empty",
            (berth_id, utc_date, minute, json.dumps(sorted(present_call_ids)),
             int(empty)),
        )

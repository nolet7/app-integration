"""SQLite storage for the sync service.

Tables
  canonical_records  the canonical copy of every CRM record (the warehouse feed)
  checkpoints        incremental-sync high-water marks per entity
  outbound_ledger    what we last pushed per external id: the idempotency and
                     conflict-detection memory of the integration
  sync_runs          one row per run with counters, used for metrics
  conflicts          field-level conflicts waiting for a human decision
  exceptions         records rejected by validation or failed after retries
  unmapped           fields and values the mappings did not recognise

`python -m app.cli init-db` creates the schema; it is safe to run repeatedly.
Swap the connection for PostgreSQL in production (see docs/production.md).
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS canonical_records (
    entity TEXT NOT NULL,
    crm_id TEXT NOT NULL,
    external_id TEXT,
    data TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    crm_modstamp TEXT,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (entity, crm_id)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    entity TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbound_ledger (
    entity TEXT NOT NULL,
    external_id TEXT NOT NULL,
    crm_id TEXT,
    source_hash TEXT NOT NULL,
    field_state TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    pushed_at TEXT NOT NULL,
    PRIMARY KEY (entity, external_id)
);
CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    correlation_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms REAL,
    attempted INTEGER DEFAULT 0,
    succeeded INTEGER DEFAULT 0,
    failed INTEGER DEFAULT 0,
    skipped INTEGER DEFAULT 0,
    deduplicated INTEGER DEFAULT 0,
    rejected INTEGER DEFAULT 0,
    conflicts INTEGER DEFAULT 0,
    requests INTEGER DEFAULT 0,
    retries INTEGER DEFAULT 0,
    details TEXT
);
CREATE TABLE IF NOT EXISTS conflicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    entity TEXT NOT NULL,
    external_id TEXT NOT NULL,
    crm_id TEXT,
    field TEXT NOT NULL,
    crm_value TEXT,
    source_value TEXT,
    last_pushed_value TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    resolution TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS exceptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    entity TEXT NOT NULL,
    record_ref TEXT,
    stage TEXT NOT NULL,
    error_code TEXT,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS unmapped (
    entity TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    occurrences INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (entity, kind, name)
);
CREATE TABLE IF NOT EXISTS reconciliations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,
    details TEXT NOT NULL
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SyncStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.init_schema()

    def init_schema(self) -> None:
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def ping(self) -> bool:
        with self.lock:
            return self.conn.execute("SELECT 1").fetchone()[0] == 1

    def _all(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def _one(self, sql: str, args: tuple = ()) -> Optional[dict]:
        with self.lock:
            row = self.conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _exec(self, sql: str, args: tuple = ()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    # -------------------------------------------------------- canonical data
    def get_canonical(self, entity: str, crm_id: str) -> Optional[dict]:
        return self._one("SELECT * FROM canonical_records WHERE entity = ? AND crm_id = ?", (entity, crm_id))

    def upsert_canonical(self, entity: str, crm_id: str, external_id: Optional[str], data: dict,
                         payload_hash: str, crm_modstamp: Optional[str]) -> None:
        self._exec(
            """INSERT INTO canonical_records (entity, crm_id, external_id, data, payload_hash, crm_modstamp, synced_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(entity, crm_id) DO UPDATE SET external_id = excluded.external_id,
                 data = excluded.data, payload_hash = excluded.payload_hash,
                 crm_modstamp = excluded.crm_modstamp, synced_at = excluded.synced_at""",
            (entity, crm_id, external_id, json.dumps(data, default=str), payload_hash, crm_modstamp, utcnow()))

    def canonical_index(self, entity: str) -> dict[str, str]:
        return {r["crm_id"]: r["crm_modstamp"] for r in
                self._all("SELECT crm_id, crm_modstamp FROM canonical_records WHERE entity = ?", (entity,))}

    def delete_canonical(self, entity: str, crm_id: str) -> None:
        self._exec("DELETE FROM canonical_records WHERE entity = ? AND crm_id = ?", (entity, crm_id))

    def list_canonical(self, entity: str, limit: int = 100) -> list[dict]:
        rows = self._all("SELECT * FROM canonical_records WHERE entity = ? ORDER BY synced_at DESC LIMIT ?",
                         (entity, limit))
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    def count_canonical(self) -> dict[str, int]:
        return {r["entity"]: r["n"] for r in
                self._all("SELECT entity, COUNT(*) AS n FROM canonical_records GROUP BY entity")}

    # ----------------------------------------------------------- checkpoints
    def get_checkpoint(self, entity: str) -> Optional[str]:
        row = self._one("SELECT value FROM checkpoints WHERE entity = ?", (entity,))
        return row["value"] if row else None

    def set_checkpoint(self, entity: str, value: str) -> None:
        self._exec("""INSERT INTO checkpoints (entity, value, updated_at) VALUES (?, ?, ?)
                      ON CONFLICT(entity) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                   (entity, value, utcnow()))

    def checkpoints(self) -> list[dict]:
        return self._all("SELECT * FROM checkpoints ORDER BY entity")

    # -------------------------------------------------------- outbound ledger
    def get_ledger(self, entity: str, external_id: str) -> Optional[dict]:
        row = self._one("SELECT * FROM outbound_ledger WHERE entity = ? AND external_id = ?", (entity, external_id))
        if row:
            row["field_state"] = json.loads(row["field_state"])
        return row

    def put_ledger(self, entity: str, external_id: str, crm_id: Optional[str], source_hash: str,
                   field_state: dict, idempotency_key: str) -> None:
        self._exec(
            """INSERT INTO outbound_ledger (entity, external_id, crm_id, source_hash, field_state, idempotency_key, pushed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(entity, external_id) DO UPDATE SET crm_id = COALESCE(excluded.crm_id, outbound_ledger.crm_id),
                 source_hash = excluded.source_hash, field_state = excluded.field_state,
                 idempotency_key = excluded.idempotency_key, pushed_at = excluded.pushed_at""",
            (entity, external_id, crm_id, source_hash, json.dumps(field_state), idempotency_key, utcnow()))

    # ------------------------------------------------------------------ runs
    def start_run(self, correlation_id: str, direction: str, trigger: str) -> int:
        return self._exec("INSERT INTO sync_runs (correlation_id, direction, trigger, status, started_at) "
                          "VALUES (?, ?, ?, 'running', ?)", (correlation_id, direction, trigger, utcnow()))

    def finish_run(self, run_id: int, status: str, duration_ms: float, counters: dict, details: dict) -> None:
        cols = ["attempted", "succeeded", "failed", "skipped", "deduplicated", "rejected", "conflicts",
                "requests", "retries"]
        self._exec(
            f"UPDATE sync_runs SET status = ?, finished_at = ?, duration_ms = ?, "
            f"{', '.join(c + ' = ?' for c in cols)}, details = ? WHERE id = ?",
            (status, utcnow(), duration_ms, *[int(counters.get(c, 0)) for c in cols],
             json.dumps(details, default=str), run_id))

    def get_run(self, run_id: int) -> Optional[dict]:
        row = self._one("SELECT * FROM sync_runs WHERE id = ?", (run_id,))
        if row and row.get("details"):
            row["details"] = json.loads(row["details"])
        return row

    def list_runs(self, limit: int = 20) -> list[dict]:
        rows = self._all("SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            r["details"] = json.loads(r["details"]) if r.get("details") else {}
        return rows

    # ------------------------------------------------------------- conflicts
    def add_conflict(self, run_id: int, entity: str, external_id: str, crm_id: Optional[str], field: str,
                     crm_value: Any, source_value: Any, last_pushed: Any) -> Optional[int]:
        existing = self._one(
            "SELECT id FROM conflicts WHERE entity = ? AND external_id = ? AND field = ? AND status = 'open' "
            "AND IFNULL(source_value, '') = IFNULL(?, '')",
            (entity, external_id, field, None if source_value is None else str(source_value)))
        if existing:
            return None  # same conflict already waiting for a decision
        return self._exec(
            "INSERT INTO conflicts (run_id, entity, external_id, crm_id, field, crm_value, source_value, "
            "last_pushed_value, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, entity, external_id, crm_id, field,
             *[None if v is None else str(v) for v in (crm_value, source_value, last_pushed)], utcnow()))

    def list_conflicts(self, status: Optional[str] = "open", limit: int = 100) -> list[dict]:
        if status:
            return self._all("SELECT * FROM conflicts WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit))
        return self._all("SELECT * FROM conflicts ORDER BY id DESC LIMIT ?", (limit,))

    def get_conflict(self, conflict_id: int) -> Optional[dict]:
        return self._one("SELECT * FROM conflicts WHERE id = ?", (conflict_id,))

    def resolve_conflict(self, conflict_id: int, resolution: str) -> None:
        self._exec("UPDATE conflicts SET status = 'resolved', resolution = ?, resolved_at = ? WHERE id = ?",
                   (resolution, utcnow(), conflict_id))

    def open_conflict_count(self) -> int:
        return self._one("SELECT COUNT(*) AS n FROM conflicts WHERE status = 'open'")["n"]

    # ------------------------------------------------------------ exceptions
    def add_exception(self, run_id: int, entity: str, record_ref: Optional[str], stage: str,
                      error_code: Optional[str], message: str) -> None:
        self._exec("INSERT INTO exceptions (run_id, entity, record_ref, stage, error_code, message, created_at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?)", (run_id, entity, record_ref, stage, error_code, message[:500], utcnow()))

    def list_exceptions(self, limit: int = 100, run_id: Optional[int] = None) -> list[dict]:
        if run_id is not None:
            return self._all("SELECT * FROM exceptions WHERE run_id = ? ORDER BY id DESC LIMIT ?", (run_id, limit))
        return self._all("SELECT * FROM exceptions ORDER BY id DESC LIMIT ?", (limit,))

    # -------------------------------------------------------------- unmapped
    def record_unmapped(self, entity: str, kind: str, name: str, count: int = 1) -> None:
        now = utcnow()
        self._exec("""INSERT INTO unmapped (entity, kind, name, occurrences, first_seen, last_seen)
                      VALUES (?, ?, ?, ?, ?, ?)
                      ON CONFLICT(entity, kind, name) DO UPDATE SET occurrences = occurrences + excluded.occurrences,
                        last_seen = excluded.last_seen""", (entity, kind, name, count, now, now))

    def list_unmapped(self) -> list[dict]:
        return self._all("SELECT * FROM unmapped ORDER BY kind, entity, occurrences DESC")

    # -------------------------------------------------------- reconciliation
    def add_reconciliation(self, details: dict) -> None:
        self._exec("INSERT INTO reconciliations (run_at, details) VALUES (?, ?)", (utcnow(), json.dumps(details)))

    def last_reconciliation(self) -> Optional[dict]:
        row = self._one("SELECT * FROM reconciliations ORDER BY id DESC LIMIT 1")
        if row:
            row["details"] = json.loads(row["details"])
        return row

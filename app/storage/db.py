"""Storage for the sync service: SQLite locally, PostgreSQL (Cloud SQL) in the pilot.

Tables
  canonical_records  the canonical copy of every CRM record (the warehouse feed)
  checkpoints        incremental-sync high-water marks per entity
  outbound_ledger    what we last pushed per external id: the idempotency and
                     conflict-detection memory of the integration
  sync_runs          one row per run with counters, used for metrics
  conflicts          field-level conflicts waiting for a human decision
  exceptions         records rejected by validation or failed after retries
  unmapped           fields and values the mappings did not recognise

  intake_documents   documents read by the AI intake (stage 2) and their review state
  rag_queries        audit log of assistant questions (stage 4)
  agent_proposals    conflict-triage proposals waiting for human approval (stage 5)

`python -m app.cli init-db` creates the schema; it is safe to run repeatedly.
Pass a path for SQLite, or a postgresql:// URL (SYNC_DATABASE_URL) for PostgreSQL.
SQL is written once with `?` placeholders and translated for PostgreSQL.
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
CREATE TABLE IF NOT EXISTS intake_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    doc_kind TEXT NOT NULL,
    content_hash TEXT NOT NULL UNIQUE,
    received_at TEXT NOT NULL,
    provider TEXT NOT NULL,
    status TEXT NOT NULL,
    contact TEXT NOT NULL,
    confidence TEXT NOT NULL,
    issues TEXT NOT NULL,
    reviewed_at TEXT,
    reviewed_by TEXT
);
CREATE TABLE IF NOT EXISTS rag_queries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asked_at TEXT NOT NULL,
    correlation_id TEXT,
    role TEXT NOT NULL,
    question TEXT NOT NULL,
    retrieved_ids TEXT NOT NULL,
    cited_ids TEXT NOT NULL,
    grounded INTEGER NOT NULL,
    provider TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS agent_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conflict_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    provider TEXT NOT NULL,
    resolution TEXT NOT NULL,
    confidence REAL NOT NULL,
    rationale TEXT NOT NULL,
    evidence TEXT NOT NULL,
    trace TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    decided_at TEXT,
    decided_by TEXT
);
"""

PG_TYPES = [("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY"), (" REAL", " DOUBLE PRECISION")]


def is_postgres(target: str) -> bool:
    return target.startswith(("postgresql://", "postgres://"))


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SyncStore:
    def __init__(self, target: str | Path):
        self.target = str(target)
        self.pg = is_postgres(self.target)
        self.lock = threading.RLock()
        if not self.pg and self.target != ":memory:":
            Path(self.target).parent.mkdir(parents=True, exist_ok=True)
        self._connect()
        self.init_schema()

    @property
    def dialect(self) -> str:
        return "postgresql" if self.pg else "sqlite"

    def _connect(self) -> None:
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row
            self.conn = psycopg.connect(self.target, autocommit=True, row_factory=dict_row)
        else:
            self.conn = sqlite3.connect(self.target, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.pg else sql

    def _run(self, sql: str, args: tuple):
        """Execute with one reconnect attempt (Cloud SQL connections can be recycled)."""
        try:
            return self.conn.execute(self._sql(sql), args)
        except Exception:
            if not self.pg or not getattr(self.conn, "closed", False):
                raise
            self._connect()
            return self.conn.execute(self._sql(sql), args)

    def init_schema(self) -> None:
        with self.lock:
            if self.pg:
                ddl = SCHEMA
                for a, b in PG_TYPES:
                    ddl = ddl.replace(a, b)
                for stmt in filter(str.strip, ddl.split(";")):
                    self.conn.execute(stmt)
            else:
                self.conn.executescript(SCHEMA)
                self.conn.commit()

    def ping(self) -> bool:
        with self.lock:
            row = self._run("SELECT 1 AS ok", ()).fetchone()
        return (row["ok"] if self.pg else row[0]) == 1

    def _all(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self._run(sql, args).fetchall()]

    def _one(self, sql: str, args: tuple = ()) -> Optional[dict]:
        with self.lock:
            row = self._run(sql, args).fetchone()
        return dict(row) if row else None

    def _exec(self, sql: str, args: tuple = ()) -> None:
        with self.lock:
            self._run(sql, args)
            if not self.pg:
                self.conn.commit()

    def _insert(self, sql: str, args: tuple = ()) -> int:
        """INSERT ... and return the new row id (RETURNING works in SQLite 3.35+ and PostgreSQL)."""
        with self.lock:
            row = self._run(sql + " RETURNING id", args).fetchone()
            if not self.pg:
                self.conn.commit()
        return row["id"] if self.pg else row[0]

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
        return self._insert("INSERT INTO sync_runs (correlation_id, direction, trigger, status, started_at) "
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
            "AND COALESCE(source_value, '') = COALESCE(?, '')",
            (entity, external_id, field, None if source_value is None else str(source_value)))
        if existing:
            return None  # same conflict already waiting for a decision
        return self._insert(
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
                      ON CONFLICT(entity, kind, name) DO UPDATE SET occurrences = unmapped.occurrences + excluded.occurrences,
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

    # ------------------------------------------------------- intake (stage 2)
    def add_intake(self, name: str, doc_kind: str, content_hash: str, provider: str, status: str,
                   contact: dict, confidence: dict, issues: list[str]) -> Optional[int]:
        if self._one("SELECT id FROM intake_documents WHERE content_hash = ?", (content_hash,)):
            return None  # the same document was already processed
        return self._insert(
            "INSERT INTO intake_documents (name, doc_kind, content_hash, received_at, provider, status, contact, "
            "confidence, issues) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, doc_kind, content_hash, utcnow(), provider, status, json.dumps(contact),
             json.dumps(confidence), json.dumps(issues)))

    def _intake_row(self, row: Optional[dict]) -> Optional[dict]:
        if row:
            for k in ("contact", "confidence", "issues"):
                row[k] = json.loads(row[k])
        return row

    def get_intake(self, intake_id: int) -> Optional[dict]:
        return self._intake_row(self._one("SELECT * FROM intake_documents WHERE id = ?", (intake_id,)))

    def list_intake(self, status: Optional[str] = None, limit: int = 100) -> list[dict]:
        if status:
            rows = self._all("SELECT * FROM intake_documents WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit))
        else:
            rows = self._all("SELECT * FROM intake_documents ORDER BY id DESC LIMIT ?", (limit,))
        return [self._intake_row(r) for r in rows]

    def review_intake(self, intake_id: int, status: str, reviewer: str, contact: Optional[dict] = None) -> None:
        if contact is not None:
            self._exec("UPDATE intake_documents SET contact = ? WHERE id = ?", (json.dumps(contact), intake_id))
        self._exec("UPDATE intake_documents SET status = ?, reviewed_at = ?, reviewed_by = ? WHERE id = ?",
                   (status, utcnow(), reviewer, intake_id))

    # ------------------------------------------------------ assistant (stage 4)
    def log_rag_query(self, **f) -> int:
        return self._insert(
            "INSERT INTO rag_queries (asked_at, correlation_id, role, question, retrieved_ids, cited_ids, grounded, "
            "provider, latency_ms, input_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (utcnow(), f.get("correlation_id"), f["role"], f["question"][:1000], json.dumps(f["retrieved_ids"]),
             json.dumps(f["cited_ids"]), int(f["grounded"]), f["provider"], f["latency_ms"],
             f.get("input_tokens", 0), f.get("output_tokens", 0)))

    def list_rag_queries(self, limit: int = 20) -> list[dict]:
        rows = self._all("SELECT * FROM rag_queries ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            r["retrieved_ids"], r["cited_ids"] = json.loads(r["retrieved_ids"]), json.loads(r["cited_ids"])
        return rows

    def all_canonical(self, entity: str) -> list[dict]:
        rows = self._all("SELECT * FROM canonical_records WHERE entity = ?", (entity,))
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    # ---------------------------------------------------------- agent (stage 5)
    def add_proposal(self, conflict_id: int, provider: str, resolution: str, confidence: float, rationale: str,
                     evidence: dict, trace: list) -> int:
        self._exec("UPDATE agent_proposals SET status = 'superseded' WHERE conflict_id = ? AND status = 'pending'",
                   (conflict_id,))
        return self._insert(
            "INSERT INTO agent_proposals (conflict_id, created_at, provider, resolution, confidence, rationale, "
            "evidence, trace) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (conflict_id, utcnow(), provider, resolution, confidence, rationale,
             json.dumps(evidence, default=str), json.dumps(trace, default=str)))

    def _proposal_row(self, row: Optional[dict]) -> Optional[dict]:
        if row:
            row["evidence"], row["trace"] = json.loads(row["evidence"]), json.loads(row["trace"])
        return row

    def get_proposal(self, proposal_id: int) -> Optional[dict]:
        return self._proposal_row(self._one("SELECT * FROM agent_proposals WHERE id = ?", (proposal_id,)))

    def list_proposals(self, status: Optional[str] = "pending", limit: int = 100) -> list[dict]:
        if status:
            rows = self._all("SELECT * FROM agent_proposals WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit))
        else:
            rows = self._all("SELECT * FROM agent_proposals ORDER BY id DESC LIMIT ?", (limit,))
        return [self._proposal_row(r) for r in rows]

    def decide_proposal(self, proposal_id: int, status: str, decided_by: str) -> None:
        self._exec("UPDATE agent_proposals SET status = ?, decided_at = ?, decided_by = ? WHERE id = ?",
                   (status, utcnow(), decided_by, proposal_id))

    def resolved_conflicts(self, field: Optional[str] = None, limit: int = 50) -> list[dict]:
        if field:
            return self._all("SELECT * FROM conflicts WHERE status = 'resolved' AND field = ? ORDER BY id DESC LIMIT ?",
                             (field, limit))
        return self._all("SELECT * FROM conflicts WHERE status = 'resolved' ORDER BY id DESC LIMIT ?", (limit,))

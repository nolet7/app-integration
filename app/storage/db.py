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
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.redaction import redact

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


# Versioned migrations. Version 1 is the original schema (SCHEMA above). Each later entry is a list of
# statements written once with SQLite types and translated for PostgreSQL (see PG_TYPES).
MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (2, "production hardening", [
        "ALTER TABLE canonical_records ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE canonical_records ADD COLUMN merged_into TEXT",
        "ALTER TABLE outbound_ledger ADD COLUMN source_meta TEXT",
        """CREATE TABLE IF NOT EXISTS locks (
            name TEXT PRIMARY KEY, holder TEXT NOT NULL, expires_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS processed_exports (
            name TEXT PRIMARY KEY, generation TEXT, rows INTEGER NOT NULL, processed_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS llm_usage (
            day TEXT NOT NULL, feature TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, feature))""",
        """CREATE TABLE IF NOT EXISTS embeddings (
            doc_id TEXT NOT NULL, model TEXT NOT NULL, content_hash TEXT NOT NULL, vector TEXT NOT NULL,
            PRIMARY KEY (doc_id, model))""",
        """CREATE TABLE IF NOT EXISTS erasure_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, subject_hash TEXT NOT NULL, requested_by TEXT NOT NULL,
            requested_at TEXT NOT NULL, details TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS ix_canonical_external ON canonical_records (entity, external_id)",
        "CREATE INDEX IF NOT EXISTS ix_conflicts_status ON conflicts (status)",
        "CREATE INDEX IF NOT EXISTS ix_intake_status ON intake_documents (status)",
        "CREATE INDEX IF NOT EXISTS ix_rag_asked ON rag_queries (asked_at)",
    ]),
]
LATEST_VERSION = max(v for v, _, _ in MIGRATIONS)


class SyncStore:
    def __init__(self, target: str | Path, pool_size: int = 5):
        self.target = str(target)
        self.pg = is_postgres(self.target)
        self.lock = threading.RLock()  # SQLite only: one connection shared across threads
        self.pool_size = pool_size
        if not self.pg and self.target != ":memory:":
            Path(self.target).parent.mkdir(parents=True, exist_ok=True)
        self._connect()
        self.init_schema()

    @property
    def dialect(self) -> str:
        return "postgresql" if self.pg else "sqlite"

    def _connect(self) -> None:
        if self.pg:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            # A pool (not one shared connection): concurrent API requests and the sync run do not serialise,
            # and broken connections are replaced automatically (check=ConnectionPool.check_connection).
            self.pool = ConnectionPool(self.target, min_size=1, max_size=self.pool_size, open=True,
                                       kwargs={"autocommit": True, "row_factory": dict_row},
                                       check=ConnectionPool.check_connection)
        else:
            self.conn = sqlite3.connect(self.target, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL") if self.target != ":memory:" else None

    def close(self) -> None:
        if self.pg:
            self.pool.close()
        else:
            self.conn.close()

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.pg else sql

    def _query(self, sql: str, args: tuple = (), fetch: Optional[str] = None):
        if self.pg:
            with self.pool.connection() as conn:
                cur = conn.execute(self._sql(sql), args)
                if fetch == "all":
                    return [dict(r) for r in cur.fetchall()]
                if fetch == "one":
                    row = cur.fetchone()
                    return dict(row) if row else None
                return cur.rowcount
        with self.lock:
            cur = self.conn.execute(sql, args)
            if fetch == "all":
                out = [dict(r) for r in cur.fetchall()]
            elif fetch == "one":
                row = cur.fetchone()
                out = dict(row) if row else None
            else:
                out = cur.rowcount
            self.conn.commit()
            return out

    # ------------------------------------------------------------ migrations
    def _ddl(self, stmt: str) -> str:
        if self.pg:
            for a, b in PG_TYPES:
                stmt = stmt.replace(a, b)
        return stmt

    def _table_exists(self, name: str) -> bool:
        if self.pg:
            return self._query("SELECT to_regclass(?) AS t", (name,), "one")["t"] is not None
        return self._query("SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (name,), "one") is not None

    def schema_version(self) -> int:
        if not self._table_exists("schema_migrations"):
            return 0
        row = self._query("SELECT MAX(version) AS v FROM schema_migrations", (), "one")
        return row["v"] or 0

    def init_schema(self) -> None:
        """Apply pending migrations. Databases created before migrations existed are adopted as version 1."""
        self._query("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, "
                    "name TEXT NOT NULL, applied_at TEXT NOT NULL)")
        if self.schema_version() == 0:
            for stmt in filter(str.strip, SCHEMA.split(";")):
                self._query(self._ddl(stmt))
            self._query("INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                        (1, "baseline", utcnow()))
        current = self.schema_version()
        for version, name, statements in MIGRATIONS:
            if version <= current:
                continue
            for stmt in statements:
                self._query(self._ddl(stmt))
            self._query("INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                        (version, name, utcnow()))

    def ping(self) -> bool:
        row = self._query("SELECT 1 AS ok", (), "one")
        return row["ok"] == 1

    def _all(self, sql: str, args: tuple = ()) -> list[dict]:
        return self._query(sql, args, "all")

    def _one(self, sql: str, args: tuple = ()) -> Optional[dict]:
        return self._query(sql, args, "one")

    def _exec(self, sql: str, args: tuple = ()) -> int:
        return self._query(sql, args)

    def _insert(self, sql: str, args: tuple = ()) -> int:
        """INSERT ... and return the new row id (RETURNING works in SQLite 3.35+ and PostgreSQL)."""
        return self._query(sql + " RETURNING id", args, "one")["id"]

    # ------------------------------------------------------------ lease lock
    def acquire_lock(self, name: str, holder: str, ttl_seconds: float) -> bool:
        """Cluster-wide mutual exclusion via a lease row; an expired lease can be taken over."""
        now = time.time()
        self._exec("""INSERT INTO locks (name, holder, expires_at) VALUES (?, ?, ?)
                      ON CONFLICT(name) DO UPDATE SET holder = excluded.holder, expires_at = excluded.expires_at
                      WHERE locks.expires_at < ? OR locks.holder = excluded.holder""",
                   (name, holder, now + ttl_seconds, now))
        row = self._one("SELECT holder FROM locks WHERE name = ?", (name,))
        return bool(row and row["holder"] == holder)

    def renew_lock(self, name: str, holder: str, ttl_seconds: float) -> bool:
        return self._exec("UPDATE locks SET expires_at = ? WHERE name = ? AND holder = ?",
                          (time.time() + ttl_seconds, name, holder)) > 0

    def release_lock(self, name: str, holder: str) -> None:
        self._exec("DELETE FROM locks WHERE name = ? AND holder = ?", (name, holder))

    def lock_holder(self, name: str) -> Optional[str]:
        row = self._one("SELECT holder, expires_at FROM locks WHERE name = ?", (name,))
        return row["holder"] if row and row["expires_at"] >= time.time() else None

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
                 crm_modstamp = excluded.crm_modstamp, synced_at = excluded.synced_at,
                 is_deleted = 0, merged_into = NULL""",
            (entity, crm_id, external_id, json.dumps(data, default=str), payload_hash, crm_modstamp, utcnow()))

    def mark_canonical_deleted(self, entity: str, crm_id: str, modstamp: Optional[str],
                               merged_into: Optional[str] = None) -> bool:
        """Tombstone (kept for audit and for the warehouse to propagate the delete). True if it was live."""
        return self._exec("UPDATE canonical_records SET is_deleted = 1, merged_into = ?, crm_modstamp = ?, synced_at = ? "
                          "WHERE entity = ? AND crm_id = ? AND is_deleted = 0",
                          (merged_into, modstamp, utcnow(), entity, crm_id)) > 0

    def canonical_index(self, entity: str) -> dict[str, str]:
        return {r["crm_id"]: r["crm_modstamp"] for r in
                self._all("SELECT crm_id, crm_modstamp FROM canonical_records WHERE entity = ? AND is_deleted = 0",
                          (entity,))}

    def delete_canonical(self, entity: str, crm_id: str) -> None:
        self._exec("DELETE FROM canonical_records WHERE entity = ? AND crm_id = ?", (entity, crm_id))

    def list_canonical(self, entity: str, limit: int = 100) -> list[dict]:
        rows = self._all("SELECT * FROM canonical_records WHERE entity = ? AND is_deleted = 0 "
                         "ORDER BY synced_at DESC LIMIT ?", (entity, limit))
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    def count_canonical(self) -> dict[str, int]:
        return {r["entity"]: r["n"] for r in
                self._all("SELECT entity, COUNT(*) AS n FROM canonical_records WHERE is_deleted = 0 GROUP BY entity")}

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
            row["source_meta"] = json.loads(row["source_meta"]) if row.get("source_meta") else {}
        return row

    def put_ledger(self, entity: str, external_id: str, crm_id: Optional[str], source_hash: str,
                   field_state: dict, idempotency_key: str, source_meta: Optional[dict] = None) -> None:
        self._exec(
            """INSERT INTO outbound_ledger (entity, external_id, crm_id, source_hash, field_state, idempotency_key,
                 pushed_at, source_meta) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(entity, external_id) DO UPDATE SET crm_id = COALESCE(excluded.crm_id, outbound_ledger.crm_id),
                 source_hash = excluded.source_hash, field_state = excluded.field_state,
                 idempotency_key = excluded.idempotency_key, pushed_at = excluded.pushed_at,
                 source_meta = COALESCE(excluded.source_meta, outbound_ledger.source_meta)""",
            (entity, external_id, crm_id, source_hash, json.dumps(field_state), idempotency_key, utcnow(),
             json.dumps(source_meta) if source_meta else None))

    def get_ledgers(self, entity: str, external_ids: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for i in range(0, len(external_ids), 500):
            chunk = external_ids[i:i + 500]
            marks = ", ".join("?" for _ in chunk)
            for row in self._all(f"SELECT * FROM outbound_ledger WHERE entity = ? AND external_id IN ({marks})",  # nosec
                                 (entity, *chunk)):
                row["field_state"] = json.loads(row["field_state"])
                row["source_meta"] = json.loads(row["source_meta"]) if row.get("source_meta") else {}
                out[row["external_id"]] = row
        return out

    def set_ledger_crm_id(self, entity: str, external_id: str, crm_id: str) -> None:
        self._exec("UPDATE outbound_ledger SET crm_id = ? WHERE entity = ? AND external_id = ?",
                   (crm_id, entity, external_id))

    # ------------------------------------------------------------------ runs
    def start_run(self, correlation_id: str, direction: str, trigger: str) -> int:
        return self._insert("INSERT INTO sync_runs (correlation_id, direction, trigger, status, started_at) "
                          "VALUES (?, ?, ?, 'running', ?)", (correlation_id, direction, trigger, utcnow()))

    def finish_run(self, run_id: int, status: str, duration_ms: float, counters: dict, details: dict) -> None:
        cols = ["attempted", "succeeded", "failed", "skipped", "deduplicated", "rejected", "conflicts",
                "requests", "retries"]
        self._exec(
            f"UPDATE sync_runs SET status = ?, finished_at = ?, duration_ms = ?, "  # nosec B608: constant columns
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
            (utcnow(), f.get("correlation_id"), f["role"], redact(f["question"])[:1000], json.dumps(f["retrieved_ids"]),
             json.dumps(f["cited_ids"]), int(f["grounded"]), f["provider"], f["latency_ms"],
             f.get("input_tokens", 0), f.get("output_tokens", 0)))

    def list_rag_queries(self, limit: int = 20) -> list[dict]:
        rows = self._all("SELECT * FROM rag_queries ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            r["retrieved_ids"], r["cited_ids"] = json.loads(r["retrieved_ids"]), json.loads(r["cited_ids"])
        return rows

    def all_canonical(self, entity: str) -> list[dict]:
        rows = self._all("SELECT * FROM canonical_records WHERE entity = ? AND is_deleted = 0", (entity,))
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

"""Data-subject erasure and retention.

Erasure (`POST /api/privacy/erase`, `python -m app.cli erase --email ...`):
  * removes the person from the canonical store, the outbound ledger, conflicts, agent proposals,
    intake documents and the assistant's audit log
  * optionally deletes the lead in the CRM (`delete_in_crm=true`); otherwise that is the CRM owner's process
  * adds the email's SHA-256 to a suppression list, so the next marketing export cannot recreate the lead
  * keeps only a hash and counts in `erasure_log` as evidence the request was carried out

Retention (`python -m app.cli retention`): purges operational data older than its retention period.
Questions stored in the assistant's audit log have emails and phone numbers redacted on write.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.observability import get_logger, log
from app.redaction import EMAIL
from app.storage.db import SyncStore, utcnow

logger = get_logger("privacy")


def subject_hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


def is_suppressed(store: SyncStore, email: Optional[str]) -> bool:
    if not email:
        return False
    return store._one("SELECT id FROM erasure_log WHERE subject_hash = ?", (subject_hash(email),)) is not None


def erase(store: SyncStore, email: str, requested_by: str, crm=None) -> dict:
    email = email.strip().lower()
    if not EMAIL.fullmatch(email):
        raise ValueError("a valid email address is required")
    counts: dict[str, int] = {}
    leads = [r for r in store._all("SELECT * FROM canonical_records WHERE entity = 'lead'")
             if (json.loads(r["data"]).get("email") or "").lower() == email]
    ext_ids = {r["external_id"] for r in leads if r["external_id"]}
    crm_ids = {r["crm_id"] for r in leads}
    for ext in list(ext_ids):
        led = store.get_ledger("lead", ext)
        if led and led.get("crm_id"):
            crm_ids.add(led["crm_id"])
    intake = [r for r in store.list_intake(limit=100_000) if (r["contact"].get("email") or "").lower() == email]
    for r in intake:
        ext_ids.add(f"MKT-{r['contact']['contact_id']}")

    if crm is not None:
        from app.models.canonical import Entity
        deleted = 0
        for cid in crm_ids:
            try:
                crm.delete(Entity.lead, cid)
                deleted += 1
            except Exception as exc:  # already gone, or not permitted: report, do not stop the erasure
                log(logger, 30, "crm delete failed during erasure", crm_id=cid, error=type(exc).__name__)
        counts["crm_leads_deleted"] = deleted
    counts["canonical_records"] = sum(store._exec("DELETE FROM canonical_records WHERE entity = 'lead' AND crm_id = ?",
                                                  (c,)) for c in crm_ids)
    conflict_ids = [c["id"] for ext in ext_ids
                    for c in store._all("SELECT id FROM conflicts WHERE external_id = ?", (ext,))]
    counts["agent_proposals"] = sum(store._exec("DELETE FROM agent_proposals WHERE conflict_id = ?", (i,))
                                    for i in conflict_ids)
    counts["conflicts"] = sum(store._exec("DELETE FROM conflicts WHERE external_id = ?", (e,)) for e in ext_ids)
    counts["ledger"] = sum(store._exec("DELETE FROM outbound_ledger WHERE external_id = ?", (e,)) for e in ext_ids)
    counts["exceptions"] = sum(store._exec("DELETE FROM exceptions WHERE record_ref = ?", (e,)) for e in ext_ids)
    counts["intake_documents"] = sum(store._exec("DELETE FROM intake_documents WHERE id = ?", (r["id"],))
                                     for r in intake)
    counts["assistant_questions"] = store._exec("DELETE FROM rag_queries WHERE LOWER(question) LIKE ?",
                                                (f"%{email}%",))
    store._insert("INSERT INTO erasure_log (subject_hash, requested_by, requested_at, details) VALUES (?, ?, ?, ?)",
                  (subject_hash(email), requested_by, utcnow(), json.dumps(counts)))
    log(logger, 20, "erasure completed", subject=subject_hash(email)[:12], requested_by=requested_by, **counts)
    return {"subject_hash": subject_hash(email), "removed": counts, "suppressed": True}


RETENTION_DEFAULTS = {"rag_queries": 90, "intake_documents": 180, "exceptions": 180, "sync_runs": 400,
                      "reconciliations": 400, "agent_proposals": 400}
TIME_COLUMN = {"rag_queries": "asked_at", "intake_documents": "received_at", "exceptions": "created_at",
               "sync_runs": "started_at", "reconciliations": "run_at", "agent_proposals": "created_at"}


def apply_retention(store: SyncStore, days: Optional[dict[str, int]] = None,
                    now: Optional[datetime] = None) -> dict[str, int]:
    days = {**RETENTION_DEFAULTS, **(days or {})}
    now = now or datetime.now(timezone.utc)
    out = {}
    for table, keep in days.items():
        cutoff = (now - timedelta(days=keep)).strftime("%Y-%m-%dT%H:%M:%SZ")
        extra = " AND status <> 'needs_review'" if table == "intake_documents" else ""
        extra += " AND status <> 'pending'" if table == "agent_proposals" else ""
        if table not in TIME_COLUMN:
            raise ValueError(f"unknown table {table}")
        out[table] = store._exec(f"DELETE FROM {table} WHERE {TIME_COLUMN[table]} < ?{extra}",  # nosec B608: allow-listed
                                 (cutoff,))
    log(logger, 20, "retention applied", **out)
    return out

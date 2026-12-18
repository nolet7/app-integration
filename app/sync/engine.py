"""The sync engine: outbound (marketing -> CRM), inbound (CRM -> canonical store), reconciliation.

Record outcomes, each counted once per run:
  succeeded     created or updated in the target
  skipped       already up to date (no write needed)
  conflicts     a field was changed on both sides; held for a human decision
  failed        the target rejected the write, or retries ran out
  rejected      invalid input, caught before any API call
  deduplicated  a duplicate of another record in the same batch, merged away

Idempotency, in three layers:
  1. writes are upserts keyed by a stable external id, so replaying one cannot
     create a duplicate record, even when the response was lost after commit
  2. every write carries an Idempotency-Key derived from (external id, payload)
  3. the outbound ledger remembers the last payload pushed per record, so an
     unchanged record costs no API call at all on the next run
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from typing import Any, Optional

from app.auth.oauth import AuthError
from app.connectors.base import ConnectorError, CRMAdapter, SourceAdapter
from app.models.canonical import Entity
from app.observability import correlation_id, get_logger, log, new_correlation_id
from app.storage.db import SyncStore
from app.sync.mapping import lead_to_crm_payload, map_inbound, map_marketing_contact

logger = get_logger("engine")
INBOUND_ORDER = [Entity.account, Entity.opportunity, Entity.lead]


def stable_hash(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def idempotency_key(entity: str, external_id: str, payload: dict) -> str:
    return hashlib.sha256(f"{entity}|{external_id}|{stable_hash(payload)}".encode()).hexdigest()[:32]


class SyncEngine:
    def __init__(self, store: SyncStore, crm: CRMAdapter, source: Optional[SourceAdapter] = None):
        self.store = store
        self.crm = crm
        self.source = source

    # ================================================================== runs
    def run(self, direction: str = "both", trigger: str = "manual") -> dict:
        if direction not in ("inbound", "outbound", "both"):
            raise ValueError("direction must be inbound, outbound or both")
        cid = correlation_id.get()
        if cid == "-":
            cid = new_correlation_id()
        token = correlation_id.set(cid)
        run_id = self.store.start_run(cid, direction, trigger)
        before = self.crm.stats.snapshot()
        counters: Counter = Counter()
        details: dict[str, Any] = {"inbound": {}, "outbound": {}, "errors": []}
        started = time.perf_counter()
        status = "success"
        log(logger, 20, "sync run started", run_id=run_id, direction=direction, trigger=trigger)
        try:
            # Outbound first, so leads pushed in this run flow back through inbound
            # into the canonical store with their CRM ids in the same run.
            if direction in ("outbound", "both"):
                self._outbound(run_id, counters, details)
            if direction in ("inbound", "both"):
                self._inbound(run_id, counters, details)
        except AuthError as exc:
            status = "failed"
            details["errors"].append(f"auth: {exc}")
            self.store.add_exception(run_id, "-", None, "auth", "AUTH_FAILED", str(exc))
        finally:
            after = self.crm.stats.snapshot()
            counters["requests"] = after["requests"] - before["requests"]
            counters["retries"] = after["retries"] - before["retries"]
            details["http"] = {k: after[k] - before[k] for k in after}
            if status == "success" and details["errors"]:
                status = "failed" if not counters["succeeded"] and not counters["skipped"] else "partial"
            if status == "success" and counters["failed"]:
                status = "partial"
            duration = (time.perf_counter() - started) * 1000
            self.store.finish_run(run_id, status, duration, counters, details)
            log(logger, 20, "sync run finished", run_id=run_id, status=status,
                duration_ms=round(duration), **{k: counters[k] for k in
                                               ("attempted", "succeeded", "skipped", "failed", "conflicts")})
            correlation_id.reset(token)
        return self.store.get_run(run_id)

    # ============================================================== outbound
    def _outbound(self, run_id: int, counters: Counter, details: dict) -> None:
        if self.source is None:
            details["outbound"]["note"] = "no source configured"
            return
        per: Counter = Counter()
        unmapped_fields: Counter = Counter()
        unmapped_values: Counter = Counter()
        try:
            raw_records = self.source.fetch()
        except Exception as exc:
            details["errors"].append(f"source fetch: {exc}")
            self.store.add_exception(run_id, "lead", None, "source_fetch", "SOURCE_UNAVAILABLE", str(exc))
            return

        # 1. validate and map to the canonical model
        valid = []
        for raw in raw_records:
            res = map_marketing_contact(raw)
            unmapped_fields.update(res.unmapped_fields)
            unmapped_values.update(res.unmapped_values)
            if not res.ok:
                per["rejected"] += 1
                self.store.add_exception(run_id, "lead", f"contact_id={raw.get('contact_id')}", "outbound_validation",
                                         "INVALID_INPUT", "; ".join(res.errors))
                continue
            valid.append((raw, res.record))

        # 2. de-duplicate inside the batch: same email (or same external id). Prefer the identity
        #    already synced to the CRM (so a new source can never fork an existing lead), then the newest.
        newest: dict[str, tuple[dict, Any]] = {}
        duplicates: list[str] = []
        synced: dict[str, bool] = {}

        def rank(raw: dict, lead) -> tuple:
            if lead.external_id not in synced:
                synced[lead.external_id] = self.store.get_ledger(Entity.lead.value, lead.external_id) is not None
            return (synced[lead.external_id], str(raw.get("updated_at", "")))

        for raw, lead in valid:
            key = lead.email or lead.external_id
            held = newest.get(key)
            if held is None or rank(raw, lead) >= rank(*held):
                if held is not None:
                    duplicates.append(held[1].external_id)
                newest[key] = (raw, lead)
            else:
                duplicates.append(lead.external_id)
        per["deduplicated"] = len(duplicates)

        # 3. push
        for _raw, lead in newest.values():
            per["attempted"] += 1
            outcome, conflict_fields = self._push_lead(run_id, lead)
            per[outcome] += 1
            if conflict_fields:
                per["conflict_fields"] += conflict_fields
                per["records_with_conflicts"] += 1

        for name, n in unmapped_fields.items():
            self.store.record_unmapped("lead", "source_field", name, n)
        for name, n in unmapped_values.items():
            self.store.record_unmapped("lead", "source_value", name, n)
        details["outbound"] = {"lead": dict(per), "duplicates_merged": duplicates,
                               "unmapped_fields": dict(unmapped_fields), "unmapped_values": dict(unmapped_values)}
        for k in ("attempted", "succeeded", "skipped", "failed", "deduplicated", "rejected"):
            counters[k] += per[k]
        # a record held only for conflicts was handled correctly, so it counts as skipped for success rate
        counters["skipped"] += per["conflicts"]
        counters["conflicts"] += per["conflict_fields"]

    def _push_lead(self, run_id: int, lead) -> tuple[str, int]:
        """Push one lead. Returns (outcome, number of new field conflicts)."""
        entity = Entity.lead
        ext = lead.external_id
        payload = lead_to_crm_payload(lead)
        source_hash = stable_hash(payload)
        ledger = self.store.get_ledger(entity.value, ext)
        if ledger and ledger["source_hash"] == source_hash:
            return "skipped", 0  # nothing changed at the source since our last push: zero API calls

        state: dict[str, dict] = dict(ledger["field_state"]) if ledger else {}
        current = None
        if ledger:
            try:
                current = self.crm.get_by_external_id(entity, ext)
            except ConnectorError as exc:
                self.store.add_exception(run_id, entity.value, ext, "outbound_read", exc.error_code, str(exc))
                return "failed", 0
            if current is None:
                # Deleted in the CRM by a person: never resurrect it automatically.
                new = self.store.add_conflict(run_id, entity.value, ext, ledger.get("crm_id"), "(record)",
                                              "deleted in CRM", "still active in marketing", None)
                self.store.put_ledger(entity.value, ext, ledger.get("crm_id"), source_hash, state,
                                      ledger["idempotency_key"])
                return "conflicts", 1 if new else 0

        to_send: dict[str, Any] = {}
        conflict_fields = 0
        for f, src_value in payload.items():
            prior = state.get(f)
            if prior is not None and src_value == prior["source"]:
                continue  # this field did not change at the source
            crm_edited = current is not None and (
                current.get(f) != prior["pushed"] if prior is not None
                else current.get(f) not in (None, ""))  # never pushed, but a person filled it in
            if crm_edited:
                # A person edited this field in the CRM after our last push.
                if current.get(f) == src_value:
                    state[f] = {"pushed": src_value, "source": src_value}
                    continue
                if self.store.add_conflict(run_id, entity.value, ext, current.get("Id"), f,
                                           current.get(f), src_value, prior["pushed"]):
                    conflict_fields += 1
                continue
            to_send[f] = src_value

        if ledger is None:
            to_send = {k: v for k, v in to_send.items() if v is not None}

        crm_id = (current or {}).get("Id") or (ledger or {}).get("crm_id")
        key = (ledger or {}).get("idempotency_key", "")
        outcome = "skipped"
        if to_send:
            key = idempotency_key(entity.value, ext, to_send)
            try:
                result = self.crm.upsert(entity, ext, to_send, key)
            except ConnectorError as exc:
                self.store.add_exception(run_id, entity.value, ext, "outbound_upsert", exc.error_code, str(exc))
                return "failed", 0
            crm_id = result.crm_id or crm_id
            for f, v in to_send.items():
                state[f] = {"pushed": v, "source": v}
            outcome = "succeeded"
        self.store.put_ledger(entity.value, ext, crm_id, source_hash, state, key or "none")
        if conflict_fields and outcome == "skipped":
            outcome = "conflicts"  # nothing written; the record is waiting on a human decision
        return outcome, conflict_fields

    # =============================================================== inbound
    def _inbound(self, run_id: int, counters: Counter, details: dict) -> None:
        for entity in INBOUND_ORDER:
            since = self.store.get_checkpoint(entity.value)
            high_water = since
            per: Counter = Counter()
            unmapped_fields: Counter = Counter()
            unmapped_values: Counter = Counter()
            try:
                for raw in self.crm.fetch_changes(entity, since):
                    per["attempted"] += 1
                    modstamp = raw.get("SystemModstamp")
                    res = map_inbound(entity, raw)
                    unmapped_fields.update(res.unmapped_fields)
                    unmapped_values.update(res.unmapped_values)
                    if not res.ok:
                        per["rejected"] += 1
                        self.store.add_exception(run_id, entity.value, raw.get("Id"), "inbound_validation",
                                                 "INVALID_RECORD", "; ".join(res.errors))
                    else:
                        data = res.record.model_dump(mode="json")
                        content_hash = stable_hash({k: v for k, v in data.items() if k != "crm_modstamp"})
                        existing = self.store.get_canonical(entity.value, data["crm_id"])
                        per["skipped" if existing and existing["payload_hash"] == content_hash else "succeeded"] += 1
                        self.store.upsert_canonical(entity.value, data["crm_id"], data.get("external_id"),
                                                    data, content_hash, modstamp)
                    if modstamp and (high_water is None or modstamp > high_water):
                        high_water = modstamp
            except ConnectorError as exc:
                details["errors"].append(f"inbound {entity.value}: {exc}")
                self.store.add_exception(run_id, entity.value, None, "inbound_fetch", exc.error_code, str(exc))
            finally:
                # Records arrive oldest-first and are processed in order, so everything up
                # to high_water is done even if the fetch failed part-way through.
                if high_water and high_water != since:
                    self.store.set_checkpoint(entity.value, high_water)
            for name, n in unmapped_fields.items():
                self.store.record_unmapped(entity.value, "crm_field", name, n)
            for name, n in unmapped_values.items():
                self.store.record_unmapped(entity.value, "crm_value", name, n)
            details["inbound"][entity.value] = {**dict(per), "checkpoint": high_water}
            # Inbound rejections are counted as failures: they are CRM data we could not land.
            per["failed"] += per.pop("rejected", 0)
            for k in ("attempted", "succeeded", "skipped", "failed"):
                counters[k] += per[k]

    # ======================================================= reconciliation
    def reconcile(self) -> dict:
        out: dict[str, Any] = {"entities": {}}
        total = matched = 0
        for entity in INBOUND_ORDER:
            remote = self.crm.list_ids(entity)
            local = self.store.canonical_index(entity.value)
            m = sum(1 for k, v in remote.items() if local.get(k) == v)
            stale = sum(1 for k, v in remote.items() if k in local and local[k] != v)
            missing = len(set(remote) - set(local))
            orphaned = len(set(local) - set(remote))
            out["entities"][entity.value] = {"crm": len(remote), "canonical": len(local), "matched": m,
                                             "stale": stale, "missing": missing, "orphaned": orphaned}
            total += len(remote)
            matched += m
        out["total"] = total
        out["matched"] = matched
        out["reconciled_pct"] = round(100 * matched / total, 2) if total else 100.0
        self.store.add_reconciliation(out)
        return out

    # ================================================ conflict resolution
    def resolve_conflict(self, conflict_id: int, resolution: str) -> dict:
        if resolution not in ("accept_source", "keep_crm"):
            raise ValueError("resolution must be accept_source or keep_crm")
        c = self.store.get_conflict(conflict_id)
        if c is None:
            raise KeyError(conflict_id)
        if c["status"] != "open":
            return c
        entity = Entity(c["entity"])
        ledger = self.store.get_ledger(c["entity"], c["external_id"])
        state = dict(ledger["field_state"]) if ledger else {}
        field = c["field"]
        if field != "(record)":
            if resolution == "accept_source":
                payload = {field: c["source_value"]}
                self.crm.upsert(entity, c["external_id"], payload,
                                idempotency_key(c["entity"], c["external_id"], payload))
                state[field] = {"pushed": c["source_value"], "source": c["source_value"]}
            else:
                state[field] = {"pushed": c["crm_value"], "source": c["source_value"]}
            if ledger:
                self.store.put_ledger(c["entity"], c["external_id"], ledger.get("crm_id"), ledger["source_hash"],
                                      state, ledger["idempotency_key"])
        self.store.resolve_conflict(conflict_id, resolution)
        log(logger, 20, "conflict resolved", conflict_id=conflict_id, field=field, resolution=resolution)
        return self.store.get_conflict(conflict_id)

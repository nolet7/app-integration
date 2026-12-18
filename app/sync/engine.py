"""The sync engine: outbound (marketing -> CRM), inbound (CRM -> canonical store), reconciliation.

Record outcomes, each counted once per run:
  succeeded     created or updated in the target
  skipped       already up to date, or held for conflict review
  conflicts     a field was changed on both sides; held for a human decision
  failed        the target rejected the write, or retries ran out
  rejected      invalid input, or no marketing consent; caught before any API call
  deduplicated  a duplicate of another record in the same batch, merged away

Idempotency, in three layers:
  1. writes are upserts keyed by a stable external id, so replaying one cannot create a duplicate
  2. existing CRM leads are matched by email and adopted (external id stamped) before anything is created,
     so the first sync does not duplicate leads that were imported by hand over the years
  3. the outbound ledger remembers the last payload pushed per record: unchanged records cost no API calls

Concurrency: one run at a time across all instances, enforced by a lease row in the database.
Every run ends with a recorded status, including crashes ("failed") and stops on API limits.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections import Counter
from typing import Any, Optional

from app.auth.oauth import AuthError
from app.connectors.base import ConnectorError, CRMAdapter, FatalConnectorError, SourceAdapter
from app.models.canonical import Entity
from app.observability import correlation_id, get_logger, log, new_correlation_id
from app.privacy import is_suppressed
from app.storage.db import SyncStore
from app.sync.mapping import MARKETING_OWNED_FIELDS, lead_to_crm_payload, map_inbound, map_marketing_contact

logger = get_logger("engine")
INBOUND_ORDER = [Entity.account, Entity.opportunity, Entity.lead]
LOCK_NAME = "sync-run"
EMPTY = (None, "", False)  # a field a person has not filled in


class RunInProgress(Exception):
    pass


def stable_hash(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def idempotency_key(entity: str, external_id: str, payload: dict) -> str:
    return hashlib.sha256(f"{entity}|{external_id}|{stable_hash(payload)}".encode()).hexdigest()[:32]


class SyncEngine:
    def __init__(self, store: SyncStore, crm: CRMAdapter, source: Optional[SourceAdapter] = None,
                 lock_ttl: float = 900, require_consent: bool = False):
        self.store = store
        self.crm = crm
        self.source = source
        self.lock_ttl = lock_ttl
        self.require_consent = require_consent
        self._holder: Optional[str] = None

    # ================================================================== runs
    def prepare(self, direction: str = "both", trigger: str = "manual") -> int:
        """Take the cluster-wide lock and create the run row. Raises RunInProgress if another run holds it."""
        if direction not in ("inbound", "outbound", "both"):
            raise ValueError("direction must be inbound, outbound or both")
        holder = f"{trigger}-{uuid.uuid4().hex[:12]}"
        if not self.store.acquire_lock(LOCK_NAME, holder, self.lock_ttl):
            raise RunInProgress(f"another sync run is in progress ({self.store.lock_holder(LOCK_NAME)})")
        self._holder = holder
        cid = correlation_id.get()
        return self.store.start_run(new_correlation_id() if cid == "-" else cid, direction, trigger)

    def heartbeat(self) -> None:
        if self._holder:
            self.store.renew_lock(LOCK_NAME, self._holder, self.lock_ttl)

    def run(self, direction: str = "both", trigger: str = "manual") -> dict:
        return self.execute(self.prepare(direction, trigger))

    def execute(self, run_id: int) -> dict:
        run = self.store.get_run(run_id)
        direction = run["direction"]
        token = correlation_id.set(run["correlation_id"])
        self.crm.begin_run()
        before = self.crm.stats.snapshot()
        counters: Counter = Counter()
        details: dict[str, Any] = {"inbound": {}, "outbound": {}, "errors": []}
        started = time.perf_counter()
        status = "success"
        crash: Optional[BaseException] = None
        log(logger, 20, "sync run started", run_id=run_id, direction=direction, trigger=run["trigger"])
        try:
            # Outbound first, so leads pushed in this run flow back through inbound in the same run.
            if direction in ("outbound", "both"):
                self._outbound(run_id, counters, details)
            if direction in ("inbound", "both"):
                self._inbound(run_id, counters, details)
        except AuthError as exc:
            status = "failed"
            details["errors"].append(f"auth: {exc}")
            self.store.add_exception(run_id, "-", None, "auth", "AUTH_FAILED", str(exc))
        except FatalConnectorError as exc:
            # Daily API limit, our API budget, retry budget or circuit breaker: stop cleanly, resume next run.
            status = "failed"
            details["errors"].append(f"stopped: {exc}")
            details["stopped_by"] = exc.error_code
            self.store.add_exception(run_id, "-", None, "run_stopped", exc.error_code, str(exc))
        except BaseException as exc:  # never leave a crashed run looking healthy
            status, crash = "failed", exc
            details["errors"].append(f"crash: {type(exc).__name__}: {exc}")
            try:
                self.store.add_exception(run_id, "-", None, "crash", type(exc).__name__, str(exc)[:500])
            except Exception:
                pass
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
            try:
                self.store.finish_run(run_id, status, duration, counters, details)
            finally:
                if self._holder:
                    self.store.release_lock(LOCK_NAME, self._holder)
                    self._holder = None
                log(logger, 40 if status == "failed" else 20, "sync run finished", run_id=run_id, status=status,
                    duration_ms=round(duration), **{k: counters[k] for k in
                                                   ("attempted", "succeeded", "skipped", "failed", "conflicts")})
                correlation_id.reset(token)
        if crash is not None:
            raise crash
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
            res = map_marketing_contact(raw, self.require_consent)
            unmapped_fields.update(res.unmapped_fields)
            unmapped_values.update(res.unmapped_values)
            if not res.ok:
                per["rejected"] += 1
                self.store.add_exception(run_id, "lead", f"contact_id={raw.get('contact_id')}", "outbound_validation",
                                         res.error_code, "; ".join(res.errors))
                continue
            if is_suppressed(self.store, res.record.email):
                per["rejected"] += 1  # the person asked to be erased: never recreate them
                self.store.add_exception(run_id, "lead", f"contact_id={raw.get('contact_id')}", "outbound_privacy",
                                         "ERASED", "contact is on the erasure suppression list")
                continue
            valid.append((raw, res.record, res.no_consent))

        ext_ids = sorted({lead.external_id for _, lead, _ in valid})
        ledgers = self.store.get_ledgers(Entity.lead.value, ext_ids)

        # 2. de-duplicate inside the batch: same email (or external id). Prefer the identity already synced,
        #    so a new source can never fork an existing lead; then the newest row.
        def rank(raw: dict, lead) -> tuple:
            return (lead.external_id in ledgers, str(raw.get("updated_at", "")))

        newest: dict[str, tuple] = {}
        duplicates: list[str] = []
        for raw, lead, no_consent in valid:
            key = lead.email or lead.external_id
            held = newest.get(key)
            if held is None or rank(raw, lead) >= rank(held[0], held[1]):
                if held is not None:
                    duplicates.append(held[1].external_id)
                newest[key] = (raw, lead, no_consent)
            else:
                duplicates.append(lead.external_id)
        per["deduplicated"] = len(duplicates)

        # 3. consent: no consent means never create a lead; for an existing lead, push the opt-out flag only
        batch = []
        for raw, lead, no_consent in newest.values():
            if no_consent and lead.external_id not in ledgers:
                per["rejected"] += 1
                self.store.add_exception(run_id, "lead", lead.external_id, "outbound_consent", "NO_CONSENT",
                                         "contact has not consented to marketing; not sent to the CRM")
                continue
            batch.append((raw, lead, no_consent))

        # 4. plan every record (batched reads), then write in batches of 200
        plans = self._plan(run_id, batch, ledgers, per)
        self.heartbeat()
        rows = [(p["ext"], p["to_send"]) for p in plans if p["to_send"]]
        results = {r.external_id: r for r in self.crm.upsert_many(Entity.lead, rows)} if rows else {}
        for p in plans:
            ext = p["ext"]
            if p["to_send"]:
                r = results[ext]
                if not r.ok:
                    per["failed"] += 1
                    msg = r.message + (f" (matches {', '.join(r.duplicate_ids)})" if r.duplicate_ids else "")
                    self.store.add_exception(run_id, "lead", ext, "outbound_upsert", r.error_code, msg)
                    continue
                for f, v in p["to_send"].items():
                    p["state"][f] = {"pushed": v, "source": v}
                p["crm_id"] = r.crm_id or p["crm_id"]
                outcome = "succeeded"
            else:
                outcome = "conflicts" if p["conflict_fields"] else "skipped"
            self.store.put_ledger("lead", ext, p["crm_id"], p["source_hash"], p["state"],
                                  idempotency_key("lead", ext, p["to_send"]) if p["to_send"] else p["key"],
                                  {"updated_at": p["updated_at"], "contact_id": p["contact_id"]})
            per[outcome] += 1
            if p["conflict_fields"]:
                per["conflict_fields"] += p["conflict_fields"]
                per["records_with_conflicts"] += 1

        if not per["failed"] and hasattr(self.source, "ack"):
            self.source.ack()  # landing-zone files are marked processed only when nothing needs a retry
        for name, n in unmapped_fields.items():
            self.store.record_unmapped("lead", "source_field", name, n)
        for name, n in unmapped_values.items():
            self.store.record_unmapped("lead", "source_value", name, n)
        details["outbound"] = {"lead": dict(per), "duplicates_merged": duplicates,
                               "unmapped_fields": dict(unmapped_fields), "unmapped_values": dict(unmapped_values),
                               "write_calls": -(-len(rows) // 200) if rows else 0}
        for k in ("attempted", "succeeded", "skipped", "failed", "deduplicated", "rejected"):
            counters[k] += per[k]
        counters["skipped"] += per["conflicts"]  # held for review = handled correctly
        counters["conflicts"] += per["conflict_fields"]

    def _plan(self, run_id: int, batch: list, ledgers: dict, per: Counter) -> list[dict]:
        """Decide, per record, which fields to send. Reads are batched; nothing is written here."""
        changed = []
        for raw, lead, no_consent in batch:
            per["attempted"] += 1
            payload = lead_to_crm_payload(lead)
            if no_consent:
                payload = {"HasOptedOutOfEmail": True}  # existing lead revoked consent: only flag it
            ledger = ledgers.get(lead.external_id)
            source_hash = stable_hash(payload)
            if ledger and ledger["source_hash"] == source_hash:
                per["skipped"] += 1  # nothing changed at the source: zero API calls
                continue
            changed.append((raw, lead, payload, ledger, source_hash))

        known = [c[1].external_id for c in changed if c[3]]
        new_emails = sorted({c[1].email for c in changed if not c[3] and c[1].email})
        try:
            current_by_ext = self.crm.get_many_by_external_id(Entity.lead, known) if known else {}
            by_email = self.crm.find_by_email(Entity.lead, new_emails) if new_emails else {}
        except ConnectorError as exc:
            if isinstance(exc, FatalConnectorError):
                raise
            # Without the current CRM state no record can be planned safely: fail them all, retry next run.
            self.store.add_exception(run_id, "lead", None, "outbound_read", exc.error_code, str(exc))
            per["failed"] += len(changed)
            return []

        plans = []
        for raw, lead, payload, ledger, source_hash in changed:
            ext = lead.external_id
            state: dict[str, dict] = dict(ledger["field_state"]) if ledger else {}
            current = current_by_ext.get(ext) if ledger else None
            crm_id = (ledger or {}).get("crm_id")

            if ledger and current is None:
                # Deleted (or merged away) in the CRM by a person: never resurrect it automatically.
                if self.store.add_conflict(run_id, "lead", ext, crm_id, "(record)", "deleted in CRM",
                                           "still active in marketing", None):
                    per["conflict_fields"] += 1
                    per["records_with_conflicts"] += 1
                self.store.put_ledger("lead", ext, crm_id, source_hash, state, ledger["idempotency_key"])
                per["conflicts"] += 1
                continue

            if not ledger and lead.email:
                matches = by_email.get(lead.email.lower(), [])
                foreign = [m for m in matches if m.get("External_Id__c") and m["External_Id__c"] != ext]
                if foreign:
                    # The same person already exists under another integration identity.
                    if self.store.add_conflict(run_id, "lead", ext, foreign[0]["Id"], "(identity)",
                                               foreign[0]["External_Id__c"], ext, None):
                        per["conflict_fields"] += 1
                        per["records_with_conflicts"] += 1
                    per["conflicts"] += 1
                    continue
                unclaimed = [m for m in matches if not m.get("External_Id__c")]
                if unclaimed:
                    # Adopt the oldest existing lead: stamp our external id so the upsert updates it.
                    target = sorted(unclaimed, key=lambda m: m.get("SystemModstamp") or "")[0]
                    try:
                        self.crm.update_by_id(Entity.lead, target["Id"], {"External_Id__c": ext})
                    except ConnectorError as exc:
                        if isinstance(exc, FatalConnectorError):
                            raise
                        per["failed"] += 1
                        self.store.add_exception(run_id, "lead", ext, "identity_match", exc.error_code, str(exc))
                        continue
                    current = self.crm.get_many_by_external_id(Entity.lead, [ext]).get(ext)
                    crm_id = target["Id"]
                    per["adopted_existing"] += 1

            to_send: dict[str, Any] = {}
            conflict_fields = 0
            for f, src_value in payload.items():
                prior = state.get(f)
                if prior is not None and src_value == prior["source"]:
                    continue
                crm_value = current.get(f) if current is not None else None
                crm_edited = current is not None and (
                    crm_value != prior["pushed"] if prior is not None else crm_value not in EMPTY)
                if crm_edited:
                    if crm_value == src_value:
                        state[f] = {"pushed": src_value, "source": src_value}
                        continue
                    if f == "HasOptedOutOfEmail" and src_value is True:
                        to_send[f] = True  # an opt-out always wins: never keep emailing someone who said no
                        continue
                    if self.store.add_conflict(run_id, "lead", ext, current.get("Id"), f, crm_value, src_value,
                                               prior["pushed"] if prior else None):
                        conflict_fields += 1
                    continue
                to_send[f] = src_value
            if current is None:
                to_send = {k: v for k, v in to_send.items() if v is not None}
            to_send = {k: v for k, v in to_send.items() if k in MARKETING_OWNED_FIELDS}
            plans.append({"ext": ext, "to_send": to_send, "state": state, "crm_id": crm_id,
                          "source_hash": source_hash, "conflict_fields": conflict_fields,
                          "key": (ledger or {}).get("idempotency_key", "none"),
                          "updated_at": raw.get("updated_at"), "contact_id": raw.get("contact_id")})
        return plans

    # =============================================================== inbound
    def _inbound(self, run_id: int, counters: Counter, details: dict) -> None:
        for entity in INBOUND_ORDER:
            self.heartbeat()
            since = self.store.get_checkpoint(entity.value)
            high_water = since
            per: Counter = Counter()
            unmapped_fields: Counter = Counter()
            unmapped_values: Counter = Counter()
            try:
                for raw in self.crm.fetch_changes(entity, since):
                    modstamp = raw.get("SystemModstamp")
                    if raw.get("IsDeleted"):
                        if self.store.mark_canonical_deleted(entity.value, raw["Id"], modstamp,
                                                             raw.get("MasterRecordId")):
                            per["deleted"] += 1
                            if raw.get("MasterRecordId"):
                                per["merged"] += 1
                                self._follow_merge(run_id, entity, raw, per)
                    else:
                        per["attempted"] += 1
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
                            same = existing and existing["payload_hash"] == content_hash and not existing.get("is_deleted")
                            per["skipped" if same else "succeeded"] += 1
                            self.store.upsert_canonical(entity.value, data["crm_id"], data.get("external_id"),
                                                        data, content_hash, modstamp)
                    if modstamp and (high_water is None or modstamp > high_water):
                        high_water = modstamp
            except FatalConnectorError:
                raise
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
            per["failed"] += per.pop("rejected", 0)
            for k in ("attempted", "succeeded", "skipped", "failed"):
                counters[k] += per[k]

    def _follow_merge(self, run_id: int, entity: Entity, loser: dict, per: Counter) -> None:
        """A lead we own was merged into another: move our identity to the surviving record."""
        ext = loser.get("External_Id__c")
        if entity != Entity.lead or not ext:
            return
        master_id = loser["MasterRecordId"]
        try:
            self.crm.update_by_id(Entity.lead, master_id, {"External_Id__c": ext})
            self.store.set_ledger_crm_id("lead", ext, master_id)
            per["identity_moved"] += 1
        except ConnectorError as exc:
            if isinstance(exc, FatalConnectorError):
                raise
            # The survivor already has an identity: leave it to a person.
            self.store.add_conflict(run_id, "lead", ext, master_id, "(identity)", "merged into a lead with "
                                    "another external id", ext, None)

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
        if not field.startswith("("):
            if resolution == "accept_source":
                value: Any = c["source_value"]
                if field == "HasOptedOutOfEmail":
                    value = value == "True"
                payload = {field: value}
                self.crm.upsert(entity, c["external_id"], payload,
                                idempotency_key(c["entity"], c["external_id"], payload))
                state[field] = {"pushed": value, "source": value}
            else:
                state[field] = {"pushed": c["crm_value"], "source": c["source_value"]}
            if ledger:
                self.store.put_ledger(c["entity"], c["external_id"], ledger.get("crm_id"), ledger["source_hash"],
                                      state, ledger["idempotency_key"])
        self.store.resolve_conflict(conflict_id, resolution)
        log(logger, 20, "conflict resolved", conflict_id=conflict_id, field=field, resolution=resolution)
        return self.store.get_conflict(conflict_id)

"""Stage 5: conflict-triage agent with human approval.

For each open conflict the agent runs a fixed plan of read-only tool calls,
gathers evidence, and proposes `keep_crm` or `accept_source` with a confidence
and a rationale. It cannot change anything: the only write path is the
existing resolve operation, and it runs only when an operator approves the
proposal in the dashboard or API.

  tools (read-only)    get_conflict, get_crm_record, get_source_record, get_past_decisions
  memory               past operator decisions on the same field
  orchestration        plan → gather evidence → decide (LLM or policy) → validate → store proposal
  human-in-the-loop    approve executes the resolution; reject leaves the conflict open

Decision policy (the offline reasoner, and the guidance given to the LLM):
  * a record deleted in the CRM is never resurrected
  * otherwise the most recent change wins: compare when the rep edited the CRM
    with when marketing's value changed
  * a lead a rep is actively working keeps the rep's contact details unless
    marketing's change is clearly newer
  * past operator decisions on the field adjust confidence
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, Optional

from app.ai.llm import LLMError, LLMProvider
from app.connectors.base import ConnectorError, CRMAdapter
from app.models.canonical import Entity
from app.observability import get_logger, log
from app.storage.db import SyncStore

logger = get_logger("ai.agent")
RESOLUTIONS = ("keep_crm", "accept_source")
WORKED_STATUSES = {"Working - Contacted", "Closed - Converted"}

DECISION_SCHEMA = {
    "type": "OBJECT",
    "properties": {"resolution": {"type": "STRING", "enum": list(RESOLUTIONS)},
                   "confidence": {"type": "NUMBER"},
                   "rationale": {"type": "STRING"}},
    "required": ["resolution", "confidence", "rationale"],
}
SYSTEM = ("You help a RevOps operator resolve CRM sync conflicts. A field was changed both by a sales rep "
          "in the CRM and by the marketing platform. Using only the evidence JSON, recommend keep_crm or "
          "accept_source. Policy: never resurrect a record deleted in the CRM; prefer the most recent "
          "change; if a rep is actively working the lead, keep the rep's contact details unless marketing's "
          "change is clearly newer; past operator decisions on the same field are a strong signal. "
          "Give a one or two sentence rationale citing the evidence. A human will review your proposal.")


def _ts(v: Optional[str]) -> Optional[datetime]:
    if not v:
        return None
    v = v.replace("Z", "+00:00")
    if v.endswith("+0000"):
        v = v[:-5] + "+00:00"
    try:
        return datetime.fromisoformat(v).astimezone(timezone.utc)
    except ValueError:
        return None


class ConflictTriageAgent:
    def __init__(self, store: SyncStore, crm: CRMAdapter, source_lookup: Callable[[str], Optional[dict]],
                 provider: Optional[LLMProvider] = None):
        self.store, self.crm, self.source_lookup, self.provider = store, crm, source_lookup, provider

    # ------------------------------------------------------------------ tools
    def _tools(self) -> dict[str, Callable]:
        return {
            "get_conflict": lambda cid: self.store.get_conflict(cid),
            "get_crm_record": lambda ext: self.crm.get_by_external_id(Entity.lead, ext),
            "get_source_record": lambda ext: self.source_lookup(ext),
            "get_past_decisions": lambda field: self.store.resolved_conflicts(field),
        }

    def gather(self, conflict_id: int) -> tuple[dict, list[dict]]:
        tools, trace = self._tools(), []

        def call(name: str, arg):
            try:
                out = tools[name](arg)
                trace.append({"tool": name, "input": arg, "ok": True})
                return out
            except ConnectorError as exc:
                trace.append({"tool": name, "input": arg, "ok": False, "error": str(exc)[:200]})
                return None

        c = call("get_conflict", conflict_id)
        if c is None:
            raise KeyError(conflict_id)
        crm = call("get_crm_record", c["external_id"]) if c["field"] != "(record)" else None
        src = call("get_source_record", c["external_id"])
        past = call("get_past_decisions", c["field"]) or []
        evidence = {
            "conflict": {k: c[k] for k in ("id", "external_id", "field", "crm_value", "source_value",
                                           "last_pushed_value", "created_at")},
            "record_deleted_in_crm": c["field"] == "(record)",
            "crm_last_modified": (crm or {}).get("LastModifiedDate"),
            "crm_lead_status": (crm or {}).get("Status"),
            "crm_current_value": (crm or {}).get(c["field"]) if crm else None,
            "source_updated_at": (src or {}).get("updated_at"),
            "past_decisions": {r: sum(1 for p in past if p["resolution"] == r) for r in RESOLUTIONS},
        }
        return evidence, trace

    # --------------------------------------------------------------- decision
    @staticmethod
    def decide_offline(ev: dict) -> tuple[str, float, str]:
        if ev["record_deleted_in_crm"]:
            return "keep_crm", 0.95, "The lead was deleted in the CRM by a person; it should not be recreated."
        crm_t, src_t = _ts(ev["crm_last_modified"]), _ts(ev["source_updated_at"])
        worked = ev.get("crm_lead_status") in WORKED_STATUSES
        if crm_t and src_t:
            newer = "accept_source" if src_t > crm_t else "keep_crm"
            gap_h = abs((src_t - crm_t).total_seconds()) / 3600
            conf = 0.65 + min(gap_h, 48) / 48 * 0.2
            why = (f"Marketing's value changed at {ev['source_updated_at']}, "
                   f"{'after' if newer == 'accept_source' else 'before'} the rep's CRM edit at "
                   f"{ev['crm_last_modified']}.")
        else:
            newer, conf, why = "keep_crm", 0.55, "Timing evidence is incomplete, so the rep's value is kept."
        if worked and newer == "keep_crm":
            conf += 0.05
            why += f" The lead is '{ev['crm_lead_status']}', so the rep is actively working it."
        elif worked and newer == "accept_source" and conf < 0.75:
            newer, conf = "keep_crm", 0.6
            why += " The change is recent but the rep is actively working the lead, so the rep's value is kept."
        past = ev["past_decisions"]
        total = sum(past.values())
        if total >= 3:
            majority = max(past, key=past.get)
            share = past[majority] / total
            if share >= 0.8:
                conf += 0.1 if majority == newer else -0.15
                why += f" Operators chose {majority} in {past[majority]} of {total} past conflicts on this field."
        return newer, round(max(0.05, min(conf, 0.99)), 2), why

    def propose(self, conflict_id: int) -> dict:
        evidence, trace = self.gather(conflict_id)
        resolution, confidence, rationale = self.decide_offline(evidence)
        used = "offline"
        if self.provider is not None and not evidence["record_deleted_in_crm"]:
            import json
            try:
                res = self.provider.generate_json(SYSTEM, json.dumps(evidence, default=str), DECISION_SCHEMA)
                r = res.data.get("resolution")
                if r not in RESOLUTIONS:
                    raise LLMError(f"invalid resolution {r!r}")
                resolution = r
                confidence = round(max(0.0, min(float(res.data.get("confidence", 0.5)), 1.0)), 2)
                rationale = str(res.data.get("rationale", ""))[:600] or rationale
                used = f"{self.provider.name}:{res.model}"
                trace.append({"step": "llm_decision", "model": res.model, "input_tokens": res.input_tokens,
                              "output_tokens": res.output_tokens})
            except (LLMError, TypeError, ValueError) as exc:
                trace.append({"step": "llm_decision", "ok": False, "error": str(exc)[:200],
                              "fallback": "offline policy"})
        trace.append({"step": "proposal", "resolution": resolution, "confidence": confidence})
        pid = self.store.add_proposal(conflict_id, used, resolution, confidence, rationale, evidence, trace)
        log(logger, 20, "proposal created", conflict_id=conflict_id, proposal_id=pid, resolution=resolution,
            confidence=confidence, provider=used)
        return self.store.get_proposal(pid)

    def triage_open(self) -> list[dict]:
        pending = {p["conflict_id"] for p in self.store.list_proposals("pending", 1000)}
        return [self.propose(c["id"]) for c in self.store.list_conflicts("open", 1000) if c["id"] not in pending]

    # ---------------------------------------------------------- human in loop
    def approve(self, proposal_id: int, operator: str, engine) -> dict:
        p = self.store.get_proposal(proposal_id)
        if p is None:
            raise KeyError(proposal_id)
        if p["status"] != "pending":
            raise ValueError(f"proposal is {p['status']}")
        engine.resolve_conflict(p["conflict_id"], p["resolution"])
        self.store.decide_proposal(proposal_id, "approved", operator)
        return self.store.get_proposal(proposal_id)

    def reject(self, proposal_id: int, operator: str) -> dict:
        p = self.store.get_proposal(proposal_id)
        if p is None:
            raise KeyError(proposal_id)
        self.store.decide_proposal(proposal_id, "rejected", operator)
        return self.store.get_proposal(proposal_id)


def source_lookup_from(*sources) -> Callable[[str], Optional[dict]]:
    """Find the newest source row for an external id across every export (and accepted intake documents)."""
    from app.sync.mapping import marketing_external_id

    def lookup(external_id: str) -> Optional[dict]:
        best = None
        for source in sources:
            for raw in source.fetch():
                if raw.get("contact_id") and marketing_external_id(raw["contact_id"]) == external_id:
                    if best is None or str(raw.get("updated_at", "")) > str(best.get("updated_at", "")):
                        best = raw
        return best
    return lookup


def source_lookup_from_ledger(store, fallback: Optional[Callable[[str], Optional[dict]]] = None
                              ) -> Callable[[str], Optional[dict]]:
    """The ledger records the source timestamp of every row the engine processed: no need to re-read exports."""
    def lookup(external_id: str) -> Optional[dict]:
        ledger = store.get_ledger("lead", external_id)
        meta = (ledger or {}).get("source_meta") or {}
        if meta.get("updated_at"):
            return meta
        return fallback(external_id) if fallback else None
    return lookup

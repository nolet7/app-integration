"""Structured answers for counting and totalling questions.

Retrieval answers "which records mention X"; it cannot add up a pipeline. Questions like
"how many open opportunities are in negotiation?" or "what is the total value of Atlas deals?"
are answered by computing over the canonical store (only the entities the caller's role may see),
with the matching records cited. No LLM is involved, so the numbers are exact.
"""
from __future__ import annotations

import re
from typing import Optional

COUNT = re.compile(r"\bhow many\b|\bnumber of\b|\bcount\b", re.I)
TOTAL = re.compile(r"\btotal\b|\bsum\b|\bhow much\b|\bworth\b|\bpipeline value\b", re.I)
ENTITY_WORDS = {"opportunity": r"opportunit|deal|pipeline", "lead": r"\blead", "account": r"\baccount|compan|customer"}
STAGES = ["Prospecting", "Qualification", "Needs Analysis", "Value Proposition", "Id. Decision Makers",
          "Perception Analysis", "Proposal/Price Quote", "Negotiation/Review", "Closed Won", "Closed Lost"]
LIFECYCLE = ["new", "working", "converted", "disqualified"]


def _entity(q: str) -> Optional[str]:
    for entity, pattern in ENTITY_WORDS.items():
        if re.search(pattern, q, re.I):
            return entity
    return None


def answer(question: str, data: dict[str, list[dict]], allowed: set[str]) -> Optional[dict]:
    """Return {answer, ids} for a counting/totalling question, or None if it isn't one."""
    q = question.strip()
    is_count, is_total = bool(COUNT.search(q)), bool(TOTAL.search(q))
    if not (is_count or is_total):
        return None
    entity = _entity(q) or ("opportunity" if is_total else None)
    if entity is None:
        return None
    if entity not in allowed:
        return {"answer": f"You don't have access to {entity} data.", "ids": [], "refused": True}
    rows = data.get(entity, [])
    ql = q.lower()
    desc = []
    accounts = {r["crm_id"]: r["data"]["name"] for r in data.get("account", [])}

    if entity == "opportunity":
        stage = next((s for s in sorted(STAGES, key=len, reverse=True)
                      if s.lower() in ql or s.split("/")[0].lower() in ql.split()), None)
        if stage:
            rows = [r for r in rows if r["data"]["stage"] == stage]
            desc.append(f"in {stage}")
        elif re.search(r"\bwon\b", ql):
            rows = [r for r in rows if r["data"].get("is_won")]
            desc.append("won")
        elif re.search(r"\blost\b", ql):
            rows = [r for r in rows if r["data"].get("is_closed") and not r["data"].get("is_won")]
            desc.append("lost")
        elif re.search(r"\bopen\b|\bpipeline\b", ql):
            rows = [r for r in rows if not r["data"].get("is_closed")]
            desc.append("open")
        acct = next((name for name in sorted(set(accounts.values()), key=len, reverse=True) if name.lower() in ql), None)
        if acct:
            rows = [r for r in rows if accounts.get(r["data"].get("account_crm_id")) == acct]
            desc.append(f"for {acct}")
    elif entity == "lead":
        stage = next((s for s in LIFECYCLE if re.search(rf"\b{s}\b", ql)), None)
        if stage:
            rows = [r for r in rows if r["data"].get("lifecycle") == stage]
            desc.append(stage)
        src = next((r["data"]["source"] for r in rows if r["data"].get("source")
                    and r["data"]["source"].lower() in ql), None)
        if src:
            rows = [r for r in rows if r["data"].get("source") == src]
            desc.append(f"from {src}")
    else:
        ind = next((r["data"]["industry"] for r in rows if r["data"].get("industry")
                    and r["data"]["industry"].lower() in ql), None)
        if ind:
            rows = [r for r in rows if r["data"].get("industry") == ind]
            desc.append(f"in {ind}")

    label = {"opportunity": "opportunities", "lead": "leads", "account": "accounts"}[entity]
    scope = (" " + " ".join(desc)) if desc else ""
    ids = [r["crm_id"] for r in rows]
    if is_total and entity == "opportunity":
        total = sum(float(r["data"].get("amount") or 0) for r in rows)
        text = f"{len(rows)} {label}{scope}, worth ${total:,.0f} in total."
    else:
        text = f"There are {len(rows)} {label}{scope}."
    if rows:
        text += " Records: " + ", ".join(f"[{i}]" for i in ids[:10]) + (" …" if len(ids) > 10 else "")
    return {"answer": text, "ids": ids, "refused": False}

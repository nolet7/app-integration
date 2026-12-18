"""Stage 2: document → lead extraction (rapid prototype).

Turns unstructured text (trade-show badge scans, business cards, email
signatures, web inquiries) into a marketing contact in the same shape as the
marketing export, so it flows through the existing, tested sync pipeline.

Safety rails, applied to both the offline extractor and the LLM:
  * per-field confidence; low-confidence or missing required fields go to
    human review instead of the CRM
  * grounding check: every extracted value must appear in the document, so a
    model cannot invent an email address or a company
  * the result is validated by the same canonical model as every other lead
  * a possible duplicate of an existing lead (same email) goes to review
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from app.ai.llm import LLMError, LLMProvider
from app.observability import get_logger, log
from app.sync.mapping import map_marketing_contact

logger = get_logger("ai.extraction")

FIELDS = ["first_name", "last_name", "company_name", "job_title", "email", "phone"]
REQUIRED = ["last_name", "company_name"]
REVIEW_THRESHOLD = 0.7
DOC_KIND_SOURCE = {"badge_scan": "tradeshow", "business_card": "tradeshow",
                   "email_signature": "inbound-email", "web_inquiry": "web-form"}

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?:\+?\(?\d[\d\s().-]{7,}\d)")
LABELLED = re.compile(
    r"^\s*(name|full name|company|organi[sz]ation|employer|title|job title|role|position|"
    r"e-?mail|phone|tel|telephone|mobile|cell)\s*[:\-–]\s*(.+?)\s*$", re.IGNORECASE)
LABEL_FIELD = {"name": "name", "full name": "name", "company": "company_name", "organisation": "company_name",
               "organization": "company_name", "employer": "company_name", "title": "job_title",
               "job title": "job_title", "role": "job_title", "position": "job_title", "email": "email",
               "e-mail": "email", "phone": "phone", "tel": "phone", "telephone": "phone", "mobile": "phone",
               "cell": "phone"}
TITLE_WORDS = re.compile(r"\b(VP|Vice President|Director|Head|Manager|Chief|Officer|Engineer|Analyst|Lead|"
                         r"CEO|CTO|COO|CFO|CIO|President|Founder|Partner|Specialist|Coordinator|Buyer)\b",
                         re.IGNORECASE)
COMPANY_WORDS = re.compile(r"\b(Inc\.?|LLC|Ltd\.?|Corp\.?|Corporation|Group|GmbH|Health|Logistics|"
                           r"Manufacturing|Energy|Retail|Analytics|Engineering|Financial|Telecom|Hospitality|"
                           r"Biotech|Freight|Systems|Labs|Industries|Supply|Partners|Solutions)\b")
NAME_LINE = re.compile(r"^[A-ZÀ-Ý][A-Za-zÀ-ÿ'’-]+(?:\s+(?:[A-Z]\.|[A-ZÀ-Ý][A-Za-zÀ-ÿ'’-]+)){1,2}$")
NOISE = re.compile(r"^(--+|best|regards|thanks|cheers|sent from|visitor|attendee|booth|badge|hello|hi\b)",
                   re.IGNORECASE)


@dataclass
class Extraction:
    contact: dict
    confidence: dict
    issues: list[str] = field(default_factory=list)
    status: str = "accepted"  # accepted | needs_review
    provider: str = "offline"
    content_hash: str = ""


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9@]", "", s.lower())


def _split_name(full: str) -> tuple[Optional[str], Optional[str]]:
    parts = full.strip().split()
    if len(parts) == 1:
        return None, parts[0]
    return " ".join(parts[:-1]), parts[-1]


def extract_offline(text: str) -> tuple[dict, dict]:
    values: dict[str, Optional[str]] = {f: None for f in FIELDS}
    conf: dict[str, float] = {f: 0.0 for f in FIELDS}

    def put(f: str, v: Optional[str], c: float) -> None:
        if v and c > conf[f]:
            values[f], conf[f] = v.strip(), c

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    free: list[str] = []
    for ln in lines:
        m = LABELLED.match(ln)
        if m:
            target = LABEL_FIELD[m.group(1).lower()]
            v = m.group(2)
            if target == "name":
                first, last = _split_name(v.title() if v.isupper() else v)
                put("first_name", first, 0.95)
                put("last_name", last, 0.95)
            elif target == "email":
                e = EMAIL.search(v)
                put("email", e.group(0) if e else None, 0.95)
            elif target == "phone":
                p = PHONE.search(v)
                put("phone", p.group(0) if p else None, 0.95)
            else:
                put(target, v, 0.95)
        else:
            free.append(ln)

    e = EMAIL.search(text)
    if e:
        put("email", e.group(0), 0.95)
    for ln in free:
        if EMAIL.search(ln) or NOISE.match(ln):
            continue
        p = PHONE.search(ln)
        if p and sum(ch.isdigit() for ch in p.group(0)) >= 10:
            put("phone", p.group(0), 0.9)
            continue
        if "|" in ln or "," in ln:  # "VP Operations, Northwind Health" or "Title | Company"
            left, right = [s.strip() for s in re.split(r"[|,]", ln, maxsplit=1)]
            if TITLE_WORDS.search(left) and right:
                put("job_title", left, 0.8)
                put("company_name", right, 0.75)
                continue
        if TITLE_WORDS.search(ln) and len(ln) < 60:
            put("job_title", ln, 0.8)
        elif COMPANY_WORDS.search(ln) and len(ln) < 80:
            put("company_name", ln, 0.8)
        elif NAME_LINE.match(ln) and not values["last_name"]:
            first, last = _split_name(ln)
            put("first_name", first, 0.8)
            put("last_name", last, 0.8)

    if values["email"]:
        local, domain = values["email"].split("@", 1)
        if not values["last_name"] and "." in local:
            first, last = local.split(".", 1)
            put("first_name", first.title(), 0.5)
            put("last_name", re.sub(r"\d+", "", last).title(), 0.5)
        if not values["company_name"]:
            org = domain.split(".")[0]
            if org not in ("gmail", "outlook", "yahoo", "hotmail", "example", "icloud"):
                put("company_name", org.title(), 0.5)
    return values, conf


EXTRACTION_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        **{f: {"type": "STRING", "nullable": True} for f in FIELDS},
        "confidence": {"type": "OBJECT", "properties": {f: {"type": "NUMBER"} for f in FIELDS}},
    },
    "required": FIELDS + ["confidence"],
}
SYSTEM = ("You extract sales-lead contact details from business documents. Copy values exactly as they "
          "appear in the document. Use null for anything not present; never guess or invent. "
          "Give each field a confidence between 0 and 1.")


def extract_llm(provider: LLMProvider, text: str, doc_kind: str) -> tuple[dict, dict, dict]:
    res = provider.generate_json(SYSTEM, f"Document type: {doc_kind}\n---\n{text}\n---", EXTRACTION_SCHEMA)
    data = res.data or {}
    values = {f: (data.get(f) or None) for f in FIELDS}
    conf = {f: float((data.get("confidence") or {}).get(f, 0.0) or 0.0) for f in FIELDS}
    usage = {"model": res.model, "input_tokens": res.input_tokens, "output_tokens": res.output_tokens}
    return values, conf, usage


def ground(values: dict, conf: dict, text: str, issues: list[str]) -> None:
    """Every value must be traceable to the document (names may come from the email address)."""
    haystack = _norm(text)
    for f, v in values.items():
        if not v:
            continue
        if _norm(v) and _norm(v) not in haystack:
            conf[f] = min(conf[f], 0.3)
            issues.append(f"{f}: '{v}' not found in the document (possible hallucination)")


def extract(text: str, doc_kind: str, name: str, provider: Optional[LLMProvider] = None,
            known_emails: Optional[set[str]] = None) -> Extraction:
    if doc_kind not in DOC_KIND_SOURCE:
        raise ValueError(f"doc_kind must be one of {sorted(DOC_KIND_SOURCE)}")
    issues: list[str] = []
    used = "offline"
    values, conf = extract_offline(text)
    if provider is not None:
        try:
            values, conf, usage = extract_llm(provider, text, doc_kind)
            used = f"{provider.name}:{usage['model']}"
        except LLMError as exc:
            issues.append(f"LLM unavailable, used offline extractor ({exc})")
            log(logger, 30, "llm extraction failed; falling back", error=str(exc)[:200])
    ground(values, conf, text, issues)

    digest = hashlib.sha256(text.strip().encode()).hexdigest()
    contact = {
        "contact_id": f"DOC-{digest[:10]}",
        "first_name": values["first_name"], "last_name": values["last_name"],
        "company_name": values["company_name"], "job_title": values["job_title"],
        "email": values["email"], "phone": values["phone"],
        "source": DOC_KIND_SOURCE[doc_kind],
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    for f in REQUIRED:
        if not values[f]:
            issues.append(f"{f}: missing")
        elif conf[f] < REVIEW_THRESHOLD:
            issues.append(f"{f}: low confidence ({conf[f]:.2f})")
    if values["email"] and conf["email"] < REVIEW_THRESHOLD:
        issues.append(f"email: low confidence ({conf['email']:.2f})")
    mapped = map_marketing_contact(contact)
    if not mapped.ok:
        issues += [f"validation: {e}" for e in mapped.errors]
    if values["email"] and known_emails and values["email"].lower() in known_emails:
        issues.append("possible duplicate: a lead with this email already exists")
    status = "needs_review" if issues else "accepted"
    return Extraction(contact=contact, confidence={k: round(v, 2) for k, v in conf.items()}, issues=issues,
                      status=status, provider=used, content_hash=digest)

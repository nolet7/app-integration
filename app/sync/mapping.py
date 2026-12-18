"""Field mapping between vendor shapes and the canonical model.

Mappings are data, not code paths, so a reviewer (or the customer's RevOps
admin) can read exactly which field goes where. Anything a mapping does not
recognise is reported rather than dropped silently:

  * unmapped *fields*: a field arrived that the mapping neither maps nor ignores
    (for example, an admin added a custom field in the CRM)
  * unmapped *values*: a picklist-like value had no translation (for example, a
    new marketing source "tiktok-ad"); a safe default is used and the value is logged
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from pydantic import ValidationError

from app.models.canonical import MODELS, Entity, Lead, LeadLifecycle

# ---------------------------------------------------------------- inbound (CRM)

LEAD_STATUS_TO_LIFECYCLE = {
    "Open - Not Contacted": LeadLifecycle.new,
    "Working - Contacted": LeadLifecycle.working,
    "Closed - Converted": LeadLifecycle.converted,
    "Closed - Not Converted": LeadLifecycle.disqualified,
}

Transform = Callable[[Any], Any]
FieldMap = dict[str, tuple[str, Optional[Transform]]]

SYSTEM_IGNORE = {"attributes", "IsDeleted", "OwnerId", "CreatedDate", "CreatedById",
                 "LastModifiedDate", "LastModifiedById"}

INBOUND: dict[Entity, dict[str, Any]] = {
    Entity.account: {
        "map": {
            "Id": ("crm_id", None), "External_Id__c": ("external_id", None),
            "SystemModstamp": ("crm_modstamp", None), "Name": ("name", None),
            "Industry": ("industry", None), "Type": ("account_type", None),
            "Website": ("website", None), "Phone": ("phone", None),
            "BillingCity": ("city", None), "BillingCountry": ("country", None),
            "AnnualRevenue": ("annual_revenue", None), "NumberOfEmployees": ("employees", None),
        },
        "ignore": SYSTEM_IGNORE | {"MasterRecordId"},
    },
    Entity.lead: {
        "map": {
            "Id": ("crm_id", None), "External_Id__c": ("external_id", None),
            "SystemModstamp": ("crm_modstamp", None), "FirstName": ("first_name", None),
            "LastName": ("last_name", None), "Company": ("company", None), "Title": ("title", None),
            "Email": ("email", None), "Phone": ("phone", None), "LeadSource": ("source", None),
            "Status": ("lifecycle", "lead_status"), "Rating": ("rating", None),
            "ConvertedAccountId": ("converted_account_crm_id", None),
            "HasOptedOutOfEmail": ("email_opt_out", None),
        },
        "ignore": SYSTEM_IGNORE | {"IsConverted", "ConvertedOpportunityId", "Industry", "MasterRecordId"},
    },
    Entity.opportunity: {
        "map": {
            "Id": ("crm_id", None), "External_Id__c": ("external_id", None),
            "SystemModstamp": ("crm_modstamp", None), "Name": ("name", None),
            "AccountId": ("account_crm_id", None), "StageName": ("stage", None),
            "Amount": ("amount", None), "CloseDate": ("close_date", None),
            "Probability": ("probability", None), "LeadSource": ("source", None),
        },
        "ignore": SYSTEM_IGNORE | {"Type"},
    },
}


@dataclass
class MapResult:
    record: Any = None
    errors: list[str] = field(default_factory=list)
    error_code: str = "INVALID_INPUT"
    no_consent: bool = False
    unmapped_fields: list[str] = field(default_factory=list)
    unmapped_values: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.record is not None and not self.errors


def _validation_errors(exc: ValidationError) -> list[str]:
    return [f"{'.'.join(str(p) for p in e['loc']) or 'record'}: {e['msg']}" for e in exc.errors()]


def map_inbound(entity: Entity, raw: dict) -> MapResult:
    spec = INBOUND[entity]
    result = MapResult()
    data: dict[str, Any] = {}
    for crm_field, value in raw.items():
        target = spec["map"].get(crm_field)
        if target is None:
            if crm_field not in spec["ignore"] and value not in (None, ""):
                result.unmapped_fields.append(crm_field)
            continue
        name, transform = target
        if transform == "lead_status":
            mapped = LEAD_STATUS_TO_LIFECYCLE.get(value)
            if mapped is None:
                result.unmapped_values.append(f"Status={value}")
                mapped = LeadLifecycle.new
            value = mapped
        elif callable(transform):
            value = transform(value)
        data[name] = value
    if entity == Entity.opportunity and data.get("stage"):
        data["is_closed"] = str(data["stage"]).startswith("Closed")
        data["is_won"] = data["stage"] == "Closed Won"
    try:
        result.record = MODELS[entity].model_validate(data)
    except ValidationError as exc:
        result.errors = _validation_errors(exc)
    return result


# ------------------------------------------------------- outbound (marketing)

MARKETING_SOURCE_TO_LEAD_SOURCE = {
    "web-form": "Web", "website": "Web", "webinar": "Webinar", "tradeshow": "Trade Show",
    "trade-show": "Trade Show", "partner": "Partner Referral", "referral": "Partner Referral",
    "inbound-call": "Phone Inquiry", "list-import": "Purchased List", "inbound-email": "Web",
}
MARKETING_KNOWN_FIELDS = {"contact_id", "full_name", "first_name", "last_name", "email", "company_name",
                          "phone", "job_title", "source", "updated_at", "consent_marketing"}
# Fields the marketing system owns in the CRM. Sales-owned fields (Status, Rating)
# are never written by the integration, so it cannot undo a rep's work.
MARKETING_OWNED_FIELDS = ["FirstName", "LastName", "Company", "Title", "Email", "Phone", "LeadSource",
                          "HasOptedOutOfEmail"]


def parse_consent(v: Any) -> Optional[bool]:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("true", "yes", "y", "1", "opted_in", "granted"):
        return True
    if s in ("false", "no", "n", "0", "opted_out", "unsubscribed", "revoked"):
        return False
    return None


def marketing_external_id(contact_id: Any) -> str:
    return f"MKT-{str(contact_id).strip()}"


def normalise_phone(v: Any) -> Optional[str]:
    if v in (None, ""):
        return None
    s = re.sub(r"[^\d+]", " ", str(v)).strip()
    return re.sub(r"\s+", " ", s) or None


def split_name(raw: dict) -> tuple[Optional[str], Optional[str]]:
    first, last = raw.get("first_name"), raw.get("last_name")
    if first or last:
        return (first or None), (last or None)
    full = (raw.get("full_name") or "").strip()
    if not full:
        return None, None
    parts = full.rsplit(" ", 1)
    return (parts[0], parts[1]) if len(parts) == 2 else (None, parts[0])


def map_marketing_contact(raw: dict, require_consent: bool = False) -> MapResult:
    """Map a marketing row. `no_consent` marks contacts that must not become new leads (see engine)."""
    result = MapResult()
    result.unmapped_fields = sorted(k for k, v in raw.items()
                                    if k not in MARKETING_KNOWN_FIELDS and v not in (None, ""))
    if not raw.get("contact_id"):
        result.errors.append("contact_id: missing (cannot build a stable external id)")
        return result
    source_raw = (raw.get("source") or "").strip().lower()
    source = MARKETING_SOURCE_TO_LEAD_SOURCE.get(source_raw)
    if source_raw and source is None:
        result.unmapped_values.append(f"source={source_raw}")
        source = "Other"
    first, last = split_name(raw)
    consent = parse_consent(raw.get("consent_marketing"))
    if raw.get("consent_marketing") not in (None, "") and consent is None:
        result.unmapped_values.append(f"consent_marketing={raw.get('consent_marketing')}")
    try:
        result.record = Lead.model_validate({
            "external_id": marketing_external_id(raw["contact_id"]),
            "first_name": first, "last_name": last, "company": raw.get("company_name"),
            "title": raw.get("job_title"), "email": raw.get("email"),
            "phone": normalise_phone(raw.get("phone")), "source": source,
            "email_opt_out": None if consent is None else not consent,
        })
    except ValidationError as exc:
        result.errors = _validation_errors(exc)
        return result
    if consent is False or (consent is None and require_consent):
        result.no_consent = True
    return result


def lead_to_crm_payload(lead: Lead) -> dict[str, Any]:
    """Canonical lead -> CRM fields (marketing-owned fields only)."""
    return {
        "FirstName": lead.first_name, "LastName": lead.last_name, "Company": lead.company,
        "Title": lead.title, "Email": lead.email, "Phone": lead.phone, "LeadSource": lead.source,
        "HasOptedOutOfEmail": bool(lead.email_opt_out),
    }

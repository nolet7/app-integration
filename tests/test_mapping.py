from __future__ import annotations

from app.models.canonical import Entity, LeadLifecycle
from app.sync.mapping import lead_to_crm_payload, map_inbound, map_marketing_contact


def test_marketing_contact_maps_to_canonical_lead():
    res = map_marketing_contact({
        "contact_id": "77", "full_name": "Maria de la Cruz", "email": "  Maria@Example.COM ",
        "company_name": "Acme", "phone": "(415) 555-0177", "source": "webinar",
        "job_title": "COO", "updated_at": "2026-12-14T10:00:00Z", "utm_campaign": "q4",
    })
    assert res.ok, res.errors
    lead = res.record
    assert lead.external_id == "MKT-77"
    assert (lead.first_name, lead.last_name) == ("Maria de la", "Cruz")
    assert lead.email == "maria@example.com"
    assert lead.phone == "415 555 0177"
    assert lead.source == "Webinar"
    assert res.unmapped_fields == ["utm_campaign"]
    assert lead_to_crm_payload(lead)["LeadSource"] == "Webinar"


def test_unknown_source_defaults_to_other_and_is_logged():
    res = map_marketing_contact({"contact_id": "1", "last_name": "X", "company_name": "Y", "source": "tiktok-ad"})
    assert res.ok
    assert res.record.source == "Other"
    assert res.unmapped_values == ["source=tiktok-ad"]


def test_invalid_marketing_rows_are_rejected_with_reasons():
    bad_email = map_marketing_contact({"contact_id": "2", "last_name": "X", "company_name": "Y", "email": "nope"})
    no_company = map_marketing_contact({"contact_id": "3", "last_name": "X", "company_name": ""})
    no_id = map_marketing_contact({"last_name": "X", "company_name": "Y"})
    assert not bad_email.ok and any("email" in e for e in bad_email.errors)
    assert not no_company.ok and any("company" in e for e in no_company.errors)
    assert not no_id.ok and "contact_id" in no_id.errors[0]


def test_inbound_lead_maps_status_and_reports_unknown_fields():
    res = map_inbound(Entity.lead, {
        "attributes": {"type": "Lead"}, "Id": "00Qx", "LastName": "Park", "Company": "Acme",
        "Status": "Working - Contacted", "SystemModstamp": "2026-12-14T09:00:00.000+0000",
        "Favourite_Colour__c": "teal", "Description": None,
    })
    assert res.ok
    assert res.record.lifecycle == LeadLifecycle.working
    assert res.unmapped_fields == ["Favourite_Colour__c"]  # empty unmapped fields are not noise


def test_inbound_unknown_status_value_is_logged():
    res = map_inbound(Entity.lead, {"Id": "00Qx", "LastName": "P", "Company": "A", "Status": "Nurture"})
    assert res.ok and res.record.lifecycle == LeadLifecycle.new
    assert res.unmapped_values == ["Status=Nurture"]


def test_inbound_opportunity_derives_closed_flags():
    res = map_inbound(Entity.opportunity, {"Id": "006x", "Name": "Deal", "StageName": "Closed Won",
                                           "CloseDate": "2026-12-31", "Amount": 1000.0})
    assert res.record.is_closed and res.record.is_won


def test_inbound_invalid_record_is_rejected():
    res = map_inbound(Entity.opportunity, {"Id": "006x", "Name": "Deal", "StageName": "Prospecting",
                                           "CloseDate": "not-a-date"})
    assert not res.ok and any("close_date" in e for e in res.errors)

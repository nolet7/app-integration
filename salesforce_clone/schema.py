"""Object metadata for Forcefield CRM, a Salesforce-style mock.

Only the standard objects this project needs are modelled: Account, Lead and
Opportunity. Field names, picklist values, ID prefixes and error codes follow
the conventions of the Salesforce REST API so the sync adapter is written the
same way it would be against a real org.
"""
from __future__ import annotations

API_VERSION = "v59.0"

INDUSTRIES = [
    "Agriculture", "Banking", "Biotechnology", "Construction", "Consulting",
    "Education", "Electronics", "Energy", "Engineering", "Finance",
    "Healthcare", "Hospitality", "Insurance", "Manufacturing", "Media",
    "Retail", "Technology", "Telecommunications", "Transportation", "Utilities",
    "Other",
]

LEAD_STATUSES = [
    "Open - Not Contacted", "Working - Contacted",
    "Closed - Converted", "Closed - Not Converted",
]

LEAD_SOURCES = [
    "Web", "Phone Inquiry", "Partner Referral", "Purchased List",
    "Webinar", "Trade Show", "Other",
]

STAGE_PROBABILITY = {
    "Prospecting": 10,
    "Qualification": 20,
    "Needs Analysis": 20,
    "Value Proposition": 50,
    "Id. Decision Makers": 60,
    "Perception Analysis": 70,
    "Proposal/Price Quote": 75,
    "Negotiation/Review": 90,
    "Closed Won": 100,
    "Closed Lost": 0,
}

SYSTEM_FIELDS = [
    "Id", "IsDeleted", "OwnerId", "CreatedDate", "CreatedById",
    "LastModifiedDate", "LastModifiedById", "SystemModstamp",
]

OBJECTS: dict[str, dict] = {
    "Account": {
        "prefix": "001",
        "label": "Account",
        "plural": "Accounts",
        "name_field": "Name",
        "list_columns": ["Name", "Industry", "Type", "BillingCity", "Phone"],
        "fields": {
            "Name": {"type": "string", "label": "Account Name", "required": True, "length": 255},
            "Industry": {"type": "picklist", "label": "Industry", "values": INDUSTRIES},
            "Type": {"type": "picklist", "label": "Type",
                     "values": ["Prospect", "Customer - Direct", "Customer - Channel", "Partner", "Other"]},
            "Website": {"type": "url", "label": "Website", "length": 255},
            "Phone": {"type": "phone", "label": "Phone", "length": 40},
            "BillingCity": {"type": "string", "label": "Billing City", "length": 40},
            "BillingCountry": {"type": "string", "label": "Billing Country", "length": 80},
            "AnnualRevenue": {"type": "currency", "label": "Annual Revenue"},
            "NumberOfEmployees": {"type": "int", "label": "Employees"},
            "Description": {"type": "textarea", "label": "Description", "length": 32000},
            "External_Id__c": {"type": "string", "label": "External Id", "length": 80,
                               "external_id": True, "unique": True},
            "MasterRecordId": {"type": "reference", "label": "Merged Into", "reference_to": "Account",
                               "readonly": True},
        },
    },
    "Lead": {
        "prefix": "00Q",
        "label": "Lead",
        "plural": "Leads",
        "name_field": "LastName",
        "list_columns": ["FirstName", "LastName", "Company", "Email", "Status", "LeadSource"],
        "fields": {
            "FirstName": {"type": "string", "label": "First Name", "length": 40},
            "LastName": {"type": "string", "label": "Last Name", "required": True, "length": 80},
            "Company": {"type": "string", "label": "Company", "required": True, "length": 255},
            "Title": {"type": "string", "label": "Title", "length": 128},
            "Email": {"type": "email", "label": "Email", "length": 80},
            "Phone": {"type": "phone", "label": "Phone", "length": 40},
            "Status": {"type": "picklist", "label": "Lead Status", "values": LEAD_STATUSES,
                       "default": "Open - Not Contacted"},
            "LeadSource": {"type": "picklist", "label": "Lead Source", "values": LEAD_SOURCES},
            "Industry": {"type": "picklist", "label": "Industry", "values": INDUSTRIES},
            "Rating": {"type": "picklist", "label": "Rating", "values": ["Hot", "Warm", "Cold"]},
            "HasOptedOutOfEmail": {"type": "boolean", "label": "Email Opt Out", "default": False},
            "Description": {"type": "textarea", "label": "Description", "length": 32000},
            "IsConverted": {"type": "boolean", "label": "Converted", "readonly": True, "default": False},
            "ConvertedAccountId": {"type": "reference", "label": "Converted Account",
                                   "reference_to": "Account", "readonly": True},
            "ConvertedOpportunityId": {"type": "reference", "label": "Converted Opportunity",
                                       "reference_to": "Opportunity", "readonly": True},
            "MasterRecordId": {"type": "reference", "label": "Merged Into", "reference_to": "Lead", "readonly": True},
            "External_Id__c": {"type": "string", "label": "External Id", "length": 80,
                               "external_id": True, "unique": True},
        },
    },
    "Opportunity": {
        "prefix": "006",
        "label": "Opportunity",
        "plural": "Opportunities",
        "name_field": "Name",
        "list_columns": ["Name", "AccountId", "StageName", "Amount", "CloseDate"],
        "fields": {
            "Name": {"type": "string", "label": "Opportunity Name", "required": True, "length": 120},
            "AccountId": {"type": "reference", "label": "Account", "reference_to": "Account"},
            "StageName": {"type": "picklist", "label": "Stage", "required": True,
                          "values": list(STAGE_PROBABILITY)},
            "Amount": {"type": "currency", "label": "Amount"},
            "CloseDate": {"type": "date", "label": "Close Date", "required": True},
            "Probability": {"type": "percent", "label": "Probability (%)"},
            "Type": {"type": "picklist", "label": "Type",
                     "values": ["New Business", "Existing Business - Upgrade",
                                "Existing Business - Renewal"]},
            "LeadSource": {"type": "picklist", "label": "Lead Source", "values": LEAD_SOURCES},
            "NextStep": {"type": "string", "label": "Next Step", "length": 255},
            "Description": {"type": "textarea", "label": "Description", "length": 32000},
            "External_Id__c": {"type": "string", "label": "External Id", "length": 80,
                               "external_id": True, "unique": True},
        },
    },
}

PREFIX_TO_OBJECT = {meta["prefix"]: name for name, meta in OBJECTS.items()}


def all_field_names(obj: str) -> list[str]:
    return SYSTEM_FIELDS + list(OBJECTS[obj]["fields"])


def describe(obj: str) -> dict:
    """Return a trimmed version of the Salesforce describe payload."""
    meta = OBJECTS[obj]
    fields = []
    for name in SYSTEM_FIELDS:
        fields.append({
            "name": name, "label": name, "type": "id" if name == "Id" else
            ("boolean" if name == "IsDeleted" else
             "reference" if name.endswith("ById") or name == "OwnerId" else "datetime"),
            "createable": False, "updateable": False, "nillable": False,
            "externalId": False, "picklistValues": [],
        })
    for name, f in meta["fields"].items():
        fields.append({
            "name": name,
            "label": f.get("label", name),
            "type": f["type"],
            "length": f.get("length", 0),
            "createable": not f.get("readonly", False),
            "updateable": not f.get("readonly", False),
            "nillable": not f.get("required", False),
            "externalId": f.get("external_id", False),
            "unique": f.get("unique", False),
            "referenceTo": [f["reference_to"]] if f.get("reference_to") else [],
            "picklistValues": [
                {"value": v, "label": v, "active": True, "defaultValue": v == f.get("default")}
                for v in f.get("values", [])
            ],
        })
    return {
        "name": obj,
        "label": meta["label"],
        "labelPlural": meta["plural"],
        "keyPrefix": meta["prefix"],
        "createable": True, "updateable": True, "deletable": True, "queryable": True,
        "fields": fields,
        "urls": {
            "sobject": f"/services/data/{API_VERSION}/sobjects/{obj}",
            "describe": f"/services/data/{API_VERSION}/sobjects/{obj}/describe",
            "rowTemplate": f"/services/data/{API_VERSION}/sobjects/{obj}/{{ID}}",
        },
    }


# Org automation that a real Salesforce org typically has, emulated so the integration must cope with it.
VALIDATION_RULES = {
    # object: [(rule name, predicate(record) -> True when INVALID, error message, fields)]
    "Lead": [("Lead_Requires_Contact_Method",
              lambda r: not (r.get("Email") or r.get("Phone")),
              "A lead needs an email address or a phone number.", ["Email", "Phone"])],
}
DUPLICATE_RULES = {
    # object: field matched case-insensitively on insert (standard "Leads with the same email" rule)
    "Lead": "Email",
}

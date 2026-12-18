"""The CRM clone must behave like a Salesforce org where the connector depends on it."""
from __future__ import annotations

from tests.conftest import CLIENT_ID

BASE = "/services/data/v59.0"


def test_token_rejects_bad_credentials(crm_http):
    r = crm_http.post("/services/oauth2/token", data={
        "grant_type": "client_credentials", "client_id": CLIENT_ID, "client_secret": "wrong"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_client"


def test_api_requires_session(crm_http):
    r = crm_http.get(f"{BASE}/limits")
    assert r.status_code == 401
    assert r.json() == [{"message": "Session expired or invalid", "errorCode": "INVALID_SESSION_ID"}]


def test_revoked_session_returns_401(crm_http, crm_token):
    assert crm_http.get(f"{BASE}/limits", headers=crm_token).status_code == 200
    crm_http.post("/admin/revoke-tokens")
    assert crm_http.get(f"{BASE}/limits", headers=crm_token).status_code == 401


def test_create_validates_required_fields(crm_http, crm_token):
    r = crm_http.post(f"{BASE}/sobjects/Lead", json={"FirstName": "Ada"}, headers=crm_token)
    assert r.status_code == 400
    err = r.json()[0]
    assert err["errorCode"] == "REQUIRED_FIELD_MISSING"
    assert set(err["fields"]) == {"LastName", "Company"}


def test_restricted_picklist_and_unknown_field(crm_http, crm_token):
    r = crm_http.post(f"{BASE}/sobjects/Lead", json={"LastName": "X", "Company": "Y", "LeadSource": "Carrier pigeon"},
                      headers=crm_token)
    assert r.json()[0]["errorCode"] == "INVALID_OR_NULL_FOR_RESTRICTED_PICKLIST"
    r = crm_http.post(f"{BASE}/sobjects/Lead", json={"LastName": "X", "Company": "Y", "Shoe_Size__c": 9},
                      headers=crm_token)
    assert r.json()[0]["errorCode"] == "INVALID_FIELD"


def test_upsert_by_external_id_creates_then_updates(crm_http, crm_token):
    url = f"{BASE}/sobjects/Lead/External_Id__c/MKT-9"
    first = crm_http.patch(url, json={"LastName": "Okafor", "Company": "Acme", "Email": "okafor@example.com"},
                           headers=crm_token)
    second = crm_http.patch(url, json={"Phone": "+1 555 0100"}, headers=crm_token)
    assert first.status_code == 201 and first.json()["created"] is True
    assert second.status_code == 200 and second.json()["created"] is False
    assert first.json()["id"] == second.json()["id"]
    got = crm_http.get(url, headers=crm_token).json()
    assert got["Phone"] == "+1 555 0100" and got["LastName"] == "Okafor"


def test_idempotency_key_replays_create(crm_http, crm_token):
    body = {"LastName": "Replay", "Company": "Acme", "Phone": "+1 555 0100"}
    h = {**crm_token, "Idempotency-Key": "abc123"}
    a = crm_http.post(f"{BASE}/sobjects/Lead", json=body, headers=h)
    b = crm_http.post(f"{BASE}/sobjects/Lead", json=body, headers=h)
    assert a.json()["id"] == b.json()["id"]
    assert b.headers.get("Idempotent-Replayed") == "true"


def test_query_paginates_with_next_records_url(crm_http, crm_token):
    h = {**crm_token, "Sforce-Query-Options": "batchSize=10"}
    page = crm_http.get(f"{BASE}/query", params={"q": "SELECT Id, Name FROM Opportunity ORDER BY Name"}, headers=h).json()
    seen = []
    while True:
        seen += [r["Id"] for r in page["records"]]
        if page["done"]:
            break
        page = crm_http.get(page["nextRecordsUrl"], headers=h).json()
    assert len(seen) == page["totalSize"] == 40
    assert len(set(seen)) == 40


def test_query_filters_on_datetime_and_relationship(crm_http, crm_token):
    q = ("SELECT Id, Account.Name, Amount FROM Opportunity "
         "WHERE SystemModstamp >= 2026-12-14T09:00:00.000+0000 AND Amount >= 100000")
    body = crm_http.get(f"{BASE}/query", params={"q": q}, headers=crm_token).json()
    assert body["totalSize"] > 0
    assert all(r["Amount"] >= 100000 and "Name" in r["Account"] for r in body["records"])


def test_malformed_query(crm_http, crm_token):
    r = crm_http.get(f"{BASE}/query", params={"q": "SELECT Id FROM Lead WHERE"}, headers=crm_token)
    assert r.status_code == 400


def test_rate_limit_fault_uses_salesforce_shape(crm_app, crm_http, crm_token):
    crm_app.state.faults.update(rate_limit=1.0)
    r = crm_http.get(f"{BASE}/limits", headers=crm_token)
    assert r.status_code == 403
    assert r.json()[0]["errorCode"] == "REQUEST_LIMIT_EXCEEDED"


def test_ui_pages_render(crm_app, crm_http):
    for path in ["/", "/lightning/o/Lead/list", "/lightning/o/Account/list?sort=Name",
                 "/lightning/o/Opportunity/new", "/lightning/setup", "/lightning/search?q=north"]:
        assert crm_http.get(path).status_code == 200, path
    acct = crm_app.state.store.all("Account")[0]
    assert crm_http.get(f"/lightning/r/Account/{acct['Id']}/view").status_code == 200


def test_ui_lead_conversion(crm_app, crm_http):
    lead = next(r for r in crm_app.state.store.all("Lead") if not r["IsConverted"])
    r = crm_http.post(f"/lightning/r/Lead/{lead['Id']}/convert",
                      data={"account_name": "Converted Co", "create_opportunity": "on"}, follow_redirects=False)
    assert r.status_code == 303
    lead = crm_app.state.store.get("Lead", lead["Id"])
    assert lead["IsConverted"] and lead["Status"] == "Closed - Converted"
    opp = crm_app.state.store.get("Opportunity", lead["ConvertedOpportunityId"])
    assert opp["AccountId"] == lead["ConvertedAccountId"]

"""Forcefield now emulates the parts of a real Salesforce org that break naive integrations."""
from __future__ import annotations

from fastapi.testclient import TestClient

from salesforce_clone.main import create_app
from tests.conftest import CLIENT_ID, CLIENT_SECRET

BASE = "/services/data/v59.0"


def test_duplicate_rule_blocks_same_email_case_insensitive(crm_http, crm_token):
    a = crm_http.post(f"{BASE}/sobjects/Lead", json={"LastName": "A", "Company": "X", "Email": "Dup@Example.com"},
                      headers=crm_token)
    assert a.status_code == 201
    b = crm_http.post(f"{BASE}/sobjects/Lead", json={"LastName": "B", "Company": "Y", "Email": "dup@example.com"},
                      headers=crm_token)
    err = b.json()[0]
    assert b.status_code == 400 and err["errorCode"] == "DUPLICATES_DETECTED"
    assert err["duplicateResult"]["matchResults"][0]["matchRecords"][0]["record"]["Id"] == a.json()["id"]
    ok = crm_http.post(f"{BASE}/sobjects/Lead", json={"LastName": "B", "Company": "Y", "Email": "dup@example.com"},
                       headers={**crm_token, "Sforce-Duplicate-Rule-Header": "allowSave=true"})
    assert ok.status_code == 201


def test_validation_rule(crm_http, crm_token):
    r = crm_http.post(f"{BASE}/sobjects/Lead", json={"LastName": "NoContact", "Company": "X"}, headers=crm_token)
    assert r.json()[0]["errorCode"] == "FIELD_CUSTOM_VALIDATION_EXCEPTION"


def test_daily_limit_is_sticky_and_distinct_from_throttling(crm_app, crm_http, crm_token):
    crm_http.post("/admin/limits", json={"used": 0, "limit": 3})
    for _ in range(3):
        assert crm_http.get(f"{BASE}/limits", headers=crm_token).status_code == 200
    r = crm_http.get(f"{BASE}/limits", headers=crm_token)
    assert r.status_code == 403 and r.json()[0]["message"] == "TotalRequests Limit exceeded."
    crm_http.post("/admin/limits", json={"used": 0, "limit": 1000})
    crm_app.state.faults.update(rate_limit=1.0)
    r = crm_http.get(f"{BASE}/limits", headers=crm_token)
    assert "ConcurrentPerOrgLongTxn" in r.json()[0]["message"]
    assert "Sforce-Limit-Info" in r.headers


def test_composite_upsert_per_record_results(crm_http, crm_token):
    body = {"allOrNone": False, "records": [
        {"attributes": {"type": "Lead"}, "External_Id__c": "C-1", "LastName": "One", "Company": "Co", "Email": "c1@example.com"},
        {"attributes": {"type": "Lead"}, "External_Id__c": "C-2", "LastName": "Two", "Company": "Co"},  # fails rule
        {"attributes": {"type": "Lead"}, "LastName": "NoKey", "Company": "Co", "Email": "c3@example.com"},
    ]}
    r = crm_http.patch(f"{BASE}/composite/sobjects/Lead/External_Id__c", json=body, headers=crm_token).json()
    assert r[0]["success"] and r[0]["created"]
    assert r[1]["errors"][0]["statusCode"] == "FIELD_CUSTOM_VALIDATION_EXCEPTION"
    assert r[2]["errors"][0]["statusCode"] == "REQUIRED_FIELD_MISSING"
    again = crm_http.patch(f"{BASE}/composite/sobjects/Lead/External_Id__c", json={"records": body["records"][:1]},
                           headers=crm_token).json()
    assert again[0]["created"] is False and again[0]["id"] == r[0]["id"]
    too_many = {"records": [{"External_Id__c": f"X{i}", "LastName": "L", "Company": "C", "Phone": "1"}
                            for i in range(201)]}
    assert crm_http.patch(f"{BASE}/composite/sobjects/Lead/External_Id__c", json=too_many,
                          headers=crm_token).json()[0]["errorCode"] == "EXCEEDED_ID_LIMIT"


def test_merge_and_query_all(crm_app, crm_http, crm_token):
    s = crm_app.state.store
    a, b = s.all("Lead")[:2]
    crm_http.post("/admin/merge", json={"object": "Lead", "master_id": a["Id"], "loser_id": b["Id"]})
    live = crm_http.get(f"{BASE}/query", params={"q": "SELECT Id FROM Lead"}, headers=crm_token).json()
    everything = crm_http.get(f"{BASE}/queryAll", params={"q": "SELECT Id, IsDeleted, MasterRecordId FROM Lead"},
                              headers=crm_token).json()
    assert b["Id"] not in {r["Id"] for r in live["records"]}
    loser = next(r for r in everything["records"] if r["Id"] == b["Id"])
    assert loser["IsDeleted"] is True and loser["MasterRecordId"] == a["Id"]


def test_soql_text_comparison_is_case_insensitive(crm_http, crm_token):
    crm_http.post(f"{BASE}/sobjects/Lead", json={"LastName": "Case", "Company": "C", "Email": "MiXeD@Example.com"},
                  headers=crm_token)
    r = crm_http.get(f"{BASE}/query", params={"q": "SELECT Id FROM Lead WHERE Email = 'mixed@example.com'"},
                     headers=crm_token).json()
    assert r["totalSize"] == 1


def test_strict_mode_enforces_minimum_batch(tmp_path):
    app = create_app(str(tmp_path / "s.db"), client_id=CLIENT_ID, client_secret=CLIENT_SECRET, faults="",
                     seed_data=True, strict_limits=True)
    c = TestClient(app)
    tok = c.post("/services/oauth2/token", data={"grant_type": "client_credentials", "client_id": CLIENT_ID,
                                                  "client_secret": CLIENT_SECRET}).json()["access_token"]
    r = c.get(f"{BASE}/query", params={"q": "SELECT Id FROM Opportunity"},
              headers={"Authorization": f"Bearer {tok}", "Sforce-Query-Options": "batchSize=5"}).json()
    assert r["done"] and len(r["records"]) == 40  # 5 is raised to Salesforce's minimum of 200


def test_admin_and_ui_can_be_locked(tmp_path):
    app = create_app(str(tmp_path / "l.db"), client_id=CLIENT_ID, client_secret=CLIENT_SECRET, faults="",
                     seed_data=False, admin_key="adm", ui_password="pw")
    c = TestClient(app)
    assert c.post("/admin/reset").status_code == 401
    assert c.post("/admin/reset", headers={"X-Admin-Key": "adm"}, params={"seed_data": False}).status_code == 200
    assert c.get("/").status_code == 401
    assert c.get("/", auth=("rep", "pw")).status_code == 200
    assert c.get("/health").status_code == 200

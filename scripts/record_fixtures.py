"""Record real responses from the CRM clone into mocks/recorded/ for contract tests.

Contract tests replay these files through httpx.MockTransport, so the connector
is checked against the exact wire format with no server running. When pointing
the connector at a real Salesforce sandbox, re-record against the sandbox and
the same tests tell you whether anything in the contract changed.

    python scripts/record_fixtures.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from salesforce_clone.main import create_app  # noqa: E402

OUT = ROOT / "mocks" / "recorded"
FIXED = datetime(2026, 12, 14, 9, 0, 0, tzinfo=timezone.utc)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(f"{tmp}/crm.db", client_id="rec", client_secret="rec", faults="", clock=lambda: FIXED,
                         strict_limits=False)
        c = TestClient(app)
        tok = c.post("/services/oauth2/token", data={"grant_type": "client_credentials",
                                                      "client_id": "rec", "client_secret": "rec"}).json()
        h = {"Authorization": f"Bearer {tok['access_token']}", "Sforce-Query-Options": "batchSize=3"}
        base = "/services/data/v59.0"
        rec: dict[str, dict] = {}

        def save(name: str, resp) -> None:
            rec[name] = {"status": resp.status_code,
                         "body": resp.json() if resp.content else None}

        tok_redacted = {**tok, "access_token": "00D_REDACTED", "signature": "REDACTED",
                        "instance_url": "https://example.my.forcefield.test"}
        rec["token"] = {"status": 200, "body": tok_redacted}
        save("describe_account", c.get(f"{base}/sobjects/Account/describe", headers=h))
        q = "SELECT Id, Name, Industry, SystemModstamp FROM Account ORDER BY Name LIMIT 5"
        p1 = c.get(f"{base}/query", params={"q": q}, headers=h)
        save("query_page1", p1)
        save("query_page2", c.get(p1.json()["nextRecordsUrl"], headers=h))
        url = f"{base}/sobjects/Lead/External_Id__c/MKT-REC-1"
        save("upsert_created", c.patch(url, json={"LastName": "Recorded", "Company": "Fixture Co",
                                                             "Email": "recorded@example.com"}, headers=h))
        save("upsert_updated", c.patch(url, json={"Phone": "+1 555 0100"}, headers=h))
        save("get_by_external_id", c.get(url, headers=h))
        save("not_found", c.get(f"{base}/sobjects/Lead/External_Id__c/MKT-NOPE", headers=h))
        save("required_field_missing", c.patch(f"{base}/sobjects/Lead/External_Id__c/MKT-REC-2",
                                               json={"FirstName": "x"}, headers=h))
        save("duplicates_detected", c.post(f"{base}/sobjects/Lead", json={
            "LastName": "Dupe", "Company": "Fixture Co", "Email": "RECORDED@example.com"}, headers=h))
        save("composite_upsert", c.patch(f"{base}/composite/sobjects/Lead/External_Id__c", json={"records": [
            {"attributes": {"type": "Lead"}, "External_Id__c": "MKT-REC-1", "Title": "Buyer"},
            {"attributes": {"type": "Lead"}, "External_Id__c": "MKT-REC-3", "LastName": "New", "Company": "C",
             "Phone": "+1 555 0101"},
            {"attributes": {"type": "Lead"}, "External_Id__c": "MKT-REC-4", "LastName": "Dupe", "Company": "C",
             "Email": "recorded@example.com"}]}, headers=h))
        save("query_all_merged", c.get(f"{base}/queryAll", params={
            "q": "SELECT Id, IsDeleted, MasterRecordId FROM Lead WHERE IsDeleted = true"}, headers=h))
        app.state.faults.update(rate_limit=1.0)
        save("request_limit_throttled", c.get(f"{base}/limits", headers=h))
        app.state.faults.update(rate_limit=0.0)
        c.post("/admin/limits", json={"used": 15000, "limit": 15000})
        save("request_limit_exceeded", c.get(f"{base}/limits", headers=h))
        c.post("/admin/limits", json={"used": 0})
        c.post("/admin/revoke-tokens")
        save("invalid_session", c.get(f"{base}/limits", headers=h))

    for name, data in rec.items():
        (OUT / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n")
    print(f"recorded {len(rec)} responses -> {OUT}")


if __name__ == "__main__":
    main()

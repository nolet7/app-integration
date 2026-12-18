"""End-to-end sync behaviour against the in-process CRM clone."""
from __future__ import annotations

from app.connectors.marketing import MarketingFileSource
from app.sync.engine import SyncEngine
from tests.conftest import DAY2, crm_leads_with_external_id, set_faults


def test_happy_path_both_directions(engine, crm_app, store):
    run = engine.run("both")
    assert run["status"] == "success"
    out = run["details"]["outbound"]["lead"]
    # 31 rows in the day-1 export: 3 invalid, 2 duplicates, 26 pushed
    assert out == {"rejected": 3, "deduplicated": 2, "attempted": 26, "succeeded": 26}
    assert len(crm_leads_with_external_id(crm_app)) == 26
    counts = store.count_canonical()
    assert counts == {"account": 24, "opportunity": 40, "lead": 56}
    assert run["failed"] == 0


def test_rerun_is_idempotent_and_makes_no_writes(engine, crm_app, clock):
    engine.run("both")
    first_leads = {r["External_Id__c"]: r["SystemModstamp"] for r in crm_leads_with_external_id(crm_app)}
    clock.now = clock.now.replace(hour=10)
    run = engine.run("both")
    out = run["details"]["outbound"]["lead"]
    assert out.get("succeeded", 0) == 0 and out["skipped"] == 26
    assert {r["External_Id__c"]: r["SystemModstamp"] for r in crm_leads_with_external_id(crm_app)} == first_leads
    assert run["succeeded"] == 0  # inbound found nothing new either


def test_invalid_and_duplicate_rows_are_explained(engine, store):
    engine.run("outbound")
    exc = store.list_exceptions()
    refs = {e["record_ref"] for e in exc}
    assert refs == {"contact_id=1027", "contact_id=1028", "contact_id=1029"}
    run = store.list_runs(1)[0]
    # the newer of the two 1003/1030 rows wins; 1031 is older than 1010
    assert sorted(run["details"]["outbound"]["duplicates_merged"]) == ["MKT-1003", "MKT-1031"]


def test_unmapped_fields_and_values_are_logged(engine, store):
    engine.run("both")
    names = {(u["kind"], u["name"]) for u in store.list_unmapped()}
    assert ("source_value", "source=linkedin-ad") in names
    assert ("source_value", "source=podcast") in names
    assert ("source_field", "utm_campaign") in names
    assert ("crm_field", "NextStep") in names


def test_transient_faults_do_not_lose_or_duplicate_records(engine, crm_app, store):
    set_faults(crm_app, rate_limit=0.2, server_error=0.15, commit_then_fail=0.1)
    crm_app.state.faults.reseed(42)
    run = engine.run("both")
    set_faults(crm_app, rate_limit=0, server_error=0, commit_then_fail=0)
    assert run["retries"] > 0
    assert run["failed"] == 0, store.list_exceptions()
    leads = crm_leads_with_external_id(crm_app)
    assert len(leads) == 26
    assert len({r["External_Id__c"] for r in leads}) == 26  # commit-then-fail created no duplicates
    assert engine.reconcile()["reconciled_pct"] == 100.0


def test_exhausted_retries_are_recorded_and_recovered_next_run(engine, crm_app, store, settings):
    settings.max_attempts = 2
    set_faults(crm_app, server_error=1.0)
    run = engine.run("outbound")
    assert run["status"] == "partial" and run["failed"] == 26
    assert {e["stage"] for e in store.list_exceptions()} <= {"outbound_read", "outbound_upsert", "outbound_validation"}
    set_faults(crm_app, server_error=0)
    run = engine.run("outbound")
    assert run["succeeded"] == 26 and run["failed"] == 0
    assert len(crm_leads_with_external_id(crm_app)) == 26


def test_auth_failure_fails_the_run_cleanly(engine, adapter, store):
    adapter.tokens.client_secret = "wrong"
    run = engine.run("inbound")
    assert run["status"] == "failed"
    assert store.list_exceptions()[0]["error_code"] == "AUTH_FAILED"


def test_revoked_session_mid_run_recovers(engine, crm_http, adapter):
    adapter.authenticate()
    crm_http.post("/admin/revoke-tokens")
    run = engine.run("inbound")
    assert run["status"] == "success" and run["details"]["http"]["auth_refreshes"] == 1


def _rep_edits(crm_app):
    s = crm_app.state.store
    for ext, phone in (("MKT-1004", "+1 617 555 0199"), ("MKT-1012", "+1 617 555 0198")):
        s.update("Lead", s.find_by("Lead", "External_Id__c", ext)["Id"], {"Phone": phone})
    # Same value marketing will send tomorrow: the two sides converge, no conflict
    s.update("Lead", s.find_by("Lead", "External_Id__c", "MKT-1018")["Id"], {"Title": "VP Revenue Operations"})
    # Sales-owned field: the integration never writes it, so no conflict possible
    s.update("Lead", s.find_by("Lead", "External_Id__c", "MKT-1015")["Id"], {"Status": "Working - Contacted"})


def test_conflicts_are_detected_and_nothing_is_overwritten(engine, crm_app, store, adapter, clock):
    engine.run("both")
    clock.now = clock.now.replace(hour=11)
    _rep_edits(crm_app)
    day2 = SyncEngine(store, adapter, MarketingFileSource(DAY2))
    run = day2.run("both")
    out = run["details"]["outbound"]["lead"]
    assert run["conflicts"] == 2 and out["records_with_conflicts"] == 2
    conflicts = {c["external_id"]: c for c in store.list_conflicts()}
    assert set(conflicts) == {"MKT-1004", "MKT-1012"}
    s = crm_app.state.store
    assert s.find_by("Lead", "External_Id__c", "MKT-1004")["Phone"] == "+1 617 555 0199"  # rep's value kept
    assert s.find_by("Lead", "External_Id__c", "MKT-1015")["Phone"] == "415 555 1415"     # clean update applied
    assert s.find_by("Lead", "External_Id__c", "MKT-1015")["Status"] == "Working - Contacted"
    assert s.find_by("Lead", "External_Id__c", "MKT-1006")["Title"] == "Chief Operating Officer"
    assert len(crm_leads_with_external_id(crm_app)) == 29  # three new contacts on day 2

    # A second run does not raise the same conflicts again
    again = day2.run("outbound")
    assert again["conflicts"] == 0 and len(store.list_conflicts()) == 2


def test_conflict_resolution_paths(engine, crm_app, store, adapter, clock):
    engine.run("both")
    clock.now = clock.now.replace(hour=11)
    _rep_edits(crm_app)
    day2 = SyncEngine(store, adapter, MarketingFileSource(DAY2))
    day2.run("outbound")
    c = {x["external_id"]: x for x in store.list_conflicts()}
    day2.resolve_conflict(c["MKT-1004"]["id"], "accept_source")
    day2.resolve_conflict(c["MKT-1012"]["id"], "keep_crm")
    s = crm_app.state.store
    assert s.find_by("Lead", "External_Id__c", "MKT-1004")["Phone"] == "415 555 1404"
    assert s.find_by("Lead", "External_Id__c", "MKT-1012")["Phone"] == "+1 617 555 0198"
    run = day2.run("outbound")
    assert run["conflicts"] == 0 and run["succeeded"] == 0  # decisions stick on later runs
    assert store.open_conflict_count() == 0


def test_lead_deleted_in_crm_is_not_resurrected(engine, crm_app, store, adapter):
    engine.run("outbound")
    s = crm_app.state.store
    rec = s.find_by("Lead", "External_Id__c", "MKT-1004")
    s.delete("Lead", rec["Id"])
    day2 = SyncEngine(store, adapter, MarketingFileSource(DAY2))
    day2.run("outbound")
    assert s.find_by("Lead", "External_Id__c", "MKT-1004") is None
    assert any(c["field"] == "(record)" and c["external_id"] == "MKT-1004" for c in store.list_conflicts())


def test_reconciliation_reports_drift(engine, crm_app, store, clock):
    engine.run("inbound")
    clock.now = clock.now.replace(hour=12)
    s = crm_app.state.store
    acct = s.all("Account")[0]
    s.update("Account", acct["Id"], {"Phone": "+1 000"})
    s.insert("Account", {"Name": "Brand New Co"})
    r = engine.reconcile()
    assert r["entities"]["account"]["stale"] == 1
    assert r["entities"]["account"]["missing"] == 1
    engine.run("inbound")
    assert engine.reconcile()["reconciled_pct"] == 100.0

"""Production gaps closed in the engine: crash status, one run at a time, existing-lead adoption, consent,
deletes and merges, API limits, batched writes, and schema migrations."""
from __future__ import annotations

import sqlite3

import pytest

from app.connectors.marketing import MarketingFileSource
from app.storage.db import LATEST_VERSION, SCHEMA, SyncStore
from app.sync.engine import LOCK_NAME, RunInProgress, SyncEngine
from tests.conftest import DAY1, DAY2, crm_leads_with_external_id, set_faults


def lead(crm_app, ext):
    return crm_app.state.store.find_by("Lead", "External_Id__c", ext)


# ------------------------------------------------------------ run status
def test_crash_is_recorded_as_failed_and_lock_released(engine, store):
    def boom(*a, **k):
        raise RuntimeError("database went away")
    original = store.get_canonical
    store.get_canonical = boom
    with pytest.raises(RuntimeError):
        engine.run("inbound")
    run = store.list_runs(1)[0]
    assert run["status"] == "failed"
    assert store.list_exceptions()[0]["stage"] == "crash"
    assert store.lock_holder(LOCK_NAME) is None
    store.get_canonical = original
    assert engine.run("inbound")["status"] == "success"


def test_only_one_run_at_a_time_across_instances(store, adapter):
    a = SyncEngine(store, adapter, MarketingFileSource(DAY1))
    b = SyncEngine(SyncStore(store.target), adapter, MarketingFileSource(DAY1))  # a second "instance"
    run_id = a.prepare("both", "scheduler")
    with pytest.raises(RunInProgress):
        b.prepare("both", "operator")
    a.execute(run_id)
    assert b.run("inbound")["status"] == "success"


def test_expired_lease_can_be_taken_over(store):
    assert store.acquire_lock("x", "crashed-worker", ttl_seconds=-1)  # already expired
    assert store.acquire_lock("x", "new-worker", ttl_seconds=60)
    assert not store.acquire_lock("x", "third", ttl_seconds=60)


# -------------------------------------------------- existing CRM data
def test_existing_leads_are_adopted_not_duplicated(engine, crm_app):
    s = crm_app.state.store
    # Leads typed in by hand before the integration existed (same people as marketing 1001 and 1002)
    manual = s.insert("Lead", {"FirstName": "Ada", "LastName": "Petrov", "Company": "Bluepeak Energy",
                               "Email": "ADA.PETROV.1001@example.com", "Status": "Working - Contacted"})
    s.insert("Lead", {"LastName": "Rossi", "Company": "Harborline Logistics",
                               "Email": "dev.rossi.1002@example.com", "Title": "Head of Ops"})
    run = engine.run("outbound")
    out = run["details"]["outbound"]["lead"]
    assert out["adopted_existing"] == 2
    assert lead(crm_app, "MKT-1001")["Id"] == manual["Id"]
    assert lead(crm_app, "MKT-1001")["Status"] == "Working - Contacted"  # sales-owned field untouched
    assert len([r for r in s.all("Lead") if (r["Email"] or "").lower() == "ada.petrov.1001@example.com"]) == 1
    # A value a person had already entered is not overwritten: it becomes a conflict
    assert lead(crm_app, "MKT-1002")["Title"] == "Head of Ops"
    assert any(c["external_id"] == "MKT-1002" and c["field"] == "Title" for c in engine.store.list_conflicts())


def test_person_owned_by_another_identity_is_flagged(engine, crm_app, store):
    crm_app.state.store.insert("Lead", {"LastName": "Petrov", "Company": "Bluepeak", "External_Id__c": "WEB-77",
                                        "Email": "ada.petrov.1001@example.com"})
    engine.run("outbound")
    assert lead(crm_app, "MKT-1001") is None
    c = next(c for c in store.list_conflicts() if c["external_id"] == "MKT-1001")
    assert c["field"] == "(identity)" and c["crm_value"] == "WEB-77"


# -------------------------------------------------------------- consent
def test_consent_is_honoured(engine, crm_app, store, adapter, clock):
    engine.run("outbound")
    assert lead(crm_app, "MKT-1009")["HasOptedOutOfEmail"] is False
    clock.now = clock.now.replace(day=15)
    run = SyncEngine(store, adapter, MarketingFileSource(DAY2)).run("outbound")
    assert lead(crm_app, "MKT-1009")["HasOptedOutOfEmail"] is True     # unsubscribe reaches sales
    assert lead(crm_app, "MKT-1035") is None                           # never created without consent
    assert any(e["error_code"] == "NO_CONSENT" for e in store.list_exceptions(run_id=run["id"]))


def test_strict_consent_mode_rejects_unknown_consent(store, adapter, crm_app):
    SyncEngine(store, adapter, MarketingFileSource(DAY1), require_consent=True).run("outbound")
    # only contact 1008 carries an explicit consent flag in the day-1 export
    assert [r["External_Id__c"] for r in crm_leads_with_external_id(crm_app)] == ["MKT-1008"]


# ------------------------------------------------------- deletes, merges
def test_deletes_and_merges_reach_the_canonical_store(engine, crm_app, store, clock):
    engine.run("both")
    s = crm_app.state.store
    clock.now = clock.now.replace(hour=12)
    acct = s.all("Account")[0]
    s.delete("Account", acct["Id"])
    master = next(r for r in s.all("Lead") if not r["External_Id__c"])   # a rep's lead with no external id
    loser = lead(crm_app, "MKT-1005")             # a marketing lead, merged into the rep's lead
    s.merge("Lead", master["Id"], loser["Id"])
    run = engine.run("both")
    inbound = run["details"]["inbound"]
    assert inbound["account"]["deleted"] == 1 and inbound["lead"]["merged"] == 1
    assert store.get_canonical("account", acct["Id"])["is_deleted"] == 1
    tomb = store.get_canonical("lead", loser["Id"])
    assert tomb["is_deleted"] == 1 and tomb["merged_into"] == master["Id"]
    # Our identity moved to the surviving record, so marketing updates keep flowing without resurrection
    assert lead(crm_app, "MKT-1005")["Id"] == master["Id"]
    assert store.get_ledger("lead", "MKT-1005")["crm_id"] == master["Id"]
    engine.run("inbound")  # picks up the survivor, whose external id was just stamped
    assert engine.reconcile()["reconciled_pct"] == 100.0


# ------------------------------------------------------------ API limits
def test_daily_api_limit_stops_the_run_cleanly(engine, crm_app, crm_http, store):
    crm_http.post("/admin/limits", json={"used": 0, "limit": 6})
    run = engine.run("both")
    assert run["status"] == "failed" and run["details"]["stopped_by"] in ("API_LIMIT_EXHAUSTED", "API_BUDGET_REACHED")
    assert run["retries"] == 0
    crm_http.post("/admin/limits", json={"used": 0, "limit": 100000})
    again = engine.run("both")
    assert again["status"] == "success" and len(crm_leads_with_external_id(crm_app)) == 26


def test_writes_are_batched(engine):
    run = engine.run("outbound")
    assert run["details"]["outbound"]["write_calls"] == 1     # 26 leads, one composite call
    assert run["requests"] <= 6


def test_upsert_errors_are_per_record(engine, crm_app, store):
    set_faults(crm_app, commit_then_fail=0.0)
    crm_app.state.store.org_rules = True
    run = engine.run("outbound")
    assert run["failed"] == 0 and run["succeeded"] == 26


# -------------------------------------------------------------- migrations
def test_database_from_previous_release_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)          # what the main branch created, with no migration table
    conn.execute("INSERT INTO checkpoints VALUES ('account', '2026-01-01T00:00:00.000+0000', 'x')")
    conn.commit()
    conn.close()
    store = SyncStore(str(path))
    assert store.schema_version() == LATEST_VERSION
    assert store.get_checkpoint("account") == "2026-01-01T00:00:00.000+0000"   # data kept
    cols = {r["name"] for r in store._all("PRAGMA table_info(canonical_records)")} if not store.pg else set()
    assert {"is_deleted", "merged_into"} <= cols
    SyncStore(str(path))  # idempotent


def test_malformed_checkpoint_is_never_interpolated(engine, store):
    store.set_checkpoint("account", "2026-01-01T00:00:00Z' OR Name != '")
    run = engine.run("inbound")
    assert any(e["error_code"] == "BAD_CHECKPOINT" for e in store.list_exceptions(run_id=run["id"]))

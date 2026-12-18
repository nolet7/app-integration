"""The sync service's HTTP API and operator dashboard."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import ui_post

KEY = {"X-API-Key": "test-api-key"}


@pytest.fixture
def api(settings, crm_http):
    return TestClient(create_app(settings, http_client=crm_http, sleep=lambda s: None))


def test_health_checks_dependencies(api, crm_app):
    assert api.get("/health").json() == {"status": "ok"}
    before = crm_app.state.api_calls
    for _ in range(5):
        api.get("/health")
    assert crm_app.state.api_calls == before          # liveness never calls the CRM
    body = api.get("/ready").json()
    assert body == {"status": "ok", "checks": {"database": True, "crm": True, "auth_configured": True}}
    api.get("/ready")
    assert crm_app.state.api_calls == before + 1      # readiness is cached
    detail = api.get("/api/health", headers=KEY).json()
    assert detail["checks"]["database"]["schema_version"] >= 2


def test_health_reports_degraded_crm(settings, crm_http, crm_app):
    crm_app.state.faults.update(server_error=1.0)
    c = TestClient(create_app(settings, http_client=crm_http, sleep=lambda s: None))
    r = c.get("/ready")
    assert r.status_code == 503 and r.json()["checks"]["crm"] is False
    assert "detail" not in str(r.json())               # no internals on an unauthenticated endpoint


def test_api_requires_key(api):
    assert api.post("/api/sync/run", json={}).status_code == 401
    assert api.post("/api/sync/run", json={}, headers={"X-API-Key": "nope"}).status_code == 401
    assert api.get("/api/records/lead").status_code == 401


def test_api_disabled_without_configured_key(settings, crm_http):
    settings.api_key = ""
    c = TestClient(create_app(settings, http_client=crm_http))
    assert c.post("/api/sync/run", json={}, headers={"X-API-Key": ""}).status_code == 503


def test_run_sync_and_read_metrics(api):
    r = api.post("/api/sync/run", json={"direction": "both", "wait": True}, headers={**KEY, "X-Correlation-ID": "demo-123"})
    assert r.status_code == 200
    assert r.json()["run"]["correlation_id"] == "demo-123"
    assert r.headers["X-Correlation-ID"] == "demo-123"
    api.post("/api/sync/reconcile", headers=KEY)
    m = api.get("/api/metrics", headers=KEY).json()
    for k in ("sync_success_rate", "retry_rate", "conflict_rate"):
        assert k in m["window"]
    assert m["records_reconciled"]["pct"] == 100.0
    run_id = r.json()["run"]["id"]
    detail = api.get(f"/api/sync/runs/{run_id}", headers=KEY).json()
    assert len(detail["exceptions"]) == 3


def test_correlation_id_reaches_the_crm(api, crm_app):
    api.post("/api/sync/run", json={"direction": "inbound", "wait": True}, headers={**KEY, "X-Correlation-ID": "trace-me"})
    assert any(r["correlation_id"] == "trace-me" for r in crm_app.state.store.recent_requests(100))


def test_invalid_input_is_rejected(api):
    assert api.post("/api/sync/run", json={"direction": "sideways"}, headers=KEY).status_code == 400
    assert api.post("/api/sync/run", json={"source_file": "../../etc/passwd"}, headers=KEY).status_code == 400
    assert api.get("/api/records/contact", headers=KEY).status_code == 422
    assert api.post("/api/conflicts/999/resolve", json={"resolution": "keep_crm"}, headers=KEY).status_code == 404


def test_dashboard_requires_operator_login(api):
    assert api.get("/").status_code == 401
    assert api.get("/", auth=("ops", "wrong")).status_code == 401
    api.post("/api/sync/run", json={}, headers=KEY)
    page = api.get("/", auth=("ops", "test-api-key"))
    assert page.status_code == 200 and "Sync success rate" in page.text
    assert api.get("/ui/runs/1", auth=("ops", "test-api-key")).status_code == 200


def test_dashboard_actions(api):
    auth = ("ops", "test-api-key")
    r = ui_post(api, "/ui/sync", {"direction": "both", "source_file": "marketing_leads_day1.json"},
                auth=auth, follow_redirects=False)
    assert r.status_code == 303 and "started" in r.headers["location"]
    assert "%23" in r.headers["location"]  # "Run #n" survives the redirect (regression)
    r = ui_post(api, "/ui/reconcile", auth=auth, follow_redirects=False)
    assert "Reconciled" in r.headers["location"]


def test_background_run_and_concurrency(api, store):
    import time
    r = api.post("/api/sync/run", json={"direction": "both"}, headers=KEY)
    assert r.status_code == 202
    run_id = r.json()["run"]["id"]
    for _ in range(100):
        status = api.get(f"/api/sync/runs/{run_id}", headers=KEY).json()["run"]["status"]
        if status != "running":
            break
        time.sleep(0.05)
    assert status == "success"
    # A run holding the lease blocks a second one, from any instance
    from app.sync.engine import LOCK_NAME
    assert store.acquire_lock(LOCK_NAME, "other-instance", 60)
    assert api.post("/api/sync/run", json={"direction": "both", "wait": True}, headers=KEY).status_code == 409
    store.release_lock(LOCK_NAME, "other-instance")

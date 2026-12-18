"""Shared fixtures. Everything runs in-process: the CRM clone is served through
FastAPI's TestClient (an httpx.Client), so no network, ports or credentials."""
from __future__ import annotations

import os
import random
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.security import hash_password
from app.connectors.marketing import MarketingFileSource
from app.connectors.salesforce import SalesforceAdapter
from app.storage.db import SyncStore
from app.sync.engine import SyncEngine
from salesforce_clone.main import create_app as create_crm_app

ROOT = Path(__file__).resolve().parent.parent
CLIENT_ID, CLIENT_SECRET = "test-client", "test-secret"
DAY1 = ROOT / "sample_data" / "marketing_leads_day1.json"
DAY2 = ROOT / "sample_data" / "marketing_leads_day2.json"


class Clock:
    """A controllable clock for the CRM clone (one-second resolution, like Salesforce)."""

    def __init__(self):
        self.now = datetime(2026, 12, 14, 9, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def crm_app(tmp_path, clock):
    return create_crm_app(str(tmp_path / "crm.db"), client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
                          faults="", fault_seed=1, clock=clock, seed_data=True, strict_limits=False)


@pytest.fixture
def crm_http(crm_app):
    return TestClient(crm_app)


@pytest.fixture
def crm_token(crm_http):
    resp = crm_http.post("/services/oauth2/token", data={
        "grant_type": "client_credentials", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


OPS_HASH = hash_password("test-api-key")      # operator "ops" (password reused from the old shared login)
VIEWER_HASH = hash_password("viewer-pass")

# Set TEST_DATABASE_URL=postgresql://... to run the whole suite against PostgreSQL.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


def _fresh_postgres(url: str) -> str:
    import psycopg
    with psycopg.connect(url, autocommit=True) as conn:
        # Close connections left open by earlier tests' pools so they cannot pile up or hold locks.
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                     "WHERE datname = current_database() AND pid <> pg_backend_pid()")
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    return url


@pytest.fixture
def settings(tmp_path):
    return Settings(crm_base_url="http://testserver", crm_client_id=CLIENT_ID, crm_client_secret=CLIENT_SECRET,
                    db_path=str(tmp_path / "sync.db"),
                    database_url=_fresh_postgres(TEST_DATABASE_URL) if TEST_DATABASE_URL else "",
                    operator_users=f"ops:{OPS_HASH},viewer:{VIEWER_HASH}:viewer", api_key="test-api-key",
                    marketing_source_path=str(DAY1), max_attempts=6, query_batch_size=25)


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def adapter(settings, crm_http, sleeps):
    return SalesforceAdapter(settings, client=crm_http, sleep=sleeps.append, rng=random.Random(0))


@pytest.fixture
def store(settings):
    return SyncStore(settings.db_target)


@pytest.fixture
def engine(store, adapter):
    return SyncEngine(store, adapter, MarketingFileSource(DAY1))


def set_faults(crm_app, **kw):
    crm_app.state.faults.update(**kw)


def crm_leads_with_external_id(crm_app) -> list[dict]:
    return [r for r in crm_app.state.store.all("Lead") if r.get("External_Id__c")]


def ui_post(client, path: str, data: dict | None = None, auth=("ops", "test-api-key"), **kw):
    """Dashboard POSTs need the CSRF token from a page load, as in a browser."""
    client.get("/", auth=auth)
    token = client.cookies.get("crm_sync_csrf")
    return client.post(path, data={**(data or {}), "csrf": token}, auth=auth, **kw)

"""Security and privacy controls: operator identity, IAP, CSRF, viewer role, rate limits, key rotation,
security headers, erasure with suppression, retention and redaction."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app.main import create_app
from app.privacy import apply_retention, erase, is_suppressed
from app.security import IapVerifier, hash_password, verify_password
from app.sync.engine import SyncEngine
from app.connectors.marketing import MarketingFileSource
from tests.conftest import DAY1, ui_post

KEY = {"X-API-Key": "test-api-key"}


@pytest.fixture
def api(settings, crm_http):
    return TestClient(create_app(settings, http_client=crm_http, sleep=lambda s: None))


def test_passwords_are_hashed_and_verified():
    h = hash_password("s3cret")
    assert h.startswith("pbkdf2$") and "s3cret" not in h
    assert verify_password("s3cret", h) and not verify_password("nope", h)


def test_operator_identity_is_individual(api):
    assert api.get("/", auth=("ops", "test-api-key")).status_code == 200
    assert api.get("/", auth=("ops", "wrong")).status_code == 401
    assert api.get("/", auth=("someone", "test-api-key")).status_code == 401   # no shared password any more
    page = api.get("/", auth=("ops", "test-api-key")).text
    assert "ops · operator" in page


def test_csrf_is_required_for_dashboard_actions(api):
    auth = ("ops", "test-api-key")
    api.get("/", auth=auth)
    assert api.post("/ui/reconcile", auth=auth, follow_redirects=False).status_code == 403
    assert api.post("/ui/reconcile", data={"csrf": "forged"}, auth=auth).status_code == 403
    token = api.cookies.get("crm_sync_csrf")
    cross = api.post("/ui/reconcile", data={"csrf": token}, auth=auth, headers={"Origin": "https://evil.example"})
    assert cross.status_code == 403
    assert ui_post(api, "/ui/reconcile", auth=auth, follow_redirects=False).status_code == 303
    assert 'name="csrf"' in api.get("/", auth=auth).text


def test_viewer_can_read_but_not_change(api):
    auth = ("viewer", "viewer-pass")
    assert api.get("/", auth=auth).status_code == 200
    assert ui_post(api, "/ui/reconcile", auth=auth).status_code == 403
    assert ui_post(api, "/ui/assistant", {"question": "pipeline", "role": "admin"}, auth=auth).status_code == 200


def test_security_headers(api):
    r = api.get("/", auth=("ops", "test-api-key"))
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    cookie = r.headers.get("set-cookie", "")
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie.replace("Strict", "strict")
    https = api.get("/health", headers={"X-Forwarded-Proto": "https"})
    assert "max-age" in https.headers["Strict-Transport-Security"]


def test_api_key_rotation(settings, crm_http):
    settings.api_keys = "new-key,"
    c = TestClient(create_app(settings, http_client=crm_http))
    for key in ("test-api-key", "new-key"):
        assert c.get("/api/metrics", headers={"X-API-Key": key}).status_code == 200
    assert c.get("/api/metrics", headers={"X-API-Key": "retired"}).status_code == 401


def test_rate_limits(settings, crm_http):
    settings.api_rate_per_minute = 3
    c = TestClient(create_app(settings, http_client=crm_http))
    codes = [c.get("/api/metrics", headers=KEY).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    assert c.get("/health").status_code == 200   # health is not rate limited


# ------------------------------------------------------------------- IAP
def _iap_setup():
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": "k1", "alg": "ES256"})
    keys = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"keys": [jwk]})))

    def token(email: str, aud: str = "/projects/1/locations/us-central1/services/crm-sync", **extra):
        now = int(time.time())
        claims = {"email": email, "aud": aud, "iss": "https://cloud.google.com/iap", "iat": now, "exp": now + 600,
                  **extra}
        return jwt.encode(claims, key, algorithm="ES256", headers={"kid": "k1"})
    return keys, token


def test_iap_identity(settings, crm_http):
    keys, token = _iap_setup()
    settings.operator_auth = "iap"
    settings.iap_audience = "/projects/1/locations/us-central1/services/crm-sync"
    settings.operator_emails = "dana@northwind.example"
    settings.viewer_emails = "cfo@northwind.example"
    c = TestClient(create_app(settings, http_client=crm_http))
    from app.security import OperatorAuth
    verifier = IapVerifier(settings.iap_audience, client=keys)
    auth = OperatorAuth(settings, iap=verifier)
    assert auth.authenticate(_req(token("dana@northwind.example"))).role == "operator"
    assert auth.authenticate(_req(token("cfo@northwind.example"))).role == "viewer"
    with pytest.raises(Exception) as exc:
        auth.authenticate(_req(token("intruder@example.com")))
    assert "not allowed" in str(exc.value.detail)
    with pytest.raises(Exception) as exc:
        auth.authenticate(_req(token("dana@northwind.example", aud="/projects/1/other")))
    assert exc.value.status_code == 401
    assert c.get("/").status_code == 401            # no assertion at all


def _req(assertion: str):
    from starlette.requests import Request
    return Request({"type": "http", "headers": [(b"x-goog-iap-jwt-assertion", assertion.encode())]})


# --------------------------------------------------------------- privacy
def test_erasure_removes_data_and_blocks_recreation(engine, store, adapter, crm_app):
    engine.run("both")
    email = "ada.petrov.1001@example.com"
    store.log_rag_query(role="admin", question=f"what about {email} or +1 415 555 0101?", retrieved_ids=[],
                        cited_ids=[], grounded=False, provider="offline", latency_ms=1)
    assert "[email]" in store.list_rag_queries(1)[0]["question"]   # redacted on write
    result = erase(store, email, "dpo@northwind.example", crm=adapter)
    assert result["removed"]["canonical_records"] == 1 and result["removed"]["ledger"] == 1
    assert result["removed"]["crm_leads_deleted"] == 1
    assert crm_app.state.store.find_by("Lead", "External_Id__c", "MKT-1001") is None
    assert is_suppressed(store, "ADA.PETROV.1001@example.com")
    run = SyncEngine(store, adapter, MarketingFileSource(DAY1)).run("outbound")
    assert crm_app.state.store.find_by("Lead", "External_Id__c", "MKT-1001") is None  # not recreated
    assert any(e["error_code"] == "ERASED" for e in store.list_exceptions(run_id=run["id"]))
    log = store._one("SELECT * FROM erasure_log")
    assert email not in json.dumps(log)              # only a hash is kept


def test_erasure_api_requires_admin(api):
    body = {"email": "nobody@example.com"}
    assert api.post("/api/privacy/erase", json=body).status_code == 401
    assert api.post("/api/privacy/erase", json=body, headers=KEY).status_code == 200
    assert api.post("/api/privacy/erase", json={"email": "not-an-email"}, headers=KEY).status_code == 400


def test_retention(store):
    store.log_rag_query(role="admin", question="old", retrieved_ids=[], cited_ids=[], grounded=True,
                        provider="offline", latency_ms=1)
    future = datetime.now(timezone.utc) + timedelta(days=91)
    out = apply_retention(store, now=future)
    assert out["rag_queries"] == 1 and store.list_rag_queries() == []


def test_metrics_endpoint(api, settings, crm_http):
    assert api.get("/metrics").status_code == 401
    api.post("/api/sync/run", json={"direction": "both", "wait": True}, headers=KEY)
    api.post("/api/sync/reconcile", headers=KEY)
    text = api.get("/metrics", headers=KEY).text
    assert "crm_sync_success_rate 1.0" in text
    assert "crm_sync_records_reconciled_ratio 1.0" in text
    assert 'crm_sync_runs{status="success"} 1.0' in text
    assert 'crm_sync_http_requests_total{route="/api/sync/run",method="POST",class="2xx"}' in text
    settings.metrics_token = "scrape-me"
    c = TestClient(create_app(settings, http_client=crm_http))
    assert c.get("/metrics", headers={"Authorization": "Bearer scrape-me"}).status_code == 200

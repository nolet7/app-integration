"""Contract tests: the connector against recorded CRM responses (mocks/recorded/).

No server and no credentials: httpx.MockTransport replays the wire format, and
scripted sequences exercise retries, backoff and re-authentication.
"""
from __future__ import annotations

import json
import random
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.connectors.base import (ApiBudgetReached, ApiLimitExhausted, CircuitOpen, ConnectorError,
                                 RetryBudgetExhausted)
from app.connectors.salesforce import SalesforceAdapter
from app.models.canonical import Entity

REC = Path(__file__).resolve().parent.parent / "mocks" / "recorded"


def recorded(name: str) -> httpx.Response:
    data = json.loads((REC / f"{name}.json").read_text())
    return httpx.Response(data["status"], json=data["body"]) if data["body"] is not None \
        else httpx.Response(data["status"])


def make_adapter(handler, **overrides):
    settings = Settings(crm_base_url="https://crm.test", crm_client_id="id", crm_client_secret="secret",
                        max_attempts=overrides.pop("max_attempts", 4), backoff_base=0.5, backoff_cap=8)
    sleeps: list[float] = []
    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://crm.test")
    adapter = SalesforceAdapter(settings, client=client, sleep=sleeps.append, rng=random.Random(0))
    return adapter, sleeps


class Script:
    """Serve the token endpoint, then the given responses in order for API calls."""

    def __init__(self, *responses: httpx.Response):
        self.responses = list(responses)
        self.api_calls: list[httpx.Request] = []
        self.token_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/services/oauth2/token":
            self.token_calls += 1
            body = json.loads((REC / "token.json").read_text())["body"]
            return httpx.Response(200, json={**body, "instance_url": "https://crm.test",
                                             "access_token": f"tok-{self.token_calls}"})
        self.api_calls.append(request)
        return self.responses.pop(0)


def test_pagination_follows_next_records_url():
    script = Script(recorded("describe_account"), recorded("query_page1"), recorded("query_page2"))
    adapter, _ = make_adapter(script)
    records = list(adapter.fetch_changes(Entity.account, "2026-12-14T09:00:00.000+0000"))
    assert len(records) == 5
    assert script.api_calls[2].url.path == json.loads((REC / "query_page1.json").read_text())["body"]["nextRecordsUrl"]
    soql = script.api_calls[1].url.params["q"]
    assert "WHERE SystemModstamp >= 2026-12-14T09:00:00.000+0000" in soql
    assert soql.endswith("ORDER BY SystemModstamp ASC")


def test_upsert_parses_created_and_updated():
    script = Script(recorded("upsert_created"), recorded("upsert_updated"))
    adapter, _ = make_adapter(script)
    a = adapter.upsert(Entity.lead, "MKT-REC-1", {"LastName": "Recorded", "Company": "Fixture Co"}, "k1")
    b = adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "+1 555 0100"}, "k2")
    assert a.created and not b.created and a.crm_id == b.crm_id
    assert script.api_calls[0].method == "PATCH"
    assert script.api_calls[0].headers["Idempotency-Key"] == "k1"
    assert script.api_calls[0].url.path.endswith("/sobjects/Lead/External_Id__c/MKT-REC-1")


def test_get_by_external_id_returns_none_on_404():
    adapter, _ = make_adapter(Script(recorded("not_found")))
    assert adapter.get_by_external_id(Entity.lead, "MKT-NOPE") is None


def test_retries_server_errors_then_succeeds():
    script = Script(httpx.Response(503, json=[{"errorCode": "SERVER_UNAVAILABLE", "message": "x"}]),
                    httpx.Response(502), recorded("upsert_created"))
    adapter, sleeps = make_adapter(script)
    assert adapter.upsert(Entity.lead, "MKT-REC-1", {"LastName": "R", "Company": "F"}, "k").created
    assert adapter.stats.retries == 2 and len(sleeps) == 2
    assert all(0 <= s <= 8 for s in sleeps)


def test_transient_throttle_is_retried_and_counted():
    script = Script(recorded("request_limit_throttled"), recorded("upsert_updated"))
    adapter, _ = make_adapter(script)
    adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "1"}, "k")
    assert adapter.stats.throttled == 1 and adapter.stats.retries == 1


def test_daily_limit_stops_immediately_without_retry():
    script = Script(recorded("request_limit_exceeded"))
    adapter, sleeps = make_adapter(script)
    with pytest.raises(ApiLimitExhausted):
        adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "1"}, "k")
    assert sleeps == [] and len(script.api_calls) == 1


def test_api_budget_stops_before_the_limit():
    resp = recorded("upsert_updated")
    resp.headers["Sforce-Limit-Info"] = "api-usage=850/1000"
    script = Script(resp, recorded("upsert_updated"))
    adapter, _ = make_adapter(script)
    adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "1"}, "k")
    with pytest.raises(ApiBudgetReached):
        adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "2"}, "k")
    assert len(script.api_calls) == 1  # the second call was never sent


def test_retry_budget_and_circuit_breaker():
    script = Script(*[httpx.Response(503) for _ in range(20)])
    adapter, _ = make_adapter(script, max_attempts=2)
    adapter.settings.retry_budget_per_run = 1
    adapter.begin_run()
    with pytest.raises(ConnectorError):
        adapter.upsert(Entity.lead, "A", {}, "k")           # uses the only retry
    with pytest.raises(RetryBudgetExhausted):
        adapter.upsert(Entity.lead, "B", {}, "k")
    adapter.settings.retry_budget_per_run, adapter.settings.circuit_breaker_threshold = 100, 2
    adapter.begin_run()
    with pytest.raises(ConnectorError):
        adapter.upsert(Entity.lead, "C", {}, "k")
    with pytest.raises(CircuitOpen):
        adapter.upsert(Entity.lead, "D", {}, "k")


def test_composite_upsert_parses_per_record_results():
    script = Script(recorded("composite_upsert"))
    adapter, _ = make_adapter(script)
    res = adapter.upsert_many(Entity.lead, [("MKT-REC-1", {"Title": "Buyer"}), ("MKT-REC-3", {}), ("MKT-REC-4", {})])
    assert [r.ok for r in res] == [True, True, False]
    assert res[1].created and not res[0].created
    assert res[2].error_code == "DUPLICATES_DETECTED" and res[2].duplicate_ids
    body = json.loads(script.api_calls[0].content)
    assert body["allOrNone"] is False and body["records"][0]["External_Id__c"] == "MKT-REC-1"


def test_retry_after_header_is_honoured():
    script = Script(httpx.Response(429, headers={"Retry-After": "3"}), recorded("upsert_updated"))
    adapter, sleeps = make_adapter(script)
    adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "1"}, "k")
    assert sleeps == [3.0]


def test_validation_errors_are_not_retried():
    script = Script(recorded("required_field_missing"))
    adapter, sleeps = make_adapter(script)
    with pytest.raises(ConnectorError) as exc:
        adapter.upsert(Entity.lead, "MKT-REC-2", {"FirstName": "x"}, "k")
    assert exc.value.error_code == "REQUIRED_FIELD_MISSING" and not exc.value.retryable
    assert sleeps == [] and len(script.api_calls) == 1


def test_expired_session_reauthenticates_once():
    script = Script(recorded("invalid_session"), recorded("upsert_updated"))
    adapter, sleeps = make_adapter(script)
    adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "1"}, "k")
    assert script.token_calls == 2 and adapter.stats.auth_refreshes == 1
    assert script.api_calls[1].headers["Authorization"] == "Bearer tok-2"
    assert sleeps == []  # re-auth is immediate, not a backoff retry


def test_persistent_401_is_raised():
    script = Script(recorded("invalid_session"), recorded("invalid_session"))
    adapter, _ = make_adapter(script)
    with pytest.raises(ConnectorError) as exc:
        adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "1"}, "k")
    assert exc.value.status == 401


def test_gives_up_after_max_attempts():
    script = Script(*[httpx.Response(503) for _ in range(4)])
    adapter, sleeps = make_adapter(script, max_attempts=4)
    with pytest.raises(ConnectorError) as exc:
        adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "1"}, "k")
    assert exc.value.retryable and len(script.api_calls) == 4 and len(sleeps) == 3


def test_transport_timeouts_are_retried():
    calls = {"n": 0}

    def handler(request):
        if request.url.path == "/services/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "instance_url": "https://crm.test"})
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return recorded("upsert_updated")

    adapter, sleeps = make_adapter(handler)
    adapter.upsert(Entity.lead, "MKT-REC-1", {"Phone": "1"}, "k")
    assert adapter.stats.transport_errors == 1 and len(sleeps) == 1


def test_backoff_is_capped_exponential_with_jitter():
    adapter, _ = make_adapter(Script())
    for attempt in range(1, 10):
        d = adapter.backoff_delay(attempt, None)
        assert 0 <= d <= min(8, 0.5 * 2 ** (attempt - 1))


def test_health_check_never_raises():
    def handler(request):
        raise httpx.ConnectError("down", request=request)
    adapter, _ = make_adapter(handler, max_attempts=1)
    h = adapter.health_check()
    assert h.ok is False

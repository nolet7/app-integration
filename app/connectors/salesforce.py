"""Connector for Salesforce-style REST APIs (Forcefield CRM locally, a real org in production).

Responsibilities kept inside the connector:
  * OAuth client-credentials, with one transparent re-auth on 401 INVALID_SESSION_ID
  * retries with capped exponential backoff and full jitter for 429/5xx,
    403 REQUEST_LIMIT_EXCEEDED and transport errors; Retry-After is honoured
  * SOQL pagination through nextRecordsUrl
  * upsert by external id, which is idempotent by construction, plus an
    Idempotency-Key header for CRMs that de-duplicate on it
"""
from __future__ import annotations

import random
import re
import time
from typing import Callable, Iterator, Optional
from urllib.parse import quote

import httpx

from app.auth.oauth import TokenManager
from app.config import Settings
from app.connectors.base import (ApiBudgetReached, ApiLimitExhausted, BatchResult, CircuitOpen,
                                 ConnectorError, CRMAdapter, HealthStatus, RequestStats, RetryBudgetExhausted,
                                 UpsertResult)
from app.models.canonical import Entity
from app.observability import correlation_id, get_logger, log

SOBJECT = {Entity.account: "Account", Entity.lead: "Lead", Entity.opportunity: "Opportunity"}
EXTERNAL_ID_FIELD = "External_Id__c"
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
# SOQL is built with f-strings (`# nosec B608`): object and field names come from our constants or the
# CRM's describe call, values are escaped with _quote(), and stored checkpoints are validated (SF_DATETIME).
SF_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{3})?(Z|[+-]\d{2}:?\d{2})")
logger = get_logger("connector.salesforce")


class SalesforceAdapter(CRMAdapter):
    name = "salesforce"

    def __init__(self, settings: Settings, client: httpx.Client | None = None,
                 sleep: Callable[[float], None] = time.sleep, rng: random.Random | None = None):
        self.settings = settings
        self.client = client or httpx.Client(base_url=settings.crm_base_url, timeout=settings.http_timeout)
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.stats = RequestStats()
        self.tokens = TokenManager(self.client, f"{settings.crm_base_url}/services/oauth2/token",
                                   settings.crm_client_id, settings.crm_client_secret,
                                   extra_headers=lambda: self.platform_headers())
        self.api = f"/services/data/{settings.crm_api_version}"
        self.gcp_tokens = None
        if settings.crm_id_token_audience:  # CRM is a private Cloud Run service
            from app.auth.gcp import MetadataTokenSource
            self.gcp_tokens = MetadataTokenSource()
        self._fields: dict[str, list[str]] = {}
        self.api_usage: tuple[int, int] | None = None  # from Sforce-Limit-Info
        self.begin_run()

    def begin_run(self) -> None:
        self.retries_left = self.settings.retry_budget_per_run
        self.consecutive_failures = 0
        self.api_usage = None  # refreshed from the first response; the daily allocation may have reset

    # ------------------------------------------------------------- transport
    def _base(self) -> str:
        return (self.tokens.instance_url or self.settings.crm_base_url).rstrip("/")

    def backoff_delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(self.settings.backoff_cap, max(0.0, float(retry_after)))
            except ValueError:
                pass
        ceiling = min(self.settings.backoff_cap, self.settings.backoff_base * (2 ** (attempt - 1)))
        return self.rng.uniform(0, ceiling)

    @staticmethod
    def _error(resp: httpx.Response) -> tuple[str, str]:
        try:
            body = resp.json()
            if isinstance(body, list) and body:
                return body[0].get("errorCode", ""), body[0].get("message", "")
            if isinstance(body, dict):
                return body.get("error", ""), body.get("error_description", "")
        except ValueError:
            pass
        return "", resp.text[:200]

    def _track_usage(self, resp: httpx.Response) -> None:
        info = resp.headers.get("Sforce-Limit-Info", "")
        if info.startswith("api-usage="):
            used, _, limit = info[len("api-usage="):].partition("/")
            if used.isdigit() and limit.isdigit():
                self.api_usage = (int(used), int(limit))

    def _check_budget(self) -> None:
        if self.api_usage and self.api_usage[1]:
            used, limit = self.api_usage
            if used / limit >= self.settings.api_budget_fraction:
                raise ApiBudgetReached(
                    f"API budget reached: {used}/{limit} daily calls used (stop at {self.settings.api_budget_fraction:.0%})",
                    error_code="API_BUDGET_REACHED")

    def request(self, method: str, path: str, *, allow_404: bool = False, **kwargs) -> httpx.Response:
        try:
            resp = self._request(method, path, allow_404=allow_404, **kwargs)
        except ConnectorError as exc:
            if not isinstance(exc, (ApiLimitExhausted, ApiBudgetReached, RetryBudgetExhausted, CircuitOpen)) \
                    and (exc.retryable or exc.status is None):
                self.consecutive_failures += 1
                if self.consecutive_failures >= self.settings.circuit_breaker_threshold:
                    raise CircuitOpen(f"circuit open after {self.consecutive_failures} consecutive failures: {exc}",
                                      status=exc.status, error_code="CIRCUIT_OPEN") from exc
            raise
        self.consecutive_failures = 0
        return resp

    def _request(self, method: str, path: str, *, allow_404: bool = False, **kwargs) -> httpx.Response:
        self._check_budget()
        url = path if path.startswith("http") else self._base() + path
        extra_headers = kwargs.pop("headers", {}) or {}
        attempt = 0
        reauthed = False
        while True:
            attempt += 1
            headers = {"Authorization": f"Bearer {self.tokens.get_token()}",
                       "X-Correlation-ID": correlation_id.get(), **self.platform_headers(), **extra_headers}
            self.stats.requests += 1
            try:
                resp = self.client.request(method, url, headers=headers, **kwargs)
            except httpx.TransportError as exc:
                self.stats.transport_errors += 1
                if attempt >= self.settings.max_attempts:
                    raise ConnectorError(f"{method} {path}: {type(exc).__name__} after {attempt} attempts",
                                         retryable=True) from exc
                self._wait(attempt, None, method, path, "transport_error")
                continue

            status = resp.status_code
            self._track_usage(resp)
            self.stats.by_status[status] = self.stats.by_status.get(status, 0) + 1
            if status < 400 or (status == 404 and allow_404):
                return resp

            code, message = self._error(resp)
            if status == 401 and not reauthed:
                reauthed = True
                attempt -= 1  # re-authentication is not a retry of the business call
                self.stats.auth_refreshes += 1
                self.tokens.invalidate()
                log(logger, 20, "session expired, re-authenticating", path=path)
                continue

            if status == 403 and code == "REQUEST_LIMIT_EXCEEDED" and "TotalRequests" in message:
                # The daily allocation is gone: retrying only burns more of tomorrow's. Stop the run.
                raise ApiLimitExhausted(f"{method} {path}: daily API limit exhausted", status=status,
                                        error_code="API_LIMIT_EXHAUSTED")
            throttled = status == 429 or (status == 403 and code == "REQUEST_LIMIT_EXCEEDED")
            retryable = throttled or status in RETRYABLE_STATUS
            if throttled:
                self.stats.throttled += 1
            elif status >= 500:
                self.stats.server_errors += 1
            if retryable and attempt < self.settings.max_attempts:
                self._wait(attempt, resp.headers.get("Retry-After"), method, path, code or str(status))
                continue
            raise ConnectorError(f"{method} {path}: {status} {code} {message}".strip(),
                                 status=status, error_code=code, retryable=retryable)

    def platform_headers(self) -> dict:
        """Cloud Run IAM: a Google ID token in X-Serverless-Authorization, leaving Authorization to the CRM."""
        if self.gcp_tokens is None:
            return {}
        return {"X-Serverless-Authorization": f"Bearer {self.gcp_tokens.id_token(self.settings.crm_id_token_audience)}"}

    def _wait(self, attempt: int, retry_after: str | None, method: str, path: str, reason: str) -> None:
        if self.retries_left <= 0:
            raise RetryBudgetExhausted(f"retry budget for this run is used up (last: {reason})",
                                       error_code="RETRY_BUDGET_EXHAUSTED")
        self.retries_left -= 1
        delay = self.backoff_delay(attempt, retry_after)
        self.stats.retries += 1
        log(logger, 30, "retrying request", method=method, path=path.split("?")[0], attempt=attempt,
            reason=reason, delay_s=round(delay, 3))
        self.sleep(delay)

    # --------------------------------------------------------------- adapter
    def authenticate(self) -> None:
        self.tokens.get_token(force=True)

    def health_check(self) -> HealthStatus:
        start = time.perf_counter()
        try:
            resp = self.request("GET", f"{self.api}/limits")
            remaining = resp.json().get("DailyApiRequests", {}).get("Remaining")
            return HealthStatus(True, f"ok, daily API requests remaining: {remaining}",
                                (time.perf_counter() - start) * 1000)
        except Exception as exc:  # health must never raise
            return HealthStatus(False, f"{type(exc).__name__}: {exc}", (time.perf_counter() - start) * 1000)

    def describe_fields(self, entity: Entity) -> list[str]:
        obj = SOBJECT[entity]
        if obj not in self._fields:
            body = self.request("GET", f"{self.api}/sobjects/{obj}/describe").json()
            self._fields[obj] = [f["name"] for f in body["fields"]]
        return self._fields[obj]

    def _query(self, soql: str) -> Iterator[dict]:
        headers = {"Sforce-Query-Options": f"batchSize={self.settings.query_batch_size}"}
        body = self.request("GET", f"{self.api}/query", params={"q": soql}, headers=headers).json()
        while True:
            yield from body.get("records", [])
            next_url = body.get("nextRecordsUrl")
            if body.get("done", True) or not next_url:
                return
            body = self.request("GET", next_url, headers=headers).json()

    def _query_all(self, soql: str) -> Iterator[dict]:
        """queryAll: includes deleted and merged records, so deletions reach the canonical store."""
        headers = {"Sforce-Query-Options": f"batchSize={self.settings.query_batch_size}"}
        body = self.request("GET", f"{self.api}/queryAll", params={"q": soql}, headers=headers).json()
        while True:
            yield from body.get("records", [])
            next_url = body.get("nextRecordsUrl")
            if body.get("done", True) or not next_url:
                return
            body = self.request("GET", next_url, headers=headers).json()

    @staticmethod
    def _quote(v: str) -> str:
        return "'" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'"

    def get_many_by_external_id(self, entity: Entity, external_ids: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        fields = ", ".join(self.describe_fields(entity))
        for i in range(0, len(external_ids), 100):
            chunk = external_ids[i:i + 100]
            soql = (f"SELECT {fields} FROM {SOBJECT[entity]} WHERE {EXTERNAL_ID_FIELD} IN "  # nosec B608
                    f"({', '.join(self._quote(x) for x in chunk)})")
            for r in self._query(soql):
                out[r[EXTERNAL_ID_FIELD]] = r
        return out

    def find_by_email(self, entity: Entity, emails: list[str]) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for i in range(0, len(emails), 100):
            chunk = emails[i:i + 100]
            soql = (f"SELECT Id, Email, {EXTERNAL_ID_FIELD}, SystemModstamp FROM {SOBJECT[entity]} "  # nosec B608
                    f"WHERE Email IN ({', '.join(self._quote(e) for e in chunk)})")
            for r in self._query(soql):
                out.setdefault((r.get("Email") or "").lower(), []).append(r)
        return out

    def upsert_many(self, entity: Entity, rows: list[tuple[str, dict]], allow_duplicates: bool = False
                    ) -> list[BatchResult]:
        """sObject Collections upsert, 200 records per call. Per-record results; a failed call fails its chunk."""
        results: list[BatchResult] = []
        headers = {"Sforce-Duplicate-Rule-Header": "allowSave=true"} if allow_duplicates else {}
        for i in range(0, len(rows), 200):
            chunk = rows[i:i + 200]
            body = {"allOrNone": False, "records": [
                {"attributes": {"type": SOBJECT[entity]}, EXTERNAL_ID_FIELD: ext, **payload} for ext, payload in chunk]}
            try:
                resp = self.request("PATCH", f"{self.api}/composite/sobjects/{SOBJECT[entity]}/{EXTERNAL_ID_FIELD}",
                                    json=body, headers=headers)
            except ConnectorError as exc:
                if isinstance(exc, (ApiLimitExhausted, ApiBudgetReached, RetryBudgetExhausted, CircuitOpen)):
                    raise
                results += [BatchResult(ext, False, error_code=exc.error_code or "REQUEST_FAILED", message=str(exc))
                            for ext, _ in chunk]
                continue
            for (ext, _), r in zip(chunk, resp.json()):
                if r.get("success"):
                    results.append(BatchResult(ext, True, r.get("id", ""), bool(r.get("created"))))
                else:
                    err = (r.get("errors") or [{}])[0]
                    dup_ids = [m["record"]["Id"] for mr in err.get("duplicateResult", {}).get("matchResults", [])
                               for m in mr.get("matchRecords", [])]
                    results.append(BatchResult(ext, False, error_code=err.get("statusCode", "ERROR"),
                                               message=err.get("message", ""), duplicate_ids=dup_ids))
        return results

    def delete(self, entity: Entity, crm_id: str) -> None:
        self.request("DELETE", f"{self.api}/sobjects/{SOBJECT[entity]}/{crm_id}")

    def update_by_id(self, entity: Entity, crm_id: str, payload: dict) -> None:
        self.request("PATCH", f"{self.api}/sobjects/{SOBJECT[entity]}/{crm_id}", json=payload)

    def fetch_changes(self, entity: Entity, since: Optional[str]) -> Iterator[dict]:
        obj = SOBJECT[entity]
        soql = f"SELECT {', '.join(self.describe_fields(entity))} FROM {obj}"  # nosec B608
        if since:
            if not SF_DATETIME.fullmatch(since):  # the checkpoint came from CRM data: never interpolate it unchecked
                raise ConnectorError(f"refusing malformed checkpoint {since[:40]!r}", error_code="BAD_CHECKPOINT")
            # Inclusive (>=): Salesforce timestamps have one-second resolution, so a
            # strict > would skip records saved in the same second as the checkpoint.
            soql += f" WHERE SystemModstamp >= {since}"
        soql += " ORDER BY SystemModstamp ASC"
        yield from self._query_all(soql)

    def list_ids(self, entity: Entity) -> dict[str, str]:
        return {r["Id"]: r["SystemModstamp"]
                for r in self._query(f"SELECT Id, SystemModstamp FROM {SOBJECT[entity]}")}  # nosec B608

    def get_by_external_id(self, entity: Entity, external_id: str) -> Optional[dict]:
        path = f"{self.api}/sobjects/{SOBJECT[entity]}/{EXTERNAL_ID_FIELD}/{quote(external_id, safe='')}"
        resp = self.request("GET", path, allow_404=True)
        return None if resp.status_code == 404 else resp.json()

    def upsert(self, entity: Entity, external_id: str, payload: dict, idempotency_key: str) -> UpsertResult:
        path = f"{self.api}/sobjects/{SOBJECT[entity]}/{EXTERNAL_ID_FIELD}/{quote(external_id, safe='')}"
        resp = self.request("PATCH", path, json=payload, headers={"Idempotency-Key": idempotency_key})
        body = resp.json() if resp.content else {}
        return UpsertResult(crm_id=body.get("id", ""), created=bool(body.get("created")))

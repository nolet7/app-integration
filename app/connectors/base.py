"""Adapter interfaces.

The sync engine only talks to these interfaces. A connector owns transport,
auth, pagination, retries and the vendor's error format; it returns raw
vendor-shaped dicts, and the mapping layer turns those into canonical models.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Iterator, Optional

from app.models.canonical import Entity


@dataclass
class HealthStatus:
    ok: bool
    detail: str
    latency_ms: float = 0.0


@dataclass
class UpsertResult:
    crm_id: str
    created: bool


@dataclass
class RequestStats:
    """Counters every connector maintains, read by the sync engine for metrics."""
    requests: int = 0
    retries: int = 0
    auth_refreshes: int = 0
    throttled: int = 0
    server_errors: int = 0
    transport_errors: int = 0
    by_status: dict[int, int] = field(default_factory=dict)

    def snapshot(self) -> dict:
        return {"requests": self.requests, "retries": self.retries, "auth_refreshes": self.auth_refreshes,
                "throttled": self.throttled, "server_errors": self.server_errors,
                "transport_errors": self.transport_errors}


class ConnectorError(Exception):
    """A failure the connector could not recover from."""

    def __init__(self, message: str, *, status: int | None = None, error_code: str | None = None,
                 retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.retryable = retryable


class FatalConnectorError(ConnectorError):
    """Stop the whole run: continuing would only make things worse."""


class ApiLimitExhausted(FatalConnectorError):
    """The CRM's daily API allocation is used up (Salesforce: TotalRequests Limit exceeded)."""


class ApiBudgetReached(FatalConnectorError):
    """Our own guard rail: stop before consuming the share of the daily allocation reserved for others."""


class RetryBudgetExhausted(FatalConnectorError):
    """Too many retries in one run: the CRM is unhealthy; stop instead of hammering it."""


class CircuitOpen(FatalConnectorError):
    """Several consecutive calls failed after all retries."""


@dataclass
class BatchResult:
    external_id: str
    ok: bool
    crm_id: str = ""
    created: bool = False
    error_code: str = ""
    message: str = ""
    duplicate_ids: list[str] = field(default_factory=list)


class CRMAdapter(ABC):
    """System of record for sales data (Salesforce-style CRM)."""

    name: str = "crm"
    stats: RequestStats

    @abstractmethod
    def authenticate(self) -> None: ...

    @abstractmethod
    def health_check(self) -> HealthStatus: ...

    @abstractmethod
    def fetch_changes(self, entity: Entity, since: Optional[str]) -> Iterator[dict]:
        """Yield raw records modified at or after `since` (inclusive), oldest first."""

    @abstractmethod
    def get_by_external_id(self, entity: Entity, external_id: str) -> Optional[dict]: ...

    @abstractmethod
    def upsert(self, entity: Entity, external_id: str, payload: dict, idempotency_key: str) -> UpsertResult:
        """Create or update by external id. Must be safe to call more than once."""

    @abstractmethod
    def list_ids(self, entity: Entity) -> dict[str, str]:
        """Return {crm_id: modstamp} for every live record (used by reconciliation)."""

    def begin_run(self) -> None:
        """Reset per-run budgets."""

    @abstractmethod
    def get_many_by_external_id(self, entity: Entity, external_ids: list[str]) -> dict[str, dict]: ...

    @abstractmethod
    def find_by_email(self, entity: Entity, emails: list[str]) -> dict[str, list[dict]]: ...

    @abstractmethod
    def upsert_many(self, entity: Entity, rows: list[tuple[str, dict]], allow_duplicates: bool = False
                    ) -> list[BatchResult]: ...

    @abstractmethod
    def update_by_id(self, entity: Entity, crm_id: str, payload: dict) -> None: ...


class SourceAdapter(ABC):
    """An upstream system that produces records to push into the CRM."""

    name: str = "source"

    @abstractmethod
    def fetch(self) -> list[dict]: ...

    @abstractmethod
    def health_check(self) -> HealthStatus: ...

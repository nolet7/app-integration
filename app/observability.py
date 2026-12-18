"""Correlation ids and structured logging.

Every sync run and every API request gets a correlation id. It is sent to the
CRM as X-Correlation-ID, so one id ties the operator dashboard, the service
logs and the CRM's own API log together. Logs carry record ids and outcomes,
never field values such as names, emails or phone numbers.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
import uuid

correlation_id: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")
trace_id: contextvars.ContextVar = contextvars.ContextVar("trace_id", default=None)


def new_correlation_id() -> str:
    return uuid.uuid4().hex[:16]


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "correlation_id": correlation_id.get(),
            # Cloud Logging reads these: severity for filtering, trace to group a request's logs in Cloud Trace
            "severity": record.levelname,
        }
        project = os.environ.get("GOOGLE_CLOUD_PROJECT")
        if trace_id.get() and project:
            payload["logging.googleapis.com/trace"] = f"projects/{project}/traces/{trace_id.get()}"
        extra = getattr(record, "fields", None)
        if extra:
            payload.update(extra)
        return json.dumps(payload)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger("crmsync")
    if root.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(level)
    root.propagate = False


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"crmsync.{name}")


def log(logger: logging.Logger, level: int, msg: str, **fields) -> None:
    logger.log(level, msg, extra={"fields": fields})

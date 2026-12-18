"""Prometheus-format metrics at /metrics (scraped by Cloud Monitoring's managed Prometheus, or any agent).

Business and pipeline gauges come from the database, so every instance reports the same values;
HTTP counters are per instance.
"""
from __future__ import annotations

import calendar
import threading
import time
from collections import Counter

from app.storage.db import SyncStore
from app.sync.metrics import compute_metrics


class HttpMetrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests: Counter = Counter()
        self.latency_sum: Counter = Counter()

    def observe(self, route: str, method: str, status: int, seconds: float) -> None:
        key = (route, method, str(status)[0] + "xx")
        with self.lock:
            self.requests[key] += 1
            self.latency_sum[key] += seconds


def _line(name: str, value, labels: dict | None = None) -> str:
    if value is None:
        return ""
    lab = ""
    if labels:
        lab = "{" + ",".join(f'{k}="{str(v)}"' for k, v in labels.items()) + "}"
    return f"{name}{lab} {float(value)}\n"


def render(store: SyncStore, http: HttpMetrics) -> str:
    m = compute_metrics(store)
    w, latest, recon = m.get("window") or {}, m.get("latest_run") or {}, m.get("records_reconciled") or {}
    out = []
    out.append("# HELP crm_sync_success_rate Valid records handled correctly / attempted (last 50 runs)\n"
               "# TYPE crm_sync_success_rate gauge\n" + _line("crm_sync_success_rate", w.get("sync_success_rate")))
    out.append("# TYPE crm_sync_retry_rate gauge\n" + _line("crm_sync_retry_rate", w.get("retry_rate")))
    out.append("# TYPE crm_sync_conflict_rate gauge\n" + _line("crm_sync_conflict_rate", w.get("conflict_rate")))
    out.append("# TYPE crm_sync_records_reconciled_ratio gauge\n" +
               _line("crm_sync_records_reconciled_ratio", (recon.get("pct") / 100) if recon else None))
    out.append("# TYPE crm_sync_open_conflicts gauge\n" + _line("crm_sync_open_conflicts", m["open_conflicts"]))
    oldest = store._one("SELECT MIN(created_at) AS t FROM conflicts WHERE status = 'open'")["t"]
    if oldest:
        age = time.time() - calendar.timegm(time.strptime(oldest, "%Y-%m-%dT%H:%M:%SZ"))
        out.append("# TYPE crm_sync_oldest_open_conflict_seconds gauge\n"
                   + _line("crm_sync_oldest_open_conflict_seconds", max(0, age)))
    if latest:
        out.append("# TYPE crm_sync_last_run_failed gauge\n"
                   + _line("crm_sync_last_run_failed", 1 if latest["status"] == "failed" else 0))
        out.append("# TYPE crm_sync_last_run_duration_seconds gauge\n"
                   + _line("crm_sync_last_run_duration_seconds", latest["duration_ms"] / 1000))
    finished = store._one("SELECT MAX(finished_at) AS t FROM sync_runs WHERE status IN ('success', 'partial')")["t"]
    if finished:
        out.append("# TYPE crm_sync_last_success_timestamp_seconds gauge\n"
                   + _line("crm_sync_last_success_timestamp_seconds",
                           calendar.timegm(time.strptime(finished, "%Y-%m-%dT%H:%M:%SZ"))))
    out.append("# TYPE crm_sync_runs gauge\n")
    for status in ("success", "partial", "failed"):
        n = store._one("SELECT COUNT(*) AS n FROM sync_runs WHERE status = ?", (status,))["n"]
        out.append(_line("crm_sync_runs", n, {"status": status}))
    out.append("# TYPE crm_sync_canonical_records gauge\n")
    for entity, n in m["canonical_records"].items():
        out.append(_line("crm_sync_canonical_records", n, {"entity": entity}))
    day = time.strftime("%Y-%m-%d", time.gmtime())
    out.append("# TYPE crm_sync_llm_tokens_today gauge\n")
    for r in store._all("SELECT feature, input_tokens + output_tokens AS n FROM llm_usage WHERE day = ?", (day,)):
        out.append(_line("crm_sync_llm_tokens_today", r["n"], {"feature": r["feature"]}))
    out.append("# TYPE crm_sync_http_requests_total counter\n")
    with http.lock:
        for (route, method, cls), n in sorted(http.requests.items()):
            out.append(_line("crm_sync_http_requests_total", n, {"route": route, "method": method, "class": cls}))
            out.append(_line("crm_sync_http_request_seconds_sum", http.latency_sum[(route, method, cls)],
                             {"route": route, "method": method, "class": cls}))
    return "".join(out)

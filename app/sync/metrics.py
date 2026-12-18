"""Operational metrics computed from the run history.

  sync_success_rate   share of valid records that ended correctly handled
                      (written, already up to date, or routed to conflict review)
                      = 1 - failed / attempted
  retry_rate          retried HTTP calls / all HTTP calls
  conflict_rate       records held for conflict review / outbound records attempted
  records_reconciled  canonical records whose CRM modstamp matches, from the last reconciliation
"""
from __future__ import annotations

from statistics import median

from app.storage.db import SyncStore


def _rate(num: float, den: float) -> float | None:
    return round(num / den, 4) if den else None


def run_metrics(run: dict) -> dict:
    out_lead = (run.get("details") or {}).get("outbound", {}).get("lead", {})
    return {
        "sync_success_rate": _rate(run["attempted"] - run["failed"], run["attempted"]),
        "retry_rate": _rate(run["retries"], run["requests"]),
        "conflict_rate": _rate(out_lead.get("records_with_conflicts", 0), out_lead.get("attempted", 0)),
        "attempted": run["attempted"], "succeeded": run["succeeded"], "skipped": run["skipped"],
        "failed": run["failed"], "rejected": run["rejected"], "deduplicated": run["deduplicated"],
        "conflicts": run["conflicts"], "requests": run["requests"], "retries": run["retries"],
        "duration_ms": round(run["duration_ms"] or 0, 1),
    }


def compute_metrics(store: SyncStore, window: int = 50) -> dict:
    runs = [r for r in store.list_runs(window) if r["status"] != "running"]
    recon = store.last_reconciliation()
    result: dict = {
        "runs_in_window": len(runs),
        "latest_run": None,
        "window": None,
        "records_reconciled": None,
        "open_conflicts": store.open_conflict_count(),
        "canonical_records": store.count_canonical(),
    }
    if recon:
        d = recon["details"]
        result["records_reconciled"] = {"matched": d["matched"], "total": d["total"],
                                        "pct": d["reconciled_pct"], "at": recon["run_at"]}
    if not runs:
        return result
    latest = runs[0]
    result["latest_run"] = {"id": latest["id"], "status": latest["status"], "direction": latest["direction"],
                            "finished_at": latest["finished_at"], "correlation_id": latest["correlation_id"],
                            **run_metrics(latest)}
    tot = {k: sum(r[k] or 0 for r in runs) for k in
           ("attempted", "succeeded", "skipped", "failed", "rejected", "deduplicated", "conflicts",
            "requests", "retries")}
    out_attempted = sum((r.get("details") or {}).get("outbound", {}).get("lead", {}).get("attempted", 0) for r in runs)
    out_conflicted = sum((r.get("details") or {}).get("outbound", {}).get("lead", {})
                         .get("records_with_conflicts", 0) for r in runs)
    durations = sorted(r["duration_ms"] or 0 for r in runs)
    result["window"] = {
        **tot,
        "sync_success_rate": _rate(tot["attempted"] - tot["failed"], tot["attempted"]),
        "retry_rate": _rate(tot["retries"], tot["requests"]),
        "conflict_rate": _rate(out_conflicted, out_attempted),
        "runs_failed": sum(1 for r in runs if r["status"] == "failed"),
        "runs_partial": sum(1 for r in runs if r["status"] == "partial"),
        "duration_ms_p50": round(median(durations), 1),
        "duration_ms_max": round(durations[-1], 1),
    }
    return result

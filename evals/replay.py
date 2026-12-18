"""Replay harness: measures sync quality and reliability under failure, and gates regressions.

Each scenario replays the same two-day story against a fresh CRM clone with a
different fault profile:

  day 1   marketing export (31 rows: 3 invalid, 2 duplicates) -> CRM, then CRM -> canonical store
  rep     two reps edit phones on synced leads; one sets a title to the value marketing will send
  day 2   marketing export with 5 phone changes, 2 title changes, 3 new contacts
  check   reconcile canonical store against the CRM

Ground truth is known, so the harness scores correctness, not just "no errors":
conflict precision/recall, duplicates created, records lost, reconciliation.

    python -m evals.replay                 # run, write evals/results.{md,json}, exit 1 on a failed gate
    python -m evals.replay --update-baseline
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.connectors.marketing import MarketingFileSource  # noqa: E402
from app.connectors.salesforce import SalesforceAdapter  # noqa: E402
from app.observability import configure_logging  # noqa: E402
from app.storage.db import SyncStore  # noqa: E402
from app.sync.engine import SyncEngine  # noqa: E402
from salesforce_clone.main import create_app  # noqa: E402

HERE = Path(__file__).resolve().parent
DAY1 = ROOT / "sample_data" / "marketing_leads_day1.json"
DAY2 = ROOT / "sample_data" / "marketing_leads_day2.json"

SCENARIOS = {
    "clean":         {},
    "flaky_10pct":   {"rate_limit": 0.05, "server_error": 0.05},
    "flaky_30pct":   {"rate_limit": 0.15, "server_error": 0.10, "commit_then_fail": 0.05},
    "lost_writes":   {"commit_then_fail": 0.30},
}
SEEDS = [1, 2, 3]

EXPECTED = {
    "marketing_leads_in_crm": 29,       # 26 valid unique day-1 contacts + 3 new on day 2
    "conflicts": {"MKT-1004", "MKT-1012"},
    "rejected_day1": 3,
    "deduplicated_day1": 2,
}

GATES = {  # metric: (comparison, threshold)
    "sync_success_rate": (">=", 0.99),
    "records_reconciled_pct": (">=", 100.0),
    "duplicates_created": ("<=", 0),
    "records_lost": ("<=", 0),
    "conflict_precision": (">=", 1.0),
    "conflict_recall": (">=", 1.0),
    "rep_edits_overwritten": ("<=", 0),
}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


def run_scenario(faults: dict, seed: int) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        clock = Clock()
        crm = create_app(f"{tmp}/crm.db", client_id="eval", client_secret="eval", faults="",
                         fault_seed=seed, clock=clock, seed_data=True)
        crm.state.faults.update(**faults)
        http = TestClient(crm)
        settings = Settings(crm_base_url="http://testserver", crm_client_id="eval", crm_client_secret="eval",
                            db_path=f"{tmp}/sync.db", max_attempts=8, query_batch_size=50)
        adapter = SalesforceAdapter(settings, client=http, sleep=lambda s: None, rng=random.Random(seed))
        store = SyncStore(settings.db_path)

        day1 = SyncEngine(store, adapter, MarketingFileSource(DAY1)).run("both", trigger="eval")

        # Rep activity (direct DB writes: reps use the UI, not the API)
        clock.now = clock.now.replace(hour=13)
        s = crm.state.store
        rep_phones = {"MKT-1004": "+1 617 555 0199", "MKT-1012": "+1 617 555 0198"}
        for ext, phone in rep_phones.items():
            s.update("Lead", s.find_by("Lead", "External_Id__c", ext)["Id"], {"Phone": phone})
        s.update("Lead", s.find_by("Lead", "External_Id__c", "MKT-1018")["Id"], {"Title": "VP Revenue Operations"})

        clock.now = clock.now.replace(day=15, hour=10)
        day2 = SyncEngine(store, adapter, MarketingFileSource(DAY2)).run("both", trigger="eval")
        crm.state.faults.update(rate_limit=0, server_error=0, commit_then_fail=0)
        recon = SyncEngine(store, adapter).reconcile()

        leads = [r for r in s.all("Lead") if r.get("External_Id__c")]
        ext_ids = [r["External_Id__c"] for r in leads]
        found = {c["external_id"] for c in store.list_conflicts()}
        tp = len(found & EXPECTED["conflicts"])
        attempted = day1["attempted"] + day2["attempted"]
        failed = day1["failed"] + day2["failed"]
        requests = day1["requests"] + day2["requests"]
        retries = day1["retries"] + day2["retries"]
        overwritten = sum(1 for ext, phone in rep_phones.items()
                          if s.find_by("Lead", "External_Id__c", ext)["Phone"] != phone)
        return {
            "sync_success_rate": round((attempted - failed) / attempted, 4) if attempted else 1.0,
            "records_reconciled_pct": recon["reconciled_pct"],
            "retry_rate": round(retries / requests, 4) if requests else 0.0,
            "conflict_rate": round(len(found) / max(1, day2["details"]["outbound"]["lead"]["attempted"]), 4),
            "conflict_precision": round(tp / len(found), 4) if found else 1.0,
            "conflict_recall": round(tp / len(EXPECTED["conflicts"]), 4),
            "duplicates_created": len(ext_ids) - len(set(ext_ids)),
            "records_lost": max(0, EXPECTED["marketing_leads_in_crm"] - len(set(ext_ids))),
            "rep_edits_overwritten": overwritten,
            "rejected_ok": day1["rejected"] == EXPECTED["rejected_day1"],
            "dedup_ok": day1["deduplicated"] == EXPECTED["deduplicated_day1"],
            "http_requests": requests,
            "retries": retries,
            "failed_records": failed,
        }


def aggregate(results: list[dict]) -> dict:
    out = {}
    for k in results[0]:
        vals = [r[k] for r in results]
        if isinstance(vals[0], bool):
            out[k] = all(vals)
        elif k in ("duplicates_created", "records_lost", "rep_edits_overwritten", "failed_records"):
            out[k] = max(vals)  # worst case
        elif k in ("sync_success_rate", "records_reconciled_pct", "conflict_precision", "conflict_recall"):
            out[k] = min(vals)  # worst case
        else:
            out[k] = round(sum(vals) / len(vals), 1 if k in ("http_requests", "retries") else 4)
    return out


def check(metrics: dict) -> list[str]:
    failures = []
    for k, (op, threshold) in GATES.items():
        v = metrics[k]
        ok = v >= threshold if op == ">=" else v <= threshold
        if not ok:
            failures.append(f"{k} = {v} (gate {op} {threshold})")
    for k in ("rejected_ok", "dedup_ok"):
        if not metrics[k]:
            failures.append(f"{k} is false")
    return failures


def main() -> int:
    configure_logging("ERROR")
    ap = argparse.ArgumentParser()
    ap.add_argument("--update-baseline", action="store_true")
    args = ap.parse_args()

    report = {}
    all_failures = []
    for name, faults in SCENARIOS.items():
        metrics = aggregate([run_scenario(faults, seed) for seed in SEEDS])
        failures = check(metrics)
        report[name] = {"faults": faults, "metrics": metrics, "passed": not failures, "failures": failures}
        all_failures += [f"{name}: {f}" for f in failures]
        print(f"{'PASS' if not failures else 'FAIL'}  {name:12s}  success={metrics['sync_success_rate']:.4f}  "
              f"reconciled={metrics['records_reconciled_pct']}%  retry_rate={metrics['retry_rate']:.3f}  "
              f"dupes={metrics['duplicates_created']}  conflicts P/R={metrics['conflict_precision']}/"
              f"{metrics['conflict_recall']}  http={metrics['http_requests']:.0f}")

    # Efficiency regression: the clean scenario's API call count must not grow >10% over baseline.
    baseline_path = HERE / "baseline.json"
    if args.update_baseline or not baseline_path.exists():
        baseline_path.write_text(json.dumps({"clean_http_requests": report["clean"]["metrics"]["http_requests"]},
                                            indent=2) + "\n")
    baseline = json.loads(baseline_path.read_text())
    clean_calls = report["clean"]["metrics"]["http_requests"]
    if clean_calls > baseline["clean_http_requests"] * 1.10:
        all_failures.append(f"efficiency: clean run used {clean_calls} HTTP calls, baseline "
                            f"{baseline['clean_http_requests']} (+10% allowed)")

    (HERE / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    write_markdown(report, baseline, all_failures)
    print("ALL GATES PASSED" if not all_failures else "GATE FAILURES:\n  " + "\n  ".join(all_failures))
    return 1 if all_failures else 0


def write_markdown(report: dict, baseline: dict, failures: list[str]) -> None:
    cols = ["sync_success_rate", "records_reconciled_pct", "retry_rate", "conflict_rate", "conflict_precision",
            "conflict_recall", "duplicates_created", "records_lost", "rep_edits_overwritten", "http_requests"]
    lines = [
        "# Replay evaluation results",
        "",
        "Simulated portfolio metrics: synthetic data, in-process CRM clone, "
        f"{len(SEEDS)} seeds per scenario (worst case for correctness metrics, mean for the rest).",
        "Regenerate with `python -m evals.replay`.",
        "",
        "| Scenario | Faults | " + " | ".join(c.replace("_", " ") for c in cols) + " | Gates |",
        "|---|---|" + "---|" * len(cols) + "---|",
    ]
    for name, r in report.items():
        faults = ", ".join(f"{k}={v}" for k, v in r["faults"].items()) or "none"
        vals = " | ".join(str(r["metrics"][c]) for c in cols)
        lines.append(f"| {name} | {faults} | {vals} | {'pass' if r['passed'] else 'FAIL'} |")
    lines += ["", "## Gates", ""]
    lines += [f"- `{k}` {op} {t}" for k, (op, t) in GATES.items()]
    lines += [f"- clean-run HTTP calls <= baseline ({baseline['clean_http_requests']}) + 10%",
              "", "## Result", "", "All gates passed." if not failures else "\n".join(f"- {f}" for f in failures), ""]
    (HERE / "results.md").write_text("\n".join(lines))


if __name__ == "__main__":
    sys.exit(main())

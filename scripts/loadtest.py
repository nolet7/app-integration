"""Load test: how the sync behaves at customer-like volumes, against the in-process CRM clone.

Measures the initial load (N new leads), an unchanged re-run, an incremental day (1% changed),
reconciliation, and assistant latency over the resulting data, with the API call count for each.
The clone enforces Salesforce's 200-record minimum query batch.

    python scripts/loadtest.py --leads 20000 --write docs/loadtest-results.md
    python scripts/loadtest.py --leads 2000 --max-seconds 120     # CI regression guard
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.ai.rag import Assistant  # noqa: E402
from app.config import Settings  # noqa: E402
from app.connectors.marketing import MarketingFileSource  # noqa: E402
from app.connectors.salesforce import SalesforceAdapter  # noqa: E402
from app.observability import configure_logging  # noqa: E402
from app.storage.db import SyncStore  # noqa: E402
from app.sync.engine import SyncEngine  # noqa: E402
from salesforce_clone.main import create_app  # noqa: E402


def contacts(n: int, rng: random.Random, stamp: str) -> list[dict]:
    first = ["Ada", "Ben", "Chloe", "Dev", "Elena", "Femi", "Grace", "Hiro", "Ines", "Jonah"]
    last = ["Park", "Okafor", "Patel", "Moreau", "Chen", "Silva", "Brooks", "Reyes", "Novak", "Iyer"]
    comp = ["Northwind Health", "Bluepeak Energy", "Harborline Logistics", "Cedarpoint Retail", "Atlas Works"]
    return [{"contact_id": str(100000 + i), "first_name": rng.choice(first), "last_name": rng.choice(last),
             "email": f"lead{i}@loadtest.example.com", "company_name": rng.choice(comp),
             "phone": f"+1 415 555 {i % 10000:04d}", "job_title": "Buyer", "source": "webinar",
             "updated_at": stamp, "consent_marketing": True} for i in range(n)]


def timed(fn):
    t = time.perf_counter()
    out = fn()
    return out, time.perf_counter() - t


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--leads", type=int, default=20000)
    ap.add_argument("--max-seconds", type=float, default=0, help="fail if the initial load is slower")
    ap.add_argument("--write", help="write a markdown report here")
    args = ap.parse_args()
    configure_logging("ERROR")
    rng = random.Random(7)
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        crm = create_app(f"{tmp}/crm.db", client_id="lt", client_secret="lt", faults="", seed_data=True,
                         strict_limits=True, daily_api_limit=10_000_000)
        settings = Settings(crm_base_url="http://testserver", crm_client_id="lt", crm_client_secret="lt",
                            db_path=f"{tmp}/sync.db", query_batch_size=2000)
        adapter = SalesforceAdapter(settings, client=TestClient(crm), sleep=lambda s: None)
        store = SyncStore(settings.db_path)
        export = Path(tmp) / "export.json"
        data = contacts(args.leads, rng, "2026-12-14T09:00:00Z")
        export.write_text(json.dumps(data))
        engine = SyncEngine(store, adapter, MarketingFileSource(export))

        def record(name, run, seconds):
            rows.append({"step": name, "seconds": round(seconds, 2), "http_calls": run.get("requests", "-"),
                         "written": run.get("succeeded", "-"), "unchanged": run.get("skipped", "-"),
                         "failed": run.get("failed", "-"),
                         "records_per_s": round((run.get("succeeded", 0) or 0) / seconds) if seconds else "-"})

        run, sec = timed(lambda: engine.run("both"))
        record(f"initial load ({args.leads:,} new leads + CRM full read)", run, sec)
        initial_seconds = sec
        run, sec = timed(lambda: engine.run("both"))
        record("unchanged re-run", run, sec)
        changed = max(1, args.leads // 100)
        for r in data[:changed]:
            r["phone"] = "+1 212 555 0000"
            r["updated_at"] = "2026-12-15T09:00:00Z"
        export.write_text(json.dumps(data))
        run, sec = timed(lambda: engine.run("both"))
        record(f"incremental day ({changed:,} changed)", run, sec)
        recon, sec = timed(engine.reconcile)
        rows.append({"step": "reconciliation", "seconds": round(sec, 2), "http_calls": "-",
                     "written": "-", "unchanged": f"{recon['reconciled_pct']}% matched", "failed": "-",
                     "records_per_s": "-"})
        assistant = Assistant(store)
        _, build = timed(lambda: assistant.index_for("sales"))
        lat = []
        for q in ["How many open opportunities are there?", "Who works at Northwind Health?",
                  "What industry is Bluepeak Energy in?", "Which opportunities are in Negotiation/Review?"] * 5:
            _, s = timed(lambda: assistant.ask(q, "sales"))
            lat.append(s * 1000)
        leads_in_crm = sum(1 for r in crm.state.store.all("Lead") if (r.get("External_Id__c") or "").startswith("MKT-"))

    table = ["| Step | Seconds | HTTP calls | Written | Unchanged | Failed | Records/s |", "|---|---|---|---|---|---|---|"]
    table += [f"| {r['step']} | {r['seconds']} | {r['http_calls']} | {r['written']} | {r['unchanged']} | "
              f"{r['failed']} | {r['records_per_s']} |" for r in rows]
    extra = [f"- Assistant index build ({args.leads:,}+ records, sales role): {build:.2f}s, then cached",
             f"- Assistant latency over 20 questions: p50 {statistics.median(lat):.0f} ms, "
             f"max {max(lat):.0f} ms",
             f"- Leads created in the CRM: {leads_in_crm:,} (expected {args.leads:,}; duplicates: "
             f"{max(0, leads_in_crm - args.leads)})"]
    print("\n".join(table + [""] + extra))
    if args.write:
        Path(args.write).write_text("\n".join([
            "# Load test results", "",
            f"`python scripts/loadtest.py --leads {args.leads}` against the in-process Forcefield clone "
            "(Salesforce-style limits: 200-record minimum query batch, 200-record composite writes). "
            "Synthetic data; one CPU-bound process, so absolute times include the clone's own work.", ""]
            + table + [""] + extra + ["",
            "What the numbers mean for a real org: the HTTP call count is what matters for Salesforce's daily "
            "API allocation. An unchanged re-run costs only the incremental reads; writes scale at 200 records "
            "per call. Above ~50k changed records per run, switch the write path to Bulk API 2.0 "
            "(see docs/production-readiness.md).", ""]))
    if leads_in_crm != args.leads:
        print("FAIL: lead count mismatch")
        return 1
    if args.max_seconds and initial_seconds > args.max_seconds:
        print(f"FAIL: initial load took {initial_seconds:.1f}s > {args.max_seconds}s")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

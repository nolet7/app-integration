"""Command-line entry points (repeatable operations; no manual database edits).

    python -m app.cli init-db
    python -m app.cli sync --direction both [--source sample_data/marketing_leads_day2.json]
    python -m app.cli reconcile
    python -m app.cli metrics
    python -m app.cli intake --folder sample_data/documents   # stage 2: extract leads from documents
    python -m app.cli smoke            # post-deploy smoke test against running services
"""
from __future__ import annotations

import argparse
import json
import sys

import httpx

from app.config import Settings
from app.connectors.marketing import MarketingFileSource
from app.connectors.salesforce import SalesforceAdapter
from app.observability import configure_logging
from app.storage.db import SyncStore
from app.sync.engine import SyncEngine
from app.sync.metrics import compute_metrics, run_metrics


def _engine(settings: Settings, source: str | None = None) -> SyncEngine:
    from app.ai.intake import CompositeSource, IntakeSource
    from app.connectors.exports import build_marketing_source
    store = SyncStore(settings.db_target)
    marketing = MarketingFileSource(source) if source else \
        build_marketing_source(settings.marketing_source, settings.marketing_source_path, store)
    src = CompositeSource(marketing, IntakeSource(store)) if settings.intake_enabled else marketing
    return SyncEngine(store, SalesforceAdapter(settings), src, lock_ttl=settings.run_lock_ttl_seconds,
                      require_consent=settings.require_marketing_consent)


def smoke(settings: Settings, service_url: str) -> int:
    """Health, primary workflow, one failure path, and the auth check."""
    failures = []
    with httpx.Client(base_url=service_url, timeout=30) as c:
        h = c.get("/ready")
        print("ready:", h.status_code, h.json().get("status"))
        if h.status_code != 200 or h.json().get("status") != "ok":
            failures.append("service is not ready")
        unauth = c.post("/api/sync/run", json={"direction": "inbound"})
        print("auth check (expect 401):", unauth.status_code)
        if unauth.status_code != 401:
            failures.append("unauthenticated sync was not rejected")
        hdr = {"X-API-Key": (settings.admin_keys or [""])[0]}
        run = c.post("/api/sync/run", json={"direction": "both", "wait": True}, headers=hdr)
        print("primary workflow:", run.status_code, run.json().get("run", {}).get("status") if run.status_code == 200 else run.text)
        if run.status_code != 200 or run.json()["run"]["status"] not in ("success", "partial"):
            failures.append("sync run failed")
        bad = c.post("/api/sync/run", json={"direction": "sideways"}, headers=hdr)
        print("failure path (expect 400):", bad.status_code)
        if bad.status_code != 400:
            failures.append("invalid input was not rejected")
    print("SMOKE", "FAILED: " + "; ".join(failures) if failures else "PASSED")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    configure_logging("WARNING")
    ap = argparse.ArgumentParser(prog="python -m app.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db")
    s = sub.add_parser("sync")
    s.add_argument("--direction", default="both", choices=["inbound", "outbound", "both"])
    s.add_argument("--source", help="marketing export to use instead of MARKETING_SOURCE_PATH")
    sub.add_parser("reconcile")
    sub.add_parser("metrics")
    sub.add_parser("hash-password")
    er = sub.add_parser("erase")
    er.add_argument("--email", required=True)
    er.add_argument("--requested-by", required=True)
    er.add_argument("--delete-in-crm", action="store_true")
    sub.add_parser("retention")
    sub.add_parser("migrate")
    it = sub.add_parser("intake")
    it.add_argument("--folder", default="sample_data/documents")
    sm = sub.add_parser("smoke")
    sm.add_argument("--url", default="http://localhost:8000")
    args = ap.parse_args(argv)
    settings = Settings.from_env()

    if args.cmd == "init-db":
        store = SyncStore(settings.db_target)
        print(f"schema ready ({store.dialect})")  # never print the URL: it can contain a password
    elif args.cmd == "sync":
        from app.sync.engine import RunInProgress
        try:
            run = _engine(settings, args.source).run(args.direction, trigger="cli")
        except RunInProgress as exc:
            print(f"skipped: {exc}")
            return 0  # a scheduled job overlapping a running one is not an error
        print(json.dumps({"run_id": run["id"], "status": run["status"], **run_metrics(run)}, indent=2))
        return 0 if run["status"] in ("success", "partial") else 1
    elif args.cmd == "reconcile":
        print(json.dumps(_engine(settings).reconcile(), indent=2))
    elif args.cmd == "metrics":
        print(json.dumps(compute_metrics(SyncStore(settings.db_target)), indent=2))
    elif args.cmd == "hash-password":
        import getpass
        from app.security import hash_password
        pw = getpass.getpass("Password: ")
        if len(pw) < 12:
            print("use at least 12 characters")
            return 1
        print(hash_password(pw))
    elif args.cmd == "erase":
        from app.privacy import erase
        store = SyncStore(settings.db_target)
        print(json.dumps(erase(store, args.email, args.requested_by,
                               SalesforceAdapter(settings) if args.delete_in_crm else None), indent=2))
    elif args.cmd == "retention":
        from app.privacy import apply_retention
        print(json.dumps(apply_retention(SyncStore(settings.db_target)), indent=2))
    elif args.cmd == "migrate":
        store = SyncStore(settings.db_target)
        print(f"schema at version {store.schema_version()} ({store.dialect})")
    elif args.cmd == "intake":
        from app.ai.intake import IntakeService
        from app.ai.llm import get_provider
        store = SyncStore(settings.db_target)
        rows = IntakeService(store, get_provider(settings, store, "extraction")).process_folder(args.folder)
        for r in rows:
            print(f"{r['name']:28s} {r['status']:13s} {'; '.join(r['issues'])}")
    elif args.cmd == "smoke":
        return smoke(settings, args.url)
    return 0


if __name__ == "__main__":
    sys.exit(main())

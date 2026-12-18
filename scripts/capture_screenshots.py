"""Run the full demo story against live servers and capture README screenshots.

Starts both apps with uvicorn on a throwaway data directory, drives the demo
(faulty day-1 sync, a rep edit, day-2 sync), and saves screenshots/*.png.

    pip install playwright && playwright install chromium
    python scripts/capture_screenshots.py [--chrome /usr/bin/google-chrome]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.security import hash_password  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "screenshots"
KEY = "demo-operator-key"
SECRET = "demo-local-secret"


def wait(url: str) -> None:
    for _ in range(60):
        try:
            if httpx.get(url, timeout=1).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"{url} did not start")


def main() -> None:
    from playwright.sync_api import sync_playwright

    ap = argparse.ArgumentParser()
    ap.add_argument("--chrome", help="path to a Chrome/Chromium binary (optional)")
    args = ap.parse_args()
    OUT.mkdir(exist_ok=True)
    tmp = tempfile.mkdtemp()
    env = {**os.environ,
           "FORCEFIELD_DB_PATH": f"{tmp}/crm.db", "FORCEFIELD_CLIENT_ID": "demo", "FORCEFIELD_CLIENT_SECRET": SECRET,
           "CRM_BASE_URL": "http://127.0.0.1:8001", "CRM_CLIENT_ID": "demo", "CRM_CLIENT_SECRET": SECRET,
           "SYNC_DB_PATH": f"{tmp}/sync.db", "SYNC_API_KEY": KEY,
           "OPERATOR_USERS": f"dana:{hash_password(KEY)}",
           "MARKETING_SOURCE_PATH": "sample_data/marketing_leads_day1.json",
           "RETRY_BACKOFF_BASE_SECONDS": "0.05", "RETRY_BACKOFF_CAP_SECONDS": "0.2"}
    procs = [
        subprocess.Popen([sys.executable, "-m", "uvicorn", "salesforce_clone.main:app", "--port", "8001"],
                         cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
        subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", "8000"],
                         cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
    ]
    try:
        wait("http://127.0.0.1:8001/health")
        wait("http://127.0.0.1:8000/health")
        crm = "http://127.0.0.1:8001"
        sync = "http://127.0.0.1:8000"
        api = httpx.Client(base_url=sync, headers={"X-API-Key": KEY}, timeout=60)

        with sync_playwright() as p:
            launch = {"executable_path": args.chrome} if args.chrome else {}
            browser = p.chromium.launch(**launch)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1,
                                      http_credentials={"username": "dana", "password": KEY})
            page = ctx.new_page()

            page.goto(crm + "/")
            page.screenshot(path=str(OUT / "01-crm-home.png"), full_page=True)

            httpx.post(crm + "/admin/faults", json={"rate_limit": 0.15, "server_error": 0.10,
                                                    "commit_then_fail": 0.05, "seed": 7})
            api.post("/api/sync/run", json={"direction": "both", "wait": True})
            api.post("/api/sync/reconcile")
            page.goto(sync + "/")
            page.screenshot(path=str(OUT / "02-dashboard-after-sync.png"), full_page=True)

            page.goto(crm + "/lightning/setup")
            page.screenshot(path=str(OUT / "04-crm-setup-api-log.png"), full_page=True)

            # A rep corrects two phone numbers in the CRM UI
            for ext, phone in (("MKT-1004", "+1 617 555 0199"), ("MKT-1012", "+1 617 555 0198")):
                page.goto(crm + f"/lightning/search?q={ext}")
                page.click("table.list a")
                page.click("text=Edit")
                page.fill("#Phone", phone)
                page.click("button:has-text('Save')")
            api.post("/api/sync/run", json={"direction": "both", "source_file": "marketing_leads_day2.json", "wait": True})
            api.post("/api/sync/reconcile")
            page.goto(sync + "/")
            page.locator("text=Conflict review").scroll_into_view_if_needed()
            page.screenshot(path=str(OUT / "03-conflict-review.png"), full_page=True)

            page.goto(sync + "/ui/runs/1")
            page.screenshot(path=str(OUT / "05-run-detail.png"), full_page=True)

            # AI features (fde branch)
            for doc in sorted((ROOT / "sample_data" / "documents").glob("*.txt")):
                api.post("/api/intake/documents", json={"doc_kind": doc.stem.split("__")[0], "name": doc.name,
                                                        "text": doc.read_text()})
            page.goto(sync + "/ui/intake")
            page.screenshot(path=str(OUT / "07-document-intake.png"), full_page=True)
            page.goto(sync + "/ui/assistant")
            page.fill("input[name=question]", "Which opportunities are in the Negotiation/Review stage?")
            page.select_option("select[name=role]", "sales")
            page.click("button:has-text('Ask')")
            page.screenshot(path=str(OUT / "08-ask-the-crm.png"), full_page=True)
            page.goto(sync + "/ui/agent")
            page.click("button:has-text('Triage')")
            page.screenshot(path=str(OUT / "09-conflict-agent.png"), full_page=True)

            page.goto(crm + "/lightning/o/Lead/list?q=MKT-")
            page.screenshot(path=str(OUT / "06-crm-synced-leads.png"), full_page=False)
            browser.close()
        print(f"screenshots written to {OUT}")
    finally:
        for proc in procs:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    main()

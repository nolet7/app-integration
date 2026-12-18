"""Browser end-to-end tests against real servers (uvicorn) with Playwright.

Run:  pytest -m e2e      (needs `python -m playwright install chromium`, or PLAYWRIGHT_CHROME=/path/to/chrome)
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from app.security import hash_password

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("e2e")
    crm_port, sync_port = free_port(), free_port()
    env = {**os.environ, "FORCEFIELD_DB_PATH": str(tmp / "crm.db"), "FORCEFIELD_CLIENT_ID": "e2e",
           "FORCEFIELD_CLIENT_SECRET": "e2e-secret", "CRM_BASE_URL": f"http://127.0.0.1:{crm_port}",
           "CRM_CLIENT_ID": "e2e", "CRM_CLIENT_SECRET": "e2e-secret", "SYNC_DB_PATH": str(tmp / "sync.db"),
           "SYNC_API_KEY": "e2e-key", "OPERATOR_USERS": f"dana:{hash_password('e2e-password-1')}",
           "MARKETING_SOURCE_PATH": "sample_data/marketing_leads_day1.json"}
    procs = [subprocess.Popen([sys.executable, "-m", "uvicorn", "salesforce_clone.main:app", "--port", str(crm_port)],
                              cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
             subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(sync_port)],
                              cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
    for url in (f"http://127.0.0.1:{crm_port}/health", f"http://127.0.0.1:{sync_port}/health"):
        for _ in range(100):
            try:
                if httpx.get(url, timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
    yield {"crm": f"http://127.0.0.1:{crm_port}", "sync": f"http://127.0.0.1:{sync_port}"}
    for p in procs:
        p.terminate()
        p.wait(timeout=10)


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        exe = os.environ.get("PLAYWRIGHT_CHROME")
        b = p.chromium.launch(**({"executable_path": exe} if exe else {}))
        yield b
        b.close()


def test_operator_journey(stack, browser):
    ctx = browser.new_context(http_credentials={"username": "dana", "password": "e2e-password-1"})
    page = ctx.new_page()
    page.goto(stack["sync"] + "/")
    assert "dana · operator" in page.content()

    page.click("button:has-text('Run sync now')")
    page.wait_for_selector(".flash")
    assert "started" in page.inner_text(".flash")
    for _ in range(50):
        page.goto(stack["sync"] + "/")
        if "success" in page.inner_text("table"):
            break
        time.sleep(0.2)
    assert "success" in page.inner_text("table")

    page.goto(stack["sync"] + "/ui/intake")
    page.select_option("select[name=doc_kind]", "business_card")
    page.fill("textarea[name=text]", (ROOT / "sample_data/documents/business_card__01.txt").read_text())
    page.click("button:has-text('Extract contact')")
    assert "accepted" in page.inner_text(".flash")

    page.goto(stack["sync"] + "/ui/assistant")
    page.fill("input[name=question]", "How many open opportunities are there?")
    page.click("button:has-text('Ask')")
    assert "grounded" in page.content() and "opportunities open" in page.content()
    ctx.close()


def test_forged_form_post_is_rejected(stack, browser):
    ctx = browser.new_context(http_credentials={"username": "dana", "password": "e2e-password-1"})
    page = ctx.new_page()
    page.goto(stack["sync"] + "/")
    resp = page.request.post(stack["sync"] + "/ui/reconcile", form={"csrf": "forged"})
    assert resp.status == 403
    ctx.close()


def test_crm_ui_shows_synced_leads(stack, browser):
    page = browser.new_page()
    page.goto(stack["crm"] + "/lightning/o/Lead/list?q=MKT-")
    assert "items" in page.content()

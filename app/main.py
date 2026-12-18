"""CRM Sync Service: API and operator dashboard.

Run:  uvicorn app.main:app --port 8000

Public:     GET /health
API key:    /api/*  (header X-API-Key)
Operator:   /       (HTTP Basic, any user name, password = SYNC_API_KEY)
"""
from __future__ import annotations

import re
import secrets
import threading
from pathlib import Path
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.config import Settings
from app.connectors.marketing import MarketingFileSource
from app.connectors.salesforce import SalesforceAdapter
from app.models.canonical import Entity
from app.observability import configure_logging, correlation_id, new_correlation_id
from app.storage.db import SyncStore
from app.sync.engine import SyncEngine
from app.sync.metrics import compute_metrics, run_metrics

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
EXPORT_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.json$")


class RunRequest(BaseModel):
    direction: str = "both"
    source_file: Optional[str] = None  # a file name inside the marketing export folder


class ResolveRequest(BaseModel):
    resolution: str  # accept_source | keep_crm


def create_app(settings: Settings | None = None, *, http_client: httpx.Client | None = None,
               sleep=None) -> FastAPI:
    settings = settings or Settings.from_env()
    configure_logging()
    app = FastAPI(title="CRM Sync Service", version="1.0.0",
                  description="Synchronises leads, accounts and opportunities with a Salesforce-style CRM.")
    store = SyncStore(settings.db_path)
    kwargs = {"sleep": sleep} if sleep else {}
    crm = SalesforceAdapter(settings, client=http_client, **kwargs)
    export_dir = Path(settings.marketing_source_path).parent
    run_lock = threading.Lock()
    app.state.settings, app.state.store, app.state.crm = settings, store, crm

    def engine_for(source_file: Optional[str] = None) -> SyncEngine:
        path = Path(settings.marketing_source_path)
        if source_file:
            if not EXPORT_NAME.match(source_file) or not (export_dir / source_file).is_file():
                raise HTTPException(400, f"unknown export file: {source_file}")
            path = export_dir / source_file
        return SyncEngine(store, crm, MarketingFileSource(path))

    def run_sync(direction: str, source_file: Optional[str], trigger: str) -> dict:
        if direction not in ("inbound", "outbound", "both"):
            raise HTTPException(400, "direction must be inbound, outbound or both")
        engine = engine_for(source_file)
        if not run_lock.acquire(blocking=False):
            raise HTTPException(409, "a sync run is already in progress")
        try:
            return engine.run(direction, trigger=trigger)
        finally:
            run_lock.release()

    # ---------------------------------------------------------------- auth
    def require_api_key(request: Request) -> None:
        if not settings.api_key:
            raise HTTPException(503, "SYNC_API_KEY is not configured; protected endpoints are disabled")
        supplied = request.headers.get("X-API-Key", "")
        if not secrets.compare_digest(supplied, settings.api_key):
            raise HTTPException(401, "missing or invalid X-API-Key")

    basic = HTTPBasic(realm="CRM Sync operator")

    def require_operator(creds: HTTPBasicCredentials = Depends(basic)) -> str:
        if not settings.api_key or not secrets.compare_digest(creds.password, settings.api_key):
            raise HTTPException(401, "invalid operator credentials", headers={"WWW-Authenticate": "Basic"})
        return creds.username

    @app.middleware("http")
    async def correlation(request: Request, call_next):
        cid = request.headers.get("X-Correlation-ID") or new_correlation_id()
        token = correlation_id.set(cid)
        try:
            response = await call_next(request)
        finally:
            correlation_id.reset(token)
        response.headers["X-Correlation-ID"] = cid
        return response

    # -------------------------------------------------------------- health
    @app.get("/health")
    def health():
        checks = {}
        try:
            checks["database"] = {"ok": store.ping()}
        except Exception as exc:
            checks["database"] = {"ok": False, "detail": str(exc)}
        h = crm.health_check()
        checks["crm"] = {"ok": h.ok, "detail": h.detail, "latency_ms": round(h.latency_ms, 1)}
        s = MarketingFileSource(settings.marketing_source_path).health_check()
        checks["marketing_source"] = {"ok": s.ok, "detail": s.detail}
        checks["auth_configured"] = {"ok": bool(settings.api_key)}
        ok = all(c["ok"] for c in checks.values())
        return {"status": "ok" if ok else "degraded", "checks": checks}

    # ----------------------------------------------------------------- API
    api = [Depends(require_api_key)]

    @app.post("/api/sync/run", dependencies=api)
    def api_run(body: RunRequest = RunRequest()):
        run = run_sync(body.direction, body.source_file, "api")
        return {"run": run, "metrics": run_metrics(run)}

    @app.post("/api/sync/reconcile", dependencies=api)
    def api_reconcile():
        return SyncEngine(store, crm).reconcile()

    @app.get("/api/sync/runs", dependencies=api)
    def api_runs(limit: int = 20):
        return store.list_runs(min(limit, 200))

    @app.get("/api/sync/runs/{run_id}", dependencies=api)
    def api_run_detail(run_id: int):
        run = store.get_run(run_id)
        if not run:
            raise HTTPException(404, "run not found")
        return {"run": run, "metrics": run_metrics(run), "exceptions": store.list_exceptions(200, run_id)}

    @app.get("/api/metrics", dependencies=api)
    def api_metrics():
        return compute_metrics(store)

    @app.get("/api/conflicts", dependencies=api)
    def api_conflicts(status: Optional[str] = "open"):
        return store.list_conflicts(status if status != "all" else None)

    @app.post("/api/conflicts/{conflict_id}/resolve", dependencies=api)
    def api_resolve(conflict_id: int, body: ResolveRequest):
        try:
            return SyncEngine(store, crm).resolve_conflict(conflict_id, body.resolution)
        except KeyError:
            raise HTTPException(404, "conflict not found")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/exceptions", dependencies=api)
    def api_exceptions(limit: int = 100):
        return store.list_exceptions(min(limit, 500))

    @app.get("/api/unmapped", dependencies=api)
    def api_unmapped():
        return store.list_unmapped()

    @app.get("/api/checkpoints", dependencies=api)
    def api_checkpoints():
        return store.checkpoints()

    @app.get("/api/records/{entity}", dependencies=api)
    def api_records(entity: Entity, limit: int = 50):
        return store.list_canonical(entity.value, min(limit, 500))

    # ------------------------------------------------------ operator UI
    def exports() -> list[str]:
        return sorted(p.name for p in export_dir.glob("*.json")) if export_dir.is_dir() else []

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, _user: str = Depends(require_operator)):
        runs = store.list_runs(15)
        return TEMPLATES.TemplateResponse(request, "dashboard.html", {
            "metrics": compute_metrics(store), "runs": runs, "run_metrics": run_metrics,
            "conflicts": store.list_conflicts("open", 50), "exceptions": store.list_exceptions(25),
            "unmapped": store.list_unmapped(), "checkpoints": store.checkpoints(),
            "recon": store.last_reconciliation(), "exports": exports(),
            "default_export": Path(settings.marketing_source_path).name,
            "crm_url": settings.crm_base_url, "flash": request.query_params.get("flash"),
        })

    @app.get("/ui/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, run_id: int, _user: str = Depends(require_operator)):
        run = store.get_run(run_id)
        if not run:
            raise HTTPException(404, "run not found")
        return TEMPLATES.TemplateResponse(request, "run.html", {
            "run": run, "m": run_metrics(run), "exceptions": store.list_exceptions(200, run_id)})

    @app.post("/ui/sync")
    async def ui_sync(request: Request, _user: str = Depends(require_operator)):
        form = await request.form()
        try:
            run = run_sync(str(form.get("direction", "both")), form.get("source_file") or None, "operator")
            flash = f"Run #{run['id']} finished: {run['status']}"
        except HTTPException as exc:
            flash = f"Run not started: {exc.detail}"
        return RedirectResponse(f"/?flash={flash}", status_code=303)

    @app.post("/ui/reconcile")
    def ui_reconcile(_user: str = Depends(require_operator)):
        r = SyncEngine(store, crm).reconcile()
        return RedirectResponse(f"/?flash=Reconciled {r['matched']}/{r['total']} records", status_code=303)

    @app.post("/ui/conflicts/{conflict_id}/resolve")
    async def ui_resolve(request: Request, conflict_id: int, _user: str = Depends(require_operator)):
        form = await request.form()
        try:
            SyncEngine(store, crm).resolve_conflict(conflict_id, str(form.get("resolution")))
            flash = f"Conflict #{conflict_id} resolved"
        except Exception as exc:
            flash = f"Could not resolve conflict #{conflict_id}: {exc}"
        return RedirectResponse(f"/?flash={flash}", status_code=303)

    return app


def __getattr__(name: str):
    # Built lazily so importing app.main in tests has no side effects.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)

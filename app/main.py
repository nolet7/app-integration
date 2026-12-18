"""CRM Sync Service: API and operator dashboard.

Run:  uvicorn app.main:app --port 8000

Public:     GET /health
API key:    /api/*  (header X-API-Key; SYNC_API_KEY = admin)
Assistant:  POST /api/assistant/ask also accepts ASSISTANT_KEYS (key -> role)
Operator:   /, /ui/*  (HTTP Basic, any user name, password = SYNC_API_KEY)
"""
from __future__ import annotations

import re
import secrets
from urllib.parse import quote
import threading
import time
from pathlib import Path
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.ai.agent import ConflictTriageAgent, source_lookup_from, source_lookup_from_ledger
from app.connectors.exports import build_marketing_source
from app.ai.extraction import DOC_KIND_SOURCE
from app.ai.intake import CompositeSource, IntakeService, IntakeSource
from app.ai.llm import get_provider
from app.ai.rag import ROLES, Assistant
from app.config import Settings
from app.connectors.marketing import MarketingFileSource
from app.connectors.salesforce import SalesforceAdapter
from app.models.canonical import Entity
from app.observability import configure_logging, correlation_id, new_correlation_id, trace_id
from app.privacy import apply_retention, erase
from app.telemetry import HttpMetrics, render as render_metrics
from app.security import (CSRF_COOKIE, SECURITY_HEADERS, OperatorAuth, RateLimiter, client_key,
                          verify_csrf)
from app.storage.db import SyncStore
from app.sync.engine import RunInProgress, SyncEngine
from app.sync.metrics import compute_metrics, run_metrics

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
EXPORT_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.json$")


class RunRequest(BaseModel):
    direction: str = "both"
    source_file: Optional[str] = None  # a file name inside the marketing export folder (file mode only)
    wait: bool = False                 # False: start in the background and return 202 with the run id


class ResolveRequest(BaseModel):
    resolution: str  # accept_source | keep_crm


class DocumentRequest(BaseModel):
    doc_kind: str
    text: str
    name: str = "api-upload"


class ReviewRequest(BaseModel):
    decision: str  # accept | reject
    contact: Optional[dict] = None


class EraseRequest(BaseModel):
    email: str
    delete_in_crm: bool = False
    requested_by: str = "api"


class AskRequest(BaseModel):
    question: str
    as_role: Optional[str] = None  # admin only: preview what another role would see


def create_app(settings: Settings | None = None, *, http_client: httpx.Client | None = None,
               sleep=None) -> FastAPI:
    settings = settings or Settings.from_env()
    configure_logging()
    app = FastAPI(title="CRM Sync Service", version="1.0.0",
                  description="Synchronises leads, accounts and opportunities with a Salesforce-style CRM.")
    store = SyncStore(settings.db_target)
    kwargs = {"sleep": sleep} if sleep else {}
    crm = SalesforceAdapter(settings, client=http_client, **kwargs)
    export_dir = Path(settings.marketing_source_path).parent
    app.state.settings, app.state.store, app.state.crm = settings, store, crm

    def engine_for(source_file: Optional[str] = None) -> SyncEngine:
        if source_file:
            if not EXPORT_NAME.match(source_file) or not (export_dir / source_file).is_file():
                raise HTTPException(400, f"unknown export file: {source_file}")
            marketing = MarketingFileSource(export_dir / source_file)
        else:
            marketing = build_marketing_source(settings.marketing_source, settings.marketing_source_path, store)
        source = CompositeSource(marketing, IntakeSource(store)) if settings.intake_enabled else marketing
        return SyncEngine(store, crm, source, lock_ttl=settings.run_lock_ttl_seconds,
                          require_consent=settings.require_marketing_consent)

    def source_for(path: Path):
        marketing = MarketingFileSource(path)
        return CompositeSource(marketing, IntakeSource(store)) if settings.intake_enabled else marketing

    provider = get_provider(settings, store, "agent")
    provider_label = f"{provider.name}:{provider.model}" if provider else "offline (rules)"
    intake = IntakeService(store, get_provider(settings, store, "extraction"))
    embedder = None
    if settings.llm_provider == "vertex" and settings.embedding_model:
        from app.ai.rag import VertexEmbedder
        embedder = VertexEmbedder(settings.gcp_project, settings.vertex_location, settings.embedding_model)
    assistant = Assistant(store, get_provider(settings, store, "assistant"), settings.crm_base_url, embedder)
    role_map = {k.strip().lower(): v.strip() for k, _, v in
                (p.partition(":") for p in settings.assistant_role_map.split(",") if ":" in p)}

    def agent() -> ConflictTriageAgent:
        exports = [MarketingFileSource(p) for p in sorted(export_dir.glob("*.json"))] if export_dir.is_dir() else []
        fallback = source_lookup_from(*exports, IntakeSource(store))
        return ConflictTriageAgent(store, crm, source_lookup_from_ledger(store, fallback), provider)

    def run_sync(direction: str, source_file: Optional[str], trigger: str, wait: bool = True) -> dict:
        if direction not in ("inbound", "outbound", "both"):
            raise HTTPException(400, "direction must be inbound, outbound or both")
        engine = engine_for(source_file)
        try:
            run_id = engine.prepare(direction, trigger)  # cluster-wide lease: one run at a time
        except RunInProgress as exc:
            raise HTTPException(409, str(exc))
        if wait:
            return engine.execute(run_id)

        def background():
            try:
                engine.execute(run_id)
            except Exception:
                pass  # already recorded as a failed run with a "crash" exception
        threading.Thread(target=background, name=f"sync-run-{run_id}", daemon=True).start()
        return store.get_run(run_id)

    # ---------------------------------------------------------------- auth
    operator_auth = OperatorAuth(settings)
    http_metrics = HttpMetrics()
    api_limiter = RateLimiter(settings.api_rate_per_minute)
    assistant_limiter = RateLimiter(settings.assistant_rate_per_minute)

    def require_api_key(request: Request) -> None:
        if not settings.admin_keys:
            raise HTTPException(503, "SYNC_API_KEY(S) not configured; protected endpoints are disabled")
        if settings.role_for_key(request.headers.get("X-API-Key", "")) != "admin":
            raise HTTPException(401, "missing or invalid X-API-Key")

    def assistant_role(request: Request) -> str:
        role = settings.role_for_key(request.headers.get("X-API-Key", ""))
        if role is None or role not in ROLES:
            raise HTTPException(401, "missing or invalid X-API-Key")
        wait = assistant_limiter.check(client_key(request))
        if wait is not None:
            raise HTTPException(429, "rate limit exceeded", headers={"Retry-After": str(int(wait) + 1)})
        return role

    def require_operator(request: Request) -> str:
        principal = operator_auth.authenticate(request)
        request.state.principal = principal
        return principal.name

    async def require_operator_write(request: Request) -> str:
        """Operator role + CSRF token: every state-changing dashboard action."""
        principal = operator_auth.authenticate(request)
        if principal.role != "operator":
            raise HTTPException(403, "read-only access: ask an operator to make this change")
        await verify_csrf(request)
        request.state.principal = principal
        return principal.name

    @app.middleware("http")
    async def correlation(request: Request, call_next):
        cid = request.headers.get("X-Correlation-ID") or new_correlation_id()
        trace = request.headers.get("X-Cloud-Trace-Context", "").split("/")[0]
        token = correlation_id.set(cid)
        trace_token = trace_id.set(trace or None)
        started = time.perf_counter()
        # CSRF token for this browser session: rendered into forms, checked on POST
        request.state.csrf = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)
        try:
            if request.url.path.startswith("/api/"):
                wait = api_limiter.check(client_key(request))
                if wait is not None:
                    response = JSONResponse(status_code=429, content={"detail": "rate limit exceeded"},
                                            headers={"Retry-After": str(int(wait) + 1)})
                else:
                    response = await call_next(request)
            else:
                response = await call_next(request)
        finally:
            correlation_id.reset(token)
            trace_id.reset(trace_token)
        response.headers["X-Correlation-ID"] = cid
        route = request.scope.get("route")
        http_metrics.observe(getattr(route, "path", "unmatched"), request.method, response.status_code,
                             time.perf_counter() - started)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if request.headers.get("X-Forwarded-Proto", request.url.scheme) == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if CSRF_COOKIE not in request.cookies and "text/html" in response.headers.get("content-type", ""):
            response.set_cookie(CSRF_COOKIE, request.state.csrf, httponly=True, samesite="strict",
                                secure=request.headers.get("X-Forwarded-Proto", request.url.scheme) == "https")
        return response

    # -------------------------------------------------------------- health
    ready_cache: dict = {"at": 0.0, "body": None}

    def dependency_checks() -> dict:
        checks = {}
        try:
            checks["database"] = {"ok": store.ping(), "schema_version": store.schema_version()}
        except Exception as exc:
            checks["database"] = {"ok": False, "detail": type(exc).__name__}
        h = crm.health_check()
        checks["crm"] = {"ok": h.ok, "detail": h.detail, "latency_ms": round(h.latency_ms, 1)}
        checks["auth_configured"] = {"ok": bool(settings.admin_keys) and (
            settings.operator_auth == "iap" or bool(settings.operator_users))}
        return checks

    @app.get("/health")
    def health():
        """Liveness: the process is up. No dependency calls, so it cannot burn CRM API quota."""
        return {"status": "ok"}

    @app.get("/ready")
    def ready():
        """Readiness: dependencies checked at most once a minute; statuses only, no internal details."""
        if ready_cache["body"] is None or time.time() - ready_cache["at"] > 60:
            checks = dependency_checks()
            ok = all(c["ok"] for c in checks.values())
            ready_cache.update(at=time.time(), body={"status": "ok" if ok else "degraded",
                                                     "checks": {k: v["ok"] for k, v in checks.items()}})
        body = ready_cache["body"]
        return JSONResponse(status_code=200 if body["status"] == "ok" else 503, content=body)

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics_endpoint(request: Request):
        """Prometheus scrape target. Protected by METRICS_TOKEN (Bearer) when set, else the admin key."""
        bearer = request.headers.get("Authorization", "")[7:]
        if settings.metrics_token:
            if not secrets.compare_digest(bearer, settings.metrics_token):
                raise HTTPException(401, "metrics token required")
        else:
            require_api_key(request)
        return render_metrics(store, http_metrics)

    @app.get("/api/health", dependencies=[Depends(require_api_key)])
    def health_detail():
        checks = dependency_checks()
        return {"status": "ok" if all(c["ok"] for c in checks.values()) else "degraded", "checks": checks}

    # ----------------------------------------------------------------- API
    api = [Depends(require_api_key)]

    @app.post("/api/sync/run", dependencies=api)
    def api_run(body: RunRequest = RunRequest()):
        run = run_sync(body.direction, body.source_file, "api", wait=body.wait)
        if not body.wait:
            return JSONResponse(status_code=202, content={
                "run": run, "status_url": f"/api/sync/runs/{run['id']}"})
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

    # ------------------------------------------------------------- privacy
    @app.post("/api/privacy/erase", dependencies=api)
    def api_erase(body: EraseRequest):
        try:
            return erase(store, body.email, body.requested_by, crm if body.delete_in_crm else None)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/api/privacy/retention", dependencies=api)
    def api_retention():
        return apply_retention(store)

    # ------------------------------------------------ stage 2: document intake
    @app.post("/api/intake/documents", dependencies=api)
    def api_intake(body: DocumentRequest):
        try:
            return intake.process(body.name, body.doc_kind, body.text)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/intake", dependencies=api)
    def api_intake_list(status: Optional[str] = None):
        return store.list_intake(status)

    @app.post("/api/intake/{intake_id}/review", dependencies=api)
    def api_intake_review(intake_id: int, body: ReviewRequest):
        try:
            return intake.review(intake_id, body.decision, "api", body.contact)
        except KeyError:
            raise HTTPException(404, "document not found")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    # ------------------------------------------------ stage 4: ask the CRM
    @app.post("/api/assistant/ask")
    def api_ask(body: AskRequest, role: str = Depends(assistant_role)):
        if body.as_role:
            if role != "admin":
                raise HTTPException(403, "only admin may use as_role")
            role = body.as_role
        try:
            return assistant.ask(body.question, role)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/assistant/queries", dependencies=api)
    def api_queries(limit: int = 50):
        return store.list_rag_queries(min(limit, 500))

    # ------------------------------------------------ stage 5: conflict agent
    @app.post("/api/agent/triage", dependencies=api)
    def api_triage():
        return agent().triage_open()

    @app.get("/api/agent/proposals", dependencies=api)
    def api_proposals(status: Optional[str] = "pending"):
        return store.list_proposals(status if status != "all" else None)

    @app.post("/api/agent/proposals/{proposal_id}/approve", dependencies=api)
    def api_approve(proposal_id: int):
        try:
            return agent().approve(proposal_id, "api", SyncEngine(store, crm))
        except KeyError:
            raise HTTPException(404, "proposal not found")
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/agent/proposals/{proposal_id}/reject", dependencies=api)
    def api_reject(proposal_id: int):
        try:
            return agent().reject(proposal_id, "api")
        except KeyError:
            raise HTTPException(404, "proposal not found")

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
    async def ui_sync(request: Request, _user: str = Depends(require_operator_write)):
        form = await request.form()
        try:
            run = run_sync(str(form.get("direction", "both")), form.get("source_file") or None, "operator",
                           wait=False)
            flash = f"Run #{run['id']} started. Refresh to follow it."
        except HTTPException as exc:
            flash = f"Run not started: {exc.detail}"
        return RedirectResponse(f"/?flash={quote(flash)}", status_code=303)

    @app.post("/ui/reconcile")
    def ui_reconcile(_user: str = Depends(require_operator_write)):
        r = SyncEngine(store, crm).reconcile()
        flash = f"Reconciled {r['matched']}/{r['total']} records"
        return RedirectResponse(f"/?flash={quote(flash)}", status_code=303)

    @app.post("/ui/conflicts/{conflict_id}/resolve")
    async def ui_resolve(request: Request, conflict_id: int, _user: str = Depends(require_operator_write)):
        form = await request.form()
        try:
            SyncEngine(store, crm).resolve_conflict(conflict_id, str(form.get("resolution")))
            flash = f"Conflict #{conflict_id} resolved"
        except Exception as exc:
            flash = f"Could not resolve conflict #{conflict_id}: {exc}"
        return RedirectResponse(f"/?flash={quote(flash)}", status_code=303)

    def page_ctx(request: Request, **kw) -> dict:
        return {"crm_url": settings.crm_base_url, "provider": provider_label,
                "principal": getattr(request.state, "principal", None),
                "flash": request.query_params.get("flash"), **kw}

    @app.get("/ui/intake", response_class=HTMLResponse)
    def ui_intake(request: Request, _user: str = Depends(require_operator)):
        return TEMPLATES.TemplateResponse(request, "intake.html", page_ctx(
            request, kinds=list(DOC_KIND_SOURCE), review=store.list_intake("needs_review"),
            recent=store.list_intake(limit=25)))

    @app.post("/ui/intake")
    async def ui_intake_add(request: Request, user: str = Depends(require_operator_write)):
        form = await request.form()
        try:
            r = intake.process(str(form.get("name") or "pasted-document"), str(form.get("doc_kind")),
                               str(form.get("text") or ""))
            flash = f"Document #{r['id']}: {r['status'].replace('_', ' ')}"
        except ValueError as exc:
            flash = f"Not processed: {exc}"
        return RedirectResponse(f"/ui/intake?flash={quote(flash)}", status_code=303)

    @app.post("/ui/intake/{intake_id}/review")
    async def ui_intake_review(request: Request, intake_id: int, user: str = Depends(require_operator_write)):
        form = await request.form()
        edits = {k: (str(form.get(k)).strip() or None) for k in
                 ("first_name", "last_name", "company_name", "job_title", "email", "phone") if k in form}
        try:
            r = intake.review(intake_id, str(form.get("decision")), user, edits)
            flash = f"Document #{intake_id} {r['status']}"
        except (KeyError, ValueError) as exc:
            flash = f"Could not review #{intake_id}: {exc}"
        return RedirectResponse(f"/ui/intake?flash={quote(flash)}", status_code=303)

    @app.get("/ui/assistant", response_class=HTMLResponse)
    def ui_assistant(request: Request, _user: str = Depends(require_operator)):
        return TEMPLATES.TemplateResponse(request, "assistant.html", page_ctx(
            request, roles=list(ROLES), role="admin", question="", result=None,
            queries=store.list_rag_queries(20)))

    @app.post("/ui/assistant", response_class=HTMLResponse)
    async def ui_ask(request: Request, _user: str = Depends(require_operator)):
        await verify_csrf(request)  # viewers may ask questions; asking changes nothing but the audit log
        form = await request.form()
        question, role = str(form.get("question") or ""), str(form.get("role") or "admin")
        principal = request.state.principal
        if principal.role != "operator":
            # viewers cannot choose a role: they get the one mapped to their identity (analyst by default)
            role = role_map.get(principal.name.lower(), "analyst")
        try:
            result = assistant.ask(question, role)
        except ValueError as exc:
            result = {"answer": str(exc), "grounded": False, "provider": "-", "role": role, "latency_ms": 0,
                      "citations": [], "retrieved": []}
        return TEMPLATES.TemplateResponse(request, "assistant.html", page_ctx(
            request, roles=list(ROLES), role=role, question=question, result=result,
            queries=store.list_rag_queries(20)))

    @app.get("/ui/agent", response_class=HTMLResponse)
    def ui_agent(request: Request, _user: str = Depends(require_operator)):
        decided = [p for p in store.list_proposals(None, 50) if p["status"] in ("approved", "rejected")]
        return TEMPLATES.TemplateResponse(request, "agent.html", page_ctx(
            request, pending=store.list_proposals("pending"), decided=decided,
            open_count=store.open_conflict_count()))

    @app.post("/ui/agent/triage")
    def ui_triage(_user: str = Depends(require_operator_write)):
        n = len(agent().triage_open())
        return RedirectResponse(f"/ui/agent?flash={quote(str(n) + ' proposal(s) created')}", status_code=303)

    @app.post("/ui/agent/proposals/{proposal_id}/{action}")
    def ui_decide(proposal_id: int, action: str, user: str = Depends(require_operator_write)):
        try:
            if action == "approve":
                agent().approve(proposal_id, user, SyncEngine(store, crm))
            elif action == "reject":
                agent().reject(proposal_id, user)
            else:
                raise ValueError("unknown action")
            flash = f"Proposal #{proposal_id} {action}d"
        except (KeyError, ValueError) as exc:
            flash = f"Proposal #{proposal_id}: {exc}"
        return RedirectResponse(f"/ui/agent?flash={quote(flash)}", status_code=303)

    return app


def __getattr__(name: str):
    # Built lazily so importing app.main in tests has no side effects.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)

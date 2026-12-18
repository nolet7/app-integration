"""Forcefield CRM: a Salesforce-style CRM clone with a REST API and a web UI.

Run:  uvicorn salesforce_clone.main:app --port 8001

REST API (Salesforce conventions)
  POST   /services/oauth2/token                              client_credentials grant
  GET    /services/data                                      API versions
  GET    /services/data/v59.0/limits                         API usage
  GET    /services/data/v59.0/sobjects                       object list
  GET    /services/data/v59.0/sobjects/{obj}/describe        metadata
  POST   /services/data/v59.0/sobjects/{obj}                 create (Idempotency-Key honoured)
  GET    /services/data/v59.0/sobjects/{obj}/{id}            read
  PATCH  /services/data/v59.0/sobjects/{obj}/{id}            update -> 204
  DELETE /services/data/v59.0/sobjects/{obj}/{id}            soft delete -> 204
  GET    /services/data/v59.0/sobjects/{obj}/{extField}/{v}  read by external id
  PATCH  /services/data/v59.0/sobjects/{obj}/{extField}/{v}  upsert by external id -> 201/200
  GET    /services/data/v59.0/query?q=SOQL                   query, paginated by nextRecordsUrl
  GET    /services/data/v59.0/query/{locator}                next page

Web UI: /  (home), /lightning/o/{obj}/list, /lightning/r/{obj}/{id}/view, /lightning/setup
"""
from __future__ import annotations

import os
import secrets
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import soql
from .faults import FaultInjector
from .schema import API_VERSION, LEAD_STATUSES, OBJECTS, STAGE_PROBABILITY, describe
from .store import ApiError, Store

BASE = f"/services/data/{API_VERSION}"
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
DAILY_API_LIMIT = 15000


def _load_dotenv(path: str = ".env") -> None:
    """Read FORCEFIELD_* settings from .env so `uvicorn salesforce_clone.main:app` just works."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def create_app(
    db_path: str | None = None,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    token_ttl: int | None = None,
    faults: str | None = None,
    fault_seed: int | None = None,
    clock: Callable[[], datetime] | None = None,
    seed_data: bool | None = None,
    strict_limits: bool | None = None,
    daily_api_limit: int | None = None,
    org_rules: bool | None = None,
    admin_key: str | None = None,
    ui_password: str | None = None,
) -> FastAPI:
    _load_dotenv()
    db_path = db_path or os.getenv("FORCEFIELD_DB_PATH", "./data/forcefield.db")
    client_id = client_id or os.getenv("FORCEFIELD_CLIENT_ID", "forcefield-demo-client")
    client_secret = client_secret or os.getenv("FORCEFIELD_CLIENT_SECRET", "forcefield-demo-secret")
    token_ttl = token_ttl if token_ttl is not None else int(os.getenv("FORCEFIELD_TOKEN_TTL", "7200"))
    faults = faults if faults is not None else os.getenv("FORCEFIELD_FAULTS", "")
    seed_env = os.getenv("FORCEFIELD_FAULT_SEED")
    fault_seed = fault_seed if fault_seed is not None else (int(seed_env) if seed_env else None)
    env_bool = lambda k, d: os.getenv(k, d).lower() == "true"  # noqa: E731
    # strict: Salesforce's real minimum query batch (200). Tests turn it off to exercise paging on small data.
    strict_limits = strict_limits if strict_limits is not None else env_bool("FORCEFIELD_STRICT_LIMITS", "true")
    daily_api_limit = daily_api_limit or int(os.getenv("FORCEFIELD_DAILY_API_LIMIT", str(DAILY_API_LIMIT)))
    org_rules = org_rules if org_rules is not None else env_bool("FORCEFIELD_ORG_RULES", "true")
    admin_key = admin_key if admin_key is not None else os.getenv("FORCEFIELD_ADMIN_KEY", "")
    ui_password = ui_password if ui_password is not None else os.getenv("FORCEFIELD_UI_PASSWORD", "")

    app = FastAPI(title="Forcefield CRM (Salesforce-style mock)", version="1.0.0")
    store = Store(db_path, clock=clock, org_rules=org_rules)
    app.state.store = store
    app.state.faults = FaultInjector(FaultInjector.parse(faults), seed=fault_seed)
    app.state.tokens: dict[str, float] = {}
    app.state.cursors: dict[str, list[dict]] = {}
    app.state.api_calls = 0
    app.state.api_day = date.today()
    app.state.daily_limit = daily_api_limit
    app.state.strict = strict_limits
    app.state.client_id = client_id
    app.state.client_secret = client_secret
    app.state.token_ttl = token_ttl

    should_seed = seed_data if seed_data is not None else os.getenv("FORCEFIELD_SEED", "true") == "true"
    if should_seed and not store.counts():
        from .seed import seed
        seed(store)

    # ------------------------------------------------------------- middleware
    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        cid = request.headers.get("X-Correlation-ID") or uuid.uuid4().hex[:16]
        request.state.correlation_id = cid
        request.state.fault = None
        response = await call_next(request)
        response.headers["X-Correlation-ID"] = cid
        if request.url.path.startswith("/services/data"):
            app.state.api_calls += 1
            response.headers["Sforce-Limit-Info"] = f"api-usage={app.state.api_calls}/{app.state.daily_limit}"
            store.log_request(request.method, request.url.path, response.status_code, cid, request.state.fault)
        return response

    @app.middleware("http")
    async def ui_auth(request: Request, call_next):
        """Optional password for the web UI (set FORCEFIELD_UI_PASSWORD when the clone is reachable by others)."""
        path = request.url.path
        if ui_password and not path.startswith(("/services/", "/admin/", "/health")):
            import base64
            header = request.headers.get("Authorization", "")
            ok = False
            if header.startswith("Basic "):
                try:
                    _, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                    ok = secrets.compare_digest(pw, ui_password)
                except Exception:
                    ok = False
            if not ok:
                return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Forcefield CRM"'})
        return await call_next(request)

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError):
        return JSONResponse(status_code=exc.status, content=exc.body())

    def api_guard(request: Request) -> None:
        auth = request.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else None
        expires = app.state.tokens.get(token or "")
        if not token or expires is None or expires < time.time():
            raise ApiError(401, "INVALID_SESSION_ID", "Session expired or invalid")
        if app.state.api_day != date.today():  # the rolling 24h allocation, simplified to a calendar day
            app.state.api_day, app.state.api_calls = date.today(), 0
        if app.state.api_calls >= app.state.daily_limit:
            request.state.fault = "daily_limit"
            raise ApiError(403, "REQUEST_LIMIT_EXCEEDED", "TotalRequests Limit exceeded.")
        f: FaultInjector = app.state.faults
        if f.config.latency_ms:
            time.sleep(f.config.latency_ms / 1000)
        if f.roll("rate_limit"):
            # Transient throttling (too many concurrent long-running requests), unlike the daily limit above.
            request.state.fault = "rate_limit"
            raise ApiError(403, "REQUEST_LIMIT_EXCEEDED", "ConcurrentPerOrgLongTxn Limit exceeded.")
        if f.roll("server_error"):
            request.state.fault = "server_error"
            raise ApiError(503, "SERVER_UNAVAILABLE", "Server temporarily unavailable. Please retry.")

    def require_admin(request: Request) -> None:
        if admin_key and not secrets.compare_digest(request.headers.get("X-Admin-Key", ""), admin_key):
            raise ApiError(401, "INVALID_AUTH", "admin key required")

    def allow_duplicates(request: Request) -> bool:
        return "allowsave=true" in request.headers.get("Sforce-Duplicate-Rule-Header", "").replace(" ", "").lower()

    def maybe_lose_response(request: Request) -> None:
        """Called after a write has committed: optionally drop the response."""
        if app.state.faults.roll("commit_then_fail"):
            request.state.fault = "commit_then_fail"
            raise ApiError(503, "SERVER_UNAVAILABLE", "Server temporarily unavailable. Please retry.")

    def obj_or_404(obj: str) -> str:
        canonical = {k.lower(): k for k in OBJECTS}
        if obj.lower() not in canonical:
            raise ApiError(404, "NOT_FOUND", f"The requested resource does not exist: sObject type '{obj}'")
        return canonical[obj.lower()]

    async def json_body(request: Request) -> dict:
        try:
            body = await request.json()
        except Exception:
            raise ApiError(400, "JSON_PARSER_ERROR", "The request body is not valid JSON.")
        if not isinstance(body, dict):
            raise ApiError(400, "JSON_PARSER_ERROR", "Expected a JSON object.")
        return body

    def with_attributes(obj: str, rec: dict) -> dict:
        return {"attributes": {"type": obj, "url": f"{BASE}/sobjects/{obj}/{rec['Id']}"}, **rec}

    # ------------------------------------------------------------------ OAuth
    @app.post("/services/oauth2/token")
    async def token(request: Request):
        form = await request.form()
        if form.get("grant_type") != "client_credentials":
            return JSONResponse(status_code=400, content={
                "error": "unsupported_grant_type", "error_description": "grant type not supported"})
        if not (secrets.compare_digest(str(form.get("client_id", "")), app.state.client_id)
                and secrets.compare_digest(str(form.get("client_secret", "")), app.state.client_secret)):
            return JSONResponse(status_code=400, content={
                "error": "invalid_client", "error_description": "invalid client credentials"})
        tok = "00D" + secrets.token_urlsafe(32)
        app.state.tokens[tok] = time.time() + app.state.token_ttl
        return {
            "access_token": tok,
            "instance_url": str(request.base_url).rstrip("/"),
            "id": f"{str(request.base_url).rstrip('/')}/id/00D000000000001EAA/005000000000001AAA",
            "token_type": "Bearer",
            "issued_at": str(int(time.time() * 1000)),
            "signature": secrets.token_urlsafe(16),
        }

    # -------------------------------------------------------------- discovery
    @app.get("/services/data")
    def versions():
        return [{"label": "Winter '24", "url": BASE, "version": API_VERSION[1:]}]

    @app.get(BASE, dependencies=[Depends(api_guard)])
    def resources():
        return {"sobjects": f"{BASE}/sobjects", "query": f"{BASE}/query", "limits": f"{BASE}/limits"}

    @app.get(f"{BASE}/limits", dependencies=[Depends(api_guard)])
    def limits():
        return {"DailyApiRequests": {"Max": app.state.daily_limit,
                                     "Remaining": max(0, app.state.daily_limit - app.state.api_calls)}}

    @app.get(f"{BASE}/sobjects", dependencies=[Depends(api_guard)])
    def sobjects():
        return {"encoding": "UTF-8", "maxBatchSize": 200, "sobjects": [
            {"name": k, "label": v["label"], "keyPrefix": v["prefix"], "queryable": True,
             "urls": {"sobject": f"{BASE}/sobjects/{k}"}} for k, v in OBJECTS.items()]}

    @app.get(f"{BASE}/sobjects/{{obj}}/describe", dependencies=[Depends(api_guard)])
    def describe_obj(obj: str):
        return describe(obj_or_404(obj))

    @app.get(f"{BASE}/sobjects/{{obj}}", dependencies=[Depends(api_guard)])
    def sobject_info(obj: str):
        obj = obj_or_404(obj)
        recent = sorted(store.all(obj), key=lambda r: r["SystemModstamp"], reverse=True)[:10]
        return {"objectDescribe": {"name": obj, "label": OBJECTS[obj]["label"],
                                   "keyPrefix": OBJECTS[obj]["prefix"]},
                "recentItems": [with_attributes(obj, {"Id": r["Id"]}) for r in recent]}

    # ------------------------------------------------------------------- CRUD
    @app.post(f"{BASE}/sobjects/{{obj}}", dependencies=[Depends(api_guard)])
    async def create(obj: str, request: Request):
        obj = obj_or_404(obj)
        key = request.headers.get("Idempotency-Key")
        if key:
            prior = store.idem_get(f"{obj}:{key}")
            if prior:
                return JSONResponse(status_code=prior[0], content=prior[1],
                                    headers={"Idempotent-Replayed": "true"})
        rec = store.insert(obj, await json_body(request), allow_duplicates=allow_duplicates(request))
        body = {"id": rec["Id"], "success": True, "errors": []}
        if key:
            store.idem_put(f"{obj}:{key}", 201, body)
        maybe_lose_response(request)
        return JSONResponse(status_code=201, content=body)

    @app.get(f"{BASE}/sobjects/{{obj}}/{{record_id}}", dependencies=[Depends(api_guard)])
    def read(obj: str, record_id: str, fields: str | None = None):
        obj = obj_or_404(obj)
        rec = store.get(obj, record_id)
        if rec is None:
            raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")
        if fields:
            wanted = [f.strip() for f in fields.split(",")]
            rec = {k: rec.get(k) for k in wanted}
            rec["Id"] = record_id
        return with_attributes(obj, rec)

    @app.patch(f"{BASE}/sobjects/{{obj}}/{{record_id}}", dependencies=[Depends(api_guard)])
    async def update(obj: str, record_id: str, request: Request):
        obj = obj_or_404(obj)
        store.update(obj, record_id, await json_body(request))
        maybe_lose_response(request)
        return Response(status_code=204)

    @app.delete(f"{BASE}/sobjects/{{obj}}/{{record_id}}", dependencies=[Depends(api_guard)])
    def delete(obj: str, record_id: str):
        obj = obj_or_404(obj)
        store.delete(obj, record_id)
        return Response(status_code=204)

    def ext_field(obj: str, field: str) -> str:
        fields = OBJECTS[obj]["fields"]
        match = next((f for f in fields if f.lower() == field.lower()), None)
        if match is None or not fields[match].get("external_id"):
            raise ApiError(400, "NOT_FOUND", f"Provided external ID field does not exist or is not accessible: {field}")
        return match

    @app.get(f"{BASE}/sobjects/{{obj}}/{{field}}/{{value}}", dependencies=[Depends(api_guard)])
    def read_by_external_id(obj: str, field: str, value: str):
        obj = obj_or_404(obj)
        rec = store.find_by(obj, ext_field(obj, field), value)
        if rec is None:
            raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")
        return with_attributes(obj, rec)

    @app.patch(f"{BASE}/sobjects/{{obj}}/{{field}}/{{value}}", dependencies=[Depends(api_guard)])
    async def upsert(obj: str, field: str, value: str, request: Request):
        obj = obj_or_404(obj)
        fname = ext_field(obj, field)
        payload = await json_body(request)
        if fname in payload and payload[fname] != value:
            raise ApiError(400, "INVALID_FIELD", f"External ID in body does not match URL: {fname}")
        payload.pop(fname, None)
        existing = store.find_by(obj, fname, value)
        if existing is None:
            rec = store.insert(obj, {**payload, fname: value}, allow_duplicates=allow_duplicates(request))
            status, body = 201, {"id": rec["Id"], "success": True, "errors": [], "created": True}
        else:
            store.update(obj, existing["Id"], payload)
            status, body = 200, {"id": existing["Id"], "success": True, "errors": [], "created": False}
        maybe_lose_response(request)
        return JSONResponse(status_code=status, content=body)

    # ------------------------------------------------------------------ query
    def page(locator: str, records: list[dict], start: int, size: int, total: int) -> dict:
        chunk = records[start:start + size]
        done = start + size >= len(records)
        body: dict[str, Any] = {"totalSize": total, "done": done, "records": chunk}
        if not done:
            body["nextRecordsUrl"] = f"{BASE}/query/{locator}-{start + size}"
        return body

    def batch_size(request: Request) -> int:
        opts = request.headers.get("Sforce-Query-Options", "")
        for part in opts.split(","):
            if part.strip().startswith("batchSize="):
                return max(200 if app.state.strict else 1, min(2000, int(part.split("=", 1)[1])))
        return 200

    @app.get(f"{BASE}/query", dependencies=[Depends(api_guard)])
    def query(q: str, request: Request):
        parsed = soql.parse(q)
        total, rows = soql.execute(store, parsed)
        if parsed.count_only:
            return {"totalSize": total, "done": True, "records": []}
        size = batch_size(request)
        if len(rows) <= size:
            return {"totalSize": total, "done": True, "records": rows}
        locator = "01g" + secrets.token_hex(6)
        app.state.cursors[locator] = rows
        if len(app.state.cursors) > 200:
            app.state.cursors.pop(next(iter(app.state.cursors)))
        return page(locator, rows, 0, size, total)

    @app.get(f"{BASE}/queryAll", dependencies=[Depends(api_guard)])
    def query_all(q: str, request: Request):
        """Like /query but includes deleted and merged records (IsDeleted = true)."""
        parsed = soql.parse(q)
        total, rows = soql.execute(store, parsed, include_deleted=True)
        size = batch_size(request)
        if len(rows) <= size:
            return {"totalSize": total, "done": True, "records": rows}
        locator = "01g" + secrets.token_hex(6)
        app.state.cursors[locator] = rows
        return page(locator, rows, 0, size, total)

    @app.patch(f"{BASE}/composite/sobjects/{{obj}}/{{field}}", dependencies=[Depends(api_guard)])
    async def composite_upsert(obj: str, field: str, request: Request):
        """sObject Collections upsert: up to 200 records in one call, per-record results (allOrNone=false)."""
        obj = obj_or_404(obj)
        fname = ext_field(obj, field)
        body = await json_body(request)
        records = body.get("records") or []
        if len(records) > 200:
            raise ApiError(400, "EXCEEDED_ID_LIMIT", "record limit exceeded: more than 200 records")
        if body.get("allOrNone"):
            raise ApiError(400, "INVALID_INPUT", "allOrNone=true is not supported by this mock")
        dupes_ok = allow_duplicates(request)
        results = []
        for raw in records:
            payload = {k: v for k, v in raw.items() if k != "attributes"}
            value = payload.pop(fname, None)
            if not value:
                results.append({"success": False, "errors": [{"statusCode": "REQUIRED_FIELD_MISSING",
                                                              "message": f"{fname} is required", "fields": [fname]}]})
                continue
            try:
                existing = store.find_by(obj, fname, value)
                if existing is None:
                    rec = store.insert(obj, {**payload, fname: value}, allow_duplicates=dupes_ok)
                    results.append({"id": rec["Id"], "success": True, "errors": [], "created": True})
                else:
                    store.update(obj, existing["Id"], payload)
                    results.append({"id": existing["Id"], "success": True, "errors": [], "created": False})
            except ApiError as e:
                err = {"statusCode": e.error_code, "message": e.message, "fields": e.fields}
                if e.extra:
                    err.update(e.extra)
                results.append({"success": False, "errors": [err]})
        maybe_lose_response(request)
        return results

    @app.get(f"{BASE}/query/{{cursor}}", dependencies=[Depends(api_guard)])
    def query_more(cursor: str, request: Request):
        locator, _, start = cursor.rpartition("-")
        rows = app.state.cursors.get(locator)
        if rows is None or not start.isdigit():
            raise ApiError(400, "INVALID_QUERY_LOCATOR", "invalid query locator")
        return page(locator, rows, int(start), batch_size(request), len(rows))

    # ------------------------------------------------------------------ admin
    @app.get("/admin/faults", dependencies=[Depends(require_admin)])
    def get_faults():
        return app.state.faults.snapshot()

    @app.post("/admin/faults", dependencies=[Depends(require_admin)])
    async def set_faults(request: Request):
        body = await request.json()
        seed = body.pop("seed", None)
        app.state.faults.update(**body)
        if seed is not None:
            app.state.faults.reseed(int(seed))
        return app.state.faults.snapshot()

    @app.post("/admin/revoke-tokens", dependencies=[Depends(require_admin)])
    def revoke_tokens():
        n = len(app.state.tokens)
        app.state.tokens.clear()
        return {"revoked": n}

    @app.post("/admin/reset", dependencies=[Depends(require_admin)])
    def reset(seed_data: bool = True):
        store.reset()
        app.state.cursors.clear()
        if seed_data:
            from .seed import seed
            seed(store)
        return {"counts": store.counts()}

    @app.post("/admin/limits", dependencies=[Depends(require_admin)])
    async def set_limits(request: Request):
        body = await request.json()
        if "used" in body:
            app.state.api_calls = int(body["used"])
        if "limit" in body:
            app.state.daily_limit = int(body["limit"])
        return {"used": app.state.api_calls, "limit": app.state.daily_limit}

    @app.post("/admin/merge", dependencies=[Depends(require_admin)])
    async def merge(request: Request):
        body = await request.json()
        return store.merge(obj_or_404(body["object"]), body["master_id"], body["loser_id"])

    @app.get("/health")
    def health():
        return {"status": "ok", "counts": store.counts(), "faults": app.state.faults.snapshot()["config"]}

    # ===================================================================== UI
    def money(v: Any) -> str:
        return "" if v in (None, "") else f"${float(v):,.0f}"

    def display(obj: str, field: str, rec: dict) -> dict:
        """Return {text, href} for a field value in the UI."""
        v = rec.get(field)
        meta = OBJECTS[obj]["fields"].get(field, {})
        if v in (None, ""):
            return {"text": "", "href": None}
        t = meta.get("type")
        if t == "reference":
            target = meta["reference_to"]
            parent = store.get(target, v, include_deleted=True)
            name = parent.get(OBJECTS[target]["name_field"]) if parent else v
            return {"text": name, "href": f"/lightning/r/{target}/{v}/view"}
        if t == "currency":
            return {"text": money(v), "href": None}
        if t == "percent":
            return {"text": f"{float(v):.0f}%", "href": None}
        if t == "boolean":
            return {"text": "Yes" if v else "No", "href": None}
        if t == "url":
            return {"text": v, "href": v if str(v).startswith("http") else f"https://{v}"}
        if t == "email":
            return {"text": v, "href": f"mailto:{v}"}
        if field in ("CreatedDate", "LastModifiedDate", "SystemModstamp"):
            return {"text": v.replace("T", " ")[:16] + " UTC", "href": None}
        return {"text": v, "href": None}

    def record_title(obj: str, rec: dict) -> str:
        if obj == "Lead":
            return f"{rec.get('FirstName') or ''} {rec.get('LastName') or ''}".strip()
        return rec.get("Name") or rec["Id"]

    def ctx(request: Request, **kw) -> dict:
        return {"request": request, "objects": OBJECTS, "display": display, "title_of": record_title,
                "money": money, **kw}

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        opps = store.all("Opportunity")
        leads = store.all("Lead")
        open_opps = [o for o in opps if not o["StageName"].startswith("Closed")]
        won = [o for o in opps if o["StageName"] == "Closed Won"]
        stages = [s for s in STAGE_PROBABILITY if not s.startswith("Closed")]
        pipeline = [{"stage": s, "count": sum(1 for o in open_opps if o["StageName"] == s),
                     "amount": sum(o.get("Amount") or 0 for o in open_opps if o["StageName"] == s)}
                    for s in stages]
        peak = max([p["amount"] for p in pipeline] + [1])
        lead_status = [{"status": s, "count": sum(1 for lead in leads if lead["Status"] == s)}
                       for s in LEAD_STATUSES]
        recent = sorted([("Lead", r) for r in leads] + [("Opportunity", r) for r in opps]
                        + [("Account", r) for r in store.all("Account")],
                        key=lambda x: x[1]["SystemModstamp"], reverse=True)[:8]
        kpis = {
            "open_leads": sum(1 for lead in leads if not lead["Status"].startswith("Closed")),
            "accounts": len(store.all("Account")),
            "open_pipeline": sum(o.get("Amount") or 0 for o in open_opps),
            "weighted": sum((o.get("Amount") or 0) * (o.get("Probability") or 0) / 100 for o in open_opps),
            "won": sum(o.get("Amount") or 0 for o in won),
            "win_rate": (len(won) / max(1, sum(1 for o in opps if o["StageName"].startswith("Closed")))) * 100,
        }
        return TEMPLATES.TemplateResponse(request, "home.html", ctx(
            request, active="Home", pipeline=pipeline, peak=peak, lead_status=lead_status,
            recent=recent, kpis=kpis))

    @app.get("/lightning/o/{obj}/list", response_class=HTMLResponse)
    def list_view(request: Request, obj: str, q: str = "", sort: str | None = None, desc: bool = False):
        obj = obj_or_404(obj)
        rows = store.all(obj)
        if q:
            ql = q.lower()
            rows = [r for r in rows if any(ql in str(v).lower() for k, v in r.items()
                                           if k in OBJECTS[obj]["fields"] and v)]
        cols = OBJECTS[obj]["list_columns"]
        sort = sort if sort in cols else None
        if sort:
            rows.sort(key=lambda r: (r.get(sort) is None, r.get(sort) or ""), reverse=desc)
        else:
            rows.sort(key=lambda r: r["SystemModstamp"], reverse=True)
        return TEMPLATES.TemplateResponse(request, "list.html", ctx(
            request, active=obj, obj=obj, rows=rows, cols=cols, q=q, sort=sort, desc=desc))

    def form_payload(obj: str, form: Any, creating: bool) -> dict:
        payload: dict[str, Any] = {}
        for name, f in OBJECTS[obj]["fields"].items():
            if f.get("readonly"):
                continue
            if f["type"] == "boolean":
                payload[name] = name in form
                continue
            if name not in form:
                continue
            v = str(form.get(name)).strip()
            if v == "" and creating:
                continue
            payload[name] = v or None
        return payload

    def account_options() -> list[tuple[str, str]]:
        return sorted(((a["Id"], a["Name"]) for a in store.all("Account")), key=lambda x: x[1].lower())

    def render_form(request: Request, obj: str, rec: dict, errors: list[dict], record_id: str | None):
        editable = [(n, f) for n, f in OBJECTS[obj]["fields"].items() if not f.get("readonly")]
        return TEMPLATES.TemplateResponse(request, "form.html", ctx(
            request, active=obj, obj=obj, rec=rec, fields=editable, errors=errors,
            record_id=record_id, accounts=account_options()),
            status_code=400 if errors else 200)

    @app.get("/lightning/o/{obj}/new", response_class=HTMLResponse)
    def new_form(request: Request, obj: str):
        obj = obj_or_404(obj)
        defaults = {n: f.get("default") for n, f in OBJECTS[obj]["fields"].items() if "default" in f}
        if obj == "Opportunity":
            defaults.update({"StageName": "Prospecting",
                             "CloseDate": (date.today() + timedelta(days=30)).isoformat(),
                             "AccountId": request.query_params.get("AccountId")})
        return render_form(request, obj, defaults, [], None)

    @app.post("/lightning/o/{obj}/new", response_class=HTMLResponse)
    async def create_form(request: Request, obj: str):
        obj = obj_or_404(obj)
        form = await request.form()
        payload = form_payload(obj, form, creating=True)
        try:
            rec = store.insert(obj, payload)
        except ApiError as e:
            return render_form(request, obj, payload, e.body(), None)
        return RedirectResponse(f"/lightning/r/{obj}/{rec['Id']}/view?saved=1", status_code=303)

    @app.get("/lightning/r/{obj}/{record_id}/view", response_class=HTMLResponse)
    def record_view(request: Request, obj: str, record_id: str):
        obj = obj_or_404(obj)
        rec = store.get(obj, record_id)
        if rec is None:
            return HTMLResponse("<h1>Record not found</h1><p><a href='/'>Home</a></p>", status_code=404)
        related: list[dict] = []
        if obj == "Account":
            related.append({"obj": "Opportunity", "rows": [o for o in store.all("Opportunity")
                                                         if o.get("AccountId") == record_id]})
            related.append({"obj": "Lead", "rows": [x for x in store.all("Lead")
                                                  if x.get("ConvertedAccountId") == record_id]})
        stages = list(STAGE_PROBABILITY) if obj == "Opportunity" else LEAD_STATUSES if obj == "Lead" else []
        current = rec.get("StageName") if obj == "Opportunity" else rec.get("Status")
        return TEMPLATES.TemplateResponse(request, "record.html", ctx(
            request, active=obj, obj=obj, rec=rec, related=related, stages=stages, current=current,
            all_fields=list(OBJECTS[obj]["fields"]), saved=request.query_params.get("saved")))

    @app.get("/lightning/r/{obj}/{record_id}/edit", response_class=HTMLResponse)
    def edit_form(request: Request, obj: str, record_id: str):
        obj = obj_or_404(obj)
        rec = store.get(obj, record_id)
        if rec is None:
            return RedirectResponse(f"/lightning/o/{obj}/list", status_code=303)
        return render_form(request, obj, rec, [], record_id)

    @app.post("/lightning/r/{obj}/{record_id}/edit", response_class=HTMLResponse)
    async def save_edit(request: Request, obj: str, record_id: str):
        obj = obj_or_404(obj)
        form = await request.form()
        payload = form_payload(obj, form, creating=False)
        try:
            store.update(obj, record_id, payload)
        except ApiError as e:
            rec = {**(store.get(obj, record_id) or {}), **payload}
            return render_form(request, obj, rec, e.body(), record_id)
        return RedirectResponse(f"/lightning/r/{obj}/{record_id}/view?saved=1", status_code=303)

    @app.post("/lightning/r/{obj}/{record_id}/stage")
    async def set_stage(request: Request, obj: str, record_id: str):
        obj = obj_or_404(obj)
        form = await request.form()
        field = "StageName" if obj == "Opportunity" else "Status"
        try:
            store.update(obj, record_id, {field: form.get("value")})
        except ApiError:
            pass
        return RedirectResponse(f"/lightning/r/{obj}/{record_id}/view?saved=1", status_code=303)

    @app.post("/lightning/r/{obj}/{record_id}/delete")
    def delete_form(obj: str, record_id: str):
        obj = obj_or_404(obj)
        try:
            store.delete(obj, record_id)
        except ApiError:
            pass
        return RedirectResponse(f"/lightning/o/{obj}/list", status_code=303)

    @app.post("/lightning/r/{obj}/{record_id}/merge")
    async def merge_form(request: Request, obj: str, record_id: str):
        obj = obj_or_404(obj)
        form = await request.form()
        try:
            store.merge(obj, record_id, str(form.get("loser_id", "")).strip())
        except ApiError:
            pass
        return RedirectResponse(f"/lightning/r/{obj}/{record_id}/view?saved=1", status_code=303)

    @app.post("/lightning/r/Lead/{record_id}/convert")
    async def convert_lead(request: Request, record_id: str):
        lead = store.get("Lead", record_id)
        if lead is None or lead.get("IsConverted"):
            return RedirectResponse(f"/lightning/r/Lead/{record_id}/view", status_code=303)
        form = await request.form()
        account_name = (form.get("account_name") or lead["Company"]).strip()
        account = store.find_by("Account", "Name", account_name) or store.insert("Account", {
            "Name": account_name, "Industry": lead.get("Industry"), "Phone": lead.get("Phone"),
            "Type": "Prospect"})
        opp_id = None
        if form.get("create_opportunity"):
            opp = store.insert("Opportunity", {
                "Name": (form.get("opportunity_name") or f"{account_name} - New Business").strip(),
                "AccountId": account["Id"], "StageName": "Qualification",
                "CloseDate": (date.today() + timedelta(days=60)).isoformat(),
                "LeadSource": lead.get("LeadSource"), "Type": "New Business"})
            opp_id = opp["Id"]
        store.update("Lead", record_id, {
            "Status": "Closed - Converted", "IsConverted": True,
            "ConvertedAccountId": account["Id"], "ConvertedOpportunityId": opp_id}, allow_readonly=True)
        return RedirectResponse(f"/lightning/r/Account/{account['Id']}/view?saved=1", status_code=303)

    @app.get("/lightning/setup", response_class=HTMLResponse)
    def setup(request: Request):
        return TEMPLATES.TemplateResponse(request, "setup.html", ctx(
            request, active="Setup", faults=app.state.faults.snapshot(), log=store.recent_requests(40),
            client_id=app.state.client_id, active_tokens=sum(1 for t in app.state.tokens.values()
                                                             if t > time.time()),
            api_calls=app.state.api_calls, limit=DAILY_API_LIMIT, counts=store.counts(),
            base_url=str(request.base_url).rstrip("/")))

    @app.post("/lightning/setup/faults")
    async def setup_faults(request: Request):
        form = await request.form()
        app.state.faults.update(**{k: form.get(k) or 0 for k in
                                   ("rate_limit", "server_error", "commit_then_fail", "latency_ms")})
        return RedirectResponse("/lightning/setup", status_code=303)

    @app.post("/lightning/setup/revoke")
    def setup_revoke():
        app.state.tokens.clear()
        return RedirectResponse("/lightning/setup", status_code=303)

    @app.get("/lightning/search", response_class=HTMLResponse)
    def global_search(request: Request, q: str = ""):
        results = []
        if q:
            ql = q.lower()
            for obj in OBJECTS:
                for r in store.all(obj):
                    if any(ql in str(v).lower() for k, v in r.items() if k in OBJECTS[obj]["fields"] and v):
                        results.append((obj, r))
        return TEMPLATES.TemplateResponse(request, "search.html", ctx(
            request, active="", q=q, results=results[:100]))

    return app


def __getattr__(name: str):
    # `uvicorn salesforce_clone.main:app` builds the app lazily, so importing this
    # module (e.g. from tests) never touches the default database on disk.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)

# CRM Integration with Salesforce-Style APIs

A Forward Deployed Engineering portfolio project that synchronises leads, accounts and opportunities between a marketing platform, a Salesforce-style CRM and a canonical data store, without duplicates, without overwriting sales reps, and with every failure visible.

It ships two applications:

- **Forcefield CRM** (`salesforce_clone/`): a working Salesforce-style CRM built first, as the system of record. It has a Lightning-style web UI (leads, accounts, opportunities, pipeline, lead conversion) and a REST API that follows Salesforce conventions (OAuth client credentials, `/services/data/v59.0/sobjects`, SOQL with `nextRecordsUrl` pagination, upsert by external id, `REQUEST_LIMIT_EXCEEDED`, the list-of-errors JSON shape), plus fault injection.
- **CRM Sync Service** (`app/`): the integration. Adapters, canonical model, field mapping, retries with backoff, idempotent writes, incremental checkpoints, conflict review, reconciliation, metrics and an operator dashboard. On the `fde` branch it also has three AI features: document intake, an "Ask the CRM" assistant and a conflict-triage agent.

**Production branch.** Every gap from the production review is closed, or listed as needing the customer, in [`docs/production-readiness.md`](docs/production-readiness.md). The changes: the clone now behaves like a real Salesforce org (duplicate and validation rules, daily API allocation, merges, composite writes); identity matching for existing leads; consent; deletes and merges; cluster-wide run locking; Cloud Run Jobs; IAP and per-user operators; CSRF; erasure and retention; migrations; Terraform for staging and prod; alerts; load and browser tests; and runbooks.

**The full 7-stage FDE workflow** (discovery → prototyping → integration → RAG → agents → evals → Google Cloud deployment) is mapped stage by stage in [`docs/fde-workflow.md`](docs/fde-workflow.md). To deploy the pilot on Google Cloud, follow [`docs/gcp-pilot.md`](docs/gcp-pilot.md).

![Sync dashboard after a day-2 run with two conflicts waiting for review](screenshots/03-conflict-review.png)

## Business problem

Northwind Industrial Supply (fictional) moves marketing leads into its CRM with a weekly CSV import. Leads reach reps up to a week late, the same person becomes two leads, the import overwrites phone numbers reps corrected, new campaign sources silently disappear, and the nightly warehouse export dies when the CRM throttles it. Full discovery notes: [`docs/01-discovery.md`](docs/01-discovery.md).

**New here?** Start with [`docs/project-workflow.md`](docs/project-workflow.md): it follows each request through the system and explains how the FDE approach solved each customer problem.

## Outcome

One service replaces the weekly import and the nightly export. It writes each marketing lead once, keyed by a stable external id, pulls only what changed in the CRM, never writes a field sales owns, and hands genuine conflicts to a person. Optimised metrics: **sync success rate, records reconciled, retry rate, conflict rate.**

## Users

| User | Needs | Gets |
|---|---|---|
| Sales rep | Fresh leads; edits that stay edited | Leads in the CRM within one sync interval; reps' changes are never overwritten |
| RevOps operator | Visibility and a place to fix exceptions | Dashboard: runs, metrics, conflict queue, exceptions with reasons, unmapped fields |
| Data / security | Reliable feed; access control; audit | Incremental canonical store, reconciliation, secrets in env, API key + operator login, correlation ids end to end |

## Architecture

```mermaid
flowchart LR
  MK[Marketing export] --> MKA[Marketing adapter]
  subgraph Sync["CRM Sync Service :8000"]
    MKA --> ENG[Sync engine]
    ENG <--> MAP[Mapping] <--> CM[Canonical model]
    ENG <--> SFA[Salesforce adapter<br/>OAuth · retries · pagination]
    ENG <--> DB[(canonical records · checkpoints ·<br/>ledger · runs · conflicts · exceptions)]
    UI[API + dashboard] --> ENG
  end
  SFA <-->|REST + Bearer + X-Correlation-ID| CRM[Forcefield CRM :8001<br/>REST API + web UI]
```

More diagrams (outbound sequence with a lost response, the conflict rule, deployment): [`docs/architecture.md`](docs/architecture.md).

## Features

**Integration**
- Canonical model defined first (`app/models/canonical.py`); connectors map to and from it.
- One adapter interface: `authenticate`, `health_check`, `fetch_changes`, `get_by_external_id`, `upsert`, `list_ids`.
- Outbound: validate → de-duplicate by email → per-field ownership check → upsert by `External_Id__c` with an `Idempotency-Key`.
- Inbound: `SystemModstamp >=` checkpoint per entity, paginated, content-hashed so re-reads write nothing.
- Retries: capped exponential backoff with full jitter on 429, 5xx, timeouts and Salesforce's `403 REQUEST_LIMIT_EXCEEDED`; `Retry-After` honoured; one silent re-auth on `401 INVALID_SESSION_ID`; validation errors never retried.
- Conflicts: if a person changed a field in the CRM after the last sync and marketing changed it too, the CRM value is kept and the conflict is queued. *Keep CRM* or *Use marketing*; the decision sticks.
- Records deleted in the CRM are never resurrected.
- Unmapped fields and values are logged, not dropped.
- Reconciliation compares every CRM id and modstamp with the canonical store.

**AI features (stages 2, 4, 5)**: offline rules by default, Gemini on Vertex AI with `LLM_PROVIDER=vertex`
- *Document intake*: badge scans, business cards, email signatures and web inquiries become leads. Each field gets a confidence score, and every value must appear in the document (a grounding check against hallucination). Uncertain extractions and possible duplicates go to a review queue; accepted ones flow through the normal sync.
- *Ask the CRM*: plain-language questions over synced records, with citations. Role-based access is applied before retrieval (admin, sales, marketing: leads only, analyst: no email or phone). Invented citations are dropped, unanswerable questions are refused, and every question is audit-logged.
- *Conflict-triage agent*: read-only tools plus memory of past operator decisions produce a proposal with rationale and evidence. Only an operator approval executes it.

**Forcefield CRM**
- Home dashboard (pipeline by stage, weighted pipeline, win rate), list views with search and sort, record pages with stage path, create/edit with server-side validation, related lists, global search, lead conversion.
- Setup page: connected-app details, session revocation, fault injection (rate limit, 503, commit-then-fail, latency) and an API log with correlation ids.

## Demo

60–90 second script: [`docs/demo-script.md`](docs/demo-script.md).

| | |
|---|---|
| ![CRM home](screenshots/01-crm-home.png) | ![Dashboard after a faulty sync](screenshots/02-dashboard-after-sync.png) |
| Forcefield CRM home (system of record) | Day-1 sync under injected faults: all retries recovered |
| ![CRM setup and API log](screenshots/04-crm-setup-api-log.png) | ![Run detail](screenshots/05-run-detail.png) |
| Fault injection and API log with correlation ids | Per-run evidence: counters, per-entity detail, exceptions |
| ![Document intake](screenshots/07-document-intake.png) | ![Ask the CRM](screenshots/08-ask-the-crm.png) |
| Stage 2: documents become leads; uncertain ones wait for review | Stage 4: grounded answers with citations, per-role access, audit log |
| ![Conflict agent](screenshots/09-conflict-agent.png) | |
| Stage 5: agent proposals with evidence, approved by a person | |

Regenerate screenshots with `python scripts/capture_screenshots.py` (needs Playwright).

## Setup

Python 3.11+.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install --upgrade pip
pip install --require-hashes -r requirements-dev.txt
cp .env.example .env               # set FORCEFIELD_CLIENT_SECRET, CRM_CLIENT_SECRET (same value), SYNC_API_KEY
python -m app.cli hash-password    # then OPERATOR_USERS=yourname:<hash> in .env
```

Run the two apps in separate terminals:

```bash
uvicorn salesforce_clone.main:app --port 8001     # CRM: http://localhost:8001
python -m app.cli migrate
uvicorn app.main:app --port 8000                  # dashboard: http://localhost:8000 (your operator account)
```

Optional AI with Gemini on Vertex AI: set `LLM_PROVIDER=vertex`, `GOOGLE_CLOUD_PROJECT`, `VERTEX_MODEL`, and `GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token)`.

Or with Docker:

```bash
docker compose up --build          # reads secrets from .env
python -m app.cli smoke            # health, primary workflow, failure path, auth check
```

`make crm`, `make sync`, `make test`, `make eval`, `make smoke` are shortcuts.

## API and workflow

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /health` | none | liveness only (no dependency calls) |
| `GET /ready` | none | cached dependency check, booleans only |
| `GET /metrics` | metrics token or admin key | Prometheus metrics |
| `POST /api/privacy/erase` | `X-API-Key` | data-subject erasure with suppression |
| `POST /api/sync/run` `{"direction": "both", "wait": false}` | `X-API-Key` | start a sync: `202` + run id (one run at a time) |
| `POST /api/sync/reconcile` | `X-API-Key` | compare canonical store with the CRM |
| `GET /api/metrics` | `X-API-Key` | success, retry and conflict rates; reconciliation |
| `GET /api/sync/runs`, `/api/sync/runs/{id}` | `X-API-Key` | run history and per-run exceptions |
| `GET /api/conflicts`, `POST /api/conflicts/{id}/resolve` `{"resolution": "keep_crm"}` | `X-API-Key` | conflict queue |
| `GET /api/exceptions`, `/api/unmapped`, `/api/checkpoints`, `/api/records/{entity}` | `X-API-Key` | operations views |

CLI: `python -m app.cli sync --direction both --source sample_data/marketing_leads_day2.json`, `reconcile`, `metrics`, `smoke`.

## Tests

```bash
pytest -q                 # 130 tests, no network, no credentials
pytest -m e2e             # browser end-to-end tests (Playwright)
python scripts/loadtest.py --leads 20000
TEST_DATABASE_URL=postgresql://... pytest -q   # the same suite on PostgreSQL (CI does both)
python -m evals.replay    # sync replay harness with quality gates
python -m evals.ai_evals  # AI gates: extraction, assistant, agent (add LLM_PROVIDER=vertex to test Gemini)
```

| Checklist item | Tests |
|---|---|
| Happy path | `test_happy_path_both_directions` |
| Invalid or missing input | `test_invalid_and_duplicate_rows_are_explained`, mapping tests, `test_invalid_input_is_rejected` |
| Boundary / edge cases | pagination, same-second checkpoint, deleted-in-CRM, converging edits |
| Dependency failure | `test_transient_faults_do_not_lose_or_duplicate_records`, `test_exhausted_retries_are_recorded_and_recovered_next_run`, connector retry tests, degraded health |
| Authorization failure | `test_api_requires_key`, `test_dashboard_requires_operator_login`, `test_auth_failure_fails_the_run_cleanly`, session revocation |
| Duplicate / retry behaviour | commit-then-fail faults, idempotency-key replay, `test_rerun_is_idempotent_and_makes_no_writes` |
| Regression found while building | `tests/test_regression_checkpoint.py` ([postmortem](docs/postmortem-checkpoint-skip.md)) |

Contract tests (`tests/test_connector_contract.py`) replay recorded CRM responses from `mocks/recorded/` through `httpx.MockTransport`. Re-record with `python scripts/record_fixtures.py`, or against a real sandbox before go-live.

## Metrics

**Simulated portfolio metrics** from `python -m evals.replay`: synthetic data, in-process CRM, 3 seeds per scenario, worst case shown for correctness metrics. The story replayed is day-1 export → two reps edit phones → day-2 export → reconcile. Full table: [`evals/results.md`](evals/results.md).

| Scenario | Injected faults | Sync success | Reconciled | Retry rate | Conflicts found (expected 2) | Duplicates | Rep edits overwritten |
|---|---|---|---|---|---|---|---|
| clean | none | 100% | 100% | 0% | 2, no false positives | 0 | 0 |
| flaky 10% | throttling + 503s | 100% | 100% | 12.9% | 2, no false positives | 0 | 0 |
| flaky 30% | throttling + 503s + lost responses | 100% | 100% | 26.5% | 2, no false positives | 0 | 0 |
| lost writes | 30% of writes commit but return 503 | 100% | 100% | 20.1% | 2, no false positives | 0 | 0 |

AI evaluation results (offline reasoner, synthetic data): [`evals/ai_results.md`](evals/ai_results.md). Extraction field precision and recall 100% on 13 documents, with 0 hallucinated values and the prompt injection ignored. Assistant hit rate 100%, citations always valid, unanswerable questions refused, 0 access-control or personal-data leaks. Agent agreement 4/4 with the documented operator policy, and 0 writes without approval. Rerun with `LLM_PROVIDER=vertex` before turning the AI features on for real users.

Baseline vs target (baselines are assumptions from synthetic discovery interviews): see [`docs/01-discovery.md#success-metrics`](docs/01-discovery.md#success-metrics). An unchanged re-run makes zero write calls, so steady-state API usage scales with change volume, not data volume.

## Security

- Secrets only in environment variables; `.env.example` holds placeholders; `.env` is git-ignored.
- `/api/*` needs `X-API-Key`; the dashboard needs HTTP Basic with the same key; with no key configured, protected endpoints are disabled (503), not open.
- All external input validated: marketing rows against the canonical model, CRM records on the way in, request bodies by pydantic, export file names against a pattern (no path traversal).
- Logs are JSON with run ids, record ids, status codes and timings; never names, emails or phones.
- `X-Correlation-ID` flows from the API request to the CRM and is stored with each run and in the CRM's API log.
- Writes are idempotent; sales-owned fields are never written.
- Container runs as a non-root user with a health check.

Demo-grade parts and the production plan: [`docs/production.md`](docs/production.md).

## Trade-offs

- **Polling over webhooks.** Simpler to operate and meets a 15-minute latency target at this volume; Salesforce Change Data Capture is the upgrade path.
- **Per-record REST calls over Bulk API.** Clear error handling per record for v1; the adapter is the only place that changes when volume demands Composite or Bulk API.
- **Field ownership over last-write-wins.** Slightly more machinery, but it is the only rule that keeps reps' trust.
- **SQLite.** Zero-setup demo; the storage layer is isolated for PostgreSQL.
- **Inclusive checkpoint.** Re-reads a few records every run, in exchange for never missing one.

## FDE workflow and Google Cloud pilot

- How all seven FDE stages map onto this repo, and why the first version stopped short: [`docs/fde-workflow.md`](docs/fde-workflow.md)
- Deploying the pilot on Google Cloud (Cloud Run, Cloud SQL, Secret Manager, Vertex AI, Cloud Scheduler, Cloud Build): [`docs/gcp-pilot.md`](docs/gcp-pilot.md) and [`deploy/gcp/`](deploy/gcp)
- Production on Google Cloud with Terraform (staging and prod, IAP, Cloud Run Jobs, alerts): [`infra/terraform/`](infra/terraform)
- Operating it: [`docs/runbooks/`](docs/runbooks), [`docs/slo.md`](docs/slo.md), [`docs/launch-plan.md`](docs/launch-plan.md), [`docs/security-review.md`](docs/security-review.md), [`docs/loadtest-results.md`](docs/loadtest-results.md)

## Repository layout

```text
salesforce_clone/   Forcefield CRM: schema, store, SOQL, faults, REST API, web UI
app/
  ai/              stage 2 intake, stage 4 assistant, stage 5 agent, LLM providers
  auth/ connectors/ models/ storage/ sync/   sync service by concern
  main.py          FastAPI app and dashboard
  cli.py           init-db, sync, reconcile, metrics, smoke
tests/              unit, contract, integration, API, regression
mocks/recorded/     recorded CRM responses for contract tests
evals/              sync replay harness and AI evals, results, baseline
deploy/gcp/         Google Cloud pilot scripts (bootstrap → database → secrets → build → deploy → scheduler → smoke)
sample_data/        synthetic marketing exports (day 1, day 2) and labelled intake documents
scripts/            sample-data generator, fixture recorder, screenshot capture
docs/               discovery, architecture, demo script, production plan, postmortem
screenshots/
```

All data is synthetic. Forcefield CRM imitates the shape of Salesforce APIs for testing; it is not affiliated with Salesforce.

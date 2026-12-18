# Deploying the pilot on Google Cloud

This runbook takes the project from a laptop to a private pilot on Google Cloud in about an hour, most of it waiting for Cloud SQL. Every step is a script in [`deploy/gcp/`](../deploy/gcp) and is safe to rerun.

> **Production:** for staging and production use the Terraform in [`infra/terraform`](../infra/terraform) (IAP, Cloud Run Jobs, alerts). These scripts remain the quickest way to stand up a pilot.
>
> **Status:** the scripts are written against current `gcloud` commands but have not yet been run against a live project from this repository. Run them in a sandbox project first and fix anything your organisation's policies block (for example, org policies on service-account keys or allowed regions).

## What gets deployed

```mermaid
flowchart LR
  OP[Operator laptop] -->|gcloud run services proxy<br/>IAM + dashboard password| SYNC
  SCH[Cloud Scheduler<br/>every 15 min + nightly reconcile] -->|OIDC token + X-API-Key| SYNC
  subgraph GCP["Google Cloud project"]
    SYNC[Cloud Run: crm-sync<br/>API · dashboard · AI features]
    CRM[Cloud Run: forcefield-crm<br/>Salesforce-style CRM clone]
    SQL[(Cloud SQL<br/>PostgreSQL 16)]
    SM[Secret Manager]
    VX[Vertex AI<br/>Gemini]
    AR[Artifact Registry]
    LOG[Cloud Logging / Monitoring]
  end
  SYNC -->|ID token in X-Serverless-Authorization<br/>+ OAuth Bearer| CRM
  SYNC -->|unix socket| SQL
  SYNC -->|access token| VX
  SM -.secrets as env vars.-> SYNC
  SM -.-> CRM
  AR -.image.-> SYNC
  AR -.-> CRM
  SYNC --> LOG
  CRM --> LOG
```

| Component | Google Cloud service | Why |
|---|---|---|
| Sync service, dashboard, AI features | Cloud Run (private) | Scales to zero between runs; IAM in front of everything |
| CRM | Cloud Run (private, 1 instance) | Stand-in for the customer's Salesforce sandbox |
| Database | Cloud SQL for PostgreSQL 16 | Durable state: ledger, checkpoints, conflicts, audit logs |
| Secrets | Secret Manager | CRM client secret, API keys, database URL, never in the image or repo |
| LLM | Vertex AI (Gemini) | Document extraction, assistant answers, agent reasoning; data stays in your project |
| Schedules | Cloud Scheduler | Sync every 15 minutes, reconcile nightly |
| Images and CI/CD | Artifact Registry, Cloud Build | Tests and eval gates run before every deploy |
| Observability | Cloud Logging, Monitoring | JSON logs with correlation ids; alert policies below |

## Prerequisites

- A Google Cloud project with billing enabled, and the Owner role (or equivalent) for the setup.
- `gcloud` CLI, logged in (`gcloud auth login`), plus Python 3.11+ with `pip install -r requirements.txt` for the smoke test.
- Access to a Gemini model in Vertex AI in your chosen region. Model names change over time, so confirm which ones your project can use in the Vertex AI Model Garden and set `VERTEX_MODEL` to match. To run the pilot without Vertex AI, set `LLM_PROVIDER="offline"`.

## Step by step

```bash
git checkout fde
cd deploy/gcp
cp config.env.example config.env      # set PROJECT_ID, REGION, VERTEX_MODEL
```

| # | Command | What it does | Time |
|---|---|---|---|
| 1 | `./01-bootstrap.sh` | Enables APIs; creates the Artifact Registry repo; creates three service accounts (`crm-sync-sa`, `forcefield-sa`, `crm-scheduler-sa`); grants the sync service Cloud SQL client and Vertex AI user | 2 min |
| 2 | `./02-database.sh` | Creates Cloud SQL Postgres 16 (backups on, deletion protection on), the `crmsync` database and user; stores the connection URL in Secret Manager | 10–15 min |
| 3 | `./03-secrets.sh` | Generates the CRM client secret, the admin API key and one assistant key per role; grants each service account access to only the secrets it needs | 1 min |
| 4 | `./04-build.sh` | Builds the image with Cloud Build and pushes it to Artifact Registry | 3 min |
| 5 | `./05-deploy.sh` | Deploys both Cloud Run services as **private**, lets the sync service invoke the CRM, creates and runs the `init-db` job | 3 min |
| 6 | `./06-scheduler.sh` | Schedules the sync and retention **Cloud Run Jobs**; the scheduler calls the Run Admin API with its own identity, so no API key is stored | 1 min |
| 7 | `./07-smoke.sh` | Through an authenticated proxy: health, sync, failure path, auth check, document intake, assistant, agent | 1 min |

### Open the dashboard

```bash
gcloud run services proxy crm-sync --region=us-central1 --port=8080
# browser: http://localhost:8080   user: anything   sign in with the operator account created by 03-secrets.sh
```

The CRM UI works the same way: `gcloud run services proxy forcefield-crm --region=us-central1 --port=8081`.

### Run a first sync

From the dashboard click **Run sync now**, or trigger the scheduled job:

```bash
gcloud scheduler jobs run crm-sync-every-15m --location=us-central1
```

### Give pilot users access to the assistant

Each role has its own key in the `assistant-keys` secret (`key:role,key:role,...`). Assistant keys can only call `POST /api/assistant/ask`; they cannot run syncs or read other endpoints. Users also need `roles/run.invoker` on `crm-sync` to reach the private service:

```bash
gcloud run services add-iam-policy-binding crm-sync --region=us-central1 \
  --member=user:rep@example.com --role=roles/run.invoker
```

## Continuous delivery

`cloudbuild.yaml` runs the tests, the replay eval gates and the AI eval gates, then builds, pushes, migrates and rolls out the new image. A failed gate stops the deploy. Connect the GitHub repo in Cloud Build, then:

```bash
gcloud builds triggers create github --name=crm-pilot-fde --repo-owner=nolet7 --repo-name=app-integration \
  --branch-pattern='^fde$' --build-config=cloudbuild.yaml --region=us-central1
```

## Security posture

- **No public endpoints.** Both services use `--no-allow-unauthenticated`; every request needs a Google identity with `run.invoker`.
- **Two layers on the sync API:** Cloud Run IAM, then the app's own key (admin key, or role-scoped assistant keys).
- **Service-to-service auth:** the sync service gets a Google ID token from the metadata server and sends it in `X-Serverless-Authorization`, leaving the `Authorization` header to the CRM's own OAuth flow (the same as with a real Salesforce org).
- **Least privilege:** each service account gets only the roles and secrets it uses.
- **Secrets** live in Secret Manager and are injected as environment variables at start; scripts never print them.
- **Data stays in the project:** Vertex AI is called in your project and region; logs carry ids and outcomes, never names, emails or phone numbers.
- **Scheduled runs** start Cloud Run Jobs with the scheduler's own identity; no shared key is stored in the scheduler.

## Monitoring to set up in week 1

| Alert | Condition |
|---|---|
| Sync failing | Log-based metric on `"sync run finished"` with `status="failed"`, any occurrence |
| Success rate | `/api/metrics` → `window.sync_success_rate` < 0.99 (probe from Cloud Monitoring uptime check via the proxy, or log-based) |
| Conflicts piling up | open conflicts > 10, or older than 24 hours |
| Retry storm | `retry_rate` > 0.2 for an hour (CRM throttling) |
| AI spend | Vertex AI token counts from `rag_queries` and the `llm call` log lines |

## Costs (rough, check the pricing calculator)

The smallest Cloud SQL tier, one always-on Cloud Run instance for the CRM clone and a scale-to-zero sync service is a low monthly cost for a pilot. Vertex AI usage scales with documents processed, questions asked and conflicts triaged; each call logs its token counts so you can measure it. Run `./99-teardown.sh` when the pilot ends.

## From pilot to production

1. Replace `forcefield-crm` with the customer's Salesforce sandbox: set `CRM_BASE_URL` to the org's instance URL, remove `CRM_ID_TOKEN_AUDIENCE`, and store the connected app's credentials in `crm-client-secret`. Re-record `mocks/recorded/` against the sandbox and rerun the contract tests first.
2. Switch Salesforce auth to the JWT bearer flow with a key in Secret Manager.
3. Put the dashboard behind Identity-Aware Proxy (IAP) with Google Workspace SSO instead of the proxy and shared password.
4. Run `python -m evals.ai_evals` with `LLM_PROVIDER=vertex` on the customer's labelled documents and conflicts before turning the AI features on for them.
5. Move Cloud SQL to a larger tier with high availability, and use Bulk API 2.0 once volumes exceed a few thousand records per run.

See [`production.md`](production.md) for the full list.

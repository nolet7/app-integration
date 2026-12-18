# What I would change for production

> On the `production` branch most of this list is implemented. See [`production-readiness.md`](production-readiness.md)
> for each gap, its fix and evidence, and the items that need the customer.

The portfolio version is honest about being demo-grade in these places.

## Demo-grade today → production

| Area | Today | Production |
|---|---|---|
| CRM | Forcefield clone | Real Salesforce sandbox, then production org. Re-record `mocks/recorded/` against the sandbox and rerun the contract tests first. |
| CRM auth | OAuth client credentials, secret in env | Salesforce JWT bearer flow with a certificate in a secrets manager (Vault, AWS Secrets Manager); a dedicated integration user with a least-privilege permission set limited to Lead, Account, Opportunity. |
| Service auth | Cloud Run IAM + static API key (role-scoped keys for the assistant); HTTP Basic for the dashboard | OIDC SSO for the dashboard (role: operator vs viewer), short-lived service tokens for the scheduler, keys rotated automatically. |
| CRM clone UI | No login | Not deployed outside local/demo environments. |
| Storage | SQLite locally; PostgreSQL supported and used on Cloud SQL in the pilot (`fde` branch) | Versioned migrations (Alembic); the canonical store published to the warehouse (e.g. via CDC or a nightly snapshot). |
| Scheduling | Cloud Scheduler every 15 min + nightly reconcile in the pilot | Alerting on `failed` runs and on open conflicts older than 24 h (see `gcp-pilot.md`). |
| Concurrency | In-process lock | Database advisory lock so two replicas never run at once. |
| Volume | Per-record REST calls | Salesforce Composite API (up to 200 records per call) or Bulk API 2.0 above a few thousand records per run; the adapter interface already isolates this. |
| Deletes | Not propagated | `queryAll` with `IsDeleted = true` to mark canonical records deleted; retention policy agreed with finance. |
| Checkpoint overlap | `>=` on a one-second timestamp | Same, plus a small look-back window (e.g. 2 minutes) to absorb clock skew and long transactions on the CRM side. |
| Rate limits | Reactive backoff | Proactive budget: read `Sforce-Limit-Info`, slow down below a threshold, and pause before the daily limit. |
| Observability | JSON logs, dashboard | OpenTelemetry traces (the correlation id becomes the trace id), metrics exported to Prometheus/Datadog, alerts on success rate < 99% and retry rate > 20%. |
| PII | Not logged; stored in SQLite unencrypted | Encryption at rest, column-level access for email/phone, data-retention job, DPA review with security. |
| Mapping changes | Code change | Mapping config versioned and reviewed by RevOps; the unmapped panel becomes a ticket queue. |
| Conflict decisions | Stored in the ledger | Also written back as a CRM Task on the lead so the rep sees the decision. |

## Things that are already production-shaped

- Adapters behind interfaces, canonical model first.
- Idempotent writes, tested with lost-response faults.
- Field ownership so the integration cannot overwrite reps.
- Every rejected record has a reason; every unknown field or value is visible.
- Correlation ids from the API call through to the CRM's API log.
- Contract tests against recorded responses; replay evals as CI gates.
- Repeatable schema initialisation (`python -m app.cli init-db`) and a post-deploy smoke test (`python -m app.cli smoke`).

## AI features (fde branch)

| Area | Pilot | Production |
|---|---|---|
| Model | Gemini on Vertex AI, model set by `VERTEX_MODEL` | Pin a model version; rerun `evals/ai_evals.py` on every model change |
| Eval data | 13 synthetic documents, generated questions, 4 labelled conflicts | Customer-labelled sets (≥ 200 documents, real operator decisions), refreshed monthly |
| Retrieval | BM25 over record summaries, index rebuilt per question | Vertex AI embeddings + hybrid search; incremental index updates after each sync |
| Access control | Role per API key | Roles from SSO groups; record-level sharing rules mirrored from the CRM |
| Agent | Proposals only; operator approves each | Same, plus auto-approve only for proposals above a confidence threshold that the customer signs off, with weekly sampling |
| Cost | Token counts logged per call | Budgets and alerts per feature; cache answers for repeated questions |

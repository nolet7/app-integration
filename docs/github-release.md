# Publishing on GitHub

## Repository

- Name: `project-031-crm-integration-with-salesforce-style-apis`
- Description: *Syncs marketing leads into a Salesforce-style CRM and CRM data into a canonical store, with no duplicates, no overwritten rep edits, and every failure visible. Includes a working CRM clone.*
- Topics: `forward-deployed-engineer`, `systems-integration`, `fastapi`, `python`, `crm`, `portfolio-project`

## Commit sequence

```text
chore: bootstrap project-031-crm-integration-with-salesforce-style-apis
feat: add Forcefield CRM (Salesforce-style REST API and web UI)
feat: add canonical model, adapters and sample data
feat: implement outbound and inbound sync with retries and idempotency
feat: expose sync API and operator dashboard
test: cover happy path, failure, auth, retry and regression scenarios
feat: add metrics, reconciliation and replay evaluation
chore: add Docker, compose and CI
docs: add discovery, architecture, screenshots and demo instructions
```

```bash
git init
git add .
git commit -m "chore: initial portfolio version"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/project-031-crm-integration-with-salesforce-style-apis.git
git push -u origin main
```

## Issue to open

**Title:** Records saved in the checkpoint's second are skipped by incremental sync
**Body:** Salesforce `SystemModstamp` has one-second resolution. A strict `>` against the checkpoint misses records saved in the same second as the last record read. Reproduce with a frozen clock: run inbound, insert an account, run inbound again, reconcile → `missing: 1`. Proposed fix: inclusive `>=` with content hashing to make the overlap free.

## Pull request to open

**Title:** fix: inclusive incremental checkpoint with content-hash skip
**Body:**
- *Scope:* connector query uses `SystemModstamp >=`; engine hashes canonical content and skips unchanged writes; checkpoint advances to the highest processed modstamp even on partial failure.
- *Testing:* `tests/test_regression_checkpoint.py` (fails on `>`, passes on `>=`); full suite and `python -m evals.replay` green.
- *Screenshots:* dashboard reconciliation panel at 100%.
- *Trade-offs:* each run re-reads records from the checkpoint second; no extra writes. A look-back window is left for production.

## Release v1.0.0 notes

**What works**
- Forcefield CRM: Salesforce-style REST API (OAuth client credentials, sObject CRUD, upsert by external id, SOQL subset with pagination, Salesforce error shapes), web UI with pipeline, list/record views, lead conversion, fault injection and API log.
- CRM Sync Service: outbound marketing → CRM leads; inbound accounts, opportunities, leads → canonical store; retries with backoff and jitter; idempotent writes; field-ownership conflicts with human resolution; unmapped field/value log; reconciliation; metrics; operator dashboard; CLI; Docker; CI with eval gates.

**Intentionally out of scope**
- Real Salesforce credentials, Bulk/Composite API, delete propagation, webhooks/CDC, SSO, PostgreSQL. See `docs/production.md`.
- AI increments (document extraction, pipeline Q&A, triage agent). See `docs/fde-workflow.md`.

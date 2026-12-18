# Production readiness: gaps found in review, and how each was closed

The `production` branch closes the gaps found in the production review of the `fde` branch. Where a
gap depends on Salesforce behaviour, the Forcefield clone was first changed to behave like a real org, so
the fix is tested against the problem rather than assumed.

Status key: **Closed**: fixed and covered by tests in CI. **Closed, verify in env**: code and
infrastructure are done; it must be exercised once in the target environment. **Customer**: needs a
decision, access or data that only the customer can provide (checklist at the end).

## P0 blockers

| # | Gap | Fix | Evidence | Status |
|---|---|---|---|---|
| 1 | A crashed run was recorded as `success` | Any unexpected exception marks the run `failed`, records a `crash` exception, releases the lock and re-raises | `test_crash_is_recorded_as_failed_and_lock_released` | Closed |
| 2 | First sync would duplicate leads already in the CRM | Before creating, leads are looked up by email (batched). An existing lead with no external id is **adopted**: our id is stamped on it, and fields a person already filled become conflicts, not overwrites. A lead owned by another integration becomes an `(identity)` conflict. The clone now enforces Salesforce's standard duplicate rule (`DUPLICATES_DETECTED`) and a validation rule | `test_existing_leads_are_adopted_not_duplicated`, `test_person_owned_by_another_identity_is_flagged`, `test_duplicate_rule_blocks_same_email_case_insensitive` | Closed |
| 3 | Never tested against real Salesforce behaviour | The clone now emulates: duplicate rules, validation rules, the 24-hour API allocation (`TotalRequests`) separate from transient throttling, `queryAll` with deleted and merged records (`IsDeleted`, `MasterRecordId`), sObject Collections upsert (200 per call, per-record errors), the 200-record minimum query batch, case-insensitive SOQL text comparison. Contract fixtures were re-recorded | `tests/test_clone_realism.py`, `mocks/recorded/` | Closed for the clone; **Customer** for the real sandbox |
| 4 | Daily API limit was retried | `TotalRequests Limit exceeded` raises `ApiLimitExhausted`: no retries, run stops cleanly, resumes next run. A configurable budget (`CRM_API_BUDGET_FRACTION`, default 80%) stops runs before the limit, using `Sforce-Limit-Info` | `test_daily_limit_stops_immediately_without_retry`, `test_api_budget_stops_before_the_limit`, `test_daily_api_limit_stops_the_run_cleanly` | Closed |
| 5 | Overlapping runs across instances | Lease lock in the database (`locks` table): one run at a time across every instance and job; expired leases can be taken over; renewed while a run makes progress | `test_only_one_run_at_a_time_across_instances`, `test_expired_lease_can_be_taken_over`, `test_background_run_and_concurrency` | Closed |
| 6 | Marketing consent ignored | `consent_marketing=false` never creates a lead; for an existing lead it pushes only `HasOptedOutOfEmail=true` (an opt-out always wins over a rep edit). `REQUIRE_MARKETING_CONSENT=true` rejects contacts with no explicit consent (default in Terraform) | `test_consent_is_honoured`, `test_strict_consent_mode_rejects_unknown_consent` | Closed; **Customer** to confirm the legal rule |
| 7 | Sync ran inside a web request | Scheduled syncs run as **Cloud Run Jobs** (1-hour timeout) started by Cloud Scheduler with its own identity. Dashboard/API runs return `202` and run in the background (`wait=true` for scripts). Writes use composite upserts (20,000 leads: 316 API calls) | `test_background_run_and_concurrency`, `docs/loadtest-results.md`, `infra/terraform/run.tf` | Closed, verify in env |

## P1 security

| Gap | Fix | Evidence | Status |
|---|---|---|---|
| Dashboard CSRF | Double-submit CSRF token on every form (SameSite=Strict, HttpOnly cookie) plus an Origin check | `test_csrf_is_required_for_dashboard_actions`, e2e `test_forged_form_post_is_rejected` | Closed |
| No real user identity; shared password | Individual operator accounts with PBKDF2 hashes (`OPERATOR_USERS`, `python -m app.cli hash-password`), or Google IAP (`OPERATOR_AUTH=iap`: the signed `X-Goog-IAP-JWT-Assertion` is verified). Operator and viewer roles. Every decision is recorded against the authenticated name | `test_operator_identity_is_individual`, `test_iap_identity`, `test_viewer_can_read_but_not_change` | Closed |
| Health check burned API quota and leaked errors | `/health` = liveness (no dependencies); `/ready` = dependency check cached for 60 s, booleans only; details at `/api/health` (admin) | `test_health_checks_dependencies`, `test_health_reports_degraded_crm` | Closed |
| Clone admin endpoints open | `FORCEFIELD_ADMIN_KEY` protects `/admin/*`; optional `FORCEFIELD_UI_PASSWORD` for the UI; Terraform keeps the clone private (staging only) | `test_admin_and_ui_can_be_locked` | Closed |
| Static keys, no rotation, no rate limiting | `SYNC_API_KEYS` accepts several admin keys for rotation; per-key token-bucket rate limits on `/api/*` and the assistant; the scheduler no longer holds any key | `test_api_key_rotation`, `test_rate_limits` | Closed (limits are per instance) |
| Supply chain | Runtime and dev requirements locked with hashes (`--require-hashes`); multi-stage image without test tools, non-root UID; pip-audit, bandit and Trivy gates in CI; Dependabot for pip, Docker, Actions and Terraform | `.github/workflows/ci.yml`, `Dockerfile`, `docs/security-review.md` | Closed; pin the base image by digest at first release |
| Security headers | CSP, frame-ancestors none, nosniff, referrer policy, HSTS behind HTTPS | `test_security_headers` | Closed |
| SOQL built from stored data | The incremental checkpoint is validated before it goes into SOQL (found by bandit) | `test_malformed_checkpoint_is_never_interpolated` | Closed |

## P1 data and compliance

| Gap | Fix | Evidence | Status |
|---|---|---|---|
| Deletes and merges not propagated | Inbound uses `queryAll`; deleted records become tombstones (`is_deleted`, `merged_into`) in the canonical store; when a lead we own is merged, our external id moves to the surviving record so updates keep flowing | `test_deletes_and_merges_reach_the_canonical_store` | Closed |
| No right to erasure | `POST /api/privacy/erase` / `python -m app.cli erase`: removes the person from every table, optionally deletes the CRM lead, adds a hashed suppression entry so future exports cannot recreate them, logs only a hash | `test_erasure_removes_data_and_blocks_recreation` | Closed |
| Personal data kept forever | Retention job (daily Cloud Run Job) with per-table periods; assistant questions stored with emails and phones redacted | `test_retention`, `app/privacy.py` | Closed; **Customer** to confirm periods |
| Vertex AI data processing | Calls stay in the customer's project and region; token usage logged per feature | `docs/gcp-pilot.md` | **Customer** (DPA, region, retention settings) |
| No versioned migrations | `schema_migrations` with numbered migrations for SQLite and PostgreSQL; databases from earlier releases are adopted as version 1; migrations run as a separate job | `test_database_from_previous_release_is_migrated` | Closed |
| Backups never restore-tested | Cloud SQL PITR + 14 backups in Terraform; `deploy/gcp/dr-restore-test.sh` restores the latest backup to a scratch instance and verifies row counts; quarterly runbook | `docs/runbooks/restore-test.md` | Closed, verify in env |

## P1 scale and reliability

| Gap | Fix | Evidence | Status |
|---|---|---|---|
| Assistant rebuilt the index on every question | Index cached per role and data version | `test_index_is_built_once_per_data_version`; 20k records: 0.33 s build, 9 ms p50 | Closed |
| One shared DB connection | `psycopg_pool` connection pool for PostgreSQL; WAL mode for SQLite | full suite on PostgreSQL in CI | Closed |
| One API call per record | sObject Collections upsert (200/call); batched lookups by external id and email (100/query) | `test_writes_are_batched`; 26 leads = 1 write call | Closed |
| No retry budget or circuit breaker | Per-run retry budget and a consecutive-failure circuit breaker stop the run cleanly | `test_retry_budget_and_circuit_breaker` | Closed |
| Marketing data baked into the image | Landing zones: `dir:` folder or `gs://bucket/prefix` (Cloud Storage, created by Terraform); each export is processed once and kept for retry if any record failed | `tests/test_sources.py` | Closed |

## P2 AI quality

| Gap | Fix | Evidence | Status |
|---|---|---|---|
| Tiny, self-written eval sets | 61 labelled documents (13 hand-written + 48 generated layouts), 13 retrieval questions incl. paraphrases, 3 exact aggregation checks, 4 + 16 agent scenarios from a written policy matrix | `evals/ai_results.md` | Improved; real held-out data is **Customer** |
| Gemini path never run live | Unchanged: needs a GCP project with Vertex AI. The same gates run with `LLM_PROVIDER=vertex` | `evals/ai_evals.py` | **Customer** / first staging deploy |
| No prompt versioning, cost control | Versioned prompts recorded on every call; per-feature daily token budget with automatic fallback to the offline path | `test_token_budget_falls_back_to_offline` | Closed |
| No totals; keyword-only retrieval | Exact count/total answers computed from the store; synonym normalisation; optional hybrid retrieval with Vertex embeddings (cached per record) | `test_counts_and_totals_are_exact`, `test_hybrid_retrieval_finds_paraphrases_lexical_search_misses` | Closed |
| Assistant roles from keys only | IAP users get roles from `ASSISTANT_ROLE_MAP`; viewers cannot choose a role | `test_viewer_gets_mapped_role_not_chosen_role` | Closed; mirroring Salesforce sharing rules is future work |

## P2 operations

| Gap | Fix | Evidence | Status |
|---|---|---|---|
| No environments, no IaC | Terraform for staging and prod (`infra/terraform`), validated in CI | `infra/terraform/README.md` | Closed, verify in env |
| Alerts only documented | Log-based metrics and alert policies in Terraform (failed run, no success in 1 h, 5xx); Prometheus `/metrics`; Cloud Trace correlation in logs | `infra/terraform/monitoring.tf`, `test_metrics_endpoint` | Closed, verify in env |
| No load or browser tests | `scripts/loadtest.py` (20k leads; small version gates CI); Playwright e2e job | `docs/loadtest-results.md`, `tests/test_e2e.py` | Closed |
| No runbooks, SLOs, rollback, launch plan | `docs/runbooks/`, `docs/slo.md`, `docs/launch-plan.md` | | Closed |

## What only the customer can close

- [ ] Salesforce sandbox access: create `External_Id__c` (External ID, unique) on Lead, a connected app (JWT bearer), an integration user with a least-privilege permission set; re-record `mocks/recorded/` and run the contract tests
- [ ] Confirm the org's real duplicate and validation rules, record types and required fields
- [ ] Legal: marketing-consent rule, retention periods, Vertex AI data processing terms and region
- [ ] Labelled data: about 200 real documents and 50 past operator conflict decisions for the AI evals with `LLM_PROVIDER=vertex`
- [ ] Identity: Google Workspace groups for operators and viewers (IAP)
- [ ] People: named on-call owner, RevOps reviewers for the conflict queue, sign-off after user acceptance testing (`docs/launch-plan.md`)

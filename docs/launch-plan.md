# Launch plan

## 1. Staging with the clone (week 1)
- Apply Terraform for staging; run the `migrate` job; smoke test (`deploy/gcp/07-smoke.sh` or the e2e suite).
- Operators sign in through IAP; run the demo script end to end.

## 2. Salesforce sandbox (weeks 2–3)
- Customer creates `External_Id__c`, the connected app and the integration user (see
  `docs/production-readiness.md`, customer checklist).
- Point staging at the sandbox (`crm_base_url`), re-record contract fixtures, run the full suite.
- Load a copy of last month's marketing exports into the landing bucket; review adoption of existing
  leads, conflicts and exceptions with RevOps.
- Run `python -m evals.ai_evals` with `LLM_PROVIDER=vertex` on the customer's labelled documents.

## 3. User acceptance testing (week 4)
- RevOps works the conflict queue and the intake queue for a week; sales checks that no edits were lost.
- Sign-off criteria: SLOs met for 5 business days, zero duplicates, no open P1 issues.

## 4. Parallel run in production (weeks 5–6)
- Production runs **inbound only** at first: set the `run` job's arguments to
  `-m app.cli sync --direction inbound` (Terraform `local.jobs.run.args`) while the old CSV import
  continues; compare the canonical store with the warehouse export daily.
- Then enable outbound for one marketing source (webinars) while the CSV import continues for the rest.

## 5. Cutover (week 7)
- Stop the CSV import; enable all sources; watch the dashboard and alerts closely for the first week.
- Rollback: pause the scheduler (`deploy-and-rollback.md`) and resume the CSV import; the ledger makes
  a later restart safe.

## 6. Support
- On-call: named engineer per week (alerts go to `alert_email`).
- RevOps owns the conflict and intake queues (target: decided within 1 business day).
- Monthly review: SLOs, API usage, token spend, eval results on fresh labelled samples.

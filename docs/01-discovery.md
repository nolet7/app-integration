# Stage 1 — Customer discovery

> Fictional customer, synthetic interviews. Everything here is a realistic composite written for a portfolio project; no real company or person is described.

## The customer

**Northwind Industrial Supply** (fictional) sells MRO equipment to mid-size manufacturers. About 400 employees, 35 sales reps, a 3-person RevOps team, a 4-person marketing team. Sales lives in a Salesforce-style CRM. Marketing runs webinars, trade shows and paid campaigns from a separate marketing platform. Finance and the data team need a clean copy of accounts, opportunities and leads in the warehouse for pipeline reporting.

## The problem in one sentence

Leads, accounts and opportunities are moved between marketing, the CRM and the warehouse by hand once a week, so reps call stale leads, duplicates pile up, and nobody trusts the pipeline report.

## Discovery interviews (synthetic)

| Who | Role | What they said (paraphrased) |
|---|---|---|
| Dana, RevOps manager | Owns the CRM and the weekly import | "Every Monday I export a CSV from marketing, clean it in a spreadsheet and push it through the data loader. It takes most of the morning, and I still create duplicates when the same person signs up twice." |
| Luis, sales rep | Works leads in the CRM | "I fixed a phone number last week and Monday's import put the old one back. Now I keep my own notes outside the CRM." |
| Priya, marketing ops | Owns the marketing platform | "Half our webinar leads take a week to reach sales. By then they've gone cold. And when we add a new campaign source, it shows up in the CRM as blank." |
| Omar, data engineer | Owns the warehouse | "I pull a full CRM export nightly because I don't trust incremental. When the API throttles us, the job dies and the dashboard is empty in the morning." |
| Grace, security | Reviews integrations | "I need to know which credentials it uses, where they're stored, that it doesn't log customer data, and that every change is traceable." |

## Current workflow (as-is)

```mermaid
flowchart LR
  M[Marketing platform] -- weekly CSV export --> D[Dana's spreadsheet clean-up]
  D -- data loader import --> C[(CRM)]
  C -- nightly full export --> W[(Warehouse)]
  R[Sales reps] -- edit leads --> C
  D -. overwrites rep edits .-> C
  W -. fails on API throttling .-> X[Empty dashboard]
```

Pain points found:

1. **Latency** — a lead captured on Tuesday reaches a rep the following Monday.
2. **Manual effort** — about 3 hours a week of RevOps time on import and clean-up.
3. **Duplicates** — the same person exported twice (different marketing contact ids, email in different case) becomes two CRM leads.
4. **Lost edits** — the import overwrites fields that reps corrected in the CRM.
5. **Silent data loss** — new campaign source values and new fields have nowhere to go, so they disappear.
6. **Fragile pipeline** — the nightly full export fails on rate limits and has no retry or checkpoint.
7. **No audit trail** — nobody can say which import changed which record.

## Target workflow (to-be)

```mermaid
flowchart LR
  M[Marketing export] --> S[CRM Sync Service]
  S -- upsert by external id --> C[(CRM)]
  C -- incremental changes since checkpoint --> S
  S --> K[(Canonical store / warehouse feed)]
  S --> O[Operator dashboard: runs, metrics, conflicts, exceptions]
  R[Sales reps] -- edit leads --> C
  O -- human decision on conflicts --> S
```

## Requirements

**Functional**

| # | Requirement | Where it is met |
|---|---|---|
| F1 | Push new and changed marketing leads to the CRM without creating duplicates | `app/sync/engine.py` outbound, upsert on `External_Id__c` |
| F2 | Pull accounts, opportunities and leads from the CRM incrementally | inbound with `SystemModstamp` checkpoints |
| F3 | Never overwrite a field a rep changed; route it to a person | field ownership + conflict queue |
| F4 | Reject bad input with a reason instead of failing the batch | canonical model validation, exceptions table |
| F5 | Show what is unmapped instead of dropping it | `unmapped` table, dashboard panel |
| F6 | Prove the canonical copy matches the CRM | reconciliation |
| F7 | Operator can run, inspect and resolve from one screen | dashboard at `/` |

**Non-functional**

| # | Requirement | Where it is met |
|---|---|---|
| N1 | Survive throttling, 5xx and timeouts without losing or duplicating data | connector retries + idempotent writes; replay eval |
| N2 | Credentials only in environment variables | `.env.example`, `app/config.py` |
| N3 | No customer data in logs | structured logs carry ids and outcomes only |
| N4 | Every run traceable end to end | correlation id sent to the CRM and stored per run |
| N5 | Reproducible demo with no real credentials | CRM clone, synthetic data, recorded fixtures |

## Success metrics

Baselines are **assumptions taken from the synthetic interviews**, not measurements. Results come from the replay evaluation and are **simulated portfolio metrics**.

| Metric | Baseline (assumed) | Target | Result (simulated, `evals/results.md`) |
|---|---|---|---|
| Sync success rate | ~90% of weekly imports finish without manual fixes | ≥ 99% of valid records | 100% in all four fault scenarios, including 30% injected failures |
| Records reconciled | unknown (no check exists) | 100% after each run | 100% |
| Retry rate | n/a (no retries; job fails) | visible and bounded | 0% clean, 13–27% under injected faults, all recovered |
| Conflict rate | unknown (edits silently overwritten) | 100% of real conflicts detected, 0 false positives | 2 of 2 detected, 0 false positives (6.9% of day-2 records) |
| Duplicates created per run | ~2–3 per weekly import | 0 | 0, including 30% lost-response faults |
| Lead latency (capture → CRM) | up to 7 days | one sync interval (e.g. 15 min) | depends on schedule; one run takes well under a second on demo data |
| RevOps time on imports | ~3 h/week | < 15 min/week (conflict review only) | estimate; not measurable on synthetic data |

## Scope for v1

In: leads (outbound and inbound), accounts and opportunities (inbound), one marketing source, conflict review, metrics, Docker deployment.

Out (and why): writing accounts or opportunities back to the CRM (no owner for those changes yet), deletes propagated to the warehouse (needs a retention decision from finance), real-time webhooks (polling meets the latency target at this volume), SSO for the dashboard (API key and Basic auth for the pilot; OIDC is in `docs/production.md`).

## Risks

| Risk | Mitigation |
|---|---|
| CRM API limits during business hours | backoff with jitter, Retry-After, zero calls for unchanged records |
| Reps lose trust if the integration overwrites them | sales-owned fields are never written; conflicts go to a person |
| A new marketing field or source silently disappears | unmapped log on the dashboard |
| Response lost after a write commits → retry creates a duplicate | idempotent upsert by external id, tested with `commit_then_fail` faults |

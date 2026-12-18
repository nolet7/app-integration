# How the project works, and how the FDE approach solved the customer's problems

This document follows real requests through the system from start to finish, then explains how a Forward Deployed Engineer (FDE) turned each customer problem into a working fix. It is written for someone new to the project: a reviewer, an interviewer, or the customer's own team.

> The customer (Northwind Industrial Supply), the people and the data are fictional. Metrics are simulated on synthetic data.

---

## Part 1: The workflow, request by request

### The cast

| Who / what | Role |
|---|---|
| **Marketing platform** | Captures leads from webinars, trade shows and web forms; exports them as JSON |
| **Forcefield CRM** | The Salesforce-style CRM where sales reps work leads, accounts and opportunities (system of record) |
| **CRM Sync Service** | The integration this project builds; sits between the two and feeds the canonical store |
| **Canonical store** | A clean, vendor-neutral copy of CRM data for reporting and the warehouse |
| **RevOps operator** | Watches the sync dashboard and decides conflicts |
| **Sales rep** | Works leads in the CRM |

### The big picture

```mermaid
flowchart LR
  MK[Marketing export] -->|1. outbound| SYNC[CRM Sync Service]
  SYNC -->|upsert by external id| CRM[(Forcefield CRM)]
  REP[Sales rep] -->|edits leads| CRM
  CRM -->|2. inbound: only what changed| SYNC
  SYNC --> STORE[(Canonical store)]
  SYNC --> DASH[Operator dashboard]
  OP[RevOps operator] -->|runs syncs, resolves conflicts| DASH
```

A sync run can be started three ways, and all three do the same thing:

| Trigger | Who uses it | How |
|---|---|---|
| Dashboard button | RevOps operator | `http://localhost:8000` → **Run sync now** |
| API call | A scheduler (cron, Airflow) every 15 min | `POST /api/sync/run` with `X-API-Key` |
| Command line | Engineers, CI | `python -m app.cli sync --direction both` |

---

### Request 1: "A new webinar lead should reach sales"

Priya's team runs a webinar. Ada Park signs up. The next sync run picks her up.

```mermaid
sequenceDiagram
  autonumber
  participant OP as Operator / scheduler
  participant API as Sync API
  participant ENG as Sync engine
  participant MAP as Mapping + canonical model
  participant LED as Outbound ledger
  participant SFA as Salesforce adapter
  participant CRM as Forcefield CRM

  OP->>API: POST /api/sync/run (X-API-Key)
  API->>API: check key, assign correlation id
  API->>ENG: run("both")
  ENG->>MAP: map marketing row → canonical Lead
  MAP-->>ENG: valid (email lower-cased, name split, "webinar" → "Webinar")
  ENG->>ENG: de-duplicate the batch by email
  ENG->>LED: have we pushed MKT-1001 before?
  LED-->>ENG: no
  ENG->>SFA: upsert(Lead, MKT-1001, fields, Idempotency-Key)
  SFA->>CRM: POST /services/oauth2/token (first call only)
  SFA->>CRM: PATCH /sobjects/Lead/External_Id__c/MKT-1001
  CRM-->>SFA: 201 created
  ENG->>LED: remember what was pushed, field by field
  ENG-->>API: run summary + metrics
```

**What happens at each step, and why:**

1. **Authenticate the caller.** `/api/*` needs `X-API-Key`; the dashboard needs a password. Without a configured key, the endpoints refuse to run rather than run open.
2. **Assign a correlation id.** It is attached to every log line and sent to the CRM, so one id traces the run across both systems (visible on the CRM's Setup → API log).
3. **Validate and map to the canonical model.** The marketing row is turned into a canonical `Lead`. Bad rows (no company, bad email, no name) are rejected with a reason and never reach the CRM.
4. **Translate values.** Marketing says `webinar`; the CRM picklist says `Webinar`. Unknown values such as `linkedin-ad` become `Other` and are listed on the dashboard instead of disappearing.
5. **De-duplicate.** The same person exported twice (different contact ids, same email in a different case) is merged, and the newest row wins.
6. **Check the ledger.** If nothing changed since the last push, the record is skipped with **zero API calls**.
7. **Upsert by external id.** `MKT-1001` is the stable key. Sending the same write twice can never create two leads.
8. **Record what was pushed.** The ledger stores each field's last pushed value, which is how later conflicts are detected.

**Result:** Ada is in the CRM in one sync interval instead of up to a week, exactly once.

---

### Request 2: "The CRM is failing. Don't lose or duplicate anything"

Monday morning: the CRM is throttling API calls, a server is flaky, and some writes succeed but their responses get lost.

```mermaid
flowchart TD
  A[Adapter sends request] --> B{Response}
  B -->|2xx| OK[Done]
  B -->|401 session expired| R[Get a new token once, resend immediately]
  R --> A
  B -->|403 REQUEST_LIMIT_EXCEEDED / 429| W[Wait: Retry-After or backoff with jitter]
  B -->|500, 502, 503, 504, timeout| W
  W --> C{Attempts left?}
  C -->|yes| A
  C -->|no| F[Record exception, leave ledger unchanged, run = partial]
  B -->|400 validation error| V[Do not retry; record the CRM's error code]
```

The dangerous case is a **lost response**: the CRM saved the lead, but the reply never arrived, so the adapter retries. Because every write is an upsert on `External_Id__c`, the retry finds the existing lead and updates it (no change) instead of creating a second one. The `Idempotency-Key` header adds a second layer of protection for CRMs that support it.

If retries run out, the ledger is not updated, so the **next run simply tries again**. Nothing is lost, and the failure is visible on the dashboard with the CRM's own error code.

**You can demo this live:** CRM → Setup → Fault injection. Set rate limit 0.15, server error 0.10, commit-then-fail 0.05, then run a sync.

---

### Request 3: "A rep fixed a phone number. Don't undo it"

Luis corrects Ada's phone number in the CRM. The next day, marketing's export also changes her phone number to something else.

```mermaid
flowchart TD
  S[New marketing value] --> Q1{Did marketing change this field<br/>since our last push?}
  Q1 -- no --> N[Leave it alone]
  Q1 -- yes --> Q2{Does the CRM still hold<br/>the value we last pushed?}
  Q2 -- yes, nobody touched it --> W[Write the new value]
  Q2 -- no, a person edited it --> Q3{Does the CRM value already<br/>equal the new value?}
  Q3 -- yes --> AG[Both sides agree: mark as synced]
  Q3 -- no --> C[Keep the rep's value.<br/>Open a conflict for a person to decide.]
```

Two rules make this safe:

- **Field ownership.** The integration only ever writes fields marketing owns (name, company, title, email, phone, source). Sales-owned fields (`Status`, `Rating`) are never sent, so a rep's pipeline work cannot be undone.
- **Detect, don't guess.** When both sides changed the same field, the system does not pick a winner. The conflict appears in the dashboard's **Conflict review** panel showing the CRM value, the marketing value and the last synced value.

The operator clicks **Keep CRM** or **Use marketing**. The decision is saved in the ledger, so the same conflict is not raised again on the next run.

---

### Request 4: "Give the warehouse a reliable copy of the CRM"

Omar's nightly full export used to fail under throttling. Inbound sync replaces it.

```mermaid
sequenceDiagram
  participant ENG as Sync engine
  participant CP as Checkpoints
  participant CRM as Forcefield CRM
  participant ST as Canonical store
  ENG->>CP: last checkpoint for Account?
  CP-->>ENG: 2026-12-14T09:00:00.000+0000
  ENG->>CRM: SELECT ... WHERE SystemModstamp >= checkpoint ORDER BY SystemModstamp
  loop each page (nextRecordsUrl)
    CRM-->>ENG: records
    ENG->>ENG: map to canonical model, hash the content
    ENG->>ST: write only if the content changed
  end
  ENG->>CP: advance to the newest timestamp processed
```

- Only changed records are fetched, page by page.
- The comparison is `>=`, not `>`. CRM timestamps have one-second resolution, so `>` silently skipped records saved in the same second as the checkpoint. That bug is documented in [`postmortem-checkpoint-skip.md`](postmortem-checkpoint-skip.md) and guarded by a regression test.
- Records are written only if their content changed, so the overlap costs nothing.
- If the CRM fails mid-fetch, the checkpoint still advances to the last record processed, so the next run continues from there.

---

### Request 5: "Prove it's correct"

The operator clicks **Reconcile with CRM** (or calls `POST /api/sync/reconcile`). Every CRM record id and timestamp is compared with the canonical store:

| Result | Meaning |
|---|---|
| matched | identical in both |
| stale | in both, but the CRM has a newer version (the next inbound run fixes it) |
| missing | in the CRM, not yet in the store |
| orphaned | in the store, deleted in the CRM |

The **Records reconciled** tile on the dashboard is this check expressed as a percentage.

---

### What the operator sees

The dashboard (`/`) answers the operator's daily questions on one screen:

| Question | Panel |
|---|---|
| Is the sync healthy? | Metric tiles: success rate, records reconciled, retry rate, conflict rate, open conflicts, run time |
| What happened in each run? | Recent runs table, with a detail page per run |
| What needs my decision? | Conflict review |
| What was rejected, and why? | Exceptions |
| What doesn't the mapping understand yet? | Unmapped fields & values |
| Where will the next run start? | Sync checkpoints |
| Does our copy match the CRM? | Last reconciliation |

---

### Requests 6–8 (fde branch): the AI features

| Request | Flow | Safety rails |
|---|---|---|
| "Here's a stack of badge scans from the trade show" | `POST /api/intake/documents` or the *Document intake* page → extract fields with confidence → ground every value in the text → validate → **accepted** (pushed on the next sync) or **needs review** | Missing or uncertain fields, values not found in the document, and possible duplicates of existing leads all go to review; a document is never processed twice |
| "Which deals are in negotiation and how big are they?" | `POST /api/assistant/ask` → role from the caller's key → index only what that role may see → BM25 retrieval → answer with `[id]` citations → audit log | No relevant records means a refusal; invented citations are dropped; marketing never sees accounts; analysts never see email or phone |
| "Help me clear the conflict queue" | `POST /api/agent/triage` → per conflict: `get_conflict`, `get_crm_record`, `get_source_record`, `get_past_decisions` → propose keep/use with confidence and rationale → operator approves or rejects | Tools are read-only; the only write is the existing resolve step, run on approval; invalid model output falls back to the policy reasoner |

All three use Gemini on Vertex AI when `LLM_PROVIDER=vertex`, and deterministic rules otherwise. See [`fde-workflow.md`](fde-workflow.md) for how they map to the seven FDE stages, and [`gcp-pilot.md`](gcp-pilot.md) for the Google Cloud deployment.

---

## Part 2: How the FDE approach solved the problems

An FDE does not start from the technology. They start from the customer's workflow, find where it breaks, and ship the smallest system that fixes it, with proof. This project followed the seven-stage workflow (see [`fde-workflow.md`](fde-workflow.md)).

### Step 1: Discover before building

The FDE interviewed the five people who touch the process ([`01-discovery.md`](01-discovery.md)) and mapped the as-is workflow. The interviews turned vague complaints into specific, testable problems:

| What people said | The real problem underneath |
|---|---|
| "Webinar leads take a week to reach sales." | Weekly manual batch → latency |
| "I spend Monday morning on the import." | Manual work → cost, and errors |
| "The same person shows up twice." | No stable identity across systems → duplicates |
| "The import put my old phone number back." | Last-write-wins → reps' edits destroyed |
| "New campaign sources show up blank." | Rigid mapping → silent data loss |
| "When the API throttles us, the dashboard is empty." | No retry, no checkpoint → fragile pipeline |
| "I need to know what changed and with which credentials." | No audit trail, unclear access |

### Step 2: Turn each problem into a design decision, and prove it

| Customer problem | FDE decision | Where it lives | Proof |
|---|---|---|---|
| Leads arrive a week late | Automated sync, runnable every 15 minutes; unchanged records cost zero API calls, so frequent runs are cheap | `app/sync/engine.py`, `POST /api/sync/run` | `test_rerun_is_idempotent_and_makes_no_writes` |
| 3 h/week of manual import | The operator's job shrinks to reviewing conflicts and exceptions on one screen | dashboard (`app/templates/dashboard.html`) | Screenshots `02`, `03` |
| Duplicates | Stable external id (`MKT-<contact_id>`), upsert instead of insert, batch de-duplication by email | `app/sync/mapping.py`, `SalesforceAdapter.upsert` | 0 duplicates in every eval scenario, including 30% lost responses |
| Reps' edits overwritten | Field ownership plus a per-field ledger; conflicts go to a person | `_push_lead` in `engine.py` | `test_conflicts_are_detected_and_nothing_is_overwritten`; eval: 0 rep edits overwritten |
| New values or fields disappear | Unmapped fields and values are logged and shown; safe defaults are used | `unmapped` table, dashboard panel | `test_unmapped_fields_and_values_are_logged` |
| Pipeline dies on throttling | Retries with capped exponential backoff and jitter, `Retry-After`, silent re-auth, checkpoints | `app/connectors/salesforce.py` | Connector contract tests; 100% success at 30% injected faults |
| Bad data breaks the batch | Validate against the canonical model first; reject the row, not the run | `app/models/canonical.py` | `test_invalid_and_duplicate_rows_are_explained` |
| Silent gaps in the warehouse copy | Inclusive checkpoint, content hashing, reconciliation as a first-class metric | inbound sync, `reconcile()` | `tests/test_regression_checkpoint.py` |
| No audit trail or access control | Correlation ids end to end, per-run records, JSON logs without personal data, API key and operator login, secrets only in env | `app/observability.py`, `app/main.py` | `test_correlation_id_reaches_the_crm`, `test_api_requires_key` |

### Step 3: Build the customer's world first

A real Salesforce org needs credentials that a portfolio reviewer does not have. Instead of faking the integration, the FDE built **Forcefield CRM**, a CRM clone that behaves like Salesforce where it matters: OAuth tokens that expire, `REQUEST_LIMIT_EXCEEDED`, SOQL paging through `nextRecordsUrl`, upsert by external id, restricted picklists, and Salesforce's error format. It also has a real UI, so a rep's edit can be shown live, and a fault-injection panel, so failure handling can be shown on demand.

That makes the demo reproducible on any laptop, and the connector is written exactly as it would be for a real org. Going live becomes a configuration change plus re-recording the contract fixtures against a sandbox.

### Step 4: Measure, and gate on the measurements

The FDE agreed four success metrics with the customer: **sync success rate, records reconciled, retry rate, conflict rate**. A replay harness (`evals/replay.py`) runs the full two-day story under four failure levels, scores it against known ground truth, and fails CI if any gate is missed:

| Gate | Result (simulated) |
|---|---|
| Sync success rate ≥ 99% | 100% in all scenarios |
| Records reconciled = 100% | 100% |
| Duplicates created = 0 | 0 |
| Records lost = 0 | 0 |
| Conflicts: precision and recall = 100% | 2 of 2 found, 0 false positives |
| Rep edits overwritten = 0 | 0 |
| API calls don't grow > 10% over baseline | within budget |

### Step 5: Ship it so someone else can run it

- One command to run locally (`make crm`, `make sync`) or with Docker (`docker compose up`).
- Repeatable schema setup (`python -m app.cli init-db`) instead of manual database edits.
- A post-deploy smoke test (`python -m app.cli smoke`) checks health, the main workflow, one failure path and authentication.
- CI runs the tests, the eval gates, the Docker build and the smoke test on every push.

### Step 6: Be honest about what is demo-grade

[`production.md`](production.md) lists exactly what changes before a real deployment: JWT auth with a secrets manager, PostgreSQL, SSO for the dashboard, Bulk API for volume, delete propagation, proactive rate-limit budgeting and alerting. Saying this up front is part of the FDE job: the customer needs to know what they are getting.

---

## The one-minute version

> Northwind's marketing leads reached sales a week late through a manual import that created duplicates and overwrote reps' edits. I interviewed the people involved, mapped the workflow, and built a sync service that writes each lead once using a stable external id. It never touches fields sales owns, sends real conflicts to a person, and pulls only what changed from the CRM. To make it testable without real credentials, I built a Salesforce-style CRM clone with fault injection. Under 30% injected failures it still synced 100% of valid records with zero duplicates and zero overwritten edits, and CI blocks any change that breaks that.

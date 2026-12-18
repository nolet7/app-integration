# Architecture

## Components

```mermaid
flowchart LR
  subgraph Sources
    MK[Marketing export<br/>sample_data/*.json]
  end
  subgraph SyncService["CRM Sync Service (FastAPI, :8000)"]
    API[API + operator dashboard]
    ENG[Sync engine]
    MAP[Mapping layer]
    CM[Canonical model<br/>pydantic]
    SFA[Salesforce adapter<br/>OAuth, retries, pagination]
    MKA[Marketing adapter]
    DB[(SQLite: canonical records,<br/>checkpoints, ledger, runs,<br/>conflicts, exceptions, unmapped)]
  end
  subgraph CRM["Forcefield CRM (Salesforce-style clone, :8001)"]
    REST[REST API /services/data/v59.0]
    UI[Lightning-style web UI]
    CDB[(SQLite)]
  end
  MK --> MKA --> ENG
  API --> ENG
  ENG <--> MAP <--> CM
  ENG <--> SFA <-->|HTTPS + Bearer token<br/>X-Correlation-ID| REST
  ENG <--> DB
  REST --- CDB
  UI --- CDB
```

The engine depends only on the `CRMAdapter` and `SourceAdapter` interfaces (`app/connectors/base.py`). Pointing at a real Salesforce org means configuration, not code: the Forcefield clone speaks the same paths, auth flow, query language subset, pagination and error format.

## Outbound: marketing lead → CRM

```mermaid
sequenceDiagram
  participant E as Sync engine
  participant L as Outbound ledger
  participant A as Salesforce adapter
  participant C as CRM
  E->>E: validate + map to canonical Lead, dedupe batch by email
  E->>L: last pushed state for MKT-1004?
  alt source unchanged since last push
    E-->>E: skip (0 API calls)
  else source changed
    E->>A: get_by_external_id(MKT-1004)
    A->>C: GET /sobjects/Lead/External_Id__c/MKT-1004
    C-->>A: current record
    E->>E: per field: did a person change it since our push?
    alt a person changed it and values differ
      E->>L: open conflict, do not send this field
    end
    E->>A: upsert(non-conflicting fields, Idempotency-Key)
    A->>C: PATCH /sobjects/Lead/External_Id__c/MKT-1004
    C--xA: 503 (write committed, response lost)
    A->>A: backoff with jitter
    A->>C: PATCH (same payload, same key)
    C-->>A: 200 created=false (no duplicate)
    E->>L: record pushed values
  end
```

## Field ownership and conflict rule

The integration only writes fields marketing owns: `FirstName, LastName, Company, Title, Email, Phone, LeadSource`. Sales-owned fields (`Status`, `Rating`) are never sent, so it cannot undo a rep's work.

For each marketing-owned field, the ledger stores `{pushed, source}`: what we last wrote, and the source value it came from.

```mermaid
flowchart TD
  A[New source value s] --> B{s == ledger.source?}
  B -- yes --> Z[Nothing to do]
  B -- no --> C{CRM value == ledger.pushed?}
  C -- yes, nobody touched it --> W[Write s]
  C -- no, a person edited it --> D{CRM value == s?}
  D -- yes, sides agree --> Y[Record as synced, no write]
  D -- no --> X[Open conflict: keep CRM value until a person decides]
```

Resolving a conflict as **Use marketing** writes the value; **Keep CRM** records the decision in the ledger so the same conflict is not raised again on the next run.

## Inbound: CRM → canonical store

`SELECT <all describe fields> FROM <Object> WHERE SystemModstamp >= <checkpoint> ORDER BY SystemModstamp ASC`, followed through `nextRecordsUrl`. Each record is mapped to the canonical model and written only if its content hash changed. The checkpoint advances to the highest modstamp processed, even if the fetch fails part-way, because records arrive in order. The inclusive `>=` is deliberate (see `postmortem-checkpoint-skip.md`).

## Failure behaviour

| Condition | Behaviour |
|---|---|
| 401 `INVALID_SESSION_ID` | invalidate token, re-authenticate once, replay the call (not counted as a retry) |
| 403 `REQUEST_LIMIT_EXCEEDED`, 429 | retry with backoff; honour `Retry-After` |
| 408, 500, 502, 503, 504, timeouts, connection errors | retry with capped exponential backoff and full jitter (base 0.5 s, cap 8 s, 6 attempts by default) |
| 400 validation errors (`REQUIRED_FIELD_MISSING`, picklist, etc.) | not retried; recorded as an exception with the CRM's error code |
| Retries exhausted | record exception, mark run `partial`, leave the ledger untouched so the next run retries |
| Bad credentials | run `failed` with `AUTH_FAILED`; nothing else attempted |
| HTTP timeout | 10 s per request (`HTTP_TIMEOUT_SECONDS`) |
| Concurrent run requested | 409; one run at a time |

## Deployment

```mermaid
flowchart LR
  U[Operator browser] -->|Basic auth| S
  CI[Scheduler / CI / cron] -->|X-API-Key| S
  subgraph Docker host
    S[sync container :8000<br/>uvicorn app.main:app] -->|OAuth client credentials| F[forcefield container :8001]
    S --- V1[(volume: sync.db)]
    F --- V2[(volume: forcefield.db)]
  end
  S -->|JSON logs with correlation_id| LOG[stdout → log collector]
  F -->|API log with correlation_id| LOG
```

Telemetry boundary: logs contain run ids, record ids, HTTP status, error codes and timings, never names, emails or phone numbers.

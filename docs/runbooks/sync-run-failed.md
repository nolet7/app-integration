# A sync run failed

**Alert:** "a sync run failed" or "no successful run in 1 hour".

1. Open the dashboard (IAP URL) → **Recent runs** → the failed run → its exceptions. Or:
   `curl -H "X-API-Key: $KEY" https://<host>/api/sync/runs?limit=5`
2. Read `details.stopped_by` and the exception stage:

| Stage / code | Meaning | Action |
|---|---|---|
| `auth` / `AUTH_FAILED` | CRM credentials rejected | Check the connected app and integration user in Salesforce; rotate per [key-rotation.md](key-rotation.md) |
| `run_stopped` / `API_LIMIT_EXHAUSTED` or `API_BUDGET_REACHED` | Daily CRM API allocation (or our 80% budget) used | [api-limit.md](api-limit.md) |
| `run_stopped` / `CIRCUIT_OPEN` or `RETRY_BUDGET_EXHAUSTED` | The CRM kept failing | Check https://status.salesforce.com; runs resume by themselves when it recovers |
| `crash` / exception class | A bug or infrastructure fault | Logs by correlation id; if the database is unreachable check Cloud SQL; open an incident if it repeats |
| `source_fetch` | Landing bucket unreadable | Check the bucket, IAM, and that the export file is valid JSON |
| `inbound_fetch` | One object failed to read | Usually transient; the checkpoint was kept, the next run continues |

3. Nothing is lost when a run fails: the ledger only records successful writes and the checkpoint only
   advances past processed records. After fixing the cause, run once by hand:
   `gcloud run jobs execute crm-sync-prod-run --region us-central1 --wait`
4. If another run holds the lock after a crash, it expires by itself (`RUN_LOCK_TTL_SECONDS`, 15 min).

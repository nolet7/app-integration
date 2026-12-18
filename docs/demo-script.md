# Demo script (60–90 seconds)

Two terminals running `make crm` and `make sync`, two browser tabs: the CRM at http://localhost:8001 and the sync dashboard at http://localhost:8000 (user: anything, password: your `SYNC_API_KEY`).

Reset to a clean state first:

```bash
rm -rf data/ && make crm   # the CRM reseeds itself on an empty database
```

| Time | Show | Say |
|---|---|---|
| 0:00 | CRM home page | "Northwind's marketing leads reach sales a week late, through a manual CSV import that creates duplicates and overwrites reps' edits." |
| 0:08 | `sample_data/marketing_leads_day1.json` | "This is the marketing export: 31 contacts, with three invalid rows, two duplicates and campaign sources the CRM has never seen." |
| 0:15 | CRM Setup → set rate limit 0.15, server error 0.10, commit-then-fail 0.05 | "I'm making the CRM fail on purpose: throttling, 503s, and writes that succeed but lose their response." |
| 0:22 | Dashboard → Run sync (both, day 1) | "One run pushes leads by external id and pulls accounts, opportunities and leads incrementally." |
| 0:30 | Runs table, Exceptions, Unmapped panels | "26 leads written, 3 rejected with reasons, 2 duplicates merged. Every retry recovered. New source values went to *Other* and are flagged for mapping, not dropped." |
| 0:40 | CRM → Leads list, search `MKT-` | "No duplicates, even with lost responses, because every write is an upsert on a stable external id." |
| 0:47 | CRM → open lead MKT-1004 → Edit phone | "A rep fixes a phone number." |
| 0:52 | Dashboard → Run sync with `marketing_leads_day2.json` | "Next day's export changes that same phone." |
| 0:58 | Conflict review panel | "The integration noticed both sides changed, kept the rep's value and asked a person. Clean updates went through." |
| 1:05 | Click *Keep CRM*, then Reconcile | "The decision sticks on later runs. Reconciliation: every CRM record matches the canonical store." |
| 1:12 | Metric tiles | "Success rate, records reconciled, retry rate and conflict rate, on simulated data. Next step: a real sandbox, then a 15-minute schedule." |

## Screenshots to capture

1. `screenshots/01-crm-home.png` — CRM home with pipeline (problem state / system of record)
2. `screenshots/02-dashboard-after-sync.png` — metrics and runs after a faulty day-1 run (processing)
3. `screenshots/03-conflict-review.png` — conflict queue after day 2 (decision + exception path)
4. `screenshots/04-crm-setup-api-log.png` — fault injection and the API log with correlation ids (failure case)
5. `screenshots/05-run-detail.png` — per-run detail with exceptions (evidence)

`scripts/capture_screenshots.py` regenerates all five with Playwright.

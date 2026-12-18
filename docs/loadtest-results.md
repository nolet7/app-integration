# Load test results

`python scripts/loadtest.py --leads 20000` against the in-process Forcefield clone (Salesforce-style limits: 200-record minimum query batch, 200-record composite writes). Synthetic data; one CPU-bound process, so absolute times include the clone's own work.

| Step | Seconds | HTTP calls | Written | Unchanged | Failed | Records/s |
|---|---|---|---|---|---|---|
| initial load (20,000 new leads + CRM full read) | 16.92 | 316 | 40094 | 0 | 0 | 2369 |
| unchanged re-run | 0.96 | 3 | 0 | 21213 | 0 | 0 |
| incremental day (200 changed) | 1.53 | 6 | 400 | 21013 | 0 | 261 |
| reconciliation | 0.35 | - | - | 100.0% matched | - | - |

- Assistant index build (20,000+ records, sales role): 0.33s, then cached
- Assistant latency over 20 questions: p50 9 ms, max 21 ms
- Leads created in the CRM: 20,000 (expected 20,000; duplicates: 0)

"Unchanged" includes inbound records re-read from the checkpoint's second: in this test every record was written within a few seconds, so the overlap is large; in normal operation it is a handful of records.

What the numbers mean for a real org: the HTTP call count is what matters for Salesforce's daily API allocation. An unchanged re-run costs only the incremental reads; writes scale at 200 records per call. Above ~50k changed records per run, switch the write path to Bulk API 2.0 (see docs/production-readiness.md).

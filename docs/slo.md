# Service-level objectives

| SLO | Target | Measured by | Alert |
|---|---|---|---|
| Freshness: a marketing lead reaches the CRM | 95% within 30 minutes of export landing | run timestamps vs export time | no successful run in 1 h |
| Sync correctness | 99.5% of valid records per day written or correctly held | `crm_sync_success_rate` | failed run |
| Completeness | 100% of CRM records reconciled after the nightly run | `crm_sync_records_reconciled_ratio` | reconcile < 100% two nights running |
| No duplicates created | 0 per month | duplicate-rule rejections in exceptions | any `DUPLICATES_DETECTED` |
| Dashboard availability | 99.5% monthly (business hours) | Cloud Run 5xx, uptime check | 5xx alert |
| Conflict turnaround | 90% decided within 1 business day | `crm_sync_oldest_open_conflict_seconds` | > 1 day |

Error budget policy: if the freshness or correctness SLO is missed two weeks running, feature work
pauses until the cause is fixed.

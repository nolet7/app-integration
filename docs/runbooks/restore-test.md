# Quarterly restore test

Goal: prove the backups restore, and measure how long it takes (RTO).

```bash
deploy/gcp/dr-restore-test.sh crm-sync-prod-pg   # restores the latest backup into a scratch instance
```

The script creates `<instance>-restore-<date>`, restores the most recent backup, counts rows in the
key tables, prints the elapsed time, and deletes the scratch instance. Record the result and time in
the operations log. Point-in-time recovery to a specific minute:
`gcloud sql instances clone <instance> <new-name> --point-in-time "2026-12-18T09:00:00Z"`.

Targets: RPO ≤ 5 minutes (PITR), RTO ≤ 1 hour.

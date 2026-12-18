# Runbooks

| Alert / task | Runbook |
|---|---|
| A sync run failed / no successful run in 1 hour | [sync-run-failed.md](sync-run-failed.md) |
| CRM API limit reached | [api-limit.md](api-limit.md) |
| Conflict or review queue growing | [review-backlog.md](review-backlog.md) |
| 5xx from the sync service | [service-errors.md](service-errors.md) |
| Deploy and roll back | [deploy-and-rollback.md](deploy-and-rollback.md) |
| Quarterly restore test | [restore-test.md](restore-test.md) |
| Rotate keys and secrets | [key-rotation.md](key-rotation.md) |
| Data-subject erasure request | [erasure-request.md](erasure-request.md) |

Every run has a correlation id. Find all logs for a run in Cloud Logging with
`jsonPayload.correlation_id="<id>"`; the same id appears in the CRM's API log.

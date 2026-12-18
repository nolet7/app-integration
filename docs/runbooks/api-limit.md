# CRM API limit reached

Salesforce allocates a rolling 24-hour API budget per org, shared with every integration.
The sync stops at 80% of it (`CRM_API_BUDGET_FRACTION`) so other systems are not starved, and stops
immediately on `TotalRequests Limit exceeded`.

1. Check usage: Salesforce Setup → System Overview → API Requests, Last 24 Hours.
2. Find the biggest consumer (Setup → Event Monitoring / API usage report). If it is this integration:
   - an unusually large export (look at the run's `attempted` count), or
   - a loop: the same records written every run. Check `/api/metrics` → `skipped` should dominate.
3. Runs resume automatically when usage falls. Do **not** raise the budget fraction above 0.9 without
   agreeing with the Salesforce admin.
4. For a planned backfill above ~50k records, schedule it outside business hours and consider the
   Bulk API path (future work in `docs/production.md`).

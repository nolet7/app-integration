# Rotate keys and secrets

**Admin API key (zero downtime):**
1. Add the new key next to the old one: set `SYNC_API_KEYS=new,old` (Secret Manager → new version).
2. Deploy; move every caller to the new key.
3. Remove the old key, deploy again.

**Salesforce connected-app secret:** create the new secret in Salesforce, add it as a new version of
`crm-sync-<env>-crm-client-secret`, deploy (new instances pick it up), then revoke the old one.

**Database password:** `terraform taint random_password.db && terraform apply`; the URL secret gets a
new version and new instances use it. Old connections drain.

**Operator accounts (basic mode):** `python -m app.cli hash-password`, update `OPERATOR_USERS`.
With IAP, manage membership in the Google group instead.

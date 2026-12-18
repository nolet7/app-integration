# Production infrastructure (Terraform)

Two environments from one configuration:

| | staging | prod |
|---|---|---|
| CRM | Forcefield clone on Cloud Run (`crm_base_url = ""`) | the customer's Salesforce org |
| Cloud SQL | zonal | regional (HA), larger tier |
| Sync service | scales to zero | one warm instance |

What it creates: APIs, service accounts with least-privilege roles, Cloud SQL for PostgreSQL 16
(PITR, 14 backups, TLS-only), generated secrets in Secret Manager, a Cloud Storage landing bucket for
marketing exports, the sync service on Cloud Run (internal + load balancer ingress only), Cloud Run Jobs
(`run`, `migrate`, `retention`, `reconcile`), Cloud Scheduler triggers that start jobs with their own
identity, an HTTPS load balancer with Identity-Aware Proxy for operators, log-based metrics and alert
policies.

```bash
cd infra/terraform
terraform init -backend-config="bucket=<state-bucket>" -backend-config="prefix=crm-sync/staging"
terraform plan  -var-file=envs/staging.tfvars
terraform apply -var-file=envs/staging.tfvars
gcloud run jobs execute crm-sync-staging-migrate --region us-central1 --wait
```

Then point the dashboard DNS name at `load_balancer_ip`. With a real org, add the connected app
secret by hand (never through Terraform):
`printf '%s' "$SECRET" | gcloud secrets versions add crm-sync-prod-crm-client-secret --data-file=-`.

CI runs `terraform validate` on every push. This configuration has not yet been applied to a live
project; apply it to staging first. The state bucket must be private: state contains generated secrets.

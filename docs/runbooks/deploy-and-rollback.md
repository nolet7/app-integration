# Deploy and roll back

**Deploy:** merging to the release branch runs Cloud Build (`cloudbuild.yaml`): tests, eval gates,
image build, `migrate` job, then the new image on the jobs and service. Promote to prod by applying
Terraform with the image **digest** that passed staging:

```bash
terraform -chdir=infra/terraform apply -var-file=envs/prod.tfvars -var image=<registry>/app@sha256:<digest>
gcloud run jobs execute crm-sync-prod-migrate --region us-central1 --wait
```

**Roll back the service** (instant, no rebuild):
```bash
gcloud run revisions list --service crm-sync-prod --region us-central1
gcloud run services update-traffic crm-sync-prod --region us-central1 --to-revisions <previous>=100
```
Then re-apply Terraform with the previous digest so jobs use it too.

**Migrations are additive** (new tables or columns, never drops in the same release), so the
previous image keeps working on a migrated database. A destructive change ships in two releases:
stop using the column, then drop it.

**Pause syncing** during an incident: `gcloud scheduler jobs pause crm-sync-prod-run --location us-central1`
(resume with `resume`).

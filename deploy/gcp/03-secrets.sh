#!/usr/bin/env bash
# Generate the pilot's secrets and grant each service access to only what it needs.
source "$(dirname "$0")/_common.sh"

step "Secrets (generated once; rerun with --rotate to replace them)"
for name in crm-client-secret sync-api-key; do
  if ! secret_exists "$name" || [[ "${1:-}" == "--rotate" ]]; then put_secret "$name" "$(random_secret)"; echo "  set $name"; fi
done
if ! secret_exists assistant-keys || [[ "${1:-}" == "--rotate" ]]; then
  put_secret assistant-keys "$(random_secret):sales,$(random_secret):marketing,$(random_secret):analyst"
  echo "  set assistant-keys (one key per assistant role)"
fi

step "Secret access"
for s in crm-client-secret sync-api-key assistant-keys sync-database-url; do
  gcloud secrets add-iam-policy-binding "$s" --member="serviceAccount:${SYNC_SA}" \
    --role=roles/secretmanager.secretAccessor >/dev/null
done
gcloud secrets add-iam-policy-binding crm-client-secret --member="serviceAccount:${CRM_SA}" \
  --role=roles/secretmanager.secretAccessor >/dev/null
echo "Read a value when you need it, e.g.: gcloud secrets versions access latest --secret=sync-api-key"

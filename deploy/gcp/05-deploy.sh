#!/usr/bin/env bash
# Deploy both services to Cloud Run as private services (IAM-authenticated), then run the schema job.
source "$(dirname "$0")/_common.sh"
TAG="${1:-$(cat "$HERE/.last_tag" 2>/dev/null || git -C "$ROOT" rev-parse --short HEAD)}"
IMAGE="${IMAGE_BASE}:${TAG}"

step "Deploying $CRM_SERVICE (Salesforce-style CRM clone)"
# One instance: the clone keeps its demo data in the container (reseeded on restart). In a real pilot this
# service is replaced by the customer's Salesforce sandbox; only CRM_BASE_URL and the secret change.
gcloud run deploy "$CRM_SERVICE" --image="$IMAGE" --region="$REGION" --service-account="$CRM_SA" \
  --no-allow-unauthenticated --min-instances=1 --max-instances=1 --memory=512Mi --cpu=1 \
  --command=sh --args="-c,uvicorn salesforce_clone.main:app --host 0.0.0.0 --port \$PORT --proxy-headers --forwarded-allow-ips=*" \
  --set-env-vars="FORCEFIELD_DB_PATH=/tmp/forcefield.db,FORCEFIELD_CLIENT_ID=crm-sync,FORCEFIELD_SEED=true" \
  --set-secrets="FORCEFIELD_CLIENT_SECRET=crm-client-secret:latest,FORCEFIELD_ADMIN_KEY=sync-api-key:latest"
CRM_URL="$(gcloud run services describe "$CRM_SERVICE" --region="$REGION" --format='value(status.url)')"

step "Allowing the sync service to call the CRM"
gcloud run services add-iam-policy-binding "$CRM_SERVICE" --region="$REGION" \
  --member="serviceAccount:${SYNC_SA}" --role=roles/run.invoker >/dev/null

step "Deploying $SYNC_SERVICE"
gcloud run deploy "$SYNC_SERVICE" --image="$IMAGE" --region="$REGION" --service-account="$SYNC_SA" \
  --no-allow-unauthenticated --min-instances=0 --max-instances=2 --concurrency=20 --memory=1Gi --cpu=1 \
  --no-cpu-throttling \
  --timeout=900 --add-cloudsql-instances="$SQL_CONNECTION" \
  --command=sh --args="-c,uvicorn app.main:app --host 0.0.0.0 --port \$PORT --proxy-headers --forwarded-allow-ips=*" \
  --set-env-vars="CRM_BASE_URL=${CRM_URL},CRM_ID_TOKEN_AUDIENCE=${CRM_URL},CRM_CLIENT_ID=crm-sync,LLM_PROVIDER=${LLM_PROVIDER},GOOGLE_CLOUD_PROJECT=${PROJECT_ID},VERTEX_LOCATION=${VERTEX_LOCATION},VERTEX_MODEL=${VERTEX_MODEL},MARKETING_SOURCE_PATH=sample_data/marketing_leads_day1.json" \
  --set-secrets="CRM_CLIENT_SECRET=crm-client-secret:latest,SYNC_API_KEY=sync-api-key:latest,ASSISTANT_KEYS=assistant-keys:latest,SYNC_DATABASE_URL=sync-database-url:latest,OPERATOR_USERS=operator-users:latest"
SYNC_URL="$(gcloud run services describe "$SYNC_SERVICE" --region="$REGION" --format='value(status.url)')"

step "Jobs: migrate (run now), sync run, retention"
SYNC_ENV="CRM_BASE_URL=${CRM_URL},CRM_ID_TOKEN_AUDIENCE=${CRM_URL},CRM_CLIENT_ID=crm-sync,LLM_PROVIDER=${LLM_PROVIDER},GOOGLE_CLOUD_PROJECT=${PROJECT_ID},VERTEX_LOCATION=${VERTEX_LOCATION},VERTEX_MODEL=${VERTEX_MODEL},MARKETING_SOURCE_PATH=sample_data/marketing_leads_day1.json"
SYNC_SECRETS="CRM_CLIENT_SECRET=crm-client-secret:latest,SYNC_API_KEY=sync-api-key:latest,ASSISTANT_KEYS=assistant-keys:latest,SYNC_DATABASE_URL=sync-database-url:latest"
upsert_job() {  # name args timeout
  local args=(--image="$IMAGE" --region="$REGION" --service-account="$SYNC_SA" --set-cloudsql-instances="$SQL_CONNECTION"
    --command=python --args="$2" --set-env-vars="$SYNC_ENV" --set-secrets="$SYNC_SECRETS" --max-retries=1 --task-timeout="$3")
  if gcloud run jobs describe "$1" --region="$REGION" >/dev/null 2>&1; then gcloud run jobs update "$1" "${args[@]}"
  else gcloud run jobs create "$1" "${args[@]}"; fi
}
upsert_job "${SYNC_SERVICE}-migrate" "-m,app.cli,migrate" 600s
upsert_job "${SYNC_SERVICE}-run" "-m,app.cli,sync,--direction,both" 3600s
upsert_job "${SYNC_SERVICE}-retention" "-m,app.cli,retention" 600s
gcloud run jobs execute "${SYNC_SERVICE}-migrate" --region="$REGION" --wait

cat <<MSG

Deployed image $TAG
  CRM:  $CRM_URL   (private)
  Sync: $SYNC_URL  (private)
Open the operator dashboard through an authenticated local proxy:
  gcloud run services proxy $SYNC_SERVICE --region=$REGION --port=8080   # then http://localhost:8080
  sign in with an operator account from the operator-users secret (03-secrets.sh)
MSG

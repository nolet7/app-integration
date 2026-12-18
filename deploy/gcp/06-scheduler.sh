#!/usr/bin/env bash
# Run the sync every 15 minutes and reconcile nightly, using an OIDC identity (no public endpoint).
source "$(dirname "$0")/_common.sh"
SYNC_URL="$(gcloud run services describe "$SYNC_SERVICE" --region="$REGION" --format='value(status.url)')"
API_KEY="$(gcloud secrets versions access latest --secret=sync-api-key)"

step "Scheduler identity may invoke $SYNC_SERVICE"
gcloud run services add-iam-policy-binding "$SYNC_SERVICE" --region="$REGION" \
  --member="serviceAccount:${SCHEDULER_SA}" --role=roles/run.invoker >/dev/null

upsert_job() {  # name schedule path body
  local verb=create
  gcloud scheduler jobs describe "$1" --location="$REGION" >/dev/null 2>&1 && verb=update
  gcloud scheduler jobs "$verb" http "$1" --location="$REGION" --schedule="$2" --time-zone="$SCHEDULER_TZ" \
    --uri="${SYNC_URL}$3" --http-method=POST --message-body="$4" \
    --oidc-service-account-email="$SCHEDULER_SA" --oidc-token-audience="$SYNC_URL" \
    --attempt-deadline=900s --max-retry-attempts=2 \
    $( [[ $verb == create ]] && echo --headers || echo --update-headers )="Content-Type=application/json,X-API-Key=${API_KEY}" >/dev/null
  echo "  $verb $1 ($2)"
}
step "Scheduler jobs"
upsert_job crm-sync-every-15m "$SYNC_SCHEDULE" /api/sync/run '{"direction":"both"}'
upsert_job crm-reconcile-nightly "15 2 * * *" /api/sync/reconcile '{}'
echo "Trigger one now: gcloud scheduler jobs run crm-sync-every-15m --location=$REGION"

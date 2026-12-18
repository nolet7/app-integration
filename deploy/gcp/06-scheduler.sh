#!/usr/bin/env bash
# Start the sync, retention and reconcile jobs on a schedule. The scheduler uses its own Google identity
# (OAuth) to call the Cloud Run Admin API: no shared API key is stored in the scheduler.
source "$(dirname "$0")/_common.sh"

upsert_job() {  # scheduler-name schedule cloud-run-job
  local uri="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/$3:run"
  gcloud run jobs add-iam-policy-binding "$3" --region="$REGION" \
    --member="serviceAccount:${SCHEDULER_SA}" --role=roles/run.invoker >/dev/null
  local verb=create
  gcloud scheduler jobs describe "$1" --location="$REGION" >/dev/null 2>&1 && verb=update
  gcloud scheduler jobs "$verb" http "$1" --location="$REGION" --schedule="$2" --time-zone="$SCHEDULER_TZ" \
    --uri="$uri" --http-method=POST --oauth-service-account-email="$SCHEDULER_SA" \
    --attempt-deadline=180s --max-retry-attempts=1 >/dev/null
  echo "  $verb $1 ($2) -> job $3"
}
step "Scheduler jobs"
upsert_job crm-sync-every-15m "$SYNC_SCHEDULE" "${SYNC_SERVICE}-run"
upsert_job crm-retention-daily "45 3 * * *" "${SYNC_SERVICE}-retention"
echo "Trigger one now: gcloud scheduler jobs run crm-sync-every-15m --location=$REGION"

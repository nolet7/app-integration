#!/usr/bin/env bash
# Delete the pilot. Cloud SQL deletion protection must be removed explicitly; data is lost.
source "$(dirname "$0")/_common.sh"
read -r -p "Delete the CRM pilot in project $PROJECT_ID (services, jobs, database, secrets, images)? Type DELETE: " ok
[[ "$ok" == "DELETE" ]] || { echo "Aborted."; exit 1; }
gcloud scheduler jobs delete crm-sync-every-15m --location="$REGION" --quiet || true
gcloud scheduler jobs delete crm-retention-daily --location="$REGION" --quiet || true
for j in migrate run retention; do gcloud run jobs delete "${SYNC_SERVICE}-$j" --region="$REGION" --quiet || true; done
gcloud run services delete "$SYNC_SERVICE" --region="$REGION" --quiet || true
gcloud run services delete "$CRM_SERVICE" --region="$REGION" --quiet || true
gcloud sql instances patch "$SQL_INSTANCE" --no-deletion-protection --quiet || true
gcloud sql instances delete "$SQL_INSTANCE" --quiet || true
for s in crm-client-secret sync-api-key assistant-keys sync-database-url operator-users; do gcloud secrets delete "$s" --quiet || true; done
gcloud artifacts repositories delete "$AR_REPO" --location="$REGION" --quiet || true
echo "Pilot removed. Service accounts were kept; delete them in IAM if no longer needed."

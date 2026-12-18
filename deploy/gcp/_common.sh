#!/usr/bin/env bash
# Shared settings for the pilot scripts. Not meant to be run directly.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
if [[ ! -f "$HERE/config.env" ]]; then
  echo "Missing deploy/gcp/config.env. Copy config.env.example and edit it first." >&2
  exit 1
fi
# shellcheck disable=SC1091
source "$HERE/config.env"
gcloud config set project "$PROJECT_ID" >/dev/null
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
IMAGE_BASE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${IMAGE_NAME}"
SQL_CONNECTION="${PROJECT_ID}:${REGION}:${SQL_INSTANCE}"
SYNC_SA="crm-sync-sa@${PROJECT_ID}.iam.gserviceaccount.com"
CRM_SA="forcefield-sa@${PROJECT_ID}.iam.gserviceaccount.com"
SCHEDULER_SA="crm-scheduler-sa@${PROJECT_ID}.iam.gserviceaccount.com"
step() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
secret_exists() { gcloud secrets describe "$1" >/dev/null 2>&1; }
put_secret() {  # put_secret NAME VALUE  (creates the secret or adds a new version; never echoes the value)
  if secret_exists "$1"; then printf '%s' "$2" | gcloud secrets versions add "$1" --data-file=- >/dev/null
  else printf '%s' "$2" | gcloud secrets create "$1" --replication-policy=automatic --data-file=- >/dev/null; fi
}
random_secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }

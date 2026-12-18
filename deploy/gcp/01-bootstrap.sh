#!/usr/bin/env bash
# Enable APIs, create the image registry and least-privilege service accounts.
source "$(dirname "$0")/_common.sh"

step "Enabling APIs"
gcloud services enable run.googleapis.com sqladmin.googleapis.com secretmanager.googleapis.com \
  artifactregistry.googleapis.com cloudbuild.googleapis.com cloudscheduler.googleapis.com \
  aiplatform.googleapis.com iam.googleapis.com logging.googleapis.com monitoring.googleapis.com

step "Artifact Registry repository: $AR_REPO"
gcloud artifacts repositories describe "$AR_REPO" --location="$REGION" >/dev/null 2>&1 || \
  gcloud artifacts repositories create "$AR_REPO" --repository-format=docker --location="$REGION" \
    --description="CRM integration pilot images"

step "Service accounts"
for sa in crm-sync-sa:"CRM sync service" forcefield-sa:"Forcefield CRM clone" crm-scheduler-sa:"Scheduler invoker"; do
  name="${sa%%:*}"; desc="${sa#*:}"
  gcloud iam service-accounts describe "${name}@${PROJECT_ID}.iam.gserviceaccount.com" >/dev/null 2>&1 || \
    gcloud iam service-accounts create "$name" --display-name="$desc"
done

step "Project roles for the sync service (Cloud SQL client, Vertex AI user)"
for role in roles/cloudsql.client roles/aiplatform.user; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${SYNC_SA}" \
    --role="$role" --condition=None >/dev/null
done

step "Cloud Build may deploy to Cloud Run as these service accounts"
CB_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
for role in roles/run.admin roles/artifactregistry.writer; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${CB_SA}" \
    --role="$role" --condition=None >/dev/null
done
for sa in "$SYNC_SA" "$CRM_SA"; do
  gcloud iam service-accounts add-iam-policy-binding "$sa" --member="serviceAccount:${CB_SA}" \
    --role=roles/iam.serviceAccountUser >/dev/null
done
echo "Bootstrap done."

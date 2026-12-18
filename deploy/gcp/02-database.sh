#!/usr/bin/env bash
# Cloud SQL for PostgreSQL: instance, database, user. The connection URL goes to Secret Manager only.
source "$(dirname "$0")/_common.sh"

step "Cloud SQL instance $SQL_INSTANCE (takes several minutes the first time)"
gcloud sql instances describe "$SQL_INSTANCE" >/dev/null 2>&1 || \
  gcloud sql instances create "$SQL_INSTANCE" --database-version=POSTGRES_16 --edition=ENTERPRISE \
    --tier="$SQL_TIER" --region="$REGION" --storage-auto-increase --backup-start-time=07:00 \
    --deletion-protection

step "Database and user"
gcloud sql databases describe "$SQL_DB" --instance="$SQL_INSTANCE" >/dev/null 2>&1 || \
  gcloud sql databases create "$SQL_DB" --instance="$SQL_INSTANCE"
PASSWORD="$(random_secret)"
if gcloud sql users list --instance="$SQL_INSTANCE" --format='value(name)' | grep -qx "$SQL_USER"; then
  gcloud sql users set-password "$SQL_USER" --instance="$SQL_INSTANCE" --password="$PASSWORD" >/dev/null
else
  gcloud sql users create "$SQL_USER" --instance="$SQL_INSTANCE" --password="$PASSWORD" >/dev/null
fi

step "Storing the connection URL in Secret Manager (sync-database-url)"
# Cloud Run reaches Cloud SQL over a unix socket mounted at /cloudsql/<connection name>.
put_secret sync-database-url "postgresql://${SQL_USER}:${PASSWORD}@/${SQL_DB}?host=/cloudsql/${SQL_CONNECTION}"
echo "Database ready: $SQL_CONNECTION"

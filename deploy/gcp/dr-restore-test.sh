#!/usr/bin/env bash
# Restore the latest Cloud SQL backup into a scratch instance, verify it, and delete it.
# Usage: ./dr-restore-test.sh <source-instance>
source "$(dirname "$0")/_common.sh"
SRC="${1:?source instance name}"
TARGET="${SRC}-restore-$(date +%Y%m%d%H%M)"
START=$(date +%s)
step "Latest backup of $SRC"
BACKUP=$(gcloud sql backups list --instance="$SRC" --filter="status=SUCCESSFUL" --sort-by=~endTime --limit=1 --format='value(id)')
[[ -n "$BACKUP" ]] || { echo "no successful backup found"; exit 1; }
TIER=$(gcloud sql instances describe "$SRC" --format='value(settings.tier)')
step "Creating scratch instance $TARGET"
gcloud sql instances create "$TARGET" --database-version=POSTGRES_16 --edition=ENTERPRISE --tier="$TIER" \
  --region="$REGION" --no-backup --quiet
step "Restoring backup $BACKUP"
gcloud sql backups restore "$BACKUP" --restore-instance="$TARGET" --backup-instance="$SRC" --quiet
step "Verifying"
gcloud sql databases list --instance="$TARGET" --format='value(name)' | grep -qx crmsync && echo "database present"
echo "Run row counts through the Cloud SQL proxy if needed, e.g.:"
echo "  SELECT COUNT(*) FROM canonical_records; SELECT MAX(version) FROM schema_migrations;"
echo "Elapsed: $(( $(date +%s) - START ))s (record this as the measured RTO)"
read -r -p "Delete $TARGET now? [y/N] " ok
[[ "$ok" == "y" ]] && gcloud sql instances delete "$TARGET" --quiet

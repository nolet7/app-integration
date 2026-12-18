#!/usr/bin/env bash
# Post-deploy checks through an authenticated proxy: health, sync, failure path, auth, and the AI features.
source "$(dirname "$0")/_common.sh"
PORT="${PORT:-8089}"
gcloud run services proxy "$SYNC_SERVICE" --region="$REGION" --port="$PORT" >/tmp/crm-sync-proxy.log 2>&1 &
PROXY=$!
trap 'kill $PROXY 2>/dev/null || true' EXIT
for _ in $(seq 1 30); do curl -fs "http://localhost:$PORT/health" >/dev/null && break; sleep 2; done

export SYNC_API_KEY="$(gcloud secrets versions access latest --secret=sync-api-key)"
step "Core smoke test"
(cd "$ROOT" && python3 -m app.cli smoke --url "http://localhost:$PORT")

step "AI features"
BASE="http://localhost:$PORT"; H=(-H "X-API-Key: $SYNC_API_KEY" -H "Content-Type: application/json")
python3 - "$ROOT/sample_data/documents/business_card__02.txt" > /tmp/doc.json <<'PY'
import json, sys; print(json.dumps({"doc_kind": "business_card", "name": "smoke-card", "text": open(sys.argv[1]).read()}))
PY
curl -fs "${H[@]}" -X POST "$BASE/api/intake/documents" -d @/tmp/doc.json | python3 -c 'import json,sys; d=json.load(sys.stdin); print("intake:", d["status"], d["provider"])'
curl -fs "${H[@]}" -X POST "$BASE/api/assistant/ask" -d '{"question":"Which opportunities are in the Negotiation/Review stage?"}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("assistant: grounded=%s citations=%d provider=%s" % (d["grounded"], len(d["citations"]), d["provider"]))'
curl -fs "${H[@]}" -X POST "$BASE/api/agent/triage" | python3 -c 'import json,sys; print("agent proposals:", len(json.load(sys.stdin)))'
echo "SMOKE (pilot) PASSED"

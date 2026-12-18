# Conflict or review queue growing

Signals: `crm_sync_open_conflicts` rising, `crm_sync_oldest_open_conflict_seconds` > 1 day, intake
"needs review" growing.

1. Dashboard → **Conflict agent** → *Triage*: the agent proposes a decision with evidence for each
   conflict. An operator approves or rejects each one; nothing changes without approval.
2. Many conflicts on one field usually mean a process change (e.g. reps now own `Title`). Agree an
   owner with RevOps; if sales owns it, remove it from `MARKETING_OWNED_FIELDS` in `app/sync/mapping.py`
   and release.
3. `(identity)` conflicts: the same person exists under another integration's id. Merge in Salesforce
   or keep both; acknowledge in the queue.
4. Intake review backlog: sort by issue; a common "company missing" pattern means a new document
   layout. Add it to `sample_data/eval_documents/` with labels and improve the extractor.

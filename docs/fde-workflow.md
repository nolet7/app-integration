# The 7-stage FDE workflow applied to Project 31

This repository follows a seven-stage Forward Deployed Engineering workflow. Stages 1, 3, 6 and 7 are the core of a CRM integration and are fully built here. Stages 2, 4 and 5 are AI stages. They are scoped below as the next increments on top of this integration, because they need the clean, synced data this project produces first.

| Stage | What it means for this customer | Status | Where |
|---|---|---|---|
| 1. Customer discovery | Interviews, as-is/to-be workflow, requirements, success metrics | Built | `docs/01-discovery.md` |
| 2. Rapid prototyping (AI document processing) | Turn inbound documents (business cards, trade-show badge scans, emailed signatures) into marketing contacts | Planned, next increment | below |
| 3. Enterprise integration | Salesforce-style CRM clone, adapters, OAuth, retries, idempotency, mapping, conflicts, reconciliation | Built | `salesforce_clone/`, `app/` |
| 4. Enterprise RAG | "Ask the pipeline" assistant over synced accounts and opportunities, with record-level access control | Planned | below |
| 5. Agentic workflows | A conflict-triage agent that proposes resolutions with evidence, executed only after human approval | Planned | below |
| 6. AI evaluations | Replay harness with ground truth and quality gates in CI | Built (for the integration) | `evals/replay.py`, `evals/results.md` |
| 7. Production deployment | Docker image, docker-compose, CI with tests, eval gates and a compose smoke test | Built | `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` |

## What was built first, and why

The Salesforce-style CRM clone (**Forcefield CRM**) came first. Without a target system that behaves like Salesforce (OAuth tokens that expire, `REQUEST_LIMIT_EXCEEDED`, SOQL pagination through `nextRecordsUrl`, upsert by external id, restricted picklists, the list-of-errors JSON shape), an integration demo only proves it can talk to itself. The clone also has a working CRM UI, so reps' edits, lead conversion and pipeline views can be shown live, and a fault-injection panel so failure handling is demonstrable on stage.

## Planned AI increments

These reuse the canonical model, the `SourceAdapter` interface and the evaluation harness rather than adding parallel systems.

**Stage 2: document → lead extraction.** A new `SourceAdapter` that takes scanned trade-show badges or email signatures, extracts `first_name, last_name, company, email, phone, job_title` with an LLM using a JSON schema, and emits the same contact shape as the marketing export. Low-confidence fields go to the existing exceptions panel instead of the CRM. Evaluation: a labelled set of 50 synthetic documents scored for field-level precision and recall in `evals/`.

**Stage 4: pipeline Q&A.** Retrieval over the canonical store (accounts, opportunities, lead notes) with filters applied *before* retrieval based on the caller's role, so a rep only retrieves their own territory. Answers cite record ids that link to the CRM. Observability: query, retrieved ids, latency and token usage per request, logged with the correlation id.

**Stage 5: conflict-triage agent.** For each open conflict, an agent gathers evidence with read-only tools (record history from the CRM API log, the marketing contact's `updated_at`, the rep's last activity) and proposes "keep CRM" or "use marketing" with a short rationale. The existing resolve endpoint is the only write tool, and it runs only when an operator approves in the dashboard. Memory: past operator decisions per field, used as examples. Evaluation: agreement with operator decisions on a replayed set.

# The end-to-end FDE workflow applied to Project 31

```mermaid
flowchart LR
  S1[1 Customer discovery] --> S2[2 Rapid prototyping] --> S3[3 Enterprise integration] --> S4[4 Enterprise RAG]
  S4 --> S5[5 Agentic workflows] --> S6[6 AI evaluations] --> S7[7 Production deployment<br/>Google Cloud]
```

## Why the first version did not follow all seven stages

The first release (`main`) built stages 1, 3, 6 and 7 and left the AI stages (2, 4 and 5) as a written plan. The reasoning was that a CRM integration needs clean, synced data before AI features are useful. That was a sequencing argument, not a reason to stop. It left the project short of the workflow it claims to follow, and stage 7 deployed to Docker rather than to a cloud.

The `fde` branch closes those gaps. Each stage now has a working output and evidence:

| Stage | Key output | What was built | Evidence |
|---|---|---|---|
| **1. Customer discovery** | Business use case & success criteria | Interviews, as-is/to-be workflow, requirements, four success metrics | [`01-discovery.md`](01-discovery.md) |
| **2. Rapid prototyping** | Validated prototype & value hypothesis | **Document intake**: badge scans, business cards, email signatures and web inquiries become leads, with confidence scores, grounding checks and a human review queue | `app/ai/extraction.py`, `app/ai/intake.py`, dashboard → *Document intake* |
| **3. Enterprise integration** | Secure, connected & compliant integration | Salesforce-style CRM clone; adapters, OAuth, retries, idempotent upserts, field ownership, conflicts, reconciliation; **PostgreSQL** support for Cloud SQL; Cloud Run service-to-service auth | `salesforce_clone/`, `app/connectors/`, `app/sync/`, `app/storage/db.py` |
| **4. Enterprise RAG** | Accurate, contextual & governed responses | **Ask the CRM**: retrieval over synced records with role-based access enforced before retrieval, PII redaction, mandatory citations, refusal when the answer isn't there, an audit log of every question | `app/ai/rag.py`, dashboard → *Ask the CRM* |
| **5. Agentic workflows** | Intelligent, actionable & outcome-oriented workflows | **Conflict-triage agent**: plans read-only tool calls, uses past operator decisions as memory, proposes a resolution with rationale and evidence; nothing changes until an operator approves | `app/ai/agent.py`, dashboard → *Conflict agent* |
| **6. AI evaluations** | Measurable quality, safety & performance insights | Replay harness for the sync (4 failure scenarios) plus AI evals: extraction precision/recall, hallucination and prompt-injection checks, retrieval hit rate, citation validity, access-control leaks, agent agreement, no writes without approval. All run as CI gates. | `evals/replay.py`, `evals/ai_evals.py`, [`../evals/ai_results.md`](../evals/ai_results.md) |
| **7. Production deployment (Google Cloud)** | Scalable, reliable & production-grade AI solution | Private Cloud Run services, Cloud SQL, Secret Manager, Vertex AI (Gemini), Cloud Scheduler, Artifact Registry, Cloud Build pipeline gated on tests and evals, smoke test, teardown | `deploy/gcp/`, `cloudbuild.yaml`, [`gcp-pilot.md`](gcp-pilot.md) |

## How the AI stages improve the application

Each AI feature closes a gap from discovery that the integration alone could not:

| Discovery finding | Before (integration only) | After (fde branch) |
|---|---|---|
| Trade-show badge scans and emailed inquiries never reach the CRM; someone retypes them | Only the marketing export was synced | Stage 2 turns documents into leads in seconds. Uncertain ones wait for review instead of polluting the CRM. |
| Reps and finance ask RevOps "what's the status of X?" all day | Data was synced but only reachable through CRM screens or SQL | Stage 4 answers in plain language with citations, and each role sees only what it is allowed to. |
| Conflicts need a person, but deciding each one takes digging | The operator saw two values and had to investigate | Stage 5 gathers the evidence (who changed what, when, how the lead is being worked, past decisions) and proposes an answer. The operator approves in one click. |
| "Will AI make things up?" (security, sales leadership) | Not applicable | Stage 6 measures it: grounding checks, citation validation, injection tests, leak tests, all gated in CI. |
| "Where does this run, and who can reach it?" (security) | A Docker host | Stage 7: private Cloud Run behind IAM, secrets in Secret Manager, Vertex AI in the customer's own project. |

## Design rules the AI features follow

1. **Same pipeline, no side doors.** Extracted documents become ordinary marketing contacts and go through the same validation, de-duplication, ownership rules and idempotent upserts as everything else.
2. **Deterministic first, LLM second.** Every feature has an offline implementation (rules, BM25 retrieval, a policy reasoner). It runs in CI and without cloud access, and it is the fallback when the LLM fails or returns invalid output.
3. **Never trust model output.** Extraction values must appear in the source document; citations must be retrieved records; agent decisions must be valid enum values. Anything else is discarded or sent to review.
4. **Access control before retrieval.** The assistant cannot leak what it never retrieves.
5. **Humans decide writes.** The agent proposes; only an operator approval executes.
6. **Everything is measured.** Token counts, latency, grounding and decisions are logged per call; quality is gated in CI.

## Bugs the evaluations caught while building

- **Single-word false matches in retrieval.** "Who won the 1998 World Cup?" retrieved CRM records because "won" matched "Closed Won". The eval's refusal gate failed. Fix: a hit must cover at least half of the question's key terms, plus light stemming.
- **Truncated dashboard messages.** "Run #3 finished" lost everything after `#` in the redirect URL (pre-existing on `main`). A UI test caught it. Fix: URL-encode all flash messages.

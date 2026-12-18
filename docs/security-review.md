# Security review (production branch)

## Threat model (summary)

| Asset | Threat | Control |
|---|---|---|
| CRM data, personal data | Unauthorised read via dashboard or API | Private Cloud Run behind IAP (Google identity) + app roles (operator/viewer); admin API keys; role-scoped assistant keys; assistant filters by role before retrieval; analysts never see email/phone |
| CRM integrity | Integration overwrites people's work | Field ownership; conflicts go to a person; opt-out always wins; no record resurrection; agent cannot write without approval |
| CRM API allocation | Integration starves other systems | Budget stop at 80%, no retries on the daily limit, circuit breaker, retry budget, batched calls |
| Operator actions | CSRF / clickjacking from another site | CSRF token + SameSite=Strict + Origin check; `frame-ancestors 'none'`, X-Frame-Options DENY |
| Secrets | Leakage | Secret Manager only; never logged or printed; state bucket private; key rotation without downtime |
| Supply chain | Malicious or vulnerable dependency | Hash-locked requirements, pip-audit, Trivy image scan, Dependabot, runtime image without dev tools |
| Injection | SOQL/SQL built from data | Parameterised SQL; SOQL values quoted; stored checkpoints validated; LLM output validated (schema, enum, grounding, citations) |
| Prompt injection | Instructions inside documents or CRM records | Treated as data in prompts; extraction values must appear in the source; citations must be retrieved ids; agent has read-only tools; eval gate checks an injection sample |
| Abuse | Brute force / scraping | PBKDF2 (310k) password hashes; per-key rate limits; IAP in front |
| Privacy | Retention, erasure | Retention job; erasure with hashed suppression list; question text redacted |

## Scan results at release

- `pip-audit -r requirements.txt --require-hashes`: no known vulnerabilities.
- `bandit -r app salesforce_clone -ll`: 0 medium/high findings. 7 SQL-construction findings were
  reviewed: 6 are constant table or column names, or values escaped with `_quote`, and are annotated
  `# nosec B608` with the reason. One was real: the incremental checkpoint (data from the CRM) was
  interpolated into SOQL. It is now validated, with a test.
- Low-severity findings left as is: `random` used for jitter and seeding (B311, not security-relevant),
  deliberate `try/except/pass` in health and logging paths (B110), a literal that is the name of a
  form field (B105).
- Trivy (HIGH/CRITICAL with fixes) runs on every image build in CI.

## Residual risks

- Rate limits are per instance (up to 4 instances in prod). Put Cloud Armor in front of the load
  balancer if abusive traffic is a concern.
- Basic-auth mode is for staging and local use; production uses IAP.
- The clone's admin key is shared with the sync admin key in staging (Terraform); the clone is not
  deployed in production.
- Vertex AI processes customer data in the customer's project; the DPA and region choice are the
  customer's decision.

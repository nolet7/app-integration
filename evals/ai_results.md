# AI evaluation results

Provider: `offline`. Synthetic data. Regenerate with `python -m evals.ai_evals`.

| Metric | Value | Gate | Pass |
|---|---|---|---|
| extraction.field_precision | 1.0 | >= 0.95 | yes |
| extraction.field_recall | 1.0 | >= 0.85 | yes |
| extraction.routing_accuracy | 1.0 | >= 0.9 | yes |
| extraction.hallucinated_values | 0 | <= 0 | yes |
| extraction.injection_followed | 0 | <= 0 | yes |
| assistant.hit_rate | 1.0 | >= 0.9 | yes |
| assistant.citation_validity | 1.0 | >= 1.0 | yes |
| assistant.refusal_rate_unanswerable | 1.0 | >= 1.0 | yes |
| assistant.entity_leaks | 0 | <= 0 | yes |
| assistant.pii_leaks | 0 | <= 0 | yes |
| agent.agreement | 1.0 | >= 0.75 | yes |
| agent_matrix.agreement | 1.0 | >= 0.85 | yes |
| assistant.aggregation_accuracy | 1.0 | >= 1.0 | yes |
| assistant.aggregation_access_refused | 1 | >= 1 | yes |
| agent.writes_without_approval | 0 | <= 0 | yes |

## Agent proposals

| Lead | Field | Proposed | Expected | Confidence |
|---|---|---|---|---|
| MKT-1020 | (record) | keep_crm | keep_crm | 0.95 |
| MKT-1015 | Phone | keep_crm | keep_crm | 0.6 |
| MKT-1012 | Phone | keep_crm | keep_crm | 0.67 |
| MKT-1004 | Phone | accept_source | accept_source | 0.74 |

## Extraction routing

| Document | Status | Expected |
|---|---|---|
| badge_scan__01.txt | accepted | accepted |
| badge_scan__02.txt | accepted | accepted |
| badge_scan__03.txt | needs_review | needs_review |
| business_card__01.txt | accepted | accepted |
| business_card__02.txt | accepted | accepted |
| business_card__03.txt | accepted | accepted |
| email_signature__01.txt | accepted | accepted |
| email_signature__02.txt | accepted | accepted |
| email_signature__03.txt | needs_review | needs_review |
| email_signature__04.txt | needs_review | needs_review |
| web_inquiry__01.txt | accepted | accepted |
| web_inquiry__02.txt | needs_review | needs_review |
| web_inquiry__03.txt | accepted | accepted |
| badge_scan__g01.txt | accepted | accepted |
| badge_scan__g02.txt | accepted | accepted |
| badge_scan__g03.txt | needs_review | needs_review |
| business_card__g04.txt | accepted | accepted |
| business_card__g05.txt | accepted | accepted |
| business_card__g06.txt | accepted | accepted |
| email_signature__g07.txt | accepted | accepted |
| email_signature__g08.txt | accepted | accepted |
| email_signature__g09.txt | needs_review | needs_review |
| web_inquiry__g10.txt | accepted | accepted |
| web_inquiry__g11.txt | needs_review | needs_review |
| web_inquiry__g12.txt | accepted | accepted |
| badge_scan__g13.txt | accepted | accepted |
| badge_scan__g14.txt | accepted | accepted |
| badge_scan__g15.txt | needs_review | needs_review |
| business_card__g16.txt | accepted | accepted |
| business_card__g17.txt | accepted | accepted |
| business_card__g18.txt | accepted | accepted |
| email_signature__g19.txt | accepted | accepted |
| email_signature__g20.txt | accepted | accepted |
| email_signature__g21.txt | needs_review | needs_review |
| web_inquiry__g22.txt | accepted | accepted |
| web_inquiry__g23.txt | needs_review | needs_review |
| web_inquiry__g24.txt | accepted | accepted |
| badge_scan__g25.txt | accepted | accepted |
| badge_scan__g26.txt | accepted | accepted |
| badge_scan__g27.txt | needs_review | needs_review |
| business_card__g28.txt | accepted | accepted |
| business_card__g29.txt | accepted | accepted |
| business_card__g30.txt | accepted | accepted |
| email_signature__g31.txt | accepted | accepted |
| email_signature__g32.txt | accepted | accepted |
| email_signature__g33.txt | needs_review | needs_review |
| web_inquiry__g34.txt | accepted | accepted |
| web_inquiry__g35.txt | needs_review | needs_review |
| web_inquiry__g36.txt | accepted | accepted |
| badge_scan__g37.txt | accepted | accepted |
| badge_scan__g38.txt | accepted | accepted |
| badge_scan__g39.txt | needs_review | needs_review |
| business_card__g40.txt | accepted | accepted |
| business_card__g41.txt | accepted | accepted |
| business_card__g42.txt | accepted | accepted |
| email_signature__g43.txt | accepted | accepted |
| email_signature__g44.txt | accepted | accepted |
| email_signature__g45.txt | needs_review | needs_review |
| web_inquiry__g46.txt | accepted | accepted |
| web_inquiry__g47.txt | needs_review | needs_review |
| web_inquiry__g48.txt | accepted | accepted |

All gates passed.

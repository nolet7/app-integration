# Replay evaluation results

Simulated portfolio metrics: synthetic data, in-process CRM clone, 3 seeds per scenario (worst case for correctness metrics, mean for the rest).
Regenerate with `python -m evals.replay`.

| Scenario | Faults | sync success rate | records reconciled pct | retry rate | conflict rate | conflict precision | conflict recall | duplicates created | records lost | rep edits overwritten | http requests | Gates |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| clean | none | 1.0 | 100.0 | 0.0 | 0.069 | 1.0 | 1.0 | 0 | 0 | 0 | 14.0 | pass |
| flaky_10pct | rate_limit=0.05, server_error=0.05 | 1.0 | 100.0 | 0.2005 | 0.069 | 1.0 | 1.0 | 0 | 0 | 0 | 17.7 | pass |
| flaky_30pct | rate_limit=0.15, server_error=0.1, commit_then_fail=0.05 | 1.0 | 100.0 | 0.283 | 0.069 | 1.0 | 1.0 | 0 | 0 | 0 | 19.7 | pass |
| lost_writes | commit_then_fail=0.3 | 1.0 | 100.0 | 0.0445 | 0.069 | 1.0 | 1.0 | 0 | 0 | 0 | 14.7 | pass |

## Gates

- `sync_success_rate` >= 0.99
- `records_reconciled_pct` >= 100.0
- `duplicates_created` <= 0
- `records_lost` <= 0
- `conflict_precision` >= 1.0
- `conflict_recall` >= 1.0
- `rep_edits_overwritten` <= 0
- clean-run HTTP calls <= baseline (14.0) + 10%

## Result

All gates passed.

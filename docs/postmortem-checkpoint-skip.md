# Postmortem: records saved in the checkpoint's second are skipped

**Severity:** silent data loss · **Caught:** in testing, before any deployment · **Guarded by:** `tests/test_regression_checkpoint.py`

## The failure mode

The natural way to write an incremental query is:

```sql
SELECT ... FROM Account WHERE SystemModstamp > {checkpoint} ORDER BY SystemModstamp ASC
```

Salesforce timestamps (and the Forcefield clone's) have one-second resolution. If a run finishes reading a record stamped `09:00:00` and another record is saved later in that same second, it is also stamped `09:00:00`. The next run's `> 09:00:00` excludes it, and it is only picked up if someone edits it again. Nothing errors; the record is just missing.

## How it shows up

The test suite runs the CRM clone on a frozen clock, so every record in a test shares one timestamp. That makes the bug reproducible every time. With the strict `>` query, `test_record_saved_in_checkpoint_second_is_not_skipped` fails: an account created in the checkpoint's second never reaches the canonical store. In a live system the symptom is reconciliation reporting `missing` records after an incremental run.

Verified: switching the connector to `>` makes both regression tests fail; `>=` makes them pass.

## Fix

1. Query with `>=` so the checkpoint second is always re-read.
2. Hash the canonical content of each record and skip the write when it is unchanged, so the overlap costs a few reads and no writes (the test asserts 1 write and 24 skips).
3. Advance the checkpoint to the highest modstamp actually processed, even if the fetch fails part-way.

## What I would add in production

A configurable look-back window (for example two minutes) to cover clock skew and long-running transactions that commit with an earlier timestamp.

## Lesson

Incremental sync on a timestamp is only correct if the comparison accounts for the timestamp's resolution. Reconciliation is the check that catches this kind of silent loss, which is why it is a first-class metric here.

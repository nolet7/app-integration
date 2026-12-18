"""Regression found while building: records saved in the same second as the
checkpoint were skipped.

The first version of the incremental query used `SystemModstamp > checkpoint`.
Salesforce timestamps have one-second resolution, so a record saved in the
same second as the last record of the previous run was never synced.
The fix is an inclusive `>=` plus content hashing, so the overlap re-reads a
few records but writes nothing. See docs/postmortem-checkpoint-skip.md.
"""
from __future__ import annotations

from app.models.canonical import Entity


def test_record_saved_in_checkpoint_second_is_not_skipped(engine, crm_app, store, clock):
    engine.run("inbound")
    checkpoint = store.get_checkpoint("account")
    assert checkpoint == "2026-12-14T09:00:00.000+0000"

    # Same wall-clock second as the checkpoint
    late = crm_app.state.store.insert("Account", {"Name": "Same Second Ltd"})
    assert late["SystemModstamp"] == checkpoint

    run = engine.run("inbound")
    assert store.get_canonical("account", late["Id"]) is not None
    acct = run["details"]["inbound"]["account"]
    assert acct["succeeded"] == 1          # only the new record is written
    assert acct["skipped"] == 24           # the overlap re-reads, but writes nothing


def test_incremental_query_is_inclusive(adapter):
    adapter.describe_fields(Entity.account)
    captured = {}
    original = adapter._query_all

    def spy(soql):
        captured["soql"] = soql
        return original(soql)

    adapter._query_all = spy
    list(adapter.fetch_changes(Entity.account, "2026-12-14T09:00:00.000+0000"))
    assert "SystemModstamp >= 2026-12-14T09:00:00.000+0000" in captured["soql"]

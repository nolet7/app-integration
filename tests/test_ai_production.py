"""AI production gaps: exact aggregations, cached index, hybrid semantic retrieval with cached embeddings,
token budgets, and role mapping for dashboard viewers."""
from __future__ import annotations

import math

import pytest
from fastapi.testclient import TestClient

from app.ai.llm import BudgetedProvider, LLMResult
from app.ai.rag import REFUSAL, Assistant, Embedder
from app.main import create_app
from tests.conftest import ui_post
from tests.test_ai import FakeProvider


@pytest.fixture
def synced(engine, store):
    engine.run("both")
    return store


def test_counts_and_totals_are_exact(synced):
    a = Assistant(synced)
    opps = synced.all_canonical("opportunity")
    negotiating = [r for r in opps if r["data"]["stage"] == "Negotiation/Review"]
    res = a.ask("What is the total value of opportunities in Negotiation/Review?", "sales")
    assert f"${sum(r['data']['amount'] for r in negotiating):,.0f}" in res["answer"]
    assert res["provider"] == "structured" and {c["id"] for c in res["citations"]} <= {r["crm_id"] for r in negotiating}
    won = [r for r in opps if r["data"]["is_won"]]
    assert f"There are {len(won)} opportunities won." in a.ask("How many won deals do we have?", "sales")["answer"]
    acct = synced.all_canonical("account")[0]["data"]["name"]
    mine = [r for r in opps if r["data"]["account_crm_id"] == synced.all_canonical("account")[0]["crm_id"]
            and not r["data"]["is_closed"]]                       # "pipeline" means open opportunities
    total = sum(r["data"]["amount"] or 0 for r in mine)
    ans = a.ask(f"How much pipeline does {acct} have in total?", "sales")["answer"]
    assert f"{len(mine)} opportunities open for {acct}, worth ${total:,.0f} in total." in ans
    denied = a.ask("How many accounts do we have?", "marketing")
    assert not denied["grounded"] and "don't have access" in denied["answer"]


def test_index_is_built_once_per_data_version(synced, engine, crm_app, clock):
    a = Assistant(synced)
    first = a.index_for("admin")
    assert a.index_for("admin") is first
    clock.now = clock.now.replace(hour=15)
    s = crm_app.state.store
    s.update("Account", s.all("Account")[0]["Id"], {"Phone": "+1 555 0000"})  # every seeded phone differs
    engine.run("inbound")
    assert a.index_for("admin") is not first


CONCEPTS = {"medical": "health", "healthcare": "health", "health": "health", "hospital": "health",
            "account": "account", "accounts": "account", "provider": "account", "providers": "account"}


class ConceptEmbedder(Embedder):
    """Deterministic stand-in for a semantic embedding model."""
    model = "concept-test"

    def __init__(self):
        self.calls = 0
        self.vocab = sorted(set(CONCEPTS.values()))

    def embed(self, texts, task):
        self.calls += len(texts)
        out = []
        for t in texts:
            v = [0.0] * len(self.vocab)
            for w in t.lower().replace(".", " ").split():
                if w in CONCEPTS:
                    v[self.vocab.index(CONCEPTS[w])] += 1
            n = math.sqrt(sum(x * x for x in v)) or 1
            out.append([x / n for x in v])
        return out


def test_hybrid_retrieval_finds_paraphrases_lexical_search_misses(synced):
    question = "Which medical providers are on our books?"
    assert Assistant(synced).ask(question, "admin")["answer"] == REFUSAL     # keywords alone: nothing
    emb = ConceptEmbedder()
    res = Assistant(synced, embedder=emb).ask(question, "admin")
    health = {r["crm_id"] for r in synced.all_canonical("account") if r["data"]["industry"] == "Healthcare"}
    assert res["grounded"] and {c["id"] for c in res["citations"]} & health


def test_embeddings_are_cached_and_only_changes_reembedded(synced, engine, crm_app, clock):
    emb = ConceptEmbedder()
    Assistant(synced, embedder=emb).index_for("admin")
    first = emb.calls
    Assistant(synced, embedder=emb).index_for("admin")     # new process, same data: vectors from the database
    assert emb.calls == first
    clock.now = clock.now.replace(hour=16)
    s = crm_app.state.store
    acct = s.all("Account")[0]
    s.update("Account", acct["Id"], {"Industry": "Utilities" if acct["Industry"] != "Utilities" else "Energy"})
    engine.run("inbound")
    Assistant(synced, embedder=emb).index_for("admin")
    assert emb.calls == first + 1


def test_token_budget_falls_back_to_offline(synced):
    acct = synced.all_canonical("account")[0]
    inner = FakeProvider({"answer": f"x [{acct['crm_id']}]", "citations": [acct["crm_id"]]})
    budgeted = BudgetedProvider(inner, synced, "assistant", daily_tokens=10)
    a = Assistant(synced, budgeted)
    q = f"What industry is {acct['data']['name']} in?"
    assert a.ask(q, "admin")["provider"].startswith("fake")
    assert budgeted.used_today() == 15
    second = a.ask(q, "admin")
    assert second["provider"] == "offline" and second["grounded"]
    assert len(inner.calls) == 1


def test_budget_usage_is_recorded_per_feature(store):
    p = BudgetedProvider(FakeProvider({"a": 1}), store, "extraction", daily_tokens=0)
    p.generate_json("s", "u", {})
    p.generate_json("s", "u", {})
    row = store._one("SELECT * FROM llm_usage WHERE feature = 'extraction'")
    assert row["calls"] == 2 and row["input_tokens"] == 20
    assert isinstance(LLMResult(data={}, provider="x", model="y"), LLMResult)


def test_viewer_gets_mapped_role_not_chosen_role(settings, crm_http, engine):
    engine.run("both")
    settings.assistant_role_map = "viewer:marketing"
    c = TestClient(create_app(settings, http_client=crm_http))
    page = ui_post(c, "/ui/assistant", {"question": "What industry is Atlaspoint Retail in?", "role": "admin"},
                   auth=("viewer", "viewer-pass"))
    assert "role marketing" in page.text

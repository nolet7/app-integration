"""Stage 4: "Ask the CRM", an internal assistant over the synced canonical store.

Retrieval → (optional) generation → verification → audit log.

Security model: access is enforced *before* retrieval. The index a caller
searches is built only from the entities their role may see, with personal
data removed where the role must not see it. The model can therefore never
quote a record the caller is not allowed to read, whatever the prompt says.

  role       entities                       email / phone
  admin      account, opportunity, lead     visible
  sales      account, opportunity, lead     visible
  marketing  lead                           visible
  analyst    account, opportunity, lead     redacted

Retrieval is BM25 over short record summaries: deterministic, dependency-free
and good at the names and numbers people ask about. Swapping in Vertex AI
embeddings is a change to `Retriever` only (see docs/gcp-pilot.md).
"""
from __future__ import annotations

import math
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import Optional

from app.ai.prompts import prompt
from app.ai import aggregate
from app.ai.llm import LLMError, LLMProvider
from app.observability import correlation_id, get_logger, log
from app.storage.db import SyncStore

logger = get_logger("ai.rag")

ROLES: dict[str, dict] = {
    "admin": {"entities": {"account", "opportunity", "lead"}, "pii": True},
    "sales": {"entities": {"account", "opportunity", "lead"}, "pii": True},
    "marketing": {"entities": {"lead"}, "pii": True},
    "analyst": {"entities": {"account", "opportunity", "lead"}, "pii": False},
}
TOKEN = re.compile(r"[a-z0-9]+")
STOP = set("a an and are as at be by did do does for from has have how i in is it its me of on or show "
           "tell that the their there these this to us was we what when where which who whose why will "
           "with you your give list find any all about they them their he she his her its our tell me know".split())
MIN_SCORE = 1.0
MIN_COVERAGE = 0.5  # a hit must match at least half of the question's key terms
REFUSAL = "I couldn't find that in the CRM data you have access to."


@dataclass
class Doc:
    id: str
    entity: str
    title: str
    text: str


def _money(v) -> str:
    return f"${float(v):,.0f}" if v not in (None, "") else "unknown"


def summarise(entity: str, d: dict, accounts: dict[str, str], pii: bool) -> Doc:
    if entity == "account":
        title = d["name"]
        text = (f"Account {d['name']}. Industry {d.get('industry') or 'unknown'}. Type {d.get('account_type') or 'unknown'}. "
                f"Located in {d.get('city') or '?'}, {d.get('country') or '?'}. Annual revenue {_money(d.get('annual_revenue'))}. "
                f"Employees {d.get('employees') or 'unknown'}.")
    elif entity == "opportunity":
        acct = accounts.get(d.get("account_crm_id") or "", "no account")
        status = "won" if d.get("is_won") else "lost" if d.get("is_closed") else "open"
        title = d["name"]
        text = (f"Opportunity {d['name']} for account {acct}. Stage {d['stage']} ({status}). "
                f"Amount {_money(d.get('amount'))}. Close date {d['close_date']}. "
                f"Probability {d.get('probability') or 0:.0f} percent. Lead source {d.get('source') or 'unknown'}.")
    else:
        name = f"{d.get('first_name') or ''} {d['last_name']}".strip()
        title = name
        contact = f" Email {d.get('email') or 'none'}. Phone {d.get('phone') or 'none'}." if pii else ""
        text = (f"Lead {name}, {d.get('title') or 'title unknown'}, works at company {d['company']}. Status {d['lifecycle']}. "
                f"Lead source {d.get('source') or 'unknown'}. Rating {d.get('rating') or 'none'}.{contact}")
    return Doc(id=d["crm_id"], entity=entity, title=title, text=text)


def _stem(t: str) -> str:
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        return t[:-1]
    return t


# Business vocabulary that people use interchangeably; applied to records and questions alike.
SYNONYMS = {"sector": "industry", "vertical": "industry", "city": "located", "location": "located",
            "based": "located", "where": "located", "deal": "opportunity", "worth": "amount",
            "value": "amount", "size": "employee", "headcount": "employee", "staff": "employee",
            "revenue": "revenue", "turnover": "revenue", "phase": "stage", "contact": "lead",
            "firm": "company", "organisation": "company", "organization": "company", "job": "title", "role": "title"}


def tokens(text: str) -> list[str]:
    out = []
    for t in TOKEN.findall(text.lower()):
        if t in STOP:
            continue
        t = _stem(t)
        out.append(SYNONYMS.get(t, t))
    return out


class Retriever:
    """Okapi BM25 (k1=1.5, b=0.75)."""

    vectors: dict[str, list[float]] = {}

    def __init__(self, docs: list[Doc]):
        self.docs = docs
        self.vectors = {}
        self.tf = [Counter(tokens(d.text + " " + d.entity)) for d in docs]
        self.len = [sum(t.values()) for t in self.tf]
        self.avg = sum(self.len) / len(self.len) if docs else 1
        df = Counter(t for tf in self.tf for t in tf)
        n = len(docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def search(self, query: str, k: int = 6) -> list[tuple[Doc, float]]:
        q = list(dict.fromkeys(tokens(query)))
        scored = []
        for i, tf in enumerate(self.tf):
            s = 0.0
            matched = 0
            for t in q:
                if t in tf:
                    f = tf[t]
                    matched += 1
                    s += self.idf[t] * f * 2.5 / (f + 1.5 * (0.25 + 0.75 * self.len[i] / self.avg))
            # Coverage guard: one shared word ("won", "stage") is not evidence the record answers the question.
            if s > 0 and q and matched / len(q) >= MIN_COVERAGE:
                scored.append((self.docs[i], s))
        scored.sort(key=lambda x: -x[1])
        return scored[:k]

    def hybrid(self, query: str, query_vec: Optional[list[float]], k: int = 6) -> list[tuple[Doc, float]]:
        """Reciprocal-rank fusion of BM25 and embedding similarity. Without vectors this is plain BM25."""
        lexical = self.search(query, k=50)
        if not query_vec or not self.vectors:
            return lexical[:k]
        dense = sorted(((d, _cosine(query_vec, self.vectors[d.id])) for d in self.docs if d.id in self.vectors),
                       key=lambda x: -x[1])[:50]
        dense = [(d, sim) for d, sim in dense if sim >= DENSE_MIN]
        fused: dict[str, float] = {}
        by_id = {}
        for rank, (d, _) in enumerate(lexical):
            fused[d.id] = fused.get(d.id, 0) + 1 / (60 + rank)
            by_id[d.id] = d
        for rank, (d, _) in enumerate(dense):
            fused[d.id] = fused.get(d.id, 0) + 1 / (60 + rank)
            by_id[d.id] = d
        ranked = sorted(fused.items(), key=lambda x: -x[1])[:k]
        # scale to the BM25 range so MIN_SCORE keeps working
        return [(by_id[i], MIN_SCORE + score * 100) for i, score in ranked]


ANSWER_SCHEMA = {
    "type": "OBJECT",
    "properties": {"answer": {"type": "STRING"},
                   "citations": {"type": "ARRAY", "items": {"type": "STRING"}}},
    "required": ["answer", "citations"],
}
PROMPT_VERSION, SYSTEM = prompt("assistant")


class Embedder:
    """Turns texts into vectors. Production: VertexEmbedder. Tests: any object with .model and .embed()."""
    model = "none"

    def embed(self, texts: list[str], task: str) -> list[list[float]]:
        raise NotImplementedError


class VertexEmbedder(Embedder):
    def __init__(self, project: str, location: str, model: str, client=None, tokens=None):
        import httpx

        from app.auth.gcp import MetadataTokenSource
        self.model = model
        self.client = client or httpx.Client(timeout=60)
        self.tokens = tokens or MetadataTokenSource()
        host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
        self.url = f"https://{host}/v1/projects/{project}/locations/{location}/publishers/google/models/{model}:predict"

    def embed(self, texts: list[str], task: str) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 50):
            body = {"instances": [{"content": t, "task_type": task} for t in texts[i:i + 50]]}
            r = self.client.post(self.url, json=body, headers={"Authorization": f"Bearer {self.tokens.access_token()}"})
            if r.status_code != 200:
                raise LLMError(f"embedding call failed: {r.status_code}")
            out += [p["embeddings"]["values"] for p in r.json()["predictions"]]
        return out


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


DENSE_MIN = 0.75  # a semantic-only hit must be this similar, so unanswerable questions still get refused


class Assistant:
    def __init__(self, store: SyncStore, provider: Optional[LLMProvider] = None, crm_url: str = "",
                 embedder: Optional[Embedder] = None, cache_seconds: float = 300):
        self.store = store
        self.provider = provider
        self.crm_url = crm_url.rstrip("/")
        self.embedder = embedder
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[str, float, Retriever, dict]] = {}

    def _data_version(self) -> str:
        # synced_at has one-second resolution; the newest CRM modstamp moves whenever a record changes.
        row = self.store._one("SELECT COUNT(*) AS n, MAX(synced_at) AS m, MAX(crm_modstamp) AS c, "
                              "SUM(is_deleted) AS d FROM canonical_records")
        return f"{row['n']}:{row['m']}:{row['c']}:{row['d']}"

    def _visible(self, role: str) -> dict[str, list[dict]]:
        return {e: self.store.all_canonical(e) for e in ("account", "opportunity", "lead")
                if e in ROLES[role]["entities"] or e == "account" and "opportunity" in ROLES[role]["entities"]}

    def index_for(self, role: str) -> Retriever:
        """Built once per role and data version (not per question); access policy applied at build time."""
        version = self._data_version()
        hit = self._cache.get(role)
        if hit and hit[0] == version and time.time() - hit[1] < self.cache_seconds:
            return hit[2]
        policy = ROLES[role]
        visible = self._visible(role)
        accounts = {r["crm_id"]: r["data"]["name"] for r in visible.get("account", [])}
        docs = [summarise(e, r["data"], accounts, policy["pii"])
                for e in ("account", "opportunity", "lead") if e in policy["entities"]
                for r in visible.get(e, [])]
        retriever = Retriever(docs)
        if self.embedder is not None:
            try:
                retriever.vectors = self._vectors(docs)
            except LLMError as exc:
                log(logger, 30, "embeddings unavailable; lexical retrieval only", error=str(exc)[:200])
        self._cache[role] = (version, time.time(), retriever, visible)
        return retriever

    def _vectors(self, docs: list[Doc]) -> dict[str, list[float]]:
        """Embeddings are cached in the database per record and content hash: only changed records are re-embedded."""
        import hashlib
        import json as _json
        model = self.embedder.model
        have = {r["doc_id"]: r for r in self.store._all("SELECT doc_id, content_hash, vector FROM embeddings "
                                                         "WHERE model = ?", (model,))}
        out, todo = {}, []
        for d in docs:
            h = hashlib.sha256(d.text.encode()).hexdigest()[:16]
            row = have.get(d.id)
            if row and row["content_hash"] == h:
                out[d.id] = _json.loads(row["vector"])
            else:
                todo.append((d, h))
        if todo:
            vecs = self.embedder.embed([d.text for d, _ in todo], "RETRIEVAL_DOCUMENT")
            for (d, h), v in zip(todo, vecs):
                out[d.id] = v
                self.store._exec("""INSERT INTO embeddings (doc_id, model, content_hash, vector) VALUES (?, ?, ?, ?)
                                    ON CONFLICT(doc_id, model) DO UPDATE SET content_hash = excluded.content_hash,
                                    vector = excluded.vector""", (d.id, model, h, _json.dumps(v)))
        return out

    def ask(self, question: str, role: str, k: int = 6) -> dict:
        if role not in ROLES:
            raise ValueError(f"unknown role: {role}")
        question = (question or "").strip()
        if not question or len(question) > 500:
            raise ValueError("question must be 1-500 characters")
        start = time.perf_counter()
        index = self.index_for(role)
        structured = aggregate.answer(question, self._cache[role][3], ROLES[role]["entities"])
        if structured is not None:
            ids = structured["ids"]
            latency = (time.perf_counter() - start) * 1000
            cited = ids[:10]
            self.store.log_rag_query(correlation_id=correlation_id.get(), role=role, question=question,
                                     retrieved_ids=ids[:50], cited_ids=cited, grounded=not structured["refused"],
                                     provider="structured", latency_ms=round(latency, 1))
            titles = {d.id: d for d in index.docs}
            return {"answer": structured["answer"], "grounded": not structured["refused"], "provider": "structured",
                    "role": role, "latency_ms": round(latency, 1), "retrieved": ids,
                    "citations": [{"id": c, "entity": titles[c].entity if c in titles else "",
                                   "title": titles[c].title if c in titles else c,
                                   "url": f"{self.crm_url}/lightning/r/{titles[c].entity.title()}/{c}/view"
                                   if self.crm_url and c in titles else None} for c in cited]}
        query_vec = None
        if self.embedder is not None and index.vectors:
            try:
                query_vec = self.embedder.embed([question], "RETRIEVAL_QUERY")[0]
            except LLMError:
                query_vec = None
        hits = [(d, s) for d, s in index.hybrid(question, query_vec, k) if s >= MIN_SCORE]
        retrieved = [d.id for d, _ in hits]
        used, usage = "offline", {"input_tokens": 0, "output_tokens": 0}

        if not hits:
            answer, cited = REFUSAL, []
        elif self.provider is not None:
            try:
                context = "\n".join(f"[{d.id}] {d.text}" for d, _ in hits)
                res = self.provider.generate_json(SYSTEM, f"Records:\n{context}\n\nQuestion: {question}",
                                                  ANSWER_SCHEMA)
                answer = str(res.data.get("answer", "")).strip()
                cited = [c for c in res.data.get("citations", []) if c in retrieved]  # drop invented ids
                used = f"{self.provider.name}:{res.model}:{PROMPT_VERSION}"
                usage = {"input_tokens": res.input_tokens, "output_tokens": res.output_tokens}
                if not cited:
                    answer = REFUSAL
            except LLMError as exc:
                log(logger, 30, "llm answer failed; falling back", error=str(exc)[:200])
                answer, cited = self._extractive(hits)
        else:
            answer, cited = self._extractive(hits)

        grounded = bool(cited) and all(c in retrieved for c in cited)
        latency = (time.perf_counter() - start) * 1000
        self.store.log_rag_query(correlation_id=correlation_id.get(), role=role, question=question,
                                 retrieved_ids=retrieved, cited_ids=cited, grounded=grounded, provider=used,
                                 latency_ms=round(latency, 1), **usage)
        by_id = {d.id: d for d, _ in hits}
        return {
            "answer": answer, "grounded": grounded, "provider": used, "role": role,
            "latency_ms": round(latency, 1),
            "citations": [{"id": c, "entity": by_id[c].entity, "title": by_id[c].title,
                           "url": f"{self.crm_url}/lightning/r/{by_id[c].entity.title()}/{c}/view"
                           if self.crm_url else None} for c in cited],
            "retrieved": retrieved,
        }

    @staticmethod
    def _extractive(hits: list[tuple[Doc, float]]) -> tuple[str, list[str]]:
        best = hits[0][1]
        top = [(d, sc) for d, sc in hits[:4] if sc >= 0.6 * best]  # only records nearly as relevant as the best
        lines = [f"- {d.text} [{d.id}]" for d, _ in top]
        return "Most relevant CRM records:\n" + "\n".join(lines), [d.id for d, _ in top]

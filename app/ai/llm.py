"""LLM provider abstraction.

Every AI feature has two implementations behind the same function:

  offline  deterministic rules, no network, no cost. Used in tests, CI, evals
           and any environment without Vertex AI. It is also the reference
           implementation that the LLM path is evaluated against.
  vertex   Gemini on Vertex AI with a JSON response schema, used in the
           Google Cloud pilot (LLM_PROVIDER=vertex).

LLM output is never trusted directly: every feature validates it (schema,
enum values, grounding against the source text or retrieved records) and
falls back to the offline result when validation fails.
"""
from __future__ import annotations

import json
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from app.auth.gcp import MetadataTokenSource
from app.observability import get_logger, log

logger = get_logger("ai.llm")


@dataclass
class LLMResult:
    data: Any
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0
    raw: dict = field(default_factory=dict)


class LLMError(Exception):
    pass


class LLMProvider(ABC):
    name: str = "llm"
    model: str = ""

    @abstractmethod
    def generate_json(self, system: str, prompt: str, schema: dict) -> LLMResult: ...


class VertexGeminiProvider(LLMProvider):
    """Gemini on Vertex AI via the REST generateContent endpoint."""

    name = "vertex"

    def __init__(self, project: str, location: str, model: str, client: httpx.Client | None = None,
                 tokens: MetadataTokenSource | None = None, max_attempts: int = 3, sleep=time.sleep):
        if not project:
            raise ValueError("GOOGLE_CLOUD_PROJECT is required for LLM_PROVIDER=vertex")
        self.project, self.location, self.model = project, location, model
        self.client = client or httpx.Client(timeout=60)
        self.tokens = tokens or MetadataTokenSource()
        self.max_attempts = max_attempts
        self.sleep = sleep
        host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
        self.url = (f"https://{host}/v1/projects/{project}/locations/{location}"
                    f"/publishers/google/models/{model}:generateContent")

    def generate_json(self, system: str, prompt: str, schema: dict) -> LLMResult:
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json",
                                 "responseSchema": schema},
        }
        start = time.perf_counter()
        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = self.client.post(self.url, json=body,
                                        headers={"Authorization": f"Bearer {self.tokens.access_token()}"})
            except httpx.TransportError as exc:
                if attempt == self.max_attempts:
                    raise LLMError(f"Vertex AI unreachable: {exc}") from exc
                self.sleep(2 ** attempt * 0.5)
                continue
            if resp.status_code in (429, 500, 503) and attempt < self.max_attempts:
                self.sleep(2 ** attempt * 0.5)
                continue
            if resp.status_code != 200:
                raise LLMError(f"Vertex AI {resp.status_code}: {resp.text[:300]}")
            payload = resp.json()
            try:
                text = payload["candidates"][0]["content"]["parts"][0]["text"]
                data = json.loads(text)
            except (KeyError, IndexError, json.JSONDecodeError) as exc:
                raise LLMError(f"unparseable model output: {exc}") from exc
            usage = payload.get("usageMetadata", {})
            result = LLMResult(data=data, provider=self.name, model=self.model,
                               input_tokens=usage.get("promptTokenCount", 0),
                               output_tokens=usage.get("candidatesTokenCount", 0),
                               latency_ms=(time.perf_counter() - start) * 1000, raw=payload)
            log(logger, 20, "llm call", model=self.model, input_tokens=result.input_tokens,
                output_tokens=result.output_tokens, latency_ms=round(result.latency_ms))
            return result
        raise LLMError("Vertex AI retries exhausted")


class BudgetedProvider(LLMProvider):
    """Records token usage per day and feature, and refuses calls once the daily budget is spent.
    Every feature treats the refusal like any other LLM error: it falls back to the offline path."""

    def __init__(self, inner: LLMProvider, store, feature: str, daily_tokens: int):
        self.inner, self.store, self.feature, self.daily_tokens = inner, store, feature, daily_tokens
        self.name, self.model = inner.name, inner.model

    def used_today(self) -> int:
        row = self.store._one("SELECT input_tokens + output_tokens AS n FROM llm_usage WHERE day = ? AND feature = ?",
                              (time.strftime("%Y-%m-%d", time.gmtime()), self.feature))
        return int(row["n"]) if row else 0

    def generate_json(self, system: str, prompt: str, schema: dict) -> LLMResult:
        if self.daily_tokens and self.used_today() >= self.daily_tokens:
            raise LLMError(f"daily token budget for {self.feature} reached ({self.daily_tokens})")
        res = self.inner.generate_json(system, prompt, schema)
        self.store._exec("""INSERT INTO llm_usage (day, feature, calls, input_tokens, output_tokens) VALUES (?, ?, 1, ?, ?)
                            ON CONFLICT(day, feature) DO UPDATE SET calls = llm_usage.calls + 1,
                              input_tokens = llm_usage.input_tokens + excluded.input_tokens,
                              output_tokens = llm_usage.output_tokens + excluded.output_tokens""",
                         (time.strftime("%Y-%m-%d", time.gmtime()), self.feature, res.input_tokens, res.output_tokens))
        return res


def get_provider(settings, store=None, feature: str = "default") -> Optional[LLMProvider]:
    """None means: use the offline implementation."""
    if settings.llm_provider == "vertex":
        inner = VertexGeminiProvider(settings.gcp_project, settings.vertex_location, settings.vertex_model)
        if store is not None:
            return BudgetedProvider(inner, store, feature, settings.llm_daily_token_budget)
        return inner
    return None

"""Document intake service and the source adapter that feeds accepted documents into sync."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from app.ai.extraction import extract
from app.ai.llm import LLMProvider
from app.connectors.base import HealthStatus, SourceAdapter
from app.storage.db import SyncStore

MAX_DOC_CHARS = 20_000


class IntakeService:
    def __init__(self, store: SyncStore, provider: Optional[LLMProvider] = None):
        self.store = store
        self.provider = provider

    def _known_emails(self) -> set[str]:
        return {(r["data"].get("email") or "").lower() for r in self.store.all_canonical("lead")} - {""}

    def process(self, name: str, doc_kind: str, text: str) -> dict:
        if not text or not text.strip():
            raise ValueError("document is empty")
        if len(text) > MAX_DOC_CHARS:
            raise ValueError(f"document is longer than {MAX_DOC_CHARS} characters")
        ex = extract(text, doc_kind, name, self.provider, self._known_emails())
        new_id = self.store.add_intake(name, doc_kind, ex.content_hash, ex.provider, ex.status, ex.contact,
                                       ex.confidence, ex.issues)
        if new_id is None:
            row = next(r for r in self.store.list_intake(limit=10_000) if r["content_hash"] == ex.content_hash)
            return {**row, "duplicate_document": True}
        return self.store.get_intake(new_id)

    def process_folder(self, folder: str | Path) -> list[dict]:
        out = []
        for path in sorted(Path(folder).glob("*.txt")):
            kind = path.stem.split("__")[0]  # file names look like badge_scan__01.txt
            out.append(self.process(path.name, kind, path.read_text()))
        return out

    def review(self, intake_id: int, decision: str, reviewer: str, contact: Optional[dict] = None) -> dict:
        row = self.store.get_intake(intake_id)
        if row is None:
            raise KeyError(intake_id)
        if decision not in ("accept", "reject"):
            raise ValueError("decision must be accept or reject")
        if contact is not None:
            contact = {**row["contact"], **{k: v for k, v in contact.items() if k in row["contact"]}}
        self.store.review_intake(intake_id, "accepted" if decision == "accept" else "rejected", reviewer, contact)
        return self.store.get_intake(intake_id)


class IntakeSource(SourceAdapter):
    """Accepted intake documents, in the marketing-export shape."""

    name = "intake"

    def __init__(self, store: SyncStore):
        self.store = store

    def fetch(self) -> list[dict]:
        return [r["contact"] for r in self.store.list_intake("accepted", limit=10_000)]

    def health_check(self) -> HealthStatus:
        return HealthStatus(True, "intake table available")


class CompositeSource(SourceAdapter):
    name = "composite"

    def __init__(self, *sources: SourceAdapter):
        self.sources = sources

    def fetch(self) -> list[dict]:
        rows: list[dict] = []
        for s in self.sources:
            rows += s.fetch()
        return rows

    def ack(self) -> None:
        for s in self.sources:
            if hasattr(s, "ack"):
                s.ack()

    def health_check(self) -> HealthStatus:
        checks = [s.health_check() for s in self.sources]
        return HealthStatus(all(c.ok for c in checks), "; ".join(c.detail for c in checks))

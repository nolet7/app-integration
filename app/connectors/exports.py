"""Where marketing exports come from in production.

  file:<path>          one export file (local development, demos)
  dir:<path>           a landing folder: every *.json file not yet processed
  gs://bucket/prefix   a Cloud Storage landing area: the marketing platform (or a transfer job) drops
                       exports there; each object generation is processed once

Folder and bucket sources remember what they processed in the `processed_exports` table. A file is
only marked processed when its run had no failed records, so a failed record is retried next run.
Re-reading a file is cheap: the outbound ledger skips records that did not change.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import httpx

from app.auth.gcp import MetadataTokenSource
from app.connectors.base import HealthStatus, SourceAdapter
from app.connectors.marketing import MarketingFileSource
from app.storage.db import SyncStore, utcnow


def _rows(data) -> list[dict]:
    if isinstance(data, dict):
        data = data.get("contacts", [])
    if not isinstance(data, list):
        raise ValueError("export must be a list or {'contacts': [...]}")
    return data


class _Tracked(SourceAdapter):
    def __init__(self, store: SyncStore):
        self.store = store
        self.pending: list[tuple[str, str, int]] = []  # (name, generation, rows)

    def _done(self, name: str, generation: str) -> bool:
        row = self.store._one("SELECT generation FROM processed_exports WHERE name = ?", (name,))
        return bool(row and row["generation"] == generation)

    def ack(self) -> None:
        for name, gen, n in self.pending:
            self.store._exec("""INSERT INTO processed_exports (name, generation, rows, processed_at) VALUES (?, ?, ?, ?)
                                ON CONFLICT(name) DO UPDATE SET generation = excluded.generation, rows = excluded.rows,
                                processed_at = excluded.processed_at""", (name, gen, n, utcnow()))
        self.pending = []


class ExportFolderSource(_Tracked):
    name = "folder"

    def __init__(self, folder: str | Path, store: SyncStore):
        super().__init__(store)
        self.folder = Path(folder)

    def fetch(self) -> list[dict]:
        rows: list[dict] = []
        self.pending = []
        for path in sorted(self.folder.glob("*.json")):
            gen = str(int(path.stat().st_mtime_ns))
            if self._done(path.name, gen):
                continue
            data = _rows(json.loads(path.read_text()))
            rows += data
            self.pending.append((path.name, gen, len(data)))
        return rows

    def health_check(self) -> HealthStatus:
        return HealthStatus(self.folder.is_dir(), "landing folder available" if self.folder.is_dir()
                            else "landing folder missing")


class GcsExportSource(_Tracked):
    """Reads export objects from Cloud Storage with the JSON API (no SDK needed)."""

    name = "gcs"
    API = "https://storage.googleapis.com/storage/v1"

    def __init__(self, uri: str, store: SyncStore, client: Optional[httpx.Client] = None,
                 tokens: Optional[MetadataTokenSource] = None):
        super().__init__(store)
        bucket_and_prefix = uri[len("gs://"):]
        self.bucket, _, self.prefix = bucket_and_prefix.partition("/")
        self.client = client or httpx.Client(timeout=60)
        self.tokens = tokens or MetadataTokenSource()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.tokens.access_token()}"}

    def _list(self) -> list[dict]:
        items, token = [], None
        while True:
            params = {"prefix": self.prefix, "fields": "items(name,generation),nextPageToken"}
            if token:
                params["pageToken"] = token
            r = self.client.get(f"{self.API}/b/{self.bucket}/o", params=params, headers=self._headers())
            r.raise_for_status()
            body = r.json()
            items += body.get("items", [])
            token = body.get("nextPageToken")
            if not token:
                return items

    def fetch(self) -> list[dict]:
        rows: list[dict] = []
        self.pending = []
        for obj in sorted(self._list(), key=lambda o: o["name"]):
            if not obj["name"].endswith(".json") or self._done(obj["name"], str(obj["generation"])):
                continue
            from urllib.parse import quote
            r = self.client.get(f"{self.API}/b/{self.bucket}/o/{quote(obj['name'], safe='')}",
                                params={"alt": "media", "generation": obj["generation"]}, headers=self._headers())
            r.raise_for_status()
            data = _rows(r.json())
            rows += data
            self.pending.append((obj["name"], str(obj["generation"]), len(data)))
        return rows

    def health_check(self) -> HealthStatus:
        try:
            r = self.client.get(f"{self.API}/b/{self.bucket}", headers=self._headers())
            return HealthStatus(r.status_code == 200, f"bucket reachable ({r.status_code})")
        except Exception as exc:  # health must never raise
            return HealthStatus(False, type(exc).__name__)


def build_marketing_source(spec: str, default_path: str, store: SyncStore) -> SourceAdapter:
    if spec.startswith("gs://"):
        return GcsExportSource(spec, store)
    if spec.startswith("dir:"):
        return ExportFolderSource(spec[4:], store)
    if spec.startswith("file:"):
        return MarketingFileSource(spec[5:])
    return MarketingFileSource(default_path)

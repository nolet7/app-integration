"""Marketing-platform source adapter.

The customer's marketing tool exports new and changed leads as a JSON file.
This adapter reads that export; swapping it for the vendor's REST API later
only changes this file, because the engine depends on SourceAdapter.
"""
from __future__ import annotations

import json
from pathlib import Path

from app.connectors.base import HealthStatus, SourceAdapter


class MarketingFileSource(SourceAdapter):
    name = "marketing"

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def fetch(self) -> list[dict]:
        data = json.loads(self.path.read_text())
        if isinstance(data, dict):
            data = data.get("contacts", [])
        if not isinstance(data, list):
            raise ValueError("marketing export must be a list or {'contacts': [...]} object")
        return data

    def health_check(self) -> HealthStatus:
        if not self.path.exists():
            return HealthStatus(False, f"export not found: {self.path}")
        return HealthStatus(True, f"export available: {self.path.name}")

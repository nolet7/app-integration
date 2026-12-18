"""Runtime configuration. Everything comes from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: str = ".env") -> None:
    """Minimal .env loader so the demo works without python-dotenv."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


@dataclass
class Settings:
    crm_base_url: str = "http://localhost:8001"
    crm_api_version: str = "v59.0"
    crm_client_id: str = ""
    crm_client_secret: str = ""
    db_path: str = "./data/sync.db"
    api_key: str = ""
    marketing_source_path: str = "sample_data/marketing_leads_day1.json"
    http_timeout: float = 10.0
    max_attempts: int = 6
    backoff_base: float = 0.5
    backoff_cap: float = 8.0
    query_batch_size: int = 200
    entities: list[str] = field(default_factory=lambda: ["account", "opportunity", "lead"])

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv()
        e = os.environ.get
        return cls(
            crm_base_url=e("CRM_BASE_URL", cls.crm_base_url).rstrip("/"),
            crm_api_version=e("CRM_API_VERSION", cls.crm_api_version),
            crm_client_id=e("CRM_CLIENT_ID", ""),
            crm_client_secret=e("CRM_CLIENT_SECRET", ""),
            db_path=e("SYNC_DB_PATH", cls.db_path),
            api_key=e("SYNC_API_KEY", ""),
            marketing_source_path=e("MARKETING_SOURCE_PATH", cls.marketing_source_path),
            http_timeout=float(e("HTTP_TIMEOUT_SECONDS", "10")),
            max_attempts=int(e("RETRY_MAX_ATTEMPTS", "6")),
            backoff_base=float(e("RETRY_BACKOFF_BASE_SECONDS", "0.5")),
            backoff_cap=float(e("RETRY_BACKOFF_CAP_SECONDS", "8")),
            query_batch_size=int(e("CRM_QUERY_BATCH_SIZE", "200")),
        )

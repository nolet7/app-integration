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
    database_url: str = ""  # postgresql://... (Cloud SQL); overrides db_path when set
    api_key: str = ""
    marketing_source_path: str = "sample_data/marketing_leads_day1.json"
    http_timeout: float = 10.0
    max_attempts: int = 6
    backoff_base: float = 0.5
    backoff_cap: float = 8.0
    query_batch_size: int = 200
    retry_budget_per_run: int = 500          # max retried calls in one run
    circuit_breaker_threshold: int = 5       # consecutive failed calls (after retries) before stopping the run
    api_budget_fraction: float = 0.8         # stop the run once this share of the daily CRM API limit is used
    run_lock_ttl_seconds: int = 900          # lease length; renewed while a run is making progress
    require_marketing_consent: bool = False  # True: contacts without an explicit consent flag are rejected
    marketing_source: str = ""               # file:<path> | dir:<path> | gs://bucket/prefix (overrides the path)
    # --- AI features (stages 2, 4, 5) ---
    llm_provider: str = "offline"            # offline | vertex
    gcp_project: str = ""
    vertex_location: str = "us-central1"
    vertex_model: str = "gemini-2.5-flash"   # check the models enabled in your project
    assistant_keys: str = ""                 # "key1:sales,key2:marketing,key3:analyst"
    assistant_role_map: str = ""             # iap users: "email:role,..." (otherwise viewers get analyst)
    llm_daily_token_budget: int = 2_000_000  # per feature per day; 0 = unlimited
    embedding_model: str = ""                # e.g. text-embedding-005: enables hybrid retrieval
    intake_enabled: bool = True
    # --- security ---
    api_keys: str = ""                       # SYNC_API_KEYS: comma-separated admin keys (rotation)
    operator_auth: str = "basic"             # basic | iap
    operator_users: str = ""                 # basic: "alice:<pbkdf2 hash>[:operator|viewer],..."
    operator_emails: str = ""                # iap: emails with the operator role
    viewer_emails: str = ""                  # iap: read-only dashboard access
    iap_audience: str = ""                   # iap: /projects/<number>/locations/<region>/services/<service>
    metrics_token: str = ""                  # Bearer token for /metrics scrapers
    api_rate_per_minute: int = 120
    assistant_rate_per_minute: int = 30
    # --- Google Cloud ---
    crm_id_token_audience: str = ""          # private Cloud Run CRM: send a Google ID token
    entities: list[str] = field(default_factory=lambda: ["account", "opportunity", "lead"])

    @property
    def db_target(self) -> str:
        return self.database_url or self.db_path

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
            database_url=e("SYNC_DATABASE_URL", ""),
            api_key=e("SYNC_API_KEY", ""),
            marketing_source_path=e("MARKETING_SOURCE_PATH", cls.marketing_source_path),
            http_timeout=float(e("HTTP_TIMEOUT_SECONDS", "10")),
            max_attempts=int(e("RETRY_MAX_ATTEMPTS", "6")),
            backoff_base=float(e("RETRY_BACKOFF_BASE_SECONDS", "0.5")),
            backoff_cap=float(e("RETRY_BACKOFF_CAP_SECONDS", "8")),
            query_batch_size=int(e("CRM_QUERY_BATCH_SIZE", "200")),
            retry_budget_per_run=int(e("RETRY_BUDGET_PER_RUN", "500")),
            circuit_breaker_threshold=int(e("CIRCUIT_BREAKER_THRESHOLD", "5")),
            api_budget_fraction=float(e("CRM_API_BUDGET_FRACTION", "0.8")),
            run_lock_ttl_seconds=int(e("RUN_LOCK_TTL_SECONDS", "900")),
            require_marketing_consent=e("REQUIRE_MARKETING_CONSENT", "false").lower() == "true",
            marketing_source=e("MARKETING_SOURCE", ""),
            llm_provider=e("LLM_PROVIDER", "offline"),
            gcp_project=e("GOOGLE_CLOUD_PROJECT", ""),
            vertex_location=e("VERTEX_LOCATION", "us-central1"),
            vertex_model=e("VERTEX_MODEL", "gemini-2.5-flash"),
            assistant_keys=e("ASSISTANT_KEYS", ""),
            assistant_role_map=e("ASSISTANT_ROLE_MAP", ""),
            llm_daily_token_budget=int(e("LLM_DAILY_TOKEN_BUDGET", "2000000")),
            embedding_model=e("EMBEDDING_MODEL", ""),
            intake_enabled=e("INTAKE_ENABLED", "true").lower() == "true",
            crm_id_token_audience=e("CRM_ID_TOKEN_AUDIENCE", ""),
            api_keys=e("SYNC_API_KEYS", ""),
            operator_auth=e("OPERATOR_AUTH", "basic"),
            operator_users=e("OPERATOR_USERS", ""),
            operator_emails=e("OPERATOR_EMAILS", ""),
            viewer_emails=e("VIEWER_EMAILS", ""),
            iap_audience=e("IAP_AUDIENCE", ""),
            api_rate_per_minute=int(e("API_RATE_PER_MINUTE", "120")),
            metrics_token=e("METRICS_TOKEN", ""),
            assistant_rate_per_minute=int(e("ASSISTANT_RATE_PER_MINUTE", "30")),
        )

    @property
    def admin_keys(self) -> list[str]:
        keys = [k.strip() for k in self.api_keys.split(",") if k.strip()]
        if self.api_key:
            keys.append(self.api_key)
        return keys

    def role_for_key(self, key: str) -> str | None:
        """SYNC_API_KEY is the admin key; ASSISTANT_KEYS map extra keys to assistant roles."""
        import secrets
        if key and any(secrets.compare_digest(key, k) for k in self.admin_keys):
            return "admin"
        for pair in filter(None, (p.strip() for p in self.assistant_keys.split(","))):
            k, _, role = pair.partition(":")
            if k and secrets.compare_digest(key, k.strip()):
                return role.strip()
        return None

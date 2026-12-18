"""Google Cloud credentials without extra SDKs.

On Cloud Run the metadata server hands out tokens for the service's own
service account:
  * access tokens, for Vertex AI calls
  * ID tokens, to call another private Cloud Run service (the CRM clone in the
    pilot). They are sent in X-Serverless-Authorization, so the CRM's own
    `Authorization: Bearer` OAuth header is left untouched.

Locally, set GOOGLE_OAUTH_ACCESS_TOKEN (e.g. from `gcloud auth print-access-token`)
to use Vertex AI from a laptop.
"""
from __future__ import annotations

import os
import threading
import time

import httpx

METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default"
HEADERS = {"Metadata-Flavor": "Google"}


class MetadataTokenSource:
    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=5)
        self._cache: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def _cached(self, key: str, fetch) -> str:
        with self._lock:
            tok, exp = self._cache.get(key, ("", 0.0))
            if tok and exp - 60 > time.time():
                return tok
            tok, ttl = fetch()
            self._cache[key] = (tok, time.time() + ttl)
            return tok

    def access_token(self) -> str:
        env = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN")
        if env:
            return env

        def fetch():
            r = self.client.get(f"{METADATA}/token", headers=HEADERS)
            r.raise_for_status()
            body = r.json()
            return body["access_token"], float(body.get("expires_in", 300))
        return self._cached("access", fetch)

    def id_token(self, audience: str) -> str:
        def fetch():
            r = self.client.get(f"{METADATA}/identity", params={"audience": audience, "format": "full"},
                                headers=HEADERS)
            r.raise_for_status()
            return r.text.strip(), 3000.0  # Google ID tokens live 1 hour
        return self._cached(f"id:{audience}", fetch)

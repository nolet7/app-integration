"""OAuth 2.0 client-credentials token handling for the CRM connector.

Credentials come only from environment variables. The token is cached in
memory and refreshed when the CRM answers 401 INVALID_SESSION_ID, which is how
Salesforce signals an expired or revoked session (it does not return
expires_in, so a client cannot rely on a timer).
"""
from __future__ import annotations

import threading

import httpx


class AuthError(Exception):
    """Credentials were rejected. Not retryable: an operator must fix config."""


class TokenManager:
    def __init__(self, client: httpx.Client, token_url: str, client_id: str, client_secret: str,
                 extra_headers=None):
        self.client = client
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret
        self._token: str | None = None
        self._instance_url: str | None = None
        self._lock = threading.Lock()
        self.refresh_count = 0
        self.extra_headers = extra_headers or (lambda: {})

    @property
    def instance_url(self) -> str | None:
        return self._instance_url

    def get_token(self, force: bool = False) -> str:
        with self._lock:
            if self._token and not force:
                return self._token
            if not self.client_id or not self.client_secret:
                raise AuthError("CRM_CLIENT_ID / CRM_CLIENT_SECRET are not set")
            resp = self.client.post(self.token_url, data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }, headers=self.extra_headers())
            if resp.status_code != 200:
                try:
                    detail = resp.json().get("error_description", resp.text)
                except ValueError:
                    detail = resp.text
                raise AuthError(f"token request failed ({resp.status_code}): {detail}")
            body = resp.json()
            self._token = body["access_token"]
            self._instance_url = body.get("instance_url")
            self.refresh_count += 1
            return self._token

    def invalidate(self) -> None:
        with self._lock:
            self._token = None

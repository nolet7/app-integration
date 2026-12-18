"""Authentication, authorisation and web-security controls for the sync service.

Operators (dashboard)
  OPERATOR_AUTH=basic   individual accounts: OPERATOR_USERS="alice:<hash>[:role],bob:<hash>:viewer"
                        (hashes from `python -m app.cli hash-password`); roles: operator | viewer
  OPERATOR_AUTH=iap     Google Identity-Aware Proxy in front of Cloud Run: the signed
                        X-Goog-IAP-JWT-Assertion header is verified (ES256, audience IAP_AUDIENCE);
                        OPERATOR_EMAILS / VIEWER_EMAILS decide the role
Every decision (conflict resolution, approvals, intake review) is attributed to an authenticated identity.

Machine access (API)
  SYNC_API_KEYS="current,next" admin keys (two allow rotation without downtime);
  ASSISTANT_KEYS="key:role,..." keys limited to the assistant endpoint.

Web controls: CSRF tokens on every form (double-submit cookie, SameSite=Strict), security headers,
and per-key rate limits.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Optional

import httpx
from fastapi import HTTPException, Request

PBKDF2_ROUNDS = 310_000
IAP_KEYS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
IAP_ISSUER = "https://cloud.google.com/iap"


@dataclass
class Principal:
    name: str
    role: str        # operator | viewer
    method: str      # basic | iap


# ------------------------------------------------------------------ passwords
def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2${PBKDF2_ROUNDS}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, rounds, salt, digest = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(rounds))
        return hmac.compare_digest(calc, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


def parse_users(spec: str) -> dict[str, tuple[str, str]]:
    users: dict[str, tuple[str, str]] = {}
    for entry in filter(None, (e.strip() for e in spec.split(","))):
        parts = entry.split(":")
        if len(parts) < 2:
            continue
        role = parts[2] if len(parts) > 2 and parts[2] in ("operator", "viewer") else "operator"
        users[parts[0]] = (parts[1], role)
    return users


# ----------------------------------------------------------------------- IAP
class IapVerifier:
    def __init__(self, audience: str, client: Optional[httpx.Client] = None, keys_url: str = IAP_KEYS_URL):
        self.audience, self.keys_url = audience, keys_url
        self.client = client or httpx.Client(timeout=5)
        self._keys: dict = {}
        self._fetched = 0.0
        self._lock = threading.Lock()

    def _jwks(self) -> dict:
        with self._lock:
            if not self._keys or time.time() - self._fetched > 3600:
                r = self.client.get(self.keys_url)
                r.raise_for_status()
                self._keys = {k["kid"]: k for k in r.json()["keys"]}
                self._fetched = time.time()
            return self._keys

    def verify(self, assertion: str) -> str:
        import jwt
        header = jwt.get_unverified_header(assertion)
        jwk = self._jwks().get(header.get("kid"))
        if jwk is None:
            raise HTTPException(401, "unknown IAP signing key")
        key = jwt.algorithms.ECAlgorithm.from_jwk(jwk)
        try:
            claims = jwt.decode(assertion, key=key, algorithms=["ES256"], audience=self.audience, issuer=IAP_ISSUER)
        except jwt.PyJWTError as exc:
            raise HTTPException(401, f"invalid IAP assertion: {type(exc).__name__}")
        return str(claims.get("email", "")).lower()


# --------------------------------------------------------------- authenticator
class OperatorAuth:
    def __init__(self, settings, iap: Optional[IapVerifier] = None):
        self.mode = settings.operator_auth
        self.users = parse_users(settings.operator_users)
        self.operators = {e.strip().lower() for e in settings.operator_emails.split(",") if e.strip()}
        self.viewers = {e.strip().lower() for e in settings.viewer_emails.split(",") if e.strip()}
        self.iap = iap or (IapVerifier(settings.iap_audience) if self.mode == "iap" else None)
        self._verified: dict[str, tuple[Principal, float]] = {}  # PBKDF2 is slow by design: cache successes 5 min

    def authenticate(self, request: Request) -> Principal:
        if self.mode == "iap":
            assertion = request.headers.get("X-Goog-IAP-JWT-Assertion")
            if not assertion:
                raise HTTPException(401, "missing IAP assertion")
            email = self.iap.verify(assertion)
            if email in self.operators:
                return Principal(email, "operator", "iap")
            if email in self.viewers:
                return Principal(email, "viewer", "iap")
            raise HTTPException(403, f"{email} is not allowed to use this dashboard")
        header = request.headers.get("Authorization", "")
        cache_key = hashlib.sha256(header.encode()).hexdigest()
        hit = self._verified.get(cache_key)
        if hit and hit[1] > time.time():
            return hit[0]
        if header.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
            except Exception:
                user, pw = "", ""
            entry = self.users.get(user)
            if entry and verify_password(pw, entry[0]):
                principal = Principal(user, entry[1], "basic")
                self._verified[cache_key] = (principal, time.time() + 300)
                return principal
        raise HTTPException(401, "operator login required", headers={"WWW-Authenticate": 'Basic realm="CRM Sync"'})


# ----------------------------------------------------------------------- CSRF
CSRF_COOKIE = "crm_sync_csrf"


async def verify_csrf(request: Request) -> None:
    """Double-submit token: the form field must match the SameSite=Strict cookie set with the page."""
    form = await request.form()  # cached by Starlette; the endpoint can read it again
    cookie = request.cookies.get(CSRF_COOKIE, "")
    sent = str(form.get("csrf", ""))
    if not cookie or not sent or not hmac.compare_digest(cookie, sent):
        raise HTTPException(403, "CSRF check failed: reload the page and try again")
    origin = request.headers.get("Origin")
    if origin and origin.split("://", 1)[-1] != request.headers.get("host", ""):
        raise HTTPException(403, "cross-origin form submission rejected")


SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


# ----------------------------------------------------------------- rate limit
class RateLimiter:
    """Token bucket per key. Per instance: with N instances the effective limit is N times higher."""

    def __init__(self, per_minute: int):
        self.rate = per_minute / 60.0
        self.capacity = float(per_minute)
        self.buckets: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def check(self, key: str) -> Optional[float]:
        """None if allowed, otherwise seconds until the next request is allowed."""
        now = time.monotonic()
        with self.lock:
            tokens, last = self.buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            if tokens >= 1:
                self.buckets[key] = (tokens - 1, now)
                return None
            self.buckets[key] = (tokens, now)
            return (1 - tokens) / self.rate


def client_key(request: Request) -> str:
    """Rate-limit identity: the API key's fingerprint, else the caller address."""
    key = request.headers.get("X-API-Key")
    if key:
        return "k:" + hashlib.sha256(key.encode()).hexdigest()[:16]
    fwd = request.headers.get("X-Forwarded-For", "")
    return "ip:" + (fwd.split(",")[0].strip() or (request.client.host if request.client else "?"))

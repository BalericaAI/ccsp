"""Per-user bearer tokens.

Tokens are random strings handed to each user once. Only their SHA-256 hashes
are stored, in a Secrets Manager secret shaped like:

    {"users": {"alice": {"sha256": "<hex>", "role": "operator", "created": "..."}}}

`scanctl mcp-user add|remove|list` edits that secret. The server re-reads it
every TOKEN_CACHE_SECONDS, and early (at most every 10 s) when it sees an
unknown token, so new users work within seconds and revoked ones stop working
within a minute.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from mcp.server.auth.provider import AccessToken

log = logging.getLogger("openvas_mcp.auth")

TOKEN_PREFIX = "ovm_"  # noqa: S105 - prefix, not a secret

# Role -> scopes. Tools check scopes, never role names.
ROLE_SCOPES: dict[str, list[str]] = {
    "viewer": ["scans:read", "reports:read"],
    "operator": ["scans:read", "reports:read", "scans:write"],
}


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_store(raw: str | None) -> dict[str, dict[str, Any]]:
    """Return {sha256: {"user": ..., "role": ...}} from the secret's JSON."""
    if not raw:
        return {}
    data = json.loads(raw)
    out: dict[str, dict[str, Any]] = {}
    for user, rec in (data.get("users") or {}).items():
        digest = (rec or {}).get("sha256", "")
        role = (rec or {}).get("role", "viewer")
        if role not in ROLE_SCOPES:
            log.warning("user %s has unknown role %r; skipping", user, role)
            continue
        if len(digest) != 64:
            log.warning("user %s has malformed hash; skipping", user)
            continue
        out[digest.lower()] = {"user": user, "role": role}
    return out


class TokenStore:
    """Thread-safe cache over a loader that returns the secret's JSON string."""

    def __init__(self, loader: Callable[[], str | None], ttl: int = 60, miss_refresh: int = 10):
        self._loader = loader
        self._ttl = ttl
        self._miss_refresh = miss_refresh
        self._lock = threading.Lock()
        self._by_hash: dict[str, dict[str, Any]] = {}
        self._loaded_at = 0.0

    def _refresh(self) -> None:
        try:
            self._by_hash = parse_store(self._loader())
            self._loaded_at = time.monotonic()
        except Exception:  # keep serving the last good copy
            log.exception("token store refresh failed")

    def lookup(self, token: str) -> dict[str, Any] | None:
        if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
            return None
        digest = hash_token(token)
        with self._lock:
            age = time.monotonic() - self._loaded_at
            if age > self._ttl:
                self._refresh()
            match = self._find(digest)
            if match is None and age > self._miss_refresh:
                self._refresh()
                match = self._find(digest)
            return match

    def _find(self, digest: str) -> dict[str, Any] | None:
        found = None
        # Compare against every entry in constant time; don't short-circuit.
        for stored, rec in self._by_hash.items():
            if hmac.compare_digest(stored, digest):
                found = rec
        return found


class StaticTokenVerifier:
    """mcp TokenVerifier backed by TokenStore."""

    def __init__(self, store: TokenStore):
        self._store = store

    async def verify_token(self, token: str) -> AccessToken | None:
        rec = self._store.lookup(token)
        if rec is None:
            return None
        return AccessToken(
            token="redacted",  # noqa: S106 - never keep the raw token
            client_id=rec["user"],
            subject=rec["user"],
            scopes=list(ROLE_SCOPES[rec["role"]]),
            claims={"role": rec["role"]},
        )


def secrets_manager_loader(secret_id: str, region: str) -> Callable[[], str | None]:
    import boto3

    client = boto3.client("secretsmanager", region_name=region)

    def load() -> str | None:
        try:
            return client.get_secret_value(SecretId=secret_id).get("SecretString")
        except client.exceptions.ResourceNotFoundException:
            # Secret exists but no user has been added yet (no version).
            return None

    return load


def secret_manager_loader(secret_name: str) -> Callable[[], str | None]:
    """GCP Secret Manager. secret_name: projects/PROJECT/secrets/NAME."""
    from google.api_core.exceptions import FailedPrecondition, NotFound
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()

    def load() -> str | None:
        try:
            resp = client.access_secret_version(name=f"{secret_name}/versions/latest")
        except (NotFound, FailedPrecondition):
            return None  # no users added yet, or latest version disabled
        return resp.payload.data.decode("utf-8")

    return load

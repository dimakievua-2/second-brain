"""Google service account: key file, signed JWT assertion, access token (cached in memory).

The token endpoint is a constant; a key file naming another one is refused. Nothing here logs or
prints the private key, the client email, the assertion, a token or a response body. Errors carry a
fixed code word only.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from secondbrain.modules.google.errors import (
    HTTP_TIMEOUT,
    AuthExpired,
    GoogleError,
    GoogleTemporary,
)

TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/calendar.events"
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"
ASSERTION_LIFETIME = 3600
EXPIRY_MARGIN = 60  # seconds before expiry at which a cached access token is renewed


@dataclass(frozen=True)
class ServiceAccountKey:
    client_email: str = field(repr=False)
    private_key: str = field(repr=False)
    private_key_id: str | None = field(repr=False)
    token_uri: str = TOKEN_URL

    def __repr__(self) -> str:
        return "ServiceAccountKey(...)"


def read_key_file(path: str | Path) -> ServiceAccountKey:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise GoogleError("no_key_file") from None
    except (OSError, ValueError):
        raise GoogleError("bad_key_file") from None
    if not isinstance(data, dict):
        raise GoogleError("bad_key_file")
    email, pem = data.get("client_email"), data.get("private_key")
    kid, uri = data.get("private_key_id"), data.get("token_uri", TOKEN_URL)
    if not (isinstance(email, str) and email and isinstance(pem, str) and pem):
        raise GoogleError("bad_key_file")
    if uri != TOKEN_URL or not (kid is None or isinstance(kid, str)):
        raise GoogleError("bad_key_file")
    try:
        loaded = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    except (ValueError, TypeError):
        raise GoogleError("bad_key_file") from None
    if not isinstance(loaded, rsa.RSAPrivateKey):
        raise GoogleError("bad_key_file")
    return ServiceAccountKey(email, pem, kid or None, uri)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _json_b64(obj: dict) -> str:
    return _b64(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


def build_assertion(key: ServiceAccountKey, now: datetime) -> str:
    """RS256 JWT for the token endpoint. No `sub`: the account acts as itself."""
    iat = int(now.timestamp())
    header: dict = {"alg": "RS256", "typ": "JWT"}
    if key.private_key_id:
        header["kid"] = key.private_key_id
    claims = {
        "iss": key.client_email,
        "scope": SCOPE,
        "aud": key.token_uri,
        "iat": iat,
        "exp": iat + ASSERTION_LIFETIME,
    }
    signing_input = f"{_json_b64(header)}.{_json_b64(claims)}"
    try:
        private = serialization.load_pem_private_key(key.private_key.encode("utf-8"), password=None)
        if not isinstance(private, rsa.RSAPrivateKey):
            raise TypeError
        signature = private.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    except (ValueError, TypeError):
        raise GoogleError("bad_key_file") from None
    return f"{signing_input}.{_b64(signature)}"


class ServiceAccountTokens:
    """Access tokens for the service account, cached in memory until shortly before expiry."""

    def __init__(
        self,
        http: httpx.Client,
        key: ServiceAccountKey,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._http = http
        self._key = key
        self._clock = clock
        self._wall = wall
        self._access: str | None = None
        self._expires = 0.0

    def get(self, force: bool = False) -> str:
        if not force and self._access is not None and self._clock() < self._expires:
            return self._access
        assertion = build_assertion(self._key, self._wall())
        try:
            resp = self._http.post(
                self._key.token_uri,
                data={"grant_type": GRANT_TYPE, "assertion": assertion},
                timeout=HTTP_TIMEOUT,
            )
        except httpx.HTTPError:
            raise GoogleTemporary("network") from None
        status = resp.status_code
        if status >= 500 or status == 429:
            raise GoogleTemporary(f"http_{status}")
        if status in (400, 401):
            raise AuthExpired("token_denied")
        if status != 200:
            raise GoogleTemporary(f"http_{status}")
        try:
            body = resp.json()
            token = body["access_token"]
            lifetime = float(body.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise GoogleTemporary("bad_answer") from None
        if not isinstance(token, str) or not token:
            raise GoogleTemporary("bad_answer")
        self._access = token
        self._expires = self._clock() + max(lifetime - EXPIRY_MARGIN, 0.0)
        return token


def calendar_enabled(
    file_path: str, calendar_id: str, jobs_enabled: bool = True
) -> tuple[bool, str]:
    """The one rule for 'push to Google Calendar': (enabled, reason code)."""
    if not jobs_enabled:
        return False, "jobs_off"
    if not Path(file_path).is_file():
        return False, "no_key_file"
    cid = calendar_id.strip()
    if not cid:
        return False, "calendar_id_missing"
    if cid.lower() == "primary":
        return False, "calendar_id_primary"
    return True, "ok"

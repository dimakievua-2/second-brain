"""Google OAuth for an installed app: consent URL (PKCE), code exchange, token file, refresh.

The endpoints are constants, never read from the client file. Only the refresh token is stored
(mode 0600, atomic write). Nothing here logs or prints a token, a code or a response body; errors
carry a fixed code word only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REDIRECT_URI = "http://127.0.0.1:8765/"
SCOPE_WRITE = "https://www.googleapis.com/auth/calendar.events.owned"
SCOPE_READ = "https://www.googleapis.com/auth/calendar.events.readonly"
SCOPES = (SCOPE_WRITE, SCOPE_READ)
EXPIRY_MARGIN = 60  # seconds before expiry at which a cached access token is renewed
HTTP_TIMEOUT = 20.0


class GoogleError(Exception):
    """Base class. `code` is a fixed word, safe to print and to store."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AuthExpired(GoogleError):
    """The refresh token no longer works (revoked, expired, wrong client): sign in again."""


class ConsentError(GoogleError):
    """The sign-in did not complete (denied, wrong state, no code, missing scope ...)."""


class GoogleTemporary(GoogleError):
    """Network trouble, 5xx or 429: retry later."""


@dataclass(frozen=True)
class ClientInfo:
    client_id: str
    client_secret: str


@dataclass(frozen=True)
class Grant:
    refresh_token: str
    scopes: tuple[str, ...]


def read_client_file(path: str | Path) -> ClientInfo:
    """`installed` (Desktop app) or `web` key of the JSON; only id and secret are used."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ConsentError("client_file_unreadable") from None
    section = data.get("installed") or data.get("web") if isinstance(data, dict) else None
    if not isinstance(section, dict):
        raise ConsentError("client_file_invalid")
    client_id, secret = section.get("client_id"), section.get("client_secret")
    if not (isinstance(client_id, str) and client_id and isinstance(secret, str) and secret):
        raise ConsentError("client_file_invalid")
    return ClientInfo(client_id, secret)


def new_state() -> str:
    return secrets.token_urlsafe(24)


def new_verifier() -> str:
    return secrets.token_urlsafe(64)  # 86 chars, within RFC 7636's 43..128


def challenge_for(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_consent_url(client_id: str, state: str, verifier: str) -> str:
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge_for(verifier),
            "code_challenge_method": "S256",
        }
    )
    return f"{AUTH_URL}?{query}"


def parse_redirect(pasted: str, expected_state: str) -> str:
    """The `code` from the address the browser failed to load. Never echoes the pasted text."""
    try:
        params = parse_qs(urlsplit(pasted.strip()).query)
    except ValueError:
        raise ConsentError("bad_url") from None
    if "error" in params:
        raise ConsentError("consent_denied")
    state = params.get("state", [""])[0]
    if not secrets.compare_digest(state.encode(), expected_state.encode()):
        raise ConsentError("state_mismatch")
    code = params.get("code", [""])[0]
    if not code:
        raise ConsentError("no_code")
    return code


def _post_token(http: httpx.Client, data: dict[str, str]) -> httpx.Response:
    try:
        return http.post(TOKEN_URL, data=data, timeout=HTTP_TIMEOUT)
    except httpx.HTTPError:
        raise GoogleTemporary("network") from None


def _error_word(resp: httpx.Response) -> str:
    """`error` of a Google error answer when it is a short plain word, else a generic one."""
    try:
        err = resp.json().get("error")
    except (ValueError, AttributeError):
        err = None
    if isinstance(err, str) and err.replace("_", "").isalnum() and len(err) <= 40:
        return err
    return f"http_{resp.status_code}"


def exchange_code(http: httpx.Client, client: ClientInfo, code: str, verifier: str) -> Grant:
    resp = _post_token(
        http,
        {
            "client_id": client.client_id,
            "client_secret": client.client_secret,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
        },
    )
    if resp.status_code >= 500 or resp.status_code == 429:
        raise GoogleTemporary(f"http_{resp.status_code}")
    if resp.status_code != 200:
        raise ConsentError(_error_word(resp))
    try:
        body = resp.json()
    except ValueError:
        raise ConsentError("bad_answer") from None
    refresh = body.get("refresh_token") if isinstance(body, dict) else None
    if not isinstance(refresh, str) or not refresh:
        raise ConsentError("no_refresh_token")
    scope = body.get("scope")
    granted = tuple(sorted(scope.split())) if isinstance(scope, str) else ()
    if not set(SCOPES) <= set(granted):
        raise ConsentError("missing_scope")
    return Grant(refresh, granted)


def write_token_file(
    path: str | Path, grant: Grant, now: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> None:
    """`{refresh_token, scopes, created_at}`, 0600 from creation, fsync, then rename into place."""
    target = Path(path)
    payload = json.dumps(
        {
            "refresh_token": grant.refresh_token,
            "scopes": list(grant.scopes),
            "created_at": now().isoformat(),
        }
    )
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".google_token.")  # mkstemp: mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_refresh_token(path: str | Path) -> str:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        token = data["refresh_token"]
    except (OSError, ValueError, KeyError, TypeError):
        raise AuthExpired("token_file_unreadable") from None
    if not isinstance(token, str) or not token:
        raise AuthExpired("token_file_unreadable")
    return token


class TokenSource:
    """Access tokens from the refresh token, cached in memory until shortly before expiry."""

    def __init__(
        self,
        http: httpx.Client,
        client: ClientInfo,
        refresh_token: str,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http
        self._client = client
        self._refresh = refresh_token
        self._clock = clock
        self._access: str | None = None
        self._expires = 0.0

    def get(self, force: bool = False) -> str:
        if not force and self._access is not None and self._clock() < self._expires:
            return self._access
        resp = _post_token(
            self._http,
            {
                "client_id": self._client.client_id,
                "client_secret": self._client.client_secret,
                "refresh_token": self._refresh,
                "grant_type": "refresh_token",
            },
        )
        if resp.status_code >= 500 or resp.status_code == 429:
            raise GoogleTemporary(f"http_{resp.status_code}")
        if resp.status_code != 200:
            word = _error_word(resp)
            # invalid_grant = revoked/expired; invalid_client / unauthorized_client = unusable
            raise AuthExpired(word)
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

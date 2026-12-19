"""Google Calendar v3 `events.insert` with our own event id (a retry can never duplicate).

Logs here: ids and HTTP status only, never titles, bodies or tokens.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from secondbrain.modules.google.errors import (
    HTTP_TIMEOUT,
    AuthExpired,
    GoogleError,
    GoogleTemporary,
)
from secondbrain.modules.google.service_account import ServiceAccountTokens

logger = logging.getLogger(__name__)

API = "https://www.googleapis.com/calendar/v3"
DEFAULT_DURATION = timedelta(minutes=60)
FILE_NAME_MAX = 80
SIGNATURE = "Saved by Second Brain"


def _one_line(value: str) -> str:
    return " ".join(value.split())


def build_event_body(
    *,
    event_id: str,
    title: str,
    starts_at: datetime,
    ends_at: datetime | None,
    all_day: bool,
    location: str | None,
    organisation: str | None,
    prep_items: Sequence[str],
    file_name: str | None,
    timezone: str,
) -> dict:
    """The JSON body. Pure: the same inputs always give the same body."""
    zone = ZoneInfo(timezone)
    start = starts_at.astimezone(zone)
    place = next((_one_line(v) for v in (location, organisation) if v and v.strip()), None)
    lines: list[str] = []
    items = [_one_line(i) for i in prep_items if i and i.strip()]
    if items:
        lines.append("Bring: " + ", ".join(items))
    if file_name and file_name.strip():
        lines.append(f"File: {_one_line(file_name)[:FILE_NAME_MAX]}")
    lines.append(SIGNATURE)
    body: dict = {
        "id": event_id,
        "summary": _one_line(title),
        "description": "\n".join(lines),
        "reminders": {"useDefault": True},
    }
    if place:
        body["location"] = place
    if all_day:
        body["start"] = {"date": start.date().isoformat()}
        body["end"] = {"date": (start.date() + timedelta(days=1)).isoformat()}
    else:
        end = ends_at.astimezone(zone) if ends_at is not None else None
        if end is None or end <= start:  # absolute 60 minutes: add in UTC, then show local
            end = (starts_at.astimezone(UTC) + DEFAULT_DURATION).astimezone(zone)
        body["start"] = {"dateTime": start.isoformat(), "timeZone": timezone}
        body["end"] = {"dateTime": end.isoformat(), "timeZone": timezone}
    return body


RATE_LIMIT_REASONS = {
    "rateLimitExceeded",
    "userRateLimitExceeded",
    "quotaExceeded",
    "calendarUsageLimitsExceeded",
}


def _is_rate_limit(resp: httpx.Response) -> bool:
    try:
        errors = resp.json()["error"]["errors"]
        return any(isinstance(e, dict) and e.get("reason") in RATE_LIMIT_REASONS for e in errors)
    except (ValueError, KeyError, TypeError):
        return False


@dataclass(frozen=True)
class InsertResult:
    created: bool  # False = it already existed (HTTP 409)
    google_event_id: str
    etag: str | None


class CalendarClient:
    def __init__(self, http: httpx.Client, tokens: ServiceAccountTokens) -> None:
        self._http = http
        self._tokens = tokens

    def check(self, calendar_id: str) -> None:
        """GET the calendar: proves the token works and the calendar is shared. Returns nothing."""
        url = f"{API}/calendars/{quote(calendar_id, safe='')}"
        resp = self._get(url, self._tokens.get())
        if resp.status_code == 401:
            resp = self._get(url, self._tokens.get(force=True))
            if resp.status_code == 401:
                raise AuthExpired("unauthorized")
        status = resp.status_code
        if status == 200:
            return
        if status >= 500 or status == 429:
            raise GoogleTemporary(f"http_{status}")
        if status == 403 and _is_rate_limit(resp):
            raise GoogleTemporary("rate_limit")
        if status in (403, 404):
            raise GoogleError("calendar_not_shared")
        raise GoogleTemporary(f"http_{status}")

    def _get(self, url: str, token: str) -> httpx.Response:
        try:
            return self._http.get(
                url, headers={"Authorization": f"Bearer {token}"}, timeout=HTTP_TIMEOUT
            )
        except httpx.HTTPError:
            raise GoogleTemporary("network") from None

    def insert(self, calendar_id: str, event_id: str, body: dict) -> InsertResult:
        """201 -> created, 409 -> already exists; 401 gets one forced refresh, then AuthExpired."""
        url = f"{API}/calendars/{quote(calendar_id, safe='')}/events"
        resp = self._post(url, body, self._tokens.get())
        if resp.status_code == 401:
            resp = self._post(url, body, self._tokens.get(force=True))
            if resp.status_code == 401:
                raise AuthExpired("unauthorized")
        status = resp.status_code
        logger.info("calendar insert: event %s http %d", event_id, status)
        if status == 409:
            return InsertResult(False, event_id, None)
        if status in (200, 201):
            try:
                data = resp.json()
            except ValueError:
                data = {}
            data = data if isinstance(data, dict) else {}
            etag = data.get("etag") if isinstance(data.get("etag"), str) else None
            gid = data.get("id") if isinstance(data.get("id"), str) else event_id
            return InsertResult(True, gid, etag)
        if status >= 500 or status == 429:
            raise GoogleTemporary(f"http_{status}")
        if status == 403:
            if _is_rate_limit(resp):  # Calendar answers rate limits with 403
                raise GoogleTemporary("rate_limit")
            raise AuthExpired("forbidden")
        raise GoogleTemporary(f"http_{status}")  # 400/404 etc.: retried, ends failed after 5 tries

    def _post(self, url: str, body: dict, token: str) -> httpx.Response:
        try:
            return self._http.post(
                url, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=HTTP_TIMEOUT
            )
        except httpx.HTTPError:
            raise GoogleTemporary("network") from None

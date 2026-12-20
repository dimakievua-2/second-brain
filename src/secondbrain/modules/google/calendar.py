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
    READ_TIMEOUT,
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


@dataclass(frozen=True)
class GoogleEvent:
    id: str
    title: str
    location: str | None
    starts_at: datetime  # aware, UTC
    ends_at: datetime  # aware, UTC; exclusive
    all_day: bool
    busy: bool


@dataclass(frozen=True)
class ListResult:
    events: list[GoogleEvent]
    truncated: bool  # a nextPageToken was present (never followed)


NO_TITLE = "(busy)"
LIST_PAGE_SIZE = 250
LIST_FIELDS = "items(id,status,summary,location,start,end,transparency),nextPageToken"


def _utc_z(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_point(raw: object, zone: ZoneInfo) -> tuple[datetime, bool] | None:
    """One `start`/`end` object -> (aware UTC datetime, all_day), or None when unusable."""
    if not isinstance(raw, dict):
        return None
    stamp = raw.get("dateTime")
    if isinstance(stamp, str):
        try:
            moment = datetime.fromisoformat(stamp)
        except ValueError:
            return None
        if moment.tzinfo is None:
            return None
        return moment.astimezone(UTC), False
    day = raw.get("date")
    if isinstance(day, str):
        try:
            parsed = datetime.fromisoformat(day)
        except ValueError:
            return None
        return parsed.replace(tzinfo=zone).astimezone(UTC), True
    return None


def parse_event(item: object, zone: ZoneInfo) -> GoogleEvent | None:
    """One `items[]` entry -> GoogleEvent. Pure; a bad or cancelled item gives None."""
    if not isinstance(item, dict) or item.get("status") == "cancelled":
        return None
    event_id = item.get("id")
    if not isinstance(event_id, str) or not event_id:
        return None
    start = _parse_point(item.get("start"), zone)
    end = _parse_point(item.get("end"), zone)
    if start is None or end is None or start[1] != end[1]:
        return None
    summary = item.get("summary")
    title = _one_line(summary) if isinstance(summary, str) else ""
    location = item.get("location")
    place = _one_line(location) if isinstance(location, str) and location.strip() else None
    return GoogleEvent(
        id=event_id,
        title=title or NO_TITLE,
        location=place,
        starts_at=start[0],
        ends_at=end[0],
        all_day=start[1],
        busy=item.get("transparency") != "transparent",
    )


class CalendarClient:
    def __init__(
        self,
        http: httpx.Client,
        tokens: ServiceAccountTokens,
        timezone: str = "Europe/Berlin",
    ) -> None:
        self._http = http
        self._tokens = tokens
        self._zone = ZoneInfo(timezone)

    def _events_get(
        self, calendar_id: str, params: dict[str, str | int], timeout: float
    ) -> httpx.Response:
        """GET events.list; 401 gets one forced refresh, then AuthExpired. Logs the status only."""
        url = f"{API}/calendars/{quote(calendar_id, safe='')}/events"
        resp = self._get(url, self._tokens.get(), params, timeout)
        if resp.status_code == 401:
            resp = self._get(url, self._tokens.get(force=True), params, timeout)
        logger.info("calendar list: http %d", resp.status_code)
        if resp.status_code == 401:
            raise AuthExpired("unauthorized")
        return resp

    def check(self, calendar_id: str) -> None:
        """events.list with one result: proves token, scope and sharing. Returns nothing.

        (`calendars.get` does not accept the `calendar.events` scope, so it is not used.)
        """
        resp = self._events_get(calendar_id, {"maxResults": 1, "fields": "kind"}, HTTP_TIMEOUT)
        status = resp.status_code
        if status == 200:
            return
        if status >= 500 or status == 429:
            raise GoogleTemporary(f"http_{status}")
        if status == 403:
            if _is_rate_limit(resp):
                raise GoogleTemporary("rate_limit")
            raise GoogleError("no_permission")
        if status == 404:
            raise GoogleError("calendar_not_shared")
        raise GoogleTemporary(f"http_{status}")

    def list_events(self, calendar_id: str, start_utc: datetime, end_utc: datetime) -> ListResult:
        """One page (250) of events overlapping [start_utc, end_utc). Never follows a page token."""
        params: dict[str, str | int] = {
            "timeMin": _utc_z(start_utc),
            "timeMax": _utc_z(end_utc),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": LIST_PAGE_SIZE,
            "fields": LIST_FIELDS,
        }
        resp = self._events_get(calendar_id, params, READ_TIMEOUT)
        status = resp.status_code
        if status >= 500 or status == 429:
            raise GoogleTemporary(f"http_{status}")
        if status == 403:
            if _is_rate_limit(resp):
                raise GoogleTemporary("rate_limit")
            raise AuthExpired("forbidden")
        if status != 200:
            raise GoogleTemporary(f"http_{status}")
        try:
            data = resp.json()
        except ValueError:
            raise GoogleTemporary("bad_response") from None
        if not isinstance(data, dict) or not isinstance(data.get("items", []), list):
            raise GoogleTemporary("bad_response")
        events = [e for e in (parse_event(i, self._zone) for i in data.get("items", [])) if e]
        return ListResult(events, truncated=bool(data.get("nextPageToken")))

    def _get(
        self,
        url: str,
        token: str,
        params: dict[str, str | int] | None = None,
        timeout: float = HTTP_TIMEOUT,
    ) -> httpx.Response:
        try:
            return self._http.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout,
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

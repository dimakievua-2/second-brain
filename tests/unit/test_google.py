"""Google service account, Calendar insert/check and the push job (MockTransport, no network).

All data is invented. Nothing here may reach the network.
"""

from __future__ import annotations

import base64
import json
import logging
import uuid
from datetime import UTC, datetime
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from secondbrain import cli
from secondbrain.modules.events import texts
from secondbrain.modules.events.plan import PlannedReminder
from secondbrain.modules.events.repo import PushView
from secondbrain.modules.google import errors
from secondbrain.modules.google import service_account as sa
from secondbrain.modules.google.calendar import CalendarClient, build_event_body
from secondbrain.modules.google.handler import AUTH_MESSAGE, CalendarPushHandler
from secondbrain.modules.jobs.registry import JobError, PermanentJobError

TZ = "Europe/Berlin"
BERLIN = ZoneInfo(TZ)
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
ACCESS = "at-SECRET-access"
EMAIL = "sb-test@project-x.iam.example"
KEY_ID = "kid-123"
CAL = "owner@example.org"

_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = _PRIVATE.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()


def http_with(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def token_ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3600})


def key_data(**kw) -> dict:
    data = {
        "type": "service_account",
        "client_email": EMAIL,
        "private_key": PEM,
        "private_key_id": KEY_ID,
        "token_uri": sa.TOKEN_URL,
    }
    data.update(kw)
    return data


def write_key(tmp_path, **kw) -> str:
    p = tmp_path / "key.json"
    p.write_text(json.dumps(key_data(**kw)))
    return str(p)


def make_key(tmp_path=None, **kw) -> sa.ServiceAccountKey:
    return sa.ServiceAccountKey(
        kw.get("client_email", EMAIL), kw.get("private_key", PEM), KEY_ID, sa.TOKEN_URL
    )


def b64d(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


# ---- key file ----------------------------------------------------------------------------------


def test_read_key_file_ok_and_repr_hides_secrets(tmp_path):
    key = sa.read_key_file(write_key(tmp_path))
    assert key.client_email == EMAIL and key.private_key_id == KEY_ID
    assert PEM not in repr(key) and EMAIL not in repr(key)


def test_read_key_file_missing(tmp_path):
    with pytest.raises(errors.GoogleError) as exc:
        sa.read_key_file(tmp_path / "nope.json")
    assert exc.value.code == "no_key_file"


def test_read_key_file_bad_json(tmp_path):
    p = tmp_path / "k.json"
    p.write_text("{not json")
    with pytest.raises(errors.GoogleError) as exc:
        sa.read_key_file(p)
    assert exc.value.code == "bad_key_file"


@pytest.mark.parametrize(
    "kw",
    [
        {"client_email": None},
        {"private_key": ""},
        {"private_key": "-----BEGIN PRIVATE KEY-----\nnope\n-----END PRIVATE KEY-----\n"},
        {"token_uri": "https://evil.example/token"},
    ],
)
def test_read_key_file_bad_content(tmp_path, kw):
    with pytest.raises(errors.GoogleError) as exc:
        sa.read_key_file(write_key(tmp_path, **kw))
    assert exc.value.code == "bad_key_file"


def test_read_key_file_not_an_object(tmp_path):
    p = tmp_path / "k.json"
    p.write_text("[1]")
    with pytest.raises(errors.GoogleError):
        sa.read_key_file(p)


# ---- assertion ---------------------------------------------------------------------------------


def test_assertion_header_claims_and_signature():
    jwt = sa.build_assertion(make_key(), NOW)
    h, c, s = jwt.split(".")
    assert "=" not in jwt
    assert json.loads(b64d(h)) == {"alg": "RS256", "typ": "JWT", "kid": KEY_ID}
    claims = json.loads(b64d(c))
    assert claims == {
        "iss": EMAIL,
        "scope": "https://www.googleapis.com/auth/calendar.events",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": int(NOW.timestamp()),
        "exp": int(NOW.timestamp()) + 3600,
    }
    assert "sub" not in claims
    _PRIVATE.public_key().verify(b64d(s), f"{h}.{c}".encode(), padding.PKCS1v15(), hashes.SHA256())


# ---- tokens ------------------------------------------------------------------------------------


def test_token_request_form_and_caching():
    calls = []
    clock = [1000.0]

    def handler(request):
        calls.append(parse_qs(request.content.decode()))
        return token_ok(request)

    ts = sa.ServiceAccountTokens(http_with(handler), make_key(), clock=lambda: clock[0])
    assert ts.get() == ACCESS and ts.get() == ACCESS
    assert len(calls) == 1
    assert calls[0]["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    assert set(calls[0]) == {"grant_type", "assertion"}  # no sub, no client secret
    assert calls[0]["assertion"][0].count(".") == 2
    clock[0] += 3600 - sa.EXPIRY_MARGIN - 1
    ts.get()
    assert len(calls) == 1
    clock[0] += 2
    ts.get()
    assert len(calls) == 2
    ts.get(force=True)
    assert len(calls) == 3


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, json={"error": "invalid_grant"}),
        httpx.Response(401),
    ],
)
def test_token_denied_is_auth_expired(response):
    with pytest.raises(errors.AuthExpired) as exc:
        sa.ServiceAccountTokens(http_with(lambda r: response), make_key()).get()
    assert exc.value.code == "token_denied"


@pytest.mark.parametrize("status", [429, 500, 503])
def test_token_server_trouble_is_temporary(status):
    with pytest.raises(errors.GoogleTemporary):
        sa.ServiceAccountTokens(http_with(lambda r: httpx.Response(status)), make_key()).get()


def test_token_network_error_and_bad_answer_are_temporary():
    def boom(request):
        raise httpx.ConnectError("boom")

    with pytest.raises(errors.GoogleTemporary):
        sa.ServiceAccountTokens(http_with(boom), make_key()).get()
    with pytest.raises(errors.GoogleTemporary):
        sa.ServiceAccountTokens(
            http_with(lambda r: httpx.Response(200, json={"x": 1})), make_key()
        ).get()


# ---- enable rules ------------------------------------------------------------------------------


def test_calendar_enabled_rules(tmp_path):
    path = write_key(tmp_path)
    assert sa.calendar_enabled(path, CAL) == (True, "ok")
    assert sa.calendar_enabled(path, CAL, jobs_enabled=False) == (False, "jobs_off")
    assert sa.calendar_enabled(str(tmp_path / "x.json"), CAL) == (False, "no_key_file")
    assert sa.calendar_enabled(path, "") == (False, "calendar_id_missing")
    assert sa.calendar_enabled(path, " Primary ") == (False, "calendar_id_primary")


def test_google_enabled_logs_one_line(tmp_path, caplog):
    from secondbrain.config import Settings
    from secondbrain.main import _google_enabled

    settings = Settings(
        postgres_db="d",
        postgres_user="u",
        postgres_password="p",
        google_service_account_file=write_key(tmp_path),
        google_calendar_id=CAL,
    )
    with caplog.at_level(logging.INFO, logger="secondbrain.main"):
        assert _google_enabled(settings) is True
    assert [r.getMessage() for r in caplog.records] == ["google calendar: enabled"]
    caplog.clear()
    off = settings.model_copy(update={"google_calendar_id": ""})
    with caplog.at_level(logging.INFO, logger="secondbrain.main"):
        assert _google_enabled(off) is False
    assert [r.getMessage() for r in caplog.records] == [
        "google calendar: disabled (calendar_id_missing)"
    ]


# ---- event body --------------------------------------------------------------------------------


def body(**kw):
    args = {
        "event_id": "ab" * 16,
        "title": "Dentist",
        "starts_at": datetime(2026, 12, 17, 9, 0, tzinfo=UTC),  # 10:00 Berlin
        "ends_at": None,
        "all_day": False,
        "location": None,
        "organisation": None,
        "prep_items": (),
        "file_name": None,
        "timezone": TZ,
    }
    args.update(kw)
    return build_event_body(**args)


def test_body_timed_without_end_is_sixty_minutes():
    b = body()
    assert b["id"] == "ab" * 16 and b["summary"] == "Dentist"
    assert b["start"] == {"dateTime": "2026-12-17T10:00:00+01:00", "timeZone": TZ}
    assert b["end"] == {"dateTime": "2026-12-17T11:00:00+01:00", "timeZone": TZ}
    assert b["reminders"] == {"useDefault": True}
    assert b["description"] == "Saved by Second Brain"
    assert "location" not in b


def test_body_timed_with_end():
    b = body(ends_at=datetime(2026, 12, 17, 9, 30, tzinfo=UTC))
    assert b["end"]["dateTime"] == "2026-12-17T10:30:00+01:00"


def test_body_end_not_after_start_falls_back():
    b = body(ends_at=datetime(2026, 12, 17, 8, 0, tzinfo=UTC))
    assert b["end"]["dateTime"] == "2026-12-17T11:00:00+01:00"


def test_body_all_day_uses_local_date_and_next_day():
    # 23:00 UTC on the 16th is 00:00 on the 17th in Berlin
    b = body(all_day=True, starts_at=datetime(2026, 12, 16, 23, 0, tzinfo=UTC), ends_at=NOW)
    assert b["start"] == {"date": "2026-12-17"} and b["end"] == {"date": "2026-12-18"}


def test_body_prep_and_file_in_description():
    b = body(prep_items=["pen", "  ID   card "], file_name="letter\n.pdf")
    assert b["description"].split("\n") == [
        "Bring: pen, ID card",
        "File: letter .pdf",
        "Saved by Second Brain",
    ]


def test_body_location_then_organisation():
    assert body(location="Main St 1", organisation="Clinic")["location"] == "Main St 1"
    assert body(organisation="Clinic")["location"] == "Clinic"
    assert body(location="  ", organisation=None).get("location") is None


def test_body_default_end_is_sixty_real_minutes_across_dst():
    # 2027-03-28 01:30 Berlin (CET) + 60 min = 03:30 CEST (the clock skips 02:00-03:00)
    start = datetime(2027, 3, 28, 0, 30, tzinfo=UTC)
    assert body(starts_at=start)["end"]["dateTime"] == "2027-03-28T03:30:00+02:00"


# ---- calendar insert and check -----------------------------------------------------------------


def make_client(api_handler, calls=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == sa.TOKEN_URL:
            if calls is not None:
                calls.append("token")
            return token_ok(request)
        if calls is not None:
            calls.append("api")
        return api_handler(request)

    http = http_with(handler)
    return CalendarClient(http, sa.ServiceAccountTokens(http, make_key()))


def test_insert_created_sends_bearer_and_body():
    seen = {}

    def ins(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "ab" * 16, "etag": '"e1"'})

    res = make_client(ins).insert("primary", "ab" * 16, {"id": "ab" * 16})
    assert res.created and res.etag == '"e1"' and res.google_event_id == "ab" * 16
    assert seen["url"] == "https://www.googleapis.com/calendar/v3/calendars/primary/events"
    assert seen["auth"] == f"Bearer {ACCESS}"


def test_insert_calendar_id_is_url_quoted():
    seen = {}

    def ins(request):
        seen["path"] = request.url.raw_path.decode()
        return httpx.Response(200, json={})

    make_client(ins).insert("me@example.org", "e", {})
    assert seen["path"] == "/calendar/v3/calendars/me%40example.org/events"


def test_insert_409_is_already_exists():
    res = make_client(lambda r: httpx.Response(409, json={})).insert("primary", "e1", {})
    assert not res.created and res.google_event_id == "e1" and res.etag is None


@pytest.mark.parametrize("status", [429, 500, 503])
def test_insert_server_trouble_is_temporary(status):
    with pytest.raises(errors.GoogleTemporary):
        make_client(lambda r: httpx.Response(status)).insert("primary", "e", {})


def test_insert_network_error_is_temporary():
    def ins(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(errors.GoogleTemporary):
        make_client(ins).insert("primary", "e", {})


def test_insert_401_refreshes_once_then_expires():
    calls = []
    with pytest.raises(errors.AuthExpired):
        make_client(lambda r: httpx.Response(401), calls).insert("primary", "e", {})
    assert calls == ["token", "api", "token", "api"]


def test_insert_401_then_ok_after_refresh():
    answers = iter([httpx.Response(401), httpx.Response(200, json={"id": "e"})])
    res = make_client(lambda r: next(answers)).insert("primary", "e", {})
    assert res.created


def test_insert_403_rate_limit_is_temporary_other_403_is_auth():
    limited = {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
    with pytest.raises(errors.GoogleTemporary):
        make_client(lambda r: httpx.Response(403, json=limited)).insert("primary", "e", {})
    denied = {"error": {"errors": [{"reason": "insufficientPermissions"}]}}
    with pytest.raises(errors.AuthExpired):
        make_client(lambda r: httpx.Response(403, json=denied)).insert("primary", "e", {})
    with pytest.raises(errors.AuthExpired):
        make_client(lambda r: httpx.Response(403, text="nope")).insert("primary", "e", {})


def test_check_ok_uses_events_list_not_calendars_get():
    seen = {}

    def api(request):
        seen["method"], seen["path"] = request.method, request.url.raw_path.decode()
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"kind": "calendar#events"})

    assert make_client(api).check(CAL) is None
    assert seen["method"] == "GET"
    assert seen["path"].startswith("/calendar/v3/calendars/owner%40example.org/events?")
    assert seen["params"] == {"maxResults": "1", "fields": "kind"}


def test_check_404_is_not_shared():
    with pytest.raises(errors.GoogleError) as exc:
        make_client(lambda r: httpx.Response(404, json={})).check(CAL)
    assert exc.value.code == "calendar_not_shared"


def test_check_403_insufficient_permissions_is_no_permission():
    denied = {"error": {"errors": [{"reason": "insufficientPermissions"}]}}
    with pytest.raises(errors.GoogleError) as exc:
        make_client(lambda r: httpx.Response(403, json=denied)).check(CAL)
    assert exc.value.code == "no_permission"
    assert type(exc.value) is errors.GoogleError
    with pytest.raises(errors.GoogleError) as exc:
        make_client(lambda r: httpx.Response(403, text="nope")).check(CAL)
    assert exc.value.code == "no_permission"


def test_check_rate_limit_and_5xx_are_temporary():
    limited = {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
    with pytest.raises(errors.GoogleTemporary):
        make_client(lambda r: httpx.Response(403, json=limited)).check(CAL)
    with pytest.raises(errors.GoogleTemporary):
        make_client(lambda r: httpx.Response(503)).check(CAL)


def test_check_401_refreshes_once():
    calls = []
    with pytest.raises(errors.AuthExpired):
        make_client(lambda r: httpx.Response(401), calls).check(CAL)
    assert calls == ["token", "api", "token", "api"]


# ---- list_events and the parser ----------------------------------------------------------------

BERLIN = ZoneInfo("Europe/Berlin")
START = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)
END = datetime(2026, 12, 23, 0, 0, tzinfo=UTC)


def test_list_events_request_params_and_timeout():
    seen = {}

    def api(request):
        seen["params"] = dict(request.url.params)
        seen["path"] = request.url.raw_path.decode()
        seen["timeout"] = request.extensions["timeout"]
        return httpx.Response(200, json={"items": []})

    res = make_client(api).list_events(CAL, START, END)
    assert res.events == [] and res.truncated is False
    assert seen["path"].startswith("/calendar/v3/calendars/owner%40example.org/events?")
    assert seen["params"] == {
        "timeMin": "2026-12-22T00:00:00Z",
        "timeMax": "2026-12-23T00:00:00Z",
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": "250",
        "fields": "items(id,status,summary,location,start,end,transparency),nextPageToken",
    }
    assert seen["timeout"]["read"] == errors.READ_TIMEOUT == 8.0


def test_list_events_params_are_utc_for_aware_non_utc_input():
    seen = {}

    def api(request):
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={})

    start = datetime(2026, 12, 22, 1, 0, tzinfo=BERLIN)
    make_client(api).list_events(CAL, start, start.replace(hour=23))
    assert seen["params"]["timeMin"] == "2026-12-22T00:00:00Z"
    assert seen["params"]["timeMax"] == "2026-12-22T22:00:00Z"


def test_check_keeps_the_long_timeout():
    seen = {}

    def api(request):
        seen["timeout"] = request.extensions["timeout"]
        return httpx.Response(200, json={})

    make_client(api).check(CAL)
    assert seen["timeout"]["read"] == errors.HTTP_TIMEOUT


def test_list_events_parses_items_and_truncated_flag():
    items = [
        {
            "id": "a1",
            "summary": "  Dentist \n  visit ",
            "location": "Main St",
            "start": {"dateTime": "2026-12-22T10:00:00+01:00"},
            "end": {"dateTime": "2026-12-22T11:00:00+01:00"},
        },
        {"id": "gone", "status": "cancelled", "start": {}, "end": {}},
        {"id": "b2", "start": {"date": "2026-12-22"}, "end": {"date": "2026-12-23"}},
    ]
    res = make_client(
        lambda r: httpx.Response(200, json={"items": items, "nextPageToken": "x"})
    ).list_events(CAL, START, END)
    assert res.truncated is True
    assert [e.id for e in res.events] == ["a1", "b2"]
    first = res.events[0]
    assert first.title == "Dentist visit" and first.location == "Main St"
    assert first.starts_at == datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
    assert first.ends_at == datetime(2026, 12, 22, 10, 0, tzinfo=UTC) and not first.all_day


def _ev(**kw):
    base = {
        "id": "e1",
        "summary": "X",
        "start": {"dateTime": "2026-12-22T10:00:00+01:00"},
        "end": {"dateTime": "2026-12-22T11:00:00+01:00"},
    }
    base.update(kw)
    return base


def test_parse_event_all_day_local_midnights_across_dst_week():
    from secondbrain.modules.google.calendar import parse_event

    winter = parse_event(_ev(start={"date": "2026-03-28"}, end={"date": "2026-03-29"}), BERLIN)
    assert winter.all_day
    assert winter.starts_at == datetime(2026, 3, 27, 23, 0, tzinfo=UTC)
    assert winter.ends_at == datetime(2026, 3, 28, 23, 0, tzinfo=UTC)
    two = parse_event(_ev(start={"date": "2026-03-29"}, end={"date": "2026-03-31"}), BERLIN)
    assert two.starts_at == datetime(2026, 3, 28, 23, 0, tzinfo=UTC)  # CET midnight
    assert two.ends_at == datetime(2026, 3, 30, 22, 0, tzinfo=UTC)  # CEST midnight (23h day)


def test_parse_event_no_summary_is_busy_word_and_transparent_is_not_busy():
    from secondbrain.modules.google.calendar import parse_event

    item = _ev(transparency="transparent")
    del item["summary"]
    ev = parse_event(item, BERLIN)
    assert ev.title == "(busy)" and ev.busy is False
    assert parse_event(_ev(summary="   "), BERLIN).title == "(busy)"
    assert parse_event(_ev(), BERLIN).busy is True
    assert parse_event(_ev(transparency="opaque"), BERLIN).busy is True


@pytest.mark.parametrize(
    "item",
    [
        None,
        "text",
        _ev(id=None),
        _ev(id=5),
        _ev(id=""),
        _ev(status="cancelled"),
        _ev(start=None),
        _ev(end={}),
        _ev(start={"dateTime": "2026-12-22T10:00:00"}),  # naive
        _ev(start={"dateTime": "garbage"}),
        _ev(start={"date": "garbage"}),
        _ev(start={"date": "2026-12-22"}),  # mixed all-day / timed
        _ev(start={"dateTime": 5}),
    ],
)
def test_parse_event_broken_items_are_dropped(item):
    from secondbrain.modules.google.calendar import parse_event

    assert parse_event(item, BERLIN) is None


def test_list_events_one_bad_item_does_not_hide_the_others():
    items = [{"id": 1}, _ev(id="ok")]
    res = make_client(lambda r: httpx.Response(200, json={"items": items})).list_events(
        CAL, START, END
    )
    assert [e.id for e in res.events] == ["ok"]


@pytest.mark.parametrize("status", [429, 500, 503, 400, 404])
def test_list_events_status_errors_are_temporary(status):
    with pytest.raises(errors.GoogleTemporary):
        make_client(lambda r: httpx.Response(status)).list_events(CAL, START, END)


def test_list_events_403_rate_limit_is_temporary_other_403_is_auth():
    limited = {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
    with pytest.raises(errors.GoogleTemporary):
        make_client(lambda r: httpx.Response(403, json=limited)).list_events(CAL, START, END)
    with pytest.raises(errors.AuthExpired):
        make_client(lambda r: httpx.Response(403, json={})).list_events(CAL, START, END)


def test_list_events_network_error_and_401_twice():
    def slow(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(errors.GoogleTemporary):
        make_client(slow).list_events(CAL, START, END)
    calls = []
    with pytest.raises(errors.AuthExpired):
        make_client(lambda r: httpx.Response(401), calls).list_events(CAL, START, END)
    assert calls == ["token", "api", "token", "api"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[1]),
        httpx.Response(200, json={"items": "x"}),
    ],
)
def test_list_events_unusable_200_is_not_an_empty_list(response):
    with pytest.raises(errors.GoogleTemporary) as exc:
        make_client(lambda r: response).list_events(CAL, START, END)
    assert exc.value.code == "bad_response"


def test_list_and_check_logs_hold_status_only(caplog):
    title = "Secret Title Q"
    items = [_ev(summary=title)]
    with caplog.at_level(logging.DEBUG):
        client = make_client(
            lambda r: httpx.Response(200, json={"items": items, "nextPageToken": "TOKEN9"})
        )
        client.list_events(CAL, START, END)
        client.check(CAL)
    assert "calendar list: http 200" in caplog.text
    for secret in (CAL, title, "TOKEN9", "2026-12-22", "timeMin", ACCESS, "/events"):
        assert secret not in caplog.text


# ---- push job ----------------------------------------------------------------------------------


EVENT_ID = uuid.uuid4()
MESSAGE_ID = uuid.uuid4()


def view(**kw) -> PushView:
    args = {
        "event_id": EVENT_ID,
        "status": "confirmed",
        "deleted": False,
        "message_id": MESSAGE_ID,
        "starts_at": datetime(2026, 12, 17, 9, 0, tzinfo=UTC),
        "ends_at": None,
        "all_day": False,
        "title": "Dentist",
        "location": None,
        "organisation": None,
        "prep_items": ("pen",),
        "file_name": None,
        "google_event_id": None,
    }
    args.update(kw)
    return PushView(**args)


class FakePushRepo:
    def __init__(self, v: PushView | None, notice_due: bool = True) -> None:
        self.v = v
        self.notice_due = notice_due
        self.synced: list[tuple] = []

    def load(self, event_id):
        return self.v

    def mark_synced(self, event_id, calendar_id, google_event_id, etag, now):
        self.synced.append((event_id, calendar_id, google_event_id, etag, now))

    def auth_notice_due(self, now):
        return self.notice_due


class FakeCalendar:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def insert(self, calendar_id, event_id, body):
        self.calls.append((calendar_id, event_id, body))
        if self.error:
            raise self.error
        return self.result


def handler_for(repo, cal, replies):
    return CalendarPushHandler(repo, cal, lambda m, t: replies.append((m, t)), CAL, TZ, lambda: NOW)


def test_push_creates_and_stores_ids():
    from secondbrain.modules.google.calendar import InsertResult

    repo = FakePushRepo(view())
    cal = FakeCalendar(InsertResult(True, EVENT_ID.hex, '"e"'))
    handler_for(repo, cal, [])({"event_id": str(EVENT_ID)})
    assert cal.calls[0][1] == EVENT_ID.hex
    assert cal.calls[0][2]["description"].startswith("Bring: pen")
    assert repo.synced == [(EVENT_ID, CAL, EVENT_ID.hex, '"e"', NOW)]


def test_push_409_is_done_without_etag():
    from secondbrain.modules.google.calendar import InsertResult

    repo = FakePushRepo(view())
    handler_for(repo, FakeCalendar(InsertResult(False, EVENT_ID.hex, None)), [])(
        {"event_id": str(EVENT_ID)}
    )
    assert repo.synced[0][3] is None and repo.synced[0][2] == EVENT_ID.hex


@pytest.mark.parametrize(
    "v",
    [view(status="cancelled"), view(deleted=True), view(google_event_id="already")],
)
def test_push_skips_cancelled_deleted_or_synced(v):
    cal = FakeCalendar()
    handler_for(FakePushRepo(v), cal, [])({"event_id": str(EVENT_ID)})
    assert cal.calls == []


def test_push_missing_event_and_bad_payload_are_permanent():
    with pytest.raises(PermanentJobError):
        handler_for(FakePushRepo(None), FakeCalendar(), [])({"event_id": str(EVENT_ID)})
    with pytest.raises(PermanentJobError):
        handler_for(FakePushRepo(view()), FakeCalendar(), [])({"event_id": "nope"})
    with pytest.raises(PermanentJobError):
        handler_for(FakePushRepo(view()), FakeCalendar(), [])({})


def test_push_temporary_error_is_retried():
    cal = FakeCalendar(error=errors.GoogleTemporary("http_503"))
    with pytest.raises(JobError) as exc:
        handler_for(FakePushRepo(view()), cal, [])({"event_id": str(EVENT_ID)})
    assert not isinstance(exc.value, PermanentJobError) and exc.value.reason == "http_503"


def test_push_auth_lost_is_permanent_with_one_message():
    replies = []
    cal = FakeCalendar(error=errors.AuthExpired("token_denied"))
    with pytest.raises(PermanentJobError) as exc:
        handler_for(FakePushRepo(view()), cal, replies)({"event_id": str(EVENT_ID)})
    assert exc.value.reason == "google_auth"
    assert replies == [(MESSAGE_ID, AUTH_MESSAGE)]
    assert "access denied" in AUTH_MESSAGE


def test_push_auth_lost_within_24h_sends_no_second_message():
    replies = []
    cal = FakeCalendar(error=errors.AuthExpired("token_denied"))
    with pytest.raises(PermanentJobError):
        handler_for(FakePushRepo(view(), notice_due=False), cal, replies)(
            {"event_id": str(EVENT_ID)}
        )
    assert replies == []


def test_push_auth_reply_failure_does_not_hide_the_permanent_error():
    def broken(m, t):
        raise RuntimeError("down")

    h = CalendarPushHandler(
        FakePushRepo(view()), FakeCalendar(error=errors.AuthExpired("x")), broken, CAL, TZ
    )
    with pytest.raises(PermanentJobError):
        h({"event_id": str(EVENT_ID)})


def test_push_logs_hold_no_title_token_or_body(caplog):
    from secondbrain.modules.google.calendar import InsertResult

    repo = FakePushRepo(view(title="Very Private Title", prep_items=("secret thing",)))
    cal = FakeCalendar(InsertResult(True, EVENT_ID.hex, '"e"'))
    with caplog.at_level(logging.DEBUG):
        handler_for(repo, cal, [])({"event_id": str(EVENT_ID)})
        with pytest.raises(PermanentJobError):
            handler_for(repo, FakeCalendar(error=errors.AuthExpired("token_denied")), [])(
                {"event_id": str(EVENT_ID)}
            )
    text = caplog.text
    assert "Very Private Title" not in text and "secret thing" not in text
    assert ACCESS not in text


def test_calendar_logs_hold_no_secrets(caplog):
    captured = []

    def api(request):
        captured.append(request)
        return httpx.Response(200, json={"id": "e"})

    with caplog.at_level(logging.DEBUG):
        client = make_client(api)
        client.insert(CAL, "e1", {"summary": "Very Private Title"})
        client.check(CAL)
    text = caplog.text
    assert "Very Private Title" not in text
    assert ACCESS not in text and CAL not in text
    assert EMAIL not in text and "PRIVATE KEY" not in text and PEM not in text


def test_httpx_loggers_are_pinned_to_warning():
    from secondbrain.logging_config import configure_logging

    configure_logging()
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


# ---- reply text --------------------------------------------------------------------------------


def test_saved_reply_google_note():
    planned = [PlannedReminder("evening_before", datetime(2026, 12, 16, 17, 0, tzinfo=UTC))]
    base = texts.saved_reply(planned, TZ)
    assert texts.saved_reply(planned, TZ, google=True) == base + " Adding to Google Calendar."
    assert (
        texts.saved_reply([], TZ, google=True)
        == "Saved ✓ No reminders (too soon). Adding to Google Calendar."
    )
    assert texts.saved_reply(None, TZ, google=True) == "Saved ✓"


# ---- CLI ---------------------------------------------------------------------------------------


def run_check(tmp_path, capsys, handler, *, calendar_id=CAL, key=None):
    files = (key if key is not None else write_key(tmp_path), calendar_id)
    rc = cli.main(["google-check"], google_http=http_with(handler), google_files=files)
    return rc, capsys.readouterr().out


def api_ok(request):
    if str(request.url) == sa.TOKEN_URL:
        return token_ok(request)
    return httpx.Response(200, json={"id": CAL})


def test_cli_google_check_ok(tmp_path, capsys):
    rc, out = run_check(tmp_path, capsys, api_ok)
    assert (rc, out) == (0, "ok\n")


def test_cli_google_check_all_failure_words(tmp_path, capsys):
    def denied(request):
        return httpx.Response(400, json={"error": "invalid_grant"})

    def not_shared(request):
        if str(request.url) == sa.TOKEN_URL:
            return token_ok(request)
        return httpx.Response(404, json={})

    def no_permission(request):
        if str(request.url) == sa.TOKEN_URL:
            return token_ok(request)
        return httpx.Response(
            403, json={"error": {"errors": [{"reason": "insufficientPermissions"}]}}
        )

    def rate_limited(request):
        if str(request.url) == sa.TOKEN_URL:
            return token_ok(request)
        return httpx.Response(403, json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}})

    def down(request):
        return httpx.Response(503)

    def offline(request):
        raise httpx.ConnectError("x")

    cases = [
        (denied, {}, "token_denied"),
        (not_shared, {}, "calendar_not_shared"),
        (no_permission, {}, "no_permission"),
        (rate_limited, {}, "network"),
        (down, {}, "network"),
        (offline, {}, "network"),
        (api_ok, {"calendar_id": ""}, "calendar_id_missing"),
        (api_ok, {"calendar_id": "primary"}, "calendar_id_missing"),
        (api_ok, {"key": str(tmp_path / "missing.json")}, "no_key_file"),
    ]
    for handler, kw, word in cases:
        rc, out = run_check(tmp_path, capsys, handler, **kw)
        assert (rc, out.strip()) == (1, word)
    bad = tmp_path / "bad.json"
    bad.write_text("nope")
    rc, out = run_check(tmp_path, capsys, api_ok, key=str(bad))
    assert (rc, out.strip()) == (1, "bad_key_file")


def test_cli_google_check_prints_no_secret(tmp_path, capsys, caplog):
    seen = []

    def handler(request):
        if str(request.url) == sa.TOKEN_URL:
            seen.append(request.content.decode())
        return api_ok(request)

    with caplog.at_level(logging.DEBUG):
        rc, out = run_check(tmp_path, capsys, handler)
    assert rc == 0 and seen
    assembled = out + caplog.text
    assertion = parse_qs(seen[0])["assertion"][0]
    for secret in (PEM, EMAIL, assertion, ACCESS, "PRIVATE KEY"):
        assert secret not in assembled


class FakeBackfill:
    def __init__(self, n):
        self.n, self.enqueued = n, 0

    def count_backfill(self, now):
        return self.n

    def enqueue_backfill(self, now):
        self.enqueued += self.n
        return self.n


def test_cli_backfill_counts_and_dry_run(tmp_path, capsys):
    files = (write_key(tmp_path), CAL)
    repo = FakeBackfill(3)
    assert (
        cli.main(["calendar-push-backfill", "--dry-run"], google_files=files, push_repo=repo) == 0
    )
    assert "3 to queue" in capsys.readouterr().out and repo.enqueued == 0
    assert cli.main(["calendar-push-backfill"], google_files=files, push_repo=repo) == 0
    out = capsys.readouterr().out
    assert out.startswith("3 queued") and repo.enqueued == 3
    assert "backend must have been restarted" in out


def test_cli_backfill_hint_only_when_something_was_queued(tmp_path, capsys):
    files = (write_key(tmp_path), CAL)
    assert cli.main(["calendar-push-backfill"], google_files=files, push_repo=FakeBackfill(0)) == 0
    assert capsys.readouterr().out == "0 queued\n"


@pytest.mark.parametrize(
    ("calendar_id", "reason"), [("", "calendar_id_missing"), ("primary", "calendar_id_primary")]
)
def test_cli_backfill_refuses_when_disabled(tmp_path, capsys, calendar_id, reason):
    repo = FakeBackfill(3)
    files = (write_key(tmp_path), calendar_id)
    assert cli.main(["calendar-push-backfill"], google_files=files, push_repo=repo) == 2
    assert repo.enqueued == 0 and reason in capsys.readouterr().out


def test_cli_backfill_refuses_without_key_file(tmp_path, capsys):
    repo = FakeBackfill(3)
    files = (str(tmp_path / "missing.json"), CAL)
    assert cli.main(["calendar-push-backfill"], google_files=files, push_repo=repo) == 2
    assert repo.enqueued == 0 and "no_key_file" in capsys.readouterr().out


# ---- lazy client in main -----------------------------------------------------------------------


def _settings(key_file):
    from secondbrain.config import Settings

    return Settings(
        postgres_db="d",
        postgres_user="u",
        postgres_password="p",
        google_service_account_file=str(key_file),
        google_calendar_id=CAL,
    )


def test_lazy_calendar_rereads_key_file_after_auth_loss(tmp_path, monkeypatch):
    from secondbrain.main import _LazyCalendar

    key_file = tmp_path / "key.json"
    key_file.write_text(json.dumps(key_data(client_email="old@example.iam")))
    seen: list[str] = []

    def fake_get(self, force=False):
        seen.append(self._key.client_email)
        if self._key.client_email == "old@example.iam":
            raise errors.AuthExpired("token_denied")
        return "access"

    monkeypatch.setattr(sa.ServiceAccountTokens, "get", fake_get)
    lazy = _LazyCalendar(_settings(key_file))
    with pytest.raises(errors.AuthExpired):
        lazy.insert("primary", "e", {})
    key_file.write_text(json.dumps(key_data(client_email="new@example.iam")))
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **k: httpx.Response(200, json={"id": "e"}))
    assert lazy.insert("primary", "e", {}).created
    assert seen == ["old@example.iam", "new@example.iam"]


def test_lazy_calendar_bad_key_file_is_auth_expired(tmp_path):
    from secondbrain.main import _LazyCalendar

    with pytest.raises(errors.AuthExpired) as exc:
        _LazyCalendar(_settings(tmp_path / "missing.json")).insert("primary", "e", {})
    assert exc.value.code == "no_key_file"


def test_auth_error_string_matches_the_runner_format():
    from secondbrain.modules.events.repo import AUTH_ERROR

    exc = PermanentJobError("google_auth")
    assert AUTH_ERROR == f"{type(exc).__name__}: {exc.reason}"


def test_backfill_query_compiles_with_bound_parameters():
    from sqlalchemy.dialects import postgresql

    from secondbrain.modules.events.repo import SqlPushRepo

    class Session:
        stmt = None

        def scalars(self, stmt):
            self.stmt = stmt
            return []

    s = Session()
    assert SqlPushRepo(None)._backfill_ids(s, NOW) == []  # type: ignore[arg-type]
    sql = str(s.stmt.compile(dialect=postgresql.dialect()))
    assert "event.google_event_id IS NULL" in sql and "NOT (EXISTS" in sql
    assert "calendar_push" not in sql  # bound, not interpolated


def test_overlap_queries_compile_with_bound_parameters():
    from sqlalchemy.dialects import postgresql

    from secondbrain.modules.events.repo import own_google_ids, timed_overlaps

    class Session:
        stmt = None

        def execute(self, stmt):
            self.stmt = stmt
            return []

    uid = uuid.uuid4()
    s = Session()
    assert own_google_ids(s, uid, START, END) == set()  # type: ignore[arg-type]
    sql = str(s.stmt.compile(dialect=postgresql.dialect()))
    assert "event.google_event_id" in sql and "event.deleted_at IS NULL" in sql
    assert "IS NOT NULL" not in sql  # no NULL filter: the event id is the other id (R1)
    assert timed_overlaps(s, uid, START, END) == []  # type: ignore[arg-type]
    sql = str(s.stmt.compile(dialect=postgresql.dialect()))
    assert "coalesce(event.ends_at" in sql and "event.all_day IS false" in sql
    assert "event.status" in sql and str(uid) not in sql


def test_lazy_calendar_shares_one_client_and_resets_after_auth_loss(tmp_path, monkeypatch):
    from secondbrain.main import _LazyCalendar
    from secondbrain.modules.google.calendar import CalendarClient, ListResult

    key_file = tmp_path / "key.json"
    key_file.write_text(json.dumps(key_data()))
    outcomes = iter([ListResult([], False), errors.AuthExpired("forbidden"), ListResult([], True)])
    calls = []

    def fake_list(self, calendar_id, start, end):
        calls.append(self)
        out = next(outcomes)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(CalendarClient, "list_events", fake_list)
    lazy = _LazyCalendar(_settings(key_file))
    lazy.list_events("c", START, END)
    with pytest.raises(errors.AuthExpired):
        lazy.list_events("c", START, END)
    assert lazy.list_events("c", START, END).truncated is True
    assert calls[1] is calls[0]  # same client until the auth loss
    assert calls[2] is not calls[0]  # a fresh client afterwards
    monkeypatch.setattr(CalendarClient, "insert", lambda self, *a: calls.append(self) or "ok")
    assert lazy.insert("c", "e", {}) == "ok" and calls[3] is calls[2]  # insert shares it


# ---- config ------------------------------------------------------------------------------------


def test_google_settings_defaults():
    from secondbrain.config import Settings

    f = Settings.model_fields
    assert f["google_service_account_file"].default == "/run/sb-secrets/google_service_account.json"
    assert f["google_calendar_id"].default == ""
    assert "google_token_file" not in f and "google_client_secret_file" not in f

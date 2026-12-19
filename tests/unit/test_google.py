"""Google sign-in, token refresh, Calendar insert and the push job (MockTransport, no network).

All data is invented. Nothing here may reach the network.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import uuid
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest

from secondbrain import cli
from secondbrain.modules.events import texts
from secondbrain.modules.events.plan import PlannedReminder
from secondbrain.modules.events.repo import PushView
from secondbrain.modules.google import oauth
from secondbrain.modules.google.calendar import CalendarClient, build_event_body
from secondbrain.modules.google.handler import AUTH_MESSAGE, CalendarPushHandler
from secondbrain.modules.jobs.registry import JobError, PermanentJobError

TZ = "Europe/Berlin"
BERLIN = ZoneInfo(TZ)
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
SECRET_TOKEN = "rt-SECRET-refresh"
ACCESS = "at-SECRET-access"
CLIENT = oauth.ClientInfo("cid.apps.example", "csecret-xyz")


def http_with(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def token_ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3600})


# ---- consent url -------------------------------------------------------------------------------


def test_consent_url_has_scopes_pkce_state_offline_consent():
    verifier = oauth.new_verifier()
    url = oauth.build_consent_url("cid", "st4te", verifier)
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == oauth.AUTH_URL
    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert q["scope"].split() == [oauth.SCOPE_WRITE, oauth.SCOPE_READ]
    assert q["access_type"] == "offline" and q["prompt"] == "consent"
    assert q["state"] == "st4te" and q["client_id"] == "cid"
    assert q["redirect_uri"] == "http://127.0.0.1:8765/" and q["response_type"] == "code"
    assert q["code_challenge_method"] == "S256"
    assert q["code_challenge"] == oauth.challenge_for(verifier)
    assert verifier not in url
    assert 43 <= len(verifier) <= 128


def test_pkce_challenge_matches_rfc_example():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert oauth.challenge_for(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


# ---- pasted address ----------------------------------------------------------------------------


def test_parse_redirect_ok():
    assert (
        oauth.parse_redirect("http://127.0.0.1:8765/?state=S&code=4%2Fabc&scope=x", "S") == "4/abc"
    )


@pytest.mark.parametrize(
    ("pasted", "word"),
    [
        ("http://127.0.0.1:8765/?state=OTHER&code=c", "state_mismatch"),
        ("http://127.0.0.1:8765/?state=S&error=access_denied", "consent_denied"),
        ("http://127.0.0.1:8765/?state=S", "no_code"),
        ("not a url", "state_mismatch"),
        ("", "state_mismatch"),
    ],
)
def test_parse_redirect_errors(pasted, word):
    with pytest.raises(oauth.ConsentError) as exc:
        oauth.parse_redirect(pasted, "S")
    assert exc.value.code == word
    assert pasted not in str(exc.value) or pasted == ""


# ---- client file -------------------------------------------------------------------------------


def test_client_file_installed_and_web(tmp_path):
    for key in ("installed", "web"):
        p = tmp_path / f"{key}.json"
        p.write_text(json.dumps({key: {"client_id": "a", "client_secret": "b", "token_uri": "x"}}))
        assert oauth.read_client_file(p) == oauth.ClientInfo("a", "b")


def test_client_file_invalid(tmp_path):
    p = tmp_path / "c.json"
    p.write_text("{}")
    with pytest.raises(oauth.ConsentError):
        oauth.read_client_file(p)
    with pytest.raises(oauth.ConsentError):
        oauth.read_client_file(tmp_path / "missing.json")


# ---- code exchange -----------------------------------------------------------------------------


def exchange(body, status=200):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["form"] = parse_qs(request.content.decode())
        return httpx.Response(status, json=body)

    return seen, lambda: oauth.exchange_code(http_with(handler), CLIENT, "the-code", "ver1f1er")


def test_exchange_ok_sends_pkce_verifier():
    seen, run = exchange(
        {"refresh_token": SECRET_TOKEN, "scope": f"{oauth.SCOPE_READ} {oauth.SCOPE_WRITE}"}
    )
    grant = run()
    assert grant.refresh_token == SECRET_TOKEN
    assert set(grant.scopes) == set(oauth.SCOPES)
    assert seen["url"] == oauth.TOKEN_URL
    assert seen["form"]["code_verifier"] == ["ver1f1er"]
    assert seen["form"]["grant_type"] == ["authorization_code"]


def test_exchange_without_refresh_token():
    _, run = exchange({"access_token": "x", "scope": " ".join(oauth.SCOPES)})
    with pytest.raises(oauth.ConsentError) as exc:
        run()
    assert exc.value.code == "no_refresh_token"


def test_exchange_missing_scope():
    _, run = exchange({"refresh_token": SECRET_TOKEN, "scope": oauth.SCOPE_WRITE})
    with pytest.raises(oauth.ConsentError) as exc:
        run()
    assert exc.value.code == "missing_scope"
    assert SECRET_TOKEN not in str(exc.value)


def test_exchange_rejected_code_gives_error_word_only():
    _, run = exchange({"error": "invalid_grant", "error_description": "secret text"}, status=400)
    with pytest.raises(oauth.ConsentError) as exc:
        run()
    assert exc.value.code == "invalid_grant"


# ---- token file --------------------------------------------------------------------------------


def test_token_file_is_0600_atomic_and_has_no_access_token(tmp_path):
    path = tmp_path / "google_token.json"
    grant = oauth.Grant(SECRET_TOKEN, tuple(oauth.SCOPES))
    oauth.write_token_file(path, grant, lambda: NOW)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    data = json.loads(path.read_text())
    assert set(data) == {"refresh_token", "scopes", "created_at"}
    assert data["refresh_token"] == SECRET_TOKEN
    assert os.listdir(tmp_path) == ["google_token.json"]  # no temp file left
    oauth.write_token_file(path, oauth.Grant("rt2", tuple(oauth.SCOPES)), lambda: NOW)
    assert oauth.read_refresh_token(path) == "rt2"
    assert os.listdir(tmp_path) == ["google_token.json"]


def test_read_refresh_token_missing_file(tmp_path):
    with pytest.raises(oauth.AuthExpired):
        oauth.read_refresh_token(tmp_path / "nope.json")


# ---- refresh and caching -----------------------------------------------------------------------


def test_token_source_caches_until_shortly_before_expiry():
    calls = []
    clock = [1000.0]

    def handler(request):
        calls.append(parse_qs(request.content.decode()))
        return token_ok(request)

    ts = oauth.TokenSource(http_with(handler), CLIENT, SECRET_TOKEN, clock=lambda: clock[0])
    assert ts.get() == ACCESS and ts.get() == ACCESS
    assert len(calls) == 1 and calls[0]["grant_type"] == ["refresh_token"]
    clock[0] += 3600 - oauth.EXPIRY_MARGIN - 1
    ts.get()
    assert len(calls) == 1
    clock[0] += 2
    ts.get()
    assert len(calls) == 2
    ts.get(force=True)
    assert len(calls) == 3


def test_token_source_invalid_grant_is_auth_expired():
    def handler(request):
        return httpx.Response(400, json={"error": "invalid_grant"})

    with pytest.raises(oauth.AuthExpired) as exc:
        oauth.TokenSource(http_with(handler), CLIENT, SECRET_TOKEN).get()
    assert exc.value.code == "invalid_grant"


@pytest.mark.parametrize("status", [429, 500, 503])
def test_token_source_server_trouble_is_temporary(status):
    with pytest.raises(oauth.GoogleTemporary):
        oauth.TokenSource(http_with(lambda r: httpx.Response(status)), CLIENT, SECRET_TOKEN).get()


def test_token_source_network_error_is_temporary():
    def handler(request):
        raise httpx.ConnectError("boom")

    with pytest.raises(oauth.GoogleTemporary):
        oauth.TokenSource(http_with(handler), CLIENT, SECRET_TOKEN).get()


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


# ---- calendar insert ---------------------------------------------------------------------------


def make_client(insert_handler, calls=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == oauth.TOKEN_URL:
            if calls is not None:
                calls.append("token")
            return token_ok(request)
        if calls is not None:
            calls.append("insert")
        return insert_handler(request)

    http = http_with(handler)
    return CalendarClient(http, oauth.TokenSource(http, CLIENT, SECRET_TOKEN))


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
    with pytest.raises(oauth.GoogleTemporary):
        make_client(lambda r: httpx.Response(status)).insert("primary", "e", {})


def test_insert_network_error_is_temporary():
    def ins(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(oauth.GoogleTemporary):
        make_client(ins).insert("primary", "e", {})


def test_insert_401_refreshes_once_then_expires():
    calls = []
    with pytest.raises(oauth.AuthExpired):
        make_client(lambda r: httpx.Response(401), calls).insert("primary", "e", {})
    assert calls == ["token", "insert", "token", "insert"]


def test_insert_401_then_ok_after_refresh():
    answers = iter([httpx.Response(401), httpx.Response(200, json={"id": "e"})])
    res = make_client(lambda r: next(answers)).insert("primary", "e", {})
    assert res.created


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
    return CalendarPushHandler(
        repo, cal, lambda m, t: replies.append((m, t)), "primary", TZ, lambda: NOW
    )


def test_push_creates_and_stores_ids():
    from secondbrain.modules.google.calendar import InsertResult

    repo = FakePushRepo(view())
    cal = FakeCalendar(InsertResult(True, EVENT_ID.hex, '"e"'))
    handler_for(repo, cal, [])({"event_id": str(EVENT_ID)})
    assert cal.calls[0][1] == EVENT_ID.hex
    assert cal.calls[0][2]["description"].startswith("Bring: pen")
    assert repo.synced == [(EVENT_ID, "primary", EVENT_ID.hex, '"e"', NOW)]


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
    cal = FakeCalendar(error=oauth.GoogleTemporary("http_503"))
    with pytest.raises(JobError) as exc:
        handler_for(FakePushRepo(view()), cal, [])({"event_id": str(EVENT_ID)})
    assert not isinstance(exc.value, PermanentJobError) and exc.value.reason == "http_503"


def test_push_auth_lost_is_permanent_with_one_message():
    replies = []
    cal = FakeCalendar(error=oauth.AuthExpired("invalid_grant"))
    with pytest.raises(PermanentJobError) as exc:
        handler_for(FakePushRepo(view()), cal, replies)({"event_id": str(EVENT_ID)})
    assert exc.value.reason == "google_auth"
    assert replies == [(MESSAGE_ID, AUTH_MESSAGE)]


def test_push_auth_lost_within_24h_sends_no_second_message():
    replies = []
    cal = FakeCalendar(error=oauth.AuthExpired("invalid_grant"))
    with pytest.raises(PermanentJobError):
        handler_for(FakePushRepo(view(), notice_due=False), cal, replies)(
            {"event_id": str(EVENT_ID)}
        )
    assert replies == []


def test_push_auth_reply_failure_does_not_hide_the_permanent_error():
    def broken(m, t):
        raise RuntimeError("down")

    h = CalendarPushHandler(
        FakePushRepo(view()), FakeCalendar(error=oauth.AuthExpired("x")), broken, "primary", TZ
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
            handler_for(repo, FakeCalendar(error=oauth.AuthExpired("invalid_grant")), [])(
                {"event_id": str(EVENT_ID)}
            )
    text = caplog.text
    assert "Very Private Title" not in text and "secret thing" not in text
    assert SECRET_TOKEN not in text and ACCESS not in text


def test_calendar_insert_logs_no_body_or_token(caplog):
    def ins(request):
        return httpx.Response(200, json={"id": "e"})

    with caplog.at_level(logging.DEBUG, logger="secondbrain"):
        make_client(ins).insert("me@example.org", "e1", {"summary": "Very Private Title"})
    assert "Very Private Title" not in caplog.text
    assert ACCESS not in caplog.text and "me@example.org" not in caplog.text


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


def write_client(tmp_path):
    p = tmp_path / "client.json"
    p.write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "cs"}}))
    return str(p)


def run_auth(tmp_path, capsys, answer_for, handler):
    """Runs `google-auth`; returns (exit code, token path, everything printed)."""
    token = tmp_path / "token.json"
    printed: list[str] = []

    def ask(prompt):
        printed.append(capsys.readouterr().out)
        return answer_for(printed[-1])

    rc = cli.main(
        ["google-auth"],
        google_http=http_with(handler),
        google_files=(write_client(tmp_path), str(token)),
        ask=ask,
    )
    return rc, token, "".join(printed) + capsys.readouterr().out


def state_of(printed: str) -> str:
    url = next(line for line in printed.splitlines() if line.startswith(oauth.AUTH_URL))
    return parse_qs(urlsplit(url).query)["state"][0]


def test_cli_google_auth_signs_in(tmp_path, capsys):
    def handler(request):
        return httpx.Response(
            200, json={"refresh_token": SECRET_TOKEN, "scope": " ".join(oauth.SCOPES)}
        )

    rc, token, out = run_auth(
        tmp_path,
        capsys,
        lambda printed: f"http://127.0.0.1:8765/?state={state_of(printed)}&code=abc-code",
        handler,
    )
    assert rc == 0
    assert "Google Calendar: signed in, scopes ok." in out
    assert SECRET_TOKEN not in out and "abc-code" not in out
    assert stat.S_IMODE(os.stat(token).st_mode) == 0o600


def test_cli_google_auth_wrong_state_writes_nothing(tmp_path, capsys):
    rc, token, out = run_auth(
        tmp_path,
        capsys,
        lambda printed: "http://127.0.0.1:8765/?state=bad&code=abc",
        lambda r: None,
    )
    assert rc == 2 and not token.exists()
    assert "state_mismatch" in out


def test_cli_google_check_ok_and_invalid_grant(tmp_path, capsys):
    token = tmp_path / "token.json"
    oauth.write_token_file(token, oauth.Grant(SECRET_TOKEN, oauth.SCOPES), lambda: NOW)
    files = (write_client(tmp_path), str(token))
    assert (
        cli.main(["google-auth", "--check"], google_http=http_with(token_ok), google_files=files)
        == 0
    )
    assert capsys.readouterr().out.strip() == "ok"

    def bad(request):
        return httpx.Response(400, json={"error": "invalid_grant"})

    assert cli.main(["google-auth", "--check"], google_http=http_with(bad), google_files=files) == 1
    out = capsys.readouterr().out
    assert out.strip() == "invalid_grant" and SECRET_TOKEN not in out


class FakeBackfill:
    def __init__(self, n):
        self.n, self.enqueued = n, 0

    def count_backfill(self, now):
        return self.n

    def enqueue_backfill(self, now):
        self.enqueued += self.n
        return self.n


def test_cli_backfill_counts_and_dry_run(tmp_path, capsys):
    token = tmp_path / "token.json"
    token.write_text("{}")
    files = (str(tmp_path / "c.json"), str(token))
    repo = FakeBackfill(3)
    assert (
        cli.main(["calendar-push-backfill", "--dry-run"], google_files=files, push_repo=repo) == 0
    )
    assert "3 to queue" in capsys.readouterr().out and repo.enqueued == 0
    assert cli.main(["calendar-push-backfill"], google_files=files, push_repo=repo) == 0
    assert capsys.readouterr().out.startswith("3 queued") and repo.enqueued == 3


def test_cli_backfill_refuses_without_token_file(tmp_path, capsys):
    repo = FakeBackfill(3)
    files = (str(tmp_path / "c.json"), str(tmp_path / "missing.json"))
    assert cli.main(["calendar-push-backfill"], google_files=files, push_repo=repo) == 2
    assert repo.enqueued == 0 and "not enabled" in capsys.readouterr().out


def test_insert_403_rate_limit_is_temporary_other_403_is_auth():
    limited = {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
    with pytest.raises(oauth.GoogleTemporary):
        make_client(lambda r: httpx.Response(403, json=limited)).insert("primary", "e", {})
    denied = {"error": {"errors": [{"reason": "insufficientPermissions"}]}}
    with pytest.raises(oauth.AuthExpired):
        make_client(lambda r: httpx.Response(403, json=denied)).insert("primary", "e", {})
    with pytest.raises(oauth.AuthExpired):
        make_client(lambda r: httpx.Response(403, text="nope")).insert("primary", "e", {})


def test_body_default_end_is_sixty_real_minutes_across_dst():
    # 2027-03-28 01:30 Berlin (CET) + 60 min = 03:30 CEST (the clock skips 02:00-03:00)
    start = datetime(2027, 3, 28, 0, 30, tzinfo=UTC)
    assert body(starts_at=start)["end"]["dateTime"] == "2027-03-28T03:30:00+02:00"


def test_lazy_calendar_rereads_token_file_after_auth_loss(tmp_path, monkeypatch):
    from secondbrain.config import Settings
    from secondbrain.main import _LazyCalendar

    client_file = write_client(tmp_path)
    token_file = tmp_path / "token.json"
    oauth.write_token_file(token_file, oauth.Grant("old", oauth.SCOPES), lambda: NOW)
    settings = Settings(
        postgres_db="d",
        postgres_user="u",
        postgres_password="p",
        google_client_secret_file=client_file,
        google_token_file=str(token_file),
    )
    seen: list[str] = []

    def fake_get(self, force=False):
        seen.append(self._refresh)
        if self._refresh == "old":
            raise oauth.AuthExpired("invalid_grant")
        return "access"

    monkeypatch.setattr(oauth.TokenSource, "get", fake_get)
    lazy = _LazyCalendar(settings)
    with pytest.raises(oauth.AuthExpired):
        lazy.insert("primary", "e", {})
    oauth.write_token_file(token_file, oauth.Grant("new", oauth.SCOPES), lambda: NOW)
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **k: httpx.Response(200, json={"id": "e"}))
    assert lazy.insert("primary", "e", {}).created
    assert seen == ["old", "new"]


def test_lazy_calendar_bad_client_file_is_auth_expired(tmp_path):
    from secondbrain.config import Settings
    from secondbrain.main import _LazyCalendar

    settings = Settings(
        postgres_db="d",
        postgres_user="u",
        postgres_password="p",
        google_client_secret_file=str(tmp_path / "missing.json"),
        google_token_file=str(tmp_path / "token.json"),
    )
    with pytest.raises(oauth.AuthExpired):
        _LazyCalendar(settings).insert("primary", "e", {})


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


# ---- config ------------------------------------------------------------------------------------


def test_google_settings_defaults():
    from secondbrain.config import Settings

    f = Settings.model_fields
    assert f["google_client_secret_file"].default == "/run/sb-secrets/google_client_secret.json"
    assert f["google_token_file"].default == "/run/sb-secrets/google_token.json"
    assert f["google_calendar_id"].default == "primary"

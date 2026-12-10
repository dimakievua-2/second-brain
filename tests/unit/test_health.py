import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from secondbrain.config import SettingsError
from secondbrain.db.session import get_connector
from secondbrain.main import create_app

SECRET = "db-host.internal:5432 secret-pw"


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value


class FakeConn:
    def __init__(self, revision=None, fail_execute=False):
        self.revision = revision
        self.fail_execute = fail_execute

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *_a, **_k):
        if self.fail_execute:
            raise OperationalError("SELECT", {}, Exception(SECRET))
        return FakeResult(self.revision)


def _client(connector):
    app = create_app()
    app.dependency_overrides[get_connector] = lambda: connector
    return TestClient(app)


def _raise(exc):
    def connector():
        raise exc

    return connector


def test_ok():
    r = _client(lambda: FakeConn("0001_foundation")).get("/health")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "db": "ok",
        "schema": "0001_foundation",
        "simplex": "disabled",
        "jobs": "disabled",
        "file_store": "disabled",
        "ocr": "missing",
    }


def test_ocr_field_follows_state():
    app = create_app()
    app.dependency_overrides[get_connector] = lambda: lambda: FakeConn("0005_document_pages")
    app.state.ocr = "ok"
    assert TestClient(app).get("/health").json()["ocr"] == "ok"


def test_jobs_and_file_store_fields_follow_state():
    app = create_app()
    app.dependency_overrides[get_connector] = lambda: lambda: FakeConn("0004_documents")
    app.state.job_runner = FakeRunner("running")
    app.state.file_store = "missing_keys"
    body = TestClient(app).get("/health").json()
    assert body["jobs"] == "running" and body["file_store"] == "missing_keys"


def test_components_are_in_the_503_body():
    app = create_app()
    app.dependency_overrides[get_connector] = lambda: _raise(
        OperationalError("connect", {}, Exception(SECRET))
    )
    app.state.job_runner = FakeRunner("stopped")
    app.state.file_store = "ok"
    r = TestClient(app).get("/health")
    assert r.status_code == 503
    assert r.json()["jobs"] == "stopped" and r.json()["file_store"] == "ok"


class FakeRunner:
    def __init__(self, status):
        self.status = status


@pytest.mark.parametrize("status", ["connected", "disconnected", "not_paired"])
def test_simplex_field_follows_runner(status):
    app = create_app()
    app.dependency_overrides[get_connector] = lambda: lambda: FakeConn("0003_simplex_pairing")
    app.state.simplex_runner = FakeRunner(status)
    r = TestClient(app).get("/health")
    assert r.status_code == 200
    assert r.json()["simplex"] == status


def test_simplex_does_not_change_http_status_when_db_down():
    app = create_app()
    app.dependency_overrides[get_connector] = lambda: _raise(
        OperationalError("connect", {}, Exception(SECRET))
    )
    app.state.simplex_runner = FakeRunner("connected")
    r = TestClient(app).get("/health")
    assert r.status_code == 503
    assert r.json()["simplex"] == "connected"


@pytest.mark.parametrize(
    "connector",
    [
        _raise(OperationalError("connect", {}, Exception(SECRET))),  # connect fails (500 bug)
        lambda: FakeConn(fail_execute=True),  # fails at execute
        _raise(SettingsError("invalid or missing environment variables: POSTGRES_PASSWORD")),
    ],
    ids=["connect", "execute", "settings"],
)
def test_degraded(connector, caplog):
    with caplog.at_level(logging.DEBUG):
        r = _client(connector).get("/health")
    assert r.status_code == 503
    assert r.json() == {
        "status": "degraded",
        "db": "unavailable",
        "simplex": "disabled",
        "jobs": "disabled",
        "file_store": "disabled",
        "ocr": "missing",
    }
    assert SECRET not in r.text
    log = caplog.text
    assert "db unavailable" in log
    for part in ("db-host", "secret-pw", "5432", "postgresql"):
        assert part not in log


def test_connector_dependency_opens_nothing(monkeypatch):
    for n in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"):
        monkeypatch.delenv(n, raising=False)
    assert callable(get_connector())  # no settings read, cannot fail

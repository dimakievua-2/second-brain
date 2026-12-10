import pytest

from secondbrain.config import Settings, SettingsError, load_settings

REQUIRED = ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD")


@pytest.fixture
def clean_env(monkeypatch):
    for name in (*REQUIRED, "POSTGRES_HOST", "POSTGRES_PORT", "APP_TIMEZONE"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_url_defaults_and_hidden_password(clean_env):
    clean_env.setenv("POSTGRES_DB", "db1")
    clean_env.setenv("POSTGRES_USER", "u1")
    clean_env.setenv("POSTGRES_PASSWORD", "s3cret-pw")
    s = load_settings()
    url = s.database_url()
    assert url.drivername == "postgresql+psycopg"
    assert (url.host, url.port, url.database) == ("postgres", 5432, "db1")
    assert s.app_timezone == "Europe/Berlin"
    for text in (repr(s), str(s), url.render_as_string(hide_password=True), repr(url)):
        assert "s3cret-pw" not in text


def test_special_characters_are_quoted(clean_env):
    s = Settings(postgres_db="d", postgres_user="u", postgres_password="p@ss/w:rd#?")
    rendered = s.database_url().render_as_string(hide_password=False)
    assert "p@ss/w:rd#?" not in rendered
    assert s.database_url().password == "p@ss/w:rd#?"


def test_simplex_approve_relays_default_and_override(clean_env):
    base = {"postgres_db": "d", "postgres_user": "u", "postgres_password": "p"}
    assert Settings(**base).simplex_approve_relays is True
    assert Settings(**base, simplex_approve_relays=False).simplex_approve_relays is False


def test_simplex_files_dir_default_and_override(clean_env):
    base = {"postgres_db": "d", "postgres_user": "u", "postgres_password": "p"}
    assert Settings(**base).simplex_files_dir == "/inbox"
    assert Settings(**base, simplex_files_dir="/x/in").simplex_files_dir == "/x/in"


@pytest.mark.parametrize("bad", ["", "inbox", "./in", "/a b"])
def test_simplex_files_dir_must_be_absolute(bad):
    with pytest.raises(ValueError):
        Settings(postgres_db="d", postgres_user="u", postgres_password="p", simplex_files_dir=bad)


def test_missing_variable_names_only(clean_env):
    clean_env.setenv("POSTGRES_DB", "db1")
    clean_env.setenv("POSTGRES_USER", "very-secret-user")
    with pytest.raises(SettingsError) as err:
        load_settings()
    msg = str(err.value)
    assert "POSTGRES_PASSWORD" in msg
    assert "very-secret-user" not in msg and "db1" not in msg

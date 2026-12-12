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


BASE = {"postgres_db": "d", "postgres_user": "u", "postgres_password": "p"}


def test_extraction_defaults(clean_env):
    s = Settings(**BASE)
    assert (s.text_min_chars, s.ocr_max_pages, s.ocr_langs) == (25, 30, "deu+ukr+eng")
    assert (s.work_dir, s.extract_slice_seconds, s.tool_mem_limit_mb) == ("/run/sb-work", 60, 1536)


@pytest.mark.parametrize(
    "override",
    [
        {"text_min_chars": 0},
        {"ocr_max_pages": 0},
        {"extract_slice_seconds": 0},
        {"tool_mem_limit_mb": 255},
        {"ocr_langs": ""},
        {"ocr_langs": "deu+"},
        {"ocr_langs": "deu ukr"},
        {"ocr_langs": "deu;rm"},
        {"ocr_langs": "DEU"},
        {"work_dir": "relative/dir"},
        {"work_dir": "/a b"},
        {"work_dir": ""},
    ],
)
def test_extraction_settings_are_validated(override):
    with pytest.raises(ValueError):
        Settings(**BASE, **override)


def test_extraction_settings_accept_valid_overrides(clean_env):
    s = Settings(
        **BASE, ocr_langs="eng", tool_mem_limit_mb=256, work_dir="/tmp/w", text_min_chars=1
    )
    assert (s.ocr_langs, s.tool_mem_limit_mb, s.work_dir, s.text_min_chars) == (
        "eng",
        256,
        "/tmp/w",
        1,
    )
    assert Settings(**BASE, ocr_langs="chi_sim+eng").ocr_langs == "chi_sim+eng"


def test_ollama_defaults_and_validation(clean_env):
    s = Settings(**BASE)
    assert (s.ollama_url, s.ollama_model) == ("http://ollama:11434", "qwen3.5:4b")
    assert (s.ollama_timeout_seconds, s.ollama_num_ctx) == (180, 4096)
    assert s.ollama_keep_alive == "30m"
    for bad in (
        {"ollama_timeout_seconds": 0},
        {"ollama_num_ctx": 0},
        {"ollama_keep_alive": "soon"},
        {"ollama_keep_alive": "30"},
        {"ollama_keep_alive": "-2"},
    ):
        with pytest.raises(ValueError):
            Settings(**BASE, **bad)
    for good in ("90s", "2h", "-1"):
        assert Settings(**BASE, ollama_keep_alive=good).ollama_keep_alive == good


def test_capture_doc_max_chars_default_and_validation(clean_env):
    assert Settings(**BASE).capture_doc_max_chars == 3000
    assert Settings(**BASE, capture_doc_max_chars=1500).capture_doc_max_chars == 1500
    with pytest.raises(ValueError):
        Settings(**BASE, capture_doc_max_chars=0)


def test_missing_variable_names_only(clean_env):
    clean_env.setenv("POSTGRES_DB", "db1")
    clean_env.setenv("POSTGRES_USER", "very-secret-user")
    with pytest.raises(SettingsError) as err:
        load_settings()
    msg = str(err.value)
    assert "POSTGRES_PASSWORD" in msg
    assert "very-secret-user" not in msg and "db1" not in msg

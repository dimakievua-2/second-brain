"""Settings read from the environment. The password never appears in repr or error messages."""

from __future__ import annotations

import re
from functools import lru_cache

from pydantic import SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class SettingsError(RuntimeError):
    """Configuration is missing or invalid. The message holds variable names only."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    postgres_db: str
    postgres_user: str
    postgres_password: SecretStr
    postgres_host: str = "postgres"
    postgres_port: int = 5432
    app_timezone: str = "Europe/Berlin"
    simplex_enabled: bool = True
    simplex_ws_url: str = "ws://simplex:5225"
    jobs_enabled: bool = True
    file_store_enabled: bool = True
    files_dir: str = "/data/files"
    inbox_dir: str = "/data/inbox"
    # The inbox as the SimpleX CLI container sees it. Must match its compose mount target and the
    # CLI's --files-folder; received files are requested with an absolute path below it.
    simplex_files_dir: str = "/inbox"
    # false = the CLI refuses files whose XFTP relays it does not know (fileNotApproved).
    simplex_approve_relays: bool = True
    secrets_dir: str = "/run/sb-secrets"
    gpg_tmp_dir: str = "/run/sb-gnupg"
    # Optional: 40-hex fingerprint of the encryption subkey. Empty = the single one in the keyring.
    file_gpg_recipient: str = ""
    # Text extraction (T-010). Plaintext only ever goes to the tmpfs at `work_dir`.
    text_min_chars: int = 25
    ocr_max_pages: int = 30
    ocr_langs: str = "deu+ukr+eng"
    work_dir: str = "/run/sb-work"
    extract_slice_seconds: int = 60
    tool_mem_limit_mb: int = 1536
    # Local AI (T-015).
    ollama_url: str = "http://ollama:11434"
    ollama_model: str = "qwen3.5:4b"
    ollama_timeout_seconds: int = 180
    ollama_num_ctx: int = 4096
    # How long Ollama keeps the model loaded after a call: "30m", "2h", "90s" or "-1" (forever).
    ollama_keep_alive: str = "30m"
    # Capture of files (T-020): characters of document text sent to the model (budget: num_ctx).
    capture_doc_max_chars: int = 3000
    # Google Calendar via a service account (T-025). Enabled at start-up when the key file exists
    # and a calendar id (not "primary") is set; the calendar must be shared with the account.
    google_service_account_file: str = "/run/sb-secrets/google_service_account.json"
    google_calendar_id: str = ""

    @field_validator(
        "text_min_chars",
        "ocr_max_pages",
        "extract_slice_seconds",
        "ollama_timeout_seconds",
        "ollama_num_ctx",
        "capture_doc_max_chars",
    )
    @classmethod
    def _positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("must be at least 1")
        return value

    @field_validator("ollama_keep_alive")
    @classmethod
    def _keep_alive(cls, value: str) -> str:
        if not re.fullmatch(r"\d+[smh]|-1", value):
            raise ValueError("must look like 30m, 2h, 90s or -1")
        return value

    @field_validator("tool_mem_limit_mb")
    @classmethod
    def _mem_limit(cls, value: int) -> int:
        if value < 256:
            raise ValueError("must be at least 256")
        return value

    @field_validator("ocr_langs")
    @classmethod
    def _langs(cls, value: str) -> str:
        if not re.fullmatch(r"[a-z_]+(\+[a-z_]+)*", value):
            raise ValueError("must look like deu+ukr+eng")
        return value

    @field_validator("work_dir")
    @classmethod
    def _work_dir_absolute(cls, value: str) -> str:
        if not value.startswith("/") or any(c.isspace() or c == "\x00" for c in value):
            raise ValueError("must be an absolute path without whitespace")
        return value

    @field_validator("simplex_files_dir")
    @classmethod
    def _files_dir_absolute(cls, value: str) -> str:
        # A relative path would resolve against the CLI's working directory (the T-009 bug).
        if not value.startswith("/") or any(c.isspace() or c == "\x00" for c in value):
            raise ValueError("must be an absolute path without whitespace")
        return value

    def database_url(self, database: str | None = None) -> URL:
        """SQLAlchemy URL; the password is quoted by SQLAlchemy, never concatenated."""
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=database or self.postgres_db,
        )


def load_settings() -> Settings:
    try:
        return Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        names = sorted({str(err["loc"][0]).upper() for err in exc.errors() if err["loc"]})
        raise SettingsError(
            "invalid or missing environment variables: " + ", ".join(names)
        ) from None


@lru_cache
def get_settings() -> Settings:
    return load_settings()

"""Settings read from the environment. The password never appears in repr or error messages."""

from __future__ import annotations

from functools import lru_cache

from pydantic import SecretStr, ValidationError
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
    secrets_dir: str = "/run/sb-secrets"
    gpg_tmp_dir: str = "/run/sb-gnupg"
    # Optional: 40-hex fingerprint of the encryption subkey. Empty = the single one in the keyring.
    file_gpg_recipient: str = ""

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

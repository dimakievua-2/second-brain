"""Start-up wiring of the file store: keys readable, round trip works, or `missing_keys`."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from secondbrain.config import Settings
from secondbrain.modules.documents.keyring import Keyring, KeyringError
from secondbrain.modules.documents.store import FileStore

logger = logging.getLogger(__name__)


@dataclass
class FileRuntime:
    status: str  # "ok" | "missing_keys" | "disabled"
    keyring: Keyring | None = None
    store: FileStore | None = None

    def close(self) -> None:
        if self.keyring is not None:
            self.keyring.close()


def open_file_store(settings: Settings) -> FileRuntime:
    if not settings.file_store_enabled:
        logger.info("file store: disabled by setting")
        return FileRuntime("disabled")
    keyring = Keyring(settings.secrets_dir, settings.gpg_tmp_dir, settings.file_gpg_recipient)
    try:
        keyring.open()
        keyring.selftest()
        store = FileStore(settings.files_dir, keyring.hmac_key, keyring)
    except KeyringError as exc:
        keyring.close()
        logger.error("file store: keys unusable (%s)", exc)
        return FileRuntime("missing_keys")
    except Exception as exc:  # noqa: BLE001 - class name only
        keyring.close()
        logger.error("file store: start failed (%s)", type(exc).__name__)
        return FileRuntime("missing_keys")
    logger.info("file store: ok")
    return FileRuntime("ok", keyring, store)

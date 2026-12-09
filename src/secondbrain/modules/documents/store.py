"""Encrypted, write-once file storage.

Layout: `<root>/originals/<k[0:2]>/<k[2:4]>/<k>.gpg` with `k = HMAC-SHA256(hmac_key, sha256_hex)`.
`open_document` is the only way to read a file back: it decrypts to memory and refuses anything
whose content, size or name no longer matches. Logs hold document ids only.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from secondbrain.modules.documents.inbox import MAX_FILE_BYTES, IntakeError, open_regular
from secondbrain.modules.documents.keyring import HashingReader, KeyringError

logger = logging.getLogger(__name__)

CHUNK = 1024 * 1024


class StoreError(Exception):
    """A file could not be stored. Carries a fixed reason code only."""


class TamperedDocument(Exception):
    """A stored file failed verification. Nothing from it is returned."""


class Crypto(Protocol):
    def encrypt(self, src: BinaryIO | HashingReader, dest: Path) -> None: ...
    def decrypt(self, path: Path) -> bytes: ...


@dataclass(frozen=True)
class Stored:
    sha256: str
    size: int
    storage_key: str


def storage_key(hmac_key: bytes, sha256_hex: str) -> str:
    return hmac.new(hmac_key, sha256_hex.encode("ascii"), hashlib.sha256).hexdigest()


def relative_path(key: str) -> Path:
    return Path("originals") / key[0:2] / key[2:4] / f"{key}.gpg"


def hash_stream(fh: BinaryIO) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    while chunk := fh.read(CHUNK):
        h.update(chunk)
        size += len(chunk)
    return h.hexdigest(), size


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class FileStore:
    def __init__(self, root: str | Path, hmac_key: bytes, crypto: Crypto) -> None:
        self._root = Path(root)
        self._key = hmac_key
        self._crypto = crypto

    def key_for(self, sha256_hex: str) -> str:
        return storage_key(self._key, sha256_hex)

    def path_for(self, key: str) -> Path:
        return self._root / relative_path(key)

    def put(self, src: str | Path, expected_sha256: str, expected_size: int) -> Stored:
        """Encrypt `src` into the store (write-once). The content must still hash to
        `expected_sha256`; a file that changed in between is refused."""
        key = self.key_for(expected_sha256)
        target = self.path_for(key)
        if target.exists():
            # Same key = same plaintext. Never overwrite; just make sure it is not truncated.
            if target.stat().st_size <= 0:
                raise StoreError("existing_empty")
            return Stored(expected_sha256, expected_size, key)
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for level in (target.parent.parent.parent, target.parent.parent, target.parent):
            level.mkdir(mode=0o700, exist_ok=True)  # every level 0700, not only the leaf
        tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
        hasher = hashlib.sha256()
        try:
            try:
                fd = open_regular(src)  # O_NOFOLLOW, regular file only (no FIFO swap)
            except (OSError, IntakeError):
                raise StoreError("source_unusable") from None
            with os.fdopen(fd, "rb") as fh:
                reader = HashingReader(fh, hasher)
                try:
                    self._crypto.encrypt(reader, tmp)
                except KeyringError:
                    raise StoreError("encrypt_failed") from None
            if hasher.hexdigest() != expected_sha256 or reader.size != expected_size:
                raise StoreError("source_changed")
            if not tmp.exists() or tmp.stat().st_size <= 0:
                raise StoreError("encrypt_empty")
            fd = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            if target.exists():  # lost a race with another writer: keep theirs
                return Stored(expected_sha256, expected_size, key)
            os.replace(tmp, target)
            _fsync_dir(target.parent)
        finally:
            tmp.unlink(missing_ok=True)
        return Stored(expected_sha256, expected_size, key)

    def open_document(self, document_id: object, sha256_hex: str, size: int, key: str) -> bytes:
        """Decrypt to memory and verify. Any problem raises TamperedDocument (id only is logged)."""
        try:
            if size > MAX_FILE_BYTES:
                raise TamperedDocument("size_limit")
            if key != self.key_for(sha256_hex):
                raise TamperedDocument("name_mismatch")
            data = self._crypto.decrypt(self.path_for(key))
            if len(data) != size:
                raise TamperedDocument("size_mismatch")
            if hashlib.sha256(data).hexdigest() != sha256_hex:
                raise TamperedDocument("hash_mismatch")
            return data
        except (KeyringError, OSError):
            logger.error("document %s refused (unreadable)", document_id)
            raise TamperedDocument("unreadable") from None
        except TamperedDocument as exc:
            logger.error("document %s refused (%s)", document_id, exc)
            raise

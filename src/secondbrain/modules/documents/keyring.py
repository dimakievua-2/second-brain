"""GPG keyring for the file store.

The backend's key material is mounted read-only. gpg and its agent need a writable home, so the
keyring is copied into a private directory on a tmpfs (container RAM only), used there, and removed
on close. The subkey has no passphrase (design: threat model); decrypt calls use
`--pinentry-mode error`, so a key that unexpectedly wants a passphrase fails instead of hanging.
Nothing here logs key ids, fingerprints, paths or file content.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import gnupg

logger = logging.getLogger(__name__)

GPG_BINARY = "gpg"
GPG_OPTIONS = ["--batch", "--no-tty", "--pinentry-mode", "error"]
FPR_RE = re.compile(r"^[0-9A-Fa-f]{40}$")
HMAC_KEY_BYTES = 32
SELFTEST_PLAINTEXT = b"second-brain file store self-test"

# python-gnupg echoes gpg's stderr (may hold paths); keep it out of the log entirely.
logging.getLogger("gnupg").setLevel(logging.CRITICAL)


class KeyringError(Exception):
    """Keys are missing, unusable or ambiguous. Carries a fixed reason code only."""


@dataclass(frozen=True)
class Subkey:
    fingerprint: str
    capabilities: str


def parse_secret_subkeys(colons: str) -> list[Subkey]:
    """Subkeys (`ssb` records) from `gpg --list-secret-keys --with-colons`.

    Expired, revoked and disabled subkeys are left out. The primary key (`sec`) is never returned,
    also when its secret part is absent (`sec#`).
    """
    out: list[Subkey] = []
    pending: tuple[str, str] | None = None  # (validity, capabilities) of the last ssb record
    for line in colons.splitlines():
        f = line.split(":")
        kind = f[0]
        if kind == "ssb":
            pending = (f[1] if len(f) > 1 else "", f[11] if len(f) > 11 else "")
        elif kind == "fpr" and pending is not None:
            validity, caps = pending
            pending = None
            if validity not in ("e", "r", "d") and len(f) > 9:
                out.append(Subkey(f[9].upper(), caps))
        elif kind in ("sec", "pub", "sub", "uid"):
            pending = None
    return out


def encryption_subkeys(subkeys: list[Subkey]) -> list[str]:
    return [s.fingerprint for s in subkeys if "e" in s.capabilities]


def choose_recipient(subkeys: list[Subkey], configured: str = "") -> str:
    """The subkey to encrypt to: the configured one (must exist) or the only encryption subkey."""
    found = encryption_subkeys(subkeys)
    configured = configured.strip()
    if configured:
        if not FPR_RE.match(configured):
            raise KeyringError("recipient_format")
        if configured.upper() not in found:
            raise KeyringError("recipient_missing")
        return configured.upper()
    if len(found) != 1:
        raise KeyringError("no_subkey" if not found else "several_subkeys")
    return found[0]


def read_hmac_key(path: Path) -> bytes:
    try:
        key = path.read_bytes()
    except OSError:
        raise KeyringError("hmac_key_unreadable") from None
    if len(key) != HMAC_KEY_BYTES:
        raise KeyringError("hmac_key_length")
    return key


def _copy_tree(src: Path, dest: Path) -> None:
    """Copy regular files and directories (no symlinks), dirs 0700, files 0600. Skips agent
    sockets and lock files."""
    dest.mkdir(mode=0o700, exist_ok=True)
    os.chmod(dest, 0o700)
    for entry in os.scandir(src):
        name = entry.name
        if name.startswith("S.") or name.endswith(".lock") or name.startswith(".#"):
            continue
        st = os.lstat(entry.path)
        target = dest / name
        if stat.S_ISDIR(st.st_mode):
            _copy_tree(Path(entry.path), target)
        elif stat.S_ISREG(st.st_mode):
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out, open(entry.path, "rb") as inp:
                shutil.copyfileobj(inp, out)


class HashingReader:
    """File wrapper that hashes what is read and counts bytes (hashing in the encrypt pass)."""

    def __init__(self, raw: BinaryIO, hasher) -> None:  # noqa: ANN001 - hashlib object
        self._raw = raw
        self._hasher = hasher
        self.size = 0

    def read(self, n: int = -1) -> bytes:
        data = self._raw.read(n)
        self._hasher.update(data)
        self.size += len(data)
        return data

    def close(self) -> None:  # python-gnupg closes only what it opened itself
        pass


class Keyring:
    """Encrypt/decrypt with a private tmpfs copy of the backend keyring."""

    def __init__(self, secrets_dir: str | Path, tmp_dir: str | Path, recipient: str = "") -> None:
        self._secrets = Path(secrets_dir)
        self._tmp = Path(tmp_dir)
        self._configured = recipient
        self._home: Path | None = None
        self._gpg: gnupg.GPG | None = None
        self.recipient: str | None = None

    def __enter__(self) -> Keyring:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def hmac_key(self) -> bytes:
        return read_hmac_key(self._secrets / "hmac.key")

    def open(self) -> None:
        src = self._secrets / "gnupg"
        if not src.is_dir():
            raise KeyringError("keyring_missing")
        read_hmac_key(self._secrets / "hmac.key")  # fail early, before anything is copied
        try:
            self._tmp.mkdir(mode=0o700, exist_ok=True)
            self._home = Path(tempfile.mkdtemp(prefix="gnupg-", dir=self._tmp))
            _copy_tree(src, self._home)
        except OSError:
            self.close()
            raise KeyringError("copy_failed") from None
        try:
            self._gpg = gnupg.GPG(
                gpgbinary=GPG_BINARY, gnupghome=str(self._home), options=list(GPG_OPTIONS)
            )
            self.recipient = choose_recipient(self._list_subkeys(), self._configured)
        except KeyringError:
            self.close()
            raise
        except Exception:
            self.close()
            raise KeyringError("gpg_unusable") from None

    def _list_subkeys(self) -> list[Subkey]:
        assert self._home is not None
        try:
            proc = subprocess.run(  # noqa: S603 - fixed argument list, no shell
                [
                    GPG_BINARY,
                    "--homedir",
                    str(self._home),
                    *GPG_OPTIONS,
                    "--list-secret-keys",
                    "--with-colons",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise KeyringError("gpg_unusable") from None
        if proc.returncode != 0:
            raise KeyringError("gpg_list_failed")
        return parse_secret_subkeys(proc.stdout)

    def close(self) -> None:
        home, self._home, self._gpg = self._home, None, None
        if home is None:
            return
        try:
            subprocess.run(  # noqa: S603 - fixed argument list, no shell
                ["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        shutil.rmtree(home, ignore_errors=True)

    # ---- crypto ------------------------------------------------------------------------------

    def encrypt(self, src: BinaryIO | HashingReader, dest: Path) -> None:
        """Encrypt the stream to `dest` (binary, no compression). Raises KeyringError on failure."""
        if self._gpg is None or self.recipient is None:
            raise KeyringError("not_open")
        result = self._gpg.encrypt_file(
            src,
            recipients=[self.recipient + "!"],
            always_trust=True,
            armor=False,
            output=str(dest),
            extra_args=["--compress-algo", "none"],
        )
        if not result.ok:
            raise KeyringError("encrypt_failed")

    def decrypt(self, path: Path) -> bytes:
        """Decrypt a file into memory. Raises KeyringError on any failure."""
        if self._gpg is None:
            raise KeyringError("not_open")
        try:
            with open(path, "rb") as fh:
                result = self._gpg.decrypt_file(fh, always_trust=True)
        except OSError:
            raise KeyringError("read_failed") from None
        if not result.ok or result.data is None:
            raise KeyringError("decrypt_failed")
        return bytes(result.data)

    def selftest(self) -> None:
        """Encrypt and decrypt a few bytes (the /health `file_store` check)."""
        if self._home is None:
            raise KeyringError("not_open")
        probe = self._home / "selftest.gpg"
        import io

        try:
            self.encrypt(io.BytesIO(SELFTEST_PLAINTEXT), probe)
            if self.decrypt(probe) != SELFTEST_PLAINTEXT:
                raise KeyringError("selftest_mismatch")
        finally:
            probe.unlink(missing_ok=True)

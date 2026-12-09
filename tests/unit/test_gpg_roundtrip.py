"""Real gpg round trip with a throw-away keyring (skipped without gpg or if keygen fails)."""

import hashlib
import shutil
import subprocess

import pytest
from doc_fakes import PDF_BYTES

from secondbrain.modules.documents.keyring import Keyring, KeyringError
from secondbrain.modules.documents.runtime import open_file_store
from secondbrain.modules.documents.store import FileStore, TamperedDocument

pytestmark = pytest.mark.skipif(shutil.which("gpg") is None, reason="gpg is not on PATH")


def gpg(home, *args, input=None):
    return subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--no-tty", "--pinentry-mode", "loopback",
         "--passphrase", "", *args],
        capture_output=True,
        input=input,
        timeout=120,
        check=False,
    )  # fmt: skip


@pytest.fixture(scope="module")
def secrets(tmp_path_factory):
    base = tmp_path_factory.mktemp("sb")
    home = base / "gnupg"
    home.mkdir(mode=0o700)
    made = gpg(home, "--quick-generate-key", "Test <t@example.invalid>", "ed25519", "cert", "never")
    if made.returncode != 0:
        pytest.skip("gpg could not generate a test key")
    fpr = next(
        line.split(":")[9]
        for line in gpg(home, "--list-keys", "--with-colons").stdout.decode().splitlines()
        if line.startswith("fpr")
    )
    added = gpg(home, "--quick-add-key", fpr, "cv25519", "encr", "never")
    if added.returncode != 0:
        pytest.skip("gpg could not add a test subkey")
    (base / "hmac.key").write_bytes(bytes(range(32)))
    subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], check=False)
    return base


@pytest.fixture
def keyring(secrets, tmp_path):
    with Keyring(secrets, tmp_path / "tmpfs") as kr:
        yield kr


def test_recipient_is_the_single_encryption_subkey(keyring):
    assert keyring.recipient is not None and len(keyring.recipient) == 40


def test_tmpfs_copy_is_removed_on_close(secrets, tmp_path):
    kr = Keyring(secrets, tmp_path / "tmpfs")
    kr.open()
    assert any((tmp_path / "tmpfs").iterdir())
    kr.close()
    assert list((tmp_path / "tmpfs").iterdir()) == []


def test_roundtrip_and_tamper(keyring, tmp_path):
    store = FileStore(tmp_path / "files", keyring.hmac_key, keyring)
    src = tmp_path / "in.part"
    src.write_bytes(PDF_BYTES)
    sha = hashlib.sha256(PDF_BYTES).hexdigest()
    s = store.put(src, sha, len(PDF_BYTES))
    path = store.path_for(s.storage_key)
    assert PDF_BYTES not in path.read_bytes()
    assert store.open_document("id", sha, s.size, s.storage_key) == PDF_BYTES

    good = path.read_bytes()
    flipped = bytearray(good)
    flipped[len(flipped) // 2] ^= 0x01
    path.write_bytes(bytes(flipped))
    with pytest.raises(TamperedDocument):
        store.open_document("id", sha, s.size, s.storage_key)

    # another valid ciphertext in its place: decrypts fine but the hash differs
    other = tmp_path / "other.part"
    other.write_bytes(b"%PDF-1.4 other")
    o = store.put(other, hashlib.sha256(b"%PDF-1.4 other").hexdigest(), 14)
    path.write_bytes(store.path_for(o.storage_key).read_bytes())
    with pytest.raises(TamperedDocument):
        store.open_document("id", sha, s.size, s.storage_key)


def test_selftest_and_health_status(secrets, tmp_path, monkeypatch):
    from secondbrain.config import Settings

    settings = Settings(
        postgres_db="d",
        postgres_user="u",
        postgres_password="p",
        secrets_dir=str(secrets),
        gpg_tmp_dir=str(tmp_path / "tmpfs"),
        files_dir=str(tmp_path / "files"),
    )
    rt = open_file_store(settings)
    try:
        assert rt.status == "ok"
    finally:
        rt.close()


def test_missing_hmac_key_is_missing_keys(secrets, tmp_path):
    from secondbrain.config import Settings

    empty = tmp_path / "empty"
    (empty / "gnupg").mkdir(parents=True)
    settings = Settings(
        postgres_db="d",
        postgres_user="u",
        postgres_password="p",
        secrets_dir=str(empty),
        gpg_tmp_dir=str(tmp_path / "tmpfs"),
    )
    assert open_file_store(settings).status == "missing_keys"
    with pytest.raises(KeyringError):
        Keyring(empty, tmp_path / "tmpfs").open()

import hashlib
import logging

import pytest
from doc_fakes import PDF_BYTES, FakeCrypto

from secondbrain.modules.documents import store as store_mod
from secondbrain.modules.documents.keyring import (
    KeyringError,
    Subkey,
    choose_recipient,
    parse_secret_subkeys,
)
from secondbrain.modules.documents.store import FileStore, StoreError, TamperedDocument

HMAC_KEY = bytes(range(32))
FPR_A = "A" * 40
FPR_B = "B" * 40
FPR_C = "C" * 40


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make(tmp_path):
    crypto = FakeCrypto()
    return FileStore(tmp_path / "files", HMAC_KEY, crypto), crypto


def put(store, tmp_path, data=PDF_BYTES):
    src = tmp_path / "in.part"
    src.write_bytes(data)
    return store.put(src, sha(data), len(data))


def test_key_is_hmac_of_hash_and_path_layout(tmp_path):
    store, _ = make(tmp_path)
    s = put(store, tmp_path)
    import hmac

    expected = hmac.new(HMAC_KEY, sha(PDF_BYTES).encode(), hashlib.sha256).hexdigest()
    assert s.storage_key == expected != sha(PDF_BYTES)
    path = tmp_path / "files" / "originals" / expected[:2] / expected[2:4] / f"{expected}.gpg"
    assert path.is_file()
    assert PDF_BYTES not in path.read_bytes()


def test_no_tmp_files_left_behind(tmp_path):
    store, _ = make(tmp_path)
    put(store, tmp_path)
    assert list((tmp_path / "files").rglob("*.tmp")) == []


def test_write_once_existing_target_is_not_overwritten(tmp_path):
    store, crypto = make(tmp_path)
    s = put(store, tmp_path)
    target = store.path_for(s.storage_key)
    before = target.read_bytes()
    mtime = target.stat().st_mtime_ns
    again = put(store, tmp_path)
    assert again == s
    assert crypto.encrypts == 1
    assert target.read_bytes() == before and target.stat().st_mtime_ns == mtime


def test_empty_existing_target_is_refused(tmp_path):
    store, _ = make(tmp_path)
    s = put(store, tmp_path)
    store.path_for(s.storage_key).write_bytes(b"")
    with pytest.raises(StoreError):
        put(store, tmp_path)


def test_source_changed_during_encryption_is_refused(tmp_path):
    store, _ = make(tmp_path)
    src = tmp_path / "in.part"
    src.write_bytes(PDF_BYTES)
    with pytest.raises(StoreError, match="source_changed"):
        store.put(src, sha(b"another content"), len(PDF_BYTES))
    assert list((tmp_path / "files").rglob("*.gpg")) == []
    assert list((tmp_path / "files").rglob("*.tmp")) == []


def test_encrypt_failure_leaves_nothing(tmp_path):
    store, crypto = make(tmp_path)
    crypto.fail_encrypt = True
    with pytest.raises(StoreError):
        put(store, tmp_path)
    assert list((tmp_path / "files").rglob("*.gpg")) == []


def test_open_roundtrip(tmp_path):
    store, _ = make(tmp_path)
    s = put(store, tmp_path)
    assert store.open_document("id", s.sha256, s.size, s.storage_key) == PDF_BYTES


def test_tamper_flipped_byte_is_refused_and_logged_by_id_only(tmp_path, caplog):
    store, _ = make(tmp_path)
    s = put(store, tmp_path)
    path = store.path_for(s.storage_key)
    raw = bytearray(path.read_bytes())
    raw[6] ^= 0x01
    path.write_bytes(bytes(raw))
    with caplog.at_level(logging.ERROR), pytest.raises(TamperedDocument):
        store.open_document("doc-123", s.sha256, s.size, s.storage_key)
    assert "doc-123" in caplog.text
    assert s.storage_key not in caplog.text and s.sha256 not in caplog.text


def test_swapped_valid_ciphertext_is_refused(tmp_path):
    store, _ = make(tmp_path)
    other = b"%PDF-1.4 a different valid file"
    a = put(store, tmp_path)
    b = put(store, tmp_path, other)
    store.path_for(a.storage_key).write_bytes(store.path_for(b.storage_key).read_bytes())
    with pytest.raises(TamperedDocument):
        store.open_document("id", a.sha256, a.size, a.storage_key)


def test_wrong_storage_key_for_hash_is_refused(tmp_path):
    store, _ = make(tmp_path)
    a = put(store, tmp_path)
    with pytest.raises(TamperedDocument, match="name_mismatch"):
        store.open_document("id", a.sha256, a.size, "0" * 64)


def test_wrong_recorded_size_is_refused(tmp_path):
    store, _ = make(tmp_path)
    s = put(store, tmp_path)
    with pytest.raises(TamperedDocument, match="size_mismatch"):
        store.open_document("id", s.sha256, s.size + 1, s.storage_key)


def test_missing_file_is_refused(tmp_path):
    store, _ = make(tmp_path)
    s = put(store, tmp_path)
    store.path_for(s.storage_key).unlink()
    with pytest.raises(TamperedDocument):
        store.open_document("id", s.sha256, s.size, s.storage_key)


def test_oversize_record_is_refused(tmp_path):
    store, _ = make(tmp_path)
    s = put(store, tmp_path)
    with pytest.raises(TamperedDocument):
        store.open_document("id", s.sha256, store_mod.MAX_FILE_BYTES + 1, s.storage_key)


# ---- recipient detection (R4) ------------------------------------------------------------------

COLONS = f"""\
sec#:u:255:22:1111111111111111:1700000000:::u:::cESC:::+:::ed25519:::0:
fpr:::::::::{"1" * 40}:
grp:::::::::AAAA:
uid:u::::1700000000::HASH::Test User <test@example.invalid>::::::::::0:
ssb:u:255:18:2222222222222222:1700000000::::::e:::+:::cv25519::
fpr:::::::::{FPR_A}:
grp:::::::::BBBB:
"""


def test_parse_takes_subkey_not_primary():
    keys = parse_secret_subkeys(COLONS)
    assert keys == [Subkey(FPR_A, "e")]
    assert choose_recipient(keys) == FPR_A


def test_expired_revoked_and_signing_subkeys_do_not_count():
    text = (
        f"ssb:e:255:18:22:1700000000::::::e:::+:::cv25519::\nfpr:::::::::{FPR_A}:\n"
        f"ssb:r:255:18:23:1700000000::::::e:::+:::cv25519::\nfpr:::::::::{FPR_B}:\n"
        f"ssb:u:255:22:24:1700000000::::::s:::+:::ed25519::\nfpr:::::::::{FPR_C}:\n"
    )
    keys = parse_secret_subkeys(text)
    assert [k.fingerprint for k in keys] == [FPR_C]  # only the valid one is listed ...
    with pytest.raises(KeyringError, match="no_subkey"):  # ... and it cannot encrypt
        choose_recipient(keys)


def test_two_encryption_subkeys_fail_closed_unless_configured():
    keys = [Subkey(FPR_A, "e"), Subkey(FPR_B, "e")]
    with pytest.raises(KeyringError, match="several_subkeys"):
        choose_recipient(keys)
    assert choose_recipient(keys, FPR_B.lower()) == FPR_B


def test_configured_recipient_must_be_40_hex_and_present():
    keys = [Subkey(FPR_A, "e")]
    with pytest.raises(KeyringError, match="recipient_format"):
        choose_recipient(keys, "not-a-fingerprint")
    with pytest.raises(KeyringError, match="recipient_missing"):
        choose_recipient(keys, FPR_B)


def test_no_subkey_at_all():
    with pytest.raises(KeyringError, match="no_subkey"):
        choose_recipient(parse_secret_subkeys("sec#:u:255:22:11:1700000000:::u:::cESC:::+::::\n"))

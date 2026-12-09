import hashlib
import io
import uuid

import pytest
from doc_fakes import PDF_BYTES, FakeCrypto, FakeRepo

from secondbrain import cli
from secondbrain.modules.documents.store import FileStore


def setup(tmp_path, contents):
    store = FileStore(tmp_path / "files", bytes(range(32)), FakeCrypto())
    repo = FakeRepo()
    ids = []
    for i, data in enumerate(contents):
        src = tmp_path / f"in{i}"
        src.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        s = store.put(src, sha, len(data))
        rec = repo.record(repo.add_message("SECRET-NAME.pdf"), sha, s.storage_key, len(data), "x")
        ids.append(rec.doc.id)
    return repo, store, ids


def run(repo, store, document_id=None):
    out = io.StringIO()
    code = cli.doc_verify(repo, store, document_id=document_id, out=out)
    return code, out.getvalue()


def test_all_ok_exits_zero_and_prints_id_and_size_only(tmp_path):
    repo, store, ids = setup(tmp_path, [PDF_BYTES, b"%PDF-1.4 second"])
    code, out = run(repo, store)
    assert code == 0
    for i in ids:
        assert f"ok {i} " in out
    assert "bytes" in out and "SECRET-NAME" not in out
    assert "2 checked, 0 refused" in out


def test_tampered_copy_is_refused_exit_one_then_restore_is_ok(tmp_path):
    repo, store, ids = setup(tmp_path, [PDF_BYTES, b"%PDF-1.4 second"])
    doc = repo.get(ids[0])
    path = store.path_for(doc.storage_key)
    good = path.read_bytes()
    bad = bytearray(good)
    bad[6] ^= 1
    path.write_bytes(bytes(bad))
    code, out = run(repo, store)
    assert code == 1
    assert f"refused {ids[0]} " in out and f"ok {ids[1]} " in out
    path.write_bytes(good)
    assert run(repo, store)[0] == 0


def test_single_id_and_unknown_id(tmp_path):
    repo, store, ids = setup(tmp_path, [PDF_BYTES])
    assert run(repo, store, ids[0])[0] == 0
    code, out = run(repo, store, uuid.uuid4())
    assert code == 1 and "refused" in out


def test_empty_store_is_ok(tmp_path):
    repo, store, _ = setup(tmp_path, [])
    code, out = run(repo, store)
    assert code == 0 and "0 checked" in out


def test_argument_rules():
    with pytest.raises(SystemExit):
        cli.main(["doc-verify"])
    with pytest.raises(SystemExit):
        cli.main(["doc-verify", "--all", str(uuid.uuid4())])
    with pytest.raises(SystemExit):
        cli.main(["doc-verify", "not-a-uuid"])

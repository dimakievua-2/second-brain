"""DB tests for 0004 (documents), the SKIP LOCKED claim and the ingest end to end.

Run by the owner (scratch database). The end-to-end test needs `gpg` (present in the image).
"""

import hashlib
import io
import shutil
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from doc_fakes import PDF_BYTES  # noqa: E402

from secondbrain import cli  # noqa: E402
from secondbrain.db.models import ChannelMessage, Document, Job  # noqa: E402
from secondbrain.modules.channels.simplex.store import SqlStore  # noqa: E402
from secondbrain.modules.documents import inbox as ib  # noqa: E402
from secondbrain.modules.documents.ingest import IngestHandler  # noqa: E402
from secondbrain.modules.documents.keyring import Keyring  # noqa: E402
from secondbrain.modules.documents.repo import SqlDocumentRepo  # noqa: E402
from secondbrain.modules.documents.store import FileStore  # noqa: E402
from secondbrain.modules.jobs.runner import JobRunner  # noqa: E402
from secondbrain.modules.jobs.store import SqlJobStore, enqueue  # noqa: E402

pytestmark = pytest.mark.db

SHA_A = "a" * 64


@pytest.fixture
def engine(scratch_url):
    c = Config(str(ROOT / "alembic.ini"))
    c.attributes["url"] = scratch_url
    command.upgrade(c, "head")
    e = create_engine(scratch_url)
    with e.begin() as conn:
        conn.execute(
            text("TRUNCATE message_document, document, channel_message, job, app_user CASCADE")
        )
    yield e
    e.dispose()


@pytest.fixture
def sf(engine):
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def user_id(engine):
    with engine.begin() as c:
        return c.execute(
            text(
                "INSERT INTO app_user (display_name, simplex_contact_id) "
                "VALUES ('x', '1') RETURNING id"
            )
        ).scalar_one()


def insert_doc(conn, user_id, sha=SHA_A, key="k1", **kw):
    values = {
        "user_id": user_id,
        "sha256": sha,
        "key": key,
        "size": 1,
        "mime": "x",
        "ts": "pending",
    }
    values.update(kw)
    return conn.execute(
        text(
            "INSERT INTO document (user_id, sha256, storage_key, size_bytes, mime, text_status) "
            "VALUES (:user_id, :sha256, :key, :size, :mime, :ts) RETURNING id"
        ),
        values,
    ).scalar_one()


def test_document_defaults(engine, user_id):
    with engine.begin() as c:
        doc_id = insert_doc(c, user_id)
        row = c.execute(text("SELECT * FROM document WHERE id=:i"), {"i": doc_id}).one()
    assert doc_id.version == 7 and row.text_status == "pending" and row.deleted_at is None


@pytest.mark.parametrize(
    "kw",
    [
        {"sha": "A" * 64},  # upper-case hex
        {"sha": "a" * 63},
        {"sha": "g" * 64},
        {"ts": "bogus"},
        {"size": -1},
    ],
)
def test_document_checks(engine, user_id, kw):
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            insert_doc(c, user_id, **kw)


def test_document_unique_hash_and_key(engine, user_id):
    with engine.begin() as c:
        insert_doc(c, user_id)
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            insert_doc(c, user_id, key="k2")  # same sha256
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            insert_doc(c, user_id, sha="b" * 64)  # same storage_key


def test_filename_length_checks(engine, user_id):
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO channel_message "
                    "(user_id, channel, direction, file_name, received_at) "
                    "VALUES (:u, 'simplex', 'in', :n, now())"
                ),
                {"u": user_id, "n": "x" * 256},
            )
    with engine.begin() as c:
        doc = insert_doc(c, user_id, sha="c" * 64, key="k3")
        c.execute(
            text("UPDATE document SET original_filename=:n WHERE id=:i"),
            {"n": "x" * 255, "i": doc},
        )
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(text("UPDATE document SET original_filename=:n"), {"n": "x" * 256})


def test_repo_record_is_idempotent_and_first_save_wins(sf, user_id):
    repo = SqlDocumentRepo(sf)
    store = SqlStore(sf)
    m1 = store.insert_file_message(user_id, "1", "cap", "first.pdf", datetime.now(UTC), "a.part")
    m2 = store.insert_file_message(user_id, "2", None, "second.pdf", datetime.now(UTC), "b.part")
    info1, info2 = repo.get_message(m1), repo.get_message(m2)
    r1 = repo.record(info1, SHA_A, "k1", 10, "application/pdf")
    assert r1.doc_new and r1.link_new
    again = repo.record(info1, SHA_A, "k1", 10, "application/pdf")
    assert not again.doc_new and not again.link_new
    r2 = repo.record(info2, SHA_A, "k1", 10, "application/pdf")
    assert not r2.doc_new and r2.link_new and r2.doc.id == r1.doc.id
    with sf() as s:
        assert s.scalar(select(Document.original_filename)) == "first.pdf"
    assert repo.has_link(m1) and repo.find_by_sha(SHA_A).id == r1.doc.id


def test_file_message_and_job_are_one_transaction_and_dedupe_on_external_id(
    sf, user_id, monkeypatch
):
    monkeypatch.setattr(
        "secondbrain.modules.channels.simplex.store.queue_file_capture", lambda *a, **k: None
    )  # card job: tests/db/test_capture_files_db.py
    store = SqlStore(sf)
    mid = store.insert_file_message(user_id, "9", "c", "f.pdf", datetime.now(UTC), "x.part")
    assert mid is not None
    assert (
        store.insert_file_message(user_id, "9", "c", "f.pdf", datetime.now(UTC), "y.part") is None
    )
    with sf() as s:
        jobs = s.scalars(select(Job)).all()
        assert len(jobs) == 1 and jobs[0].kind == "ingest_file"
        assert jobs[0].payload == {"message_id": str(mid), "inbox_name": "x.part"}
        assert s.get(ChannelMessage, mid).file_name == "f.pdf"
    assert store.contact_for_message(mid) == (user_id, "1")


def test_skip_locked_second_claimer_gets_nothing(sf):
    with sf.begin() as s:
        enqueue(s, "k", {"a": 1})
    now = datetime.now(UTC)
    holder = sf()
    try:
        locked = holder.scalars(
            select(Job).where(Job.status == "pending").with_for_update(skip_locked=True)
        ).all()
        assert len(locked) == 1
        assert SqlJobStore(sf).claim(now) is None  # second session skips the locked row
    finally:
        holder.rollback()
        holder.close()
    claimed = SqlJobStore(sf).claim(now)
    assert claimed is not None and claimed.attempts == 1
    assert SqlJobStore(sf).claim(now) is None  # now `running`


def test_store_state_transitions_and_stale_recovery(sf):
    with sf.begin() as s:
        job_id = enqueue(s, "k", {})
    js = SqlJobStore(sf)
    now = datetime.now(UTC)
    assert js.claim(now).id == job_id
    js.retry(job_id, now, "ValueError: handler failed", now)
    with sf() as s:
        j = s.get(Job, job_id)
        assert (j.status, j.attempts, j.last_error) == ("pending", 1, "ValueError: handler failed")
    js.claim(now)
    from datetime import timedelta

    assert js.recover_stale(now + timedelta(minutes=16), timedelta(minutes=15)) == 1
    js.claim(now)
    js.fail(job_id, "E: x", now)
    js.complete(job_id, now)
    with sf() as s:
        assert s.get(Job, job_id).status == "done"


# ---- ingest end to end ------------------------------------------------------------------------


def _gpg(home, *args):
    return subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--no-tty", "--pinentry-mode", "loopback",
         "--passphrase", "", *args],
        capture_output=True,
        timeout=120,
        check=False,
    )  # fmt: skip


@pytest.fixture
def secrets(tmp_path):
    if shutil.which("gpg") is None:
        pytest.skip("gpg is not on PATH")
    home = tmp_path / "secrets" / "gnupg"
    home.mkdir(parents=True, mode=0o700)
    if _gpg(
        home, "--quick-generate-key", "T <t@example.invalid>", "ed25519", "cert", "never"
    ).returncode:
        pytest.skip("gpg could not generate a test key")
    fpr = next(
        ln.split(":")[9]
        for ln in _gpg(home, "--list-keys", "--with-colons").stdout.decode().splitlines()
        if ln.startswith("fpr")
    )
    _gpg(home, "--quick-add-key", fpr, "cv25519", "encr", "never")
    (tmp_path / "secrets" / "hmac.key").write_bytes(bytes(range(32)))
    subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], check=False)
    return tmp_path / "secrets"


def test_ingest_dedup_tamper_and_verify_end_to_end(sf, user_id, secrets, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "secondbrain.modules.channels.simplex.store.queue_file_capture", lambda *a, **k: None
    )  # card job: tests/db/test_capture_files_db.py
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    replies = []
    sql_store = SqlStore(sf)
    repo = SqlDocumentRepo(sf)
    with Keyring(secrets, tmp_path / "tmpfs") as kr:
        store = FileStore(tmp_path / "files", kr.hmac_key, kr)
        handler = IngestHandler(repo, store, inbox, lambda m, t: replies.append(t))
        from secondbrain.modules.jobs.registry import JobKind

        runner = JobRunner(SqlJobStore(sf), {"ingest_file": JobKind(handler, None)})

        def send(data, ext_id, name):
            inbox_name = ib.new_inbox_name()
            (inbox / inbox_name).write_bytes(data)
            sql_store.insert_file_message(
                user_id, ext_id, None, name, datetime.now(UTC), inbox_name
            )
            assert runner.run_once() is True

        send(PDF_BYTES, "1", "a.pdf")
        send(PDF_BYTES, "2", "b.pdf")  # same content again
        send(b"%PDF-1.4 other file", "3", "c.pdf")
        assert replies[0].startswith("Saved ✓ PDF, ")
        assert replies[1].startswith("Already saved ✓ (first saved ")
        assert replies[2].startswith("Saved ✓ PDF, ")
        assert list(inbox.iterdir()) == []
        assert len(list((tmp_path / "files" / "originals").rglob("*.gpg"))) == 2
        with sf() as s:
            assert len(s.scalars(select(Document)).all()) == 2
            assert s.execute(text("SELECT count(*) FROM message_document")).scalar_one() == 3

        out = io.StringIO()
        assert cli.doc_verify(repo, store, document_id=None, out=out) == 0

        # tamper 1: flip a byte; tamper 2: swap in another valid ciphertext
        doc_a = repo.find_by_sha(hashlib.sha256(PDF_BYTES).hexdigest())
        doc_c = repo.find_by_sha(hashlib.sha256(b"%PDF-1.4 other file").hexdigest())
        path_a, path_c = store.path_for(doc_a.storage_key), store.path_for(doc_c.storage_key)
        good_a, good_c = path_a.read_bytes(), path_c.read_bytes()
        flipped = bytearray(good_a)
        flipped[len(flipped) // 2] ^= 1
        path_a.write_bytes(bytes(flipped))
        path_c.write_bytes(good_a)
        out = io.StringIO()
        assert cli.doc_verify(repo, store, document_id=None, out=out) == 1
        assert f"refused {doc_a.id} " in out.getvalue()
        assert f"refused {doc_c.id} " in out.getvalue()
        path_a.write_bytes(good_a)
        path_c.write_bytes(good_c)
        assert cli.doc_verify(repo, store, document_id=None, out=io.StringIO()) == 0
        assert uuid.UUID(str(doc_a.id))

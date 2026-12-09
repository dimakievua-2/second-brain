import hashlib
import logging
import uuid

import pytest
from doc_fakes import JPEG_BYTES, PDF_BYTES, T0, FakeCrypto, FakeRepo

from secondbrain.modules.documents import ingest as ingest_mod
from secondbrain.modules.documents.ingest import IngestHandler
from secondbrain.modules.documents.store import FileStore
from secondbrain.modules.jobs.registry import JobError, PermanentJobError
from secondbrain.modules.jobs.store import JobRecord

HMAC_KEY = bytes(range(32))


class Env:
    def __init__(self, tmp_path):
        self.inbox = tmp_path / "inbox"
        self.inbox.mkdir()
        self.crypto = FakeCrypto()
        self.store = FileStore(tmp_path / "files", HMAC_KEY, self.crypto)
        self.repo = FakeRepo()
        self.replies: list[tuple[uuid.UUID, str]] = []
        self.handler = IngestHandler(
            self.repo, self.store, self.inbox, lambda m, t: self.replies.append((m, t))
        )

    def drop(self, data: bytes) -> str:
        name = ingest_mod.inbox.new_inbox_name()
        (self.inbox / name).write_bytes(data)
        return name

    def run(self, message, name):
        self.handler({"message_id": str(message.id), "inbox_name": name})

    def texts(self):
        return [t for _, t in self.replies]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_new_pdf_is_saved_and_inbox_emptied(env):
    msg = env.repo.add_message("invoice.pdf")
    env.run(msg, env.drop(PDF_BYTES))
    sha = hashlib.sha256(PDF_BYTES).hexdigest()
    doc = env.repo.docs[sha]
    assert doc.mime == "application/pdf" and doc.size_bytes == len(PDF_BYTES)
    assert env.repo.names[doc.id] == "invoice.pdf"
    assert env.store.path_for(doc.storage_key).is_file()
    assert env.texts() == [f"Saved ✓ PDF, {len(PDF_BYTES)} B"]
    assert list(env.inbox.iterdir()) == []


def test_same_file_again_links_replies_already_saved_and_encrypts_once(env):
    first = env.repo.add_message("a.pdf")
    env.run(first, env.drop(PDF_BYTES))
    second = env.repo.add_message("b.pdf")
    env.run(second, env.drop(PDF_BYTES))
    assert env.crypto.encrypts == 1
    assert len(env.repo.docs) == 1 and len(env.repo.links) == 2
    # first save time 23:30 UTC on 8 Dec = 00:30 on 9 Dec in Berlin
    assert env.texts()[1] == "Already saved ✓ (first saved 2026-12-09)"
    assert list(env.inbox.iterdir()) == []
    # first save wins for the file name
    assert list(env.repo.names.values()) == ["a.pdf"]


def test_retry_after_success_gives_no_second_reply(env):
    msg = env.repo.add_message()
    name = env.drop(PDF_BYTES)
    env.run(msg, name)
    (env.inbox / name).write_bytes(PDF_BYTES)  # the same job runs again with the file present
    env.run(msg, name)
    assert len(env.replies) == 1
    assert len(env.repo.links) == 1


def test_missing_file_after_finished_job_is_silently_done(env):
    msg = env.repo.add_message()
    name = env.drop(PDF_BYTES)
    env.run(msg, name)
    env.run(msg, name)  # file already gone, link exists
    assert len(env.replies) == 1


def test_missing_file_without_link_is_retryable(env):
    msg = env.repo.add_message()
    with pytest.raises(JobError) as err:
        env.run(msg, ingest_mod.inbox.new_inbox_name())
    assert not isinstance(err.value, PermanentJobError)


def test_unsupported_type_replies_deletes_and_stores_nothing(env):
    msg = env.repo.add_message("fake.pdf")
    env.run(msg, env.drop(b"PK\x03\x04 really a zip"))
    assert env.texts() == ["This file type isn't supported yet."]
    assert env.repo.docs == {} and env.repo.links == set()
    assert list(env.inbox.iterdir()) == []
    assert env.crypto.encrypts == 0


def test_jpeg_label(env):
    env.run(env.repo.add_message(), env.drop(JPEG_BYTES))
    assert env.texts()[0].startswith("Saved ✓ JPEG, ")


def test_bad_payload_and_names_are_permanent(env):
    with pytest.raises(PermanentJobError):
        env.handler({"nope": 1})
    msg = env.repo.add_message()
    for bad in ("../x", "a.part", "x" * 300, "/etc/passwd", 5):
        with pytest.raises(PermanentJobError):
            env.handler({"message_id": str(msg.id), "inbox_name": bad})
    with pytest.raises(PermanentJobError):
        env.handler({"message_id": str(uuid.uuid4()), "inbox_name": env.drop(PDF_BYTES)})


def test_symlink_in_inbox_is_not_followed(env, tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_bytes(PDF_BYTES)
    name = ingest_mod.inbox.new_inbox_name()
    (env.inbox / name).symlink_to(secret)
    msg = env.repo.add_message()
    with pytest.raises(PermanentJobError):
        env.run(msg, name)
    assert env.repo.docs == {}
    assert secret.exists()  # target untouched, only the link was removed
    assert not (env.inbox / name).exists()


def test_encrypt_failure_is_retryable_and_keeps_inbox_file(env):
    env.crypto.fail_encrypt = True
    msg = env.repo.add_message()
    name = env.drop(PDF_BYTES)
    with pytest.raises(JobError):
        env.run(msg, name)
    assert (env.inbox / name).exists() and env.repo.docs == {}


def test_unavailable_file_store_is_retryable_and_final_failure_still_replies(tmp_path):
    e = Env(tmp_path)
    handler = IngestHandler(e.repo, None, e.inbox, lambda m, t: e.replies.append((m, t)))
    msg = e.repo.add_message()
    name = e.drop(PDF_BYTES)
    with pytest.raises(JobError) as err:
        handler({"message_id": str(msg.id), "inbox_name": name})
    assert not isinstance(err.value, PermanentJobError)
    handler.on_final_failure(
        JobRecord(uuid.uuid4(), "ingest_file", {"message_id": str(msg.id), "inbox_name": name}, 5)
    )
    assert e.replies[-1][1] == "Couldn't save the file, please send it again."
    assert list(e.inbox.iterdir()) == []


def test_oversize_file_is_refused_before_reading(env, monkeypatch):
    monkeypatch.setattr(ingest_mod.inbox, "MAX_FILE_BYTES", 10)
    msg = env.repo.add_message()
    env.run(msg, env.drop(PDF_BYTES))
    assert env.texts() == ["This file is too big (50 MB max)."]
    assert env.repo.docs == {} and list(env.inbox.iterdir()) == []


def test_failed_reply_hand_off_does_not_fail_the_job(tmp_path):
    e = Env(tmp_path)

    def broken(m, t):
        raise RuntimeError("queue gone")

    e.handler = IngestHandler(e.repo, e.store, e.inbox, broken)
    e.run(e.repo.add_message(), e.drop(PDF_BYTES))
    assert len(e.repo.docs) == 1


def test_final_failure_hook_replies_and_cleans_inbox(env):
    msg = env.repo.add_message()
    name = env.drop(PDF_BYTES)
    env.handler.on_final_failure(
        JobRecord(uuid.uuid4(), "ingest_file", {"message_id": str(msg.id), "inbox_name": name}, 5)
    )
    assert env.replies == [(msg.id, "Couldn't save the file, please send it again.")]
    assert list(env.inbox.iterdir()) == []


def test_final_failure_hook_ignores_broken_payload(env):
    env.handler.on_final_failure(JobRecord(uuid.uuid4(), "ingest_file", {}, 5))
    assert env.replies == []


def test_logs_hold_ids_only(env, caplog):
    marker = "MARKER-FILE-NAME-XYZ"
    msg = env.repo.add_message(marker + ".pdf")
    with caplog.at_level(logging.DEBUG):
        env.run(msg, env.drop(PDF_BYTES))
    assert marker not in caplog.text
    assert hashlib.sha256(PDF_BYTES).hexdigest() not in caplog.text


def test_reply_texts_are_the_documented_constants():
    assert ingest_mod.REPLY_TOO_BIG == "This file is too big (50 MB max)."
    assert ingest_mod.REPLY_NOT_RECEIVED == "Couldn't receive the file, please send it again."
    assert ingest_mod.REPLY_NOT_SAVED == "Couldn't save the file, please send it again."
    assert T0.tzinfo is not None

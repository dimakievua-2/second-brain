import logging
from datetime import timedelta

import pytest
from doc_fakes import T0, FakeJobStore
from simplex_fakes import Clock

from secondbrain.modules.jobs.registry import JobContinue, JobKind
from secondbrain.modules.jobs.runner import JobRunner
from secondbrain.modules.jobs.store import kind_priority


def make(handlers, hook=None):
    store = FakeJobStore()
    clock = Clock(T0)
    registry = {name: JobKind(h, hook) for name, h in handlers.items()}
    return store, clock, JobRunner(store, registry, now=clock)


def test_continue_defers_without_failure_bookkeeping(caplog):
    hooked = []

    def handler(payload):
        raise JobContinue()

    store, clock, runner = make({"k": handler}, hook=hooked.append)
    jid = store.add("k", {"a": 1})
    with caplog.at_level(logging.INFO):
        assert runner.run_once() is True
    job = store.jobs[jid]
    assert job["status"] == "pending" and job["locked_at"] is None
    assert job["attempts"] == 0  # the claim's attempt is given back
    assert job["last_error"] is None
    assert job["run_after"] == clock.t  # due at once: no backoff
    assert hooked == []
    assert f"job {jid} kind=k continued" in caplog.text
    assert runner.run_once() is True  # claimable again right away


def test_continue_does_not_use_up_the_five_attempts():
    calls = []

    def handler(payload):
        calls.append(1)
        if len(calls) < 20:
            raise JobContinue()

    store, _, runner = make({"k": handler})
    jid = store.add("k")
    for _ in range(20):
        runner.run_once()
    assert len(calls) == 20
    assert store.jobs[jid]["status"] == "done" and store.jobs[jid]["attempts"] == 1


def test_priority_ingest_before_extract_before_unknown_then_age():
    order = []
    store, _, runner = make(
        {
            k: (lambda p, k=k: order.append((k, p["n"])))
            for k in ("ingest_file", "extract_text", "x")
        }
    )
    old = T0 - timedelta(seconds=100)
    store.add("x", {"n": 0}, run_after=old - timedelta(seconds=50))
    store.add("extract_text", {"n": 1}, run_after=old)
    store.add("extract_text", {"n": 2}, run_after=old + timedelta(seconds=1))
    store.add("ingest_file", {"n": 3}, run_after=T0 - timedelta(seconds=1))
    for _ in range(4):
        runner.run_once()
    assert order == [("ingest_file", 3), ("extract_text", 1), ("extract_text", 2), ("x", 0)]
    assert kind_priority("ingest_file") < kind_priority("extract_text") < kind_priority("other")


def test_ingest_runs_between_two_slices_of_an_extract_job():
    order = []
    slices = {"left": 3}

    def extract(payload):
        order.append("extract")
        slices["left"] -= 1
        if slices["left"]:
            raise JobContinue()

    store, _, runner = make(
        {"extract_text": extract, "ingest_file": lambda p: order.append("ingest")}
    )
    store.add("extract_text")
    runner.run_once()  # slice 1
    store.add("ingest_file")  # arrives while the extract job is deferred
    for _ in range(3):
        runner.run_once()
    assert order == ["extract", "ingest", "extract", "extract"]


def test_other_exceptions_still_retry_with_backoff():
    def boom(payload):
        raise ValueError("x")

    store, _, runner = make({"k": boom})
    jid = store.add("k")
    runner.run_once()
    assert store.jobs[jid]["status"] == "pending" and store.jobs[jid]["attempts"] == 1
    assert store.jobs[jid]["last_error"] == "ValueError: handler failed"


def test_continue_after_sets_run_after_and_lets_other_jobs_run():
    order = []

    def waiting(payload):
        order.append("wait")
        raise JobContinue(after=timedelta(seconds=5))

    store, clock, runner = make(
        {"ai_extract": waiting, "ingest_file": lambda p: order.append("ingest")}
    )
    jid = store.add("ai_extract")
    runner.run_once()
    assert store.jobs[jid]["run_after"] == clock.t + timedelta(seconds=5)
    assert store.jobs[jid]["attempts"] == 0
    store.add("ingest_file")
    runner.run_once()  # the deferred job is not due: the ingest job runs
    assert runner.run_once() is False
    assert order == ["wait", "ingest"]


def test_continue_default_is_zero_and_negative_is_rejected():
    assert JobContinue().after == timedelta(0)
    with pytest.raises(ValueError):
        JobContinue(after=timedelta(seconds=-1))

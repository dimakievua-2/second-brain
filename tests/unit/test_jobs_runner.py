import logging
from datetime import timedelta

from doc_fakes import T0, FakeJobStore
from simplex_fakes import Clock

from secondbrain.modules.jobs.registry import JobError, JobKind, PermanentJobError
from secondbrain.modules.jobs.runner import MAX_ATTEMPTS, JobRunner, backoff_seconds


def make(handlers, hook=None, on_start=None):
    store = FakeJobStore()
    clock = Clock(T0)
    registry = {name: JobKind(h, hook) for name, h in handlers.items()}
    return store, clock, JobRunner(store, registry, now=clock, on_start=on_start)


def test_success_marks_done_and_runs_handler_with_payload():
    seen = []
    store, _, runner = make({"k": seen.append})
    jid = store.add("k", {"a": 1})
    assert runner.run_once() is True
    assert seen == [{"a": 1}]
    assert store.jobs[jid]["status"] == "done" and store.jobs[jid]["attempts"] == 1
    assert runner.run_once() is False  # nothing left


def test_not_yet_due_is_not_claimed():
    store, clock, runner = make({"k": lambda p: None})
    jid = store.add("k", run_after=T0 + timedelta(seconds=10))
    assert runner.run_once() is False
    clock.advance(11)
    assert runner.run_once() is True
    assert store.jobs[jid]["status"] == "done"


def test_backoff_schedule():
    assert [backoff_seconds(n) for n in (1, 2, 3, 4)] == [30, 60, 120, 240]


def test_failure_backs_off_then_fails_after_five_attempts_with_hook():
    hooked = []

    def boom(payload):
        raise ValueError("secret text that must never be stored")

    store, clock, runner = make({"k": boom}, hook=hooked.append)
    jid = store.add("k", {"message_id": "m"})
    for attempt in range(1, MAX_ATTEMPTS):
        assert runner.run_once() is True
        job = store.jobs[jid]
        assert job["status"] == "pending" and job["attempts"] == attempt
        assert job["run_after"] == clock.t + timedelta(seconds=backoff_seconds(attempt))
        assert runner.run_once() is False  # still backing off
        clock.advance(backoff_seconds(attempt))
    assert hooked == []
    assert runner.run_once() is True
    job = store.jobs[jid]
    assert job["status"] == "failed" and job["attempts"] == MAX_ATTEMPTS
    assert job["last_error"] == "ValueError: handler failed"
    assert "secret" not in job["last_error"]
    assert len(hooked) == 1 and hooked[0].id == jid and hooked[0].payload == {"message_id": "m"}


def test_job_error_reason_is_stored_permanent_fails_at_once():
    def permanent(payload):
        raise PermanentJobError("bad_payload")

    hooked = []
    store, _, runner = make({"k": permanent}, hook=hooked.append)
    jid = store.add("k")
    runner.run_once()
    assert store.jobs[jid]["status"] == "failed"
    assert store.jobs[jid]["last_error"] == "PermanentJobError: bad_payload"
    assert len(hooked) == 1


def test_retryable_job_error_keeps_fixed_reason():
    def flaky(payload):
        raise JobError("inbox_file_missing")

    store, _, runner = make({"k": flaky})
    jid = store.add("k")
    runner.run_once()
    assert store.jobs[jid]["status"] == "pending"
    assert store.jobs[jid]["last_error"] == "JobError: inbox_file_missing"


def test_unknown_kind_fails_at_once_without_hook():
    hooked = []
    store, _, runner = make({"k": lambda p: None}, hook=hooked.append)
    jid = store.add("nope")
    runner.run_once()
    assert store.jobs[jid]["status"] == "failed"
    assert store.jobs[jid]["attempts"] == 1
    assert hooked == []


def test_failing_hook_does_not_break_the_runner(caplog):
    def boom(payload):
        raise ValueError("x")

    def bad_hook(job):
        raise RuntimeError("hook text")

    store, clock, runner = make({"k": boom}, hook=bad_hook)
    jid = store.add("k")
    with caplog.at_level(logging.WARNING):
        for _ in range(MAX_ATTEMPTS):
            runner.run_once()
            clock.advance(1000)
    assert store.jobs[jid]["status"] == "failed"
    assert "hook text" not in caplog.text


def test_stale_running_job_goes_back_to_pending_at_start():
    started = []
    store, clock, runner = make({"k": lambda p: None}, on_start=lambda: started.append(1))
    stale = store.add("k", status="running")
    store.jobs[stale]["locked_at"] = T0 - timedelta(minutes=16)
    fresh = store.add("k", status="running")
    store.jobs[fresh]["locked_at"] = T0 - timedelta(minutes=5)
    runner.startup()
    assert store.jobs[stale]["status"] == "pending"
    assert store.jobs[fresh]["status"] == "running"
    assert started == [1]


def test_failing_start_hook_is_contained():
    def bad():
        raise OSError("nope")

    _, _, runner = make({}, on_start=bad)
    runner.startup()  # does not raise


def test_oldest_due_job_first():
    order = []
    store, _, runner = make({"k": lambda p: order.append(p["n"])})
    store.add("k", {"n": 2}, run_after=T0 - timedelta(seconds=1))
    store.add("k", {"n": 1}, run_after=T0 - timedelta(seconds=5))
    runner.run_once()
    runner.run_once()
    assert order == [1, 2]


def test_status_before_start_and_after_stop():
    _, _, runner = make({})
    assert runner.status == "stopped"
    runner.start()
    assert runner.status == "running"
    runner.stop(timeout=2)
    assert runner.status == "stopped"

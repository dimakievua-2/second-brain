import threading

import pytest
from simplex_fakes import FakeStore, FakeTransport, default_responder

from secondbrain.modules.channels.simplex.runner import SimplexRunner, next_delay
from secondbrain.modules.channels.simplex.transport import TransportClosed


def test_backoff_doubles_and_caps():
    assert [next_delay(a) for a in range(8)] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert next_delay(100) == 60


def test_jitter_only_shortens_and_stays_within_cap():
    for attempt in range(10):
        for j in (0.0, 0.5, 0.999):
            d = next_delay(attempt, j)
            assert 0 < d <= 60
            assert d >= next_delay(attempt) * 0.8 - 1e-9


def run_with(make_transport, max_waits):
    waits = []
    runner = None

    def wait(seconds):
        waits.append(seconds)
        return len(waits) >= max_waits  # True = stop

    runner = SimplexRunner(
        make_transport, FakeStore(owner_contact="1"), wait=wait, rand=lambda: 0.0
    )
    runner.run()
    return runner, waits


def test_reconnect_backoff_with_fake_clock():
    def make():
        t = FakeTransport()
        t.connect_error = TransportClosed("refused")
        return t

    runner, waits = run_with(make, max_waits=8)
    assert waits == [1, 2, 4, 8, 16, 32, 60, 60]
    assert runner.status == "disconnected"


def test_backoff_restarts_after_a_working_session():
    count = []

    def make():
        t = FakeTransport(default_responder())
        count.append(t)
        n = len(count)
        if n != 3:  # sessions 1, 2, 4: refused; session 3 works, then drops
            t.connect_error = TransportClosed("refused")
        else:
            real_recv, calls = t.recv, []

            def recv(timeout):
                calls.append(1)
                if len(calls) > 2:  # /user and /_contacts answered, then the link breaks
                    raise TransportClosed("closed")
                return real_recv(timeout)

            t.recv = recv
        return t

    runner, waits = run_with(make, max_waits=4)
    assert waits == [1, 2, 1, 2]  # the working session 3 resets the backoff
    assert runner.connected is False


def test_status_values_and_thread_stop():
    stop_after = threading.Event()
    transports = []

    def make():
        t = FakeTransport(default_responder())
        transports.append(t)
        return t

    store = FakeStore(owner_contact="1")
    runner = SimplexRunner(make, store)
    assert runner.status == "disconnected"
    runner.start()
    try:
        for _ in range(200):
            if runner.connected:
                break
            stop_after.wait(0.05)
        assert runner.status == "connected"
        store.owner_contact = None
        runner._paired = False
        assert runner.status == "not_paired"
    finally:
        runner.stop(timeout=5)
    assert runner.status == "disconnected"
    assert transports[0].closed


@pytest.mark.parametrize("exc", [TransportClosed("x"), RuntimeError("secret-marker")])
def test_errors_are_logged_by_class_only(exc, caplog):
    def make():
        t = FakeTransport()
        t.connect_error = exc
        return t

    run_with(make, max_waits=1)
    assert "secret-marker" not in caplog.text
    assert type(exc).__name__ in caplog.text

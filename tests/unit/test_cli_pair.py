import io
from datetime import UTC, datetime, timedelta

from simplex_fakes import Clock, FakeStore

from secondbrain import cli

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
LINK = "https://example.invalid/invitation#FAKE-LINK-MARKER"


def run(store, clock, sleep, **kw):
    out = io.StringIO()
    args = {"name": "Test", "replace": False, "stranger_test": False}
    args.update(kw)
    code = cli.simplex_pair(store, out=out, now=clock, sleep=sleep, **args)
    return code, out.getvalue()


def test_qr_rendering_is_text_and_nonempty():
    qr = cli.render_qr(LINK)
    assert len(qr.splitlines()) > 5 and "\n" in qr


def test_pairs_and_prints_link_and_qr():
    store, clock = FakeStore(), Clock(T0)

    def sleep(_):
        clock.advance(1)
        ((pid, p),) = store.pairings.items()
        if p.state == "requested":
            store.mark_invited(pid, LINK, "77", clock())
        elif p.state == "invited":
            store.mark_connected(pid, clock())

    code, out = run(store, clock, sleep)
    assert code == 0
    assert LINK in out and out.rstrip().endswith("paired")
    assert out.count(LINK) == 1


def test_refuses_when_paired_without_replace():
    store, clock = FakeStore(owner_contact="1"), Clock(T0)
    code, out = run(store, clock, lambda _: None)
    assert code == 2 and "Refused" in out
    assert store.pairings == {}


def test_replace_is_allowed_when_paired():
    store, clock = FakeStore(owner_contact="1"), Clock(T0)

    def sleep(_):
        clock.advance(1)
        ((pid, p),) = store.pairings.items()
        assert p.replace is True
        store.mark_failed(pid, clock())

    code, _ = run(store, clock, sleep, replace=True)
    assert code == 1


def test_timeout_cancels_pending_invitation():
    store, clock = FakeStore(), Clock(T0)
    code, out = run(store, clock, lambda _: clock.advance(60))
    assert code == 1 and out.rstrip().endswith("timed out")
    (p,) = store.pairings.values()
    assert p.state == "cancelled" and p.invitation_link is None


def test_ctrl_c_cancels_the_pairing():
    store, clock = FakeStore(), Clock(T0)

    def sleep(_):
        raise KeyboardInterrupt

    code, out = run(store, clock, sleep)
    assert code == 130 and "cancelled" in out
    (p,) = store.pairings.values()
    assert p.state == "cancelled"


def test_in_progress_conflict_is_reported():
    store, clock = FakeStore(), Clock(T0)
    store.create_pairing("owner", "x", False, T0, timedelta(minutes=10))
    code, out = run(store, clock, lambda _: None)
    assert code == 3 and "already in progress" in out


def test_stale_pairing_does_not_block_a_new_one():
    store, clock = FakeStore(), Clock(T0)
    store.create_pairing("owner", "x", False, T0 - timedelta(minutes=30), timedelta(minutes=10))

    def sleep(_):
        clock.advance(600)

    code, out = run(store, clock, sleep)
    assert code == 1 and "timed out" in out  # got past creation


def test_stranger_test_never_touches_owner_and_says_so():
    store, clock = FakeStore(owner_contact="1"), Clock(T0)

    def sleep(_):
        clock.advance(1)
        ((pid, p),) = store.pairings.items()
        assert p.kind == "stranger" and p.name is None and p.replace is False
        store.mark_connected(pid, clock())

    code, out = run(store, clock, sleep, stranger_test=True, replace=True)
    assert code == 0
    assert "owner binding is not touched" in out
    assert store.owner_contact == "1"

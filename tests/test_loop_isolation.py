"""One bad item in a minute-loop step must not hold back the others (it would fail the same way every minute)."""
from datetime import datetime, timezone

from bot import parties, prog_queue, run_edit, snapshots
from conftest import run_async


def test_one_event_that_fails_to_close_does_not_stop_the_others(ctx, make_run, clock, monkeypatch):
    a = make_run("A")
    b = make_run("B")
    clock["now"] = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
    real = run_edit.close_event

    def close(ctx_, run, *args, **kw):
        if run["id"] == a["id"]:
            raise RuntimeError("broken event")
        return real(ctx_, run, *args, **kw)
    monkeypatch.setattr(run_edit, "close_event", close)
    assert run_async(run_edit.close_finished(ctx)) == [b["id"]]
    assert ctx.db.run(b["id"])["status"] == "closed"


def test_one_failing_snapshot_does_not_stop_the_others(ctx, make_run, clock, monkeypatch):
    run = make_run(per_day=True)
    clock["now"] = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
    real = ctx.db.take_snapshot

    def take(run_id, day, *a, **kw):
        if day == "2026-11-01":
            raise RuntimeError("broken day")
        return real(run_id, day, *a, **kw)
    monkeypatch.setattr(ctx.db, "take_snapshot", take)
    taken = snapshots.take_due_snapshots(ctx.db, ctx.now(), ctx.cfg)
    assert [d for _, d, _ in taken] == ["2026-11-02", "2026-11-03"]


def test_one_failing_party_does_not_stop_the_others_ending(ctx, make_run, clock, monkeypatch):
    from test_votes import two_parties
    run, pa, pb = two_parties(ctx, make_run)
    clock["now"] = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)      # both parties' slots are over
    done = []

    def enqueue(ctx_, party_id):
        if party_id == pa:
            raise RuntimeError("broken lookup")
        done.append(party_id)
    monkeypatch.setattr(prog_queue, "enqueue_party_end", enqueue)
    ended = run_async(parties.auto_end_parties(ctx))
    assert set(ended) == {pa, pb} and done == [pb]

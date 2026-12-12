"""Events of a server the bot is not in (a copied test database, or the bot was removed): their data stays and
database-only work goes on, but nothing tries Discord there, nothing is queued for retry and the log says it once."""
import logging
from datetime import datetime, timedelta, timezone

import pytest

from bot import announce_card, grid_card, reminders, retries, run_edit
from bot.services import joined
from conftest import run_async
from test_retries import G, PARTIES, REMIND, Server, add, forbidden

UTC = timezone.utc


@pytest.fixture
def away(ctx):
    """The bot is not in server 100 (every test event's server); every channel lookup is recorded."""
    s = Server(REMIND, PARTIES)
    looked = []

    async def get(cid):
        looked.append(int(cid))
        return await s.get(cid)
    ctx.get_channel = get
    ctx.in_guild = lambda guild_id: str(guild_id) != G
    ctx.db.set_guild_setting(G, "reminder_channel_id", REMIND)
    return looked


def test_without_a_server_list_every_server_counts_as_joined(ctx):
    assert joined(ctx, G) and joined(ctx, "999")


def test_it_is_logged_once_per_server(ctx, away, caplog):
    with caplog.at_level(logging.INFO, logger="raidbot"):
        assert not joined(ctx, G) and not joined(ctx, G)
        assert joined(ctx, "200")
    lines = [r.getMessage() for r in caplog.records if "Not in server" in r.getMessage()]
    assert lines == [f"Not in server {G}: skipping its Discord updates (its events stay in the database)."]


def test_a_refusal_in_a_server_the_bot_left_is_not_queued(ctx, away):
    assert not add(ctx, 1, "post the parties")
    assert ctx.db.retries_of(G) == [] and away == []                  # and nobody is told


def test_stored_retries_wait_while_the_bot_is_not_in_the_server(ctx, away, clock, monkeypatch):
    calls = []

    async def runner(ctx_, payload):
        calls.append(payload)
        return True
    monkeypatch.setitem(retries.RUNNERS, "test", runner)
    ctx.in_guild = None                                                # stored while the bot was there
    add(ctx, 1, "post the parties")
    ctx.in_guild = lambda guild_id: str(guild_id) != G
    clock["now"] += timedelta(minutes=10)
    assert run_async(retries.run_due(ctx)) == ([], [])
    assert calls == [] and len(ctx.db.retries_of(G)) == 1             # kept for when the bot is back


def test_a_finished_event_still_closes_but_nobody_is_told(ctx, away, make_run, clock):
    run = make_run("Event A")
    clock["now"] = datetime(2026, 11, 4, 12, tzinfo=UTC)
    assert run_async(run_edit.close_finished(ctx)) == [run["id"]]
    assert ctx.db.run(run["id"])["status"] == "closed" and away == []


def test_announcements_and_live_grids_are_left_alone(ctx, away, make_run):
    run = make_run("Event A")
    ctx.db.set_announce_message(run["id"], 777)
    ctx.db.set_live_grid(run["id"], PARTIES, 778, "old")
    assert run_async(announce_card.refresh_due_cards(ctx)) == 0
    assert run_async(grid_card.refresh_live_grids(ctx)) == 0
    assert away == []


def test_export_reminders_skip_the_server(ctx, away, make_run, clock):
    from conftest import add_player
    run = make_run("Event A")
    add_player(ctx, run, 1, "melee", 0, ["2026-11-02T17:00"])
    clock["now"] = datetime(2026, 10, 31, 12, tzinfo=UTC)               # after the cutoff, before the slots
    assert run_async(reminders.send_due_reminders(ctx, ctx.get_channel)) == 0
    assert away == []


def test_cancel_notices_wait_for_the_bot(ctx, away, make_run, clock):
    run = make_run("Event A")
    run_edit.cancel_event(ctx, run, actor_id=1)
    clock["now"] += timedelta(hours=1)
    assert run_async(run_edit.send_cancel_notices(ctx)) == 0
    assert away == [] and ctx.db.cancel_notices_due(ctx.now())            # still due once the bot is back

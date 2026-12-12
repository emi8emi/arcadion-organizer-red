"""The grid card of an availability event (bot/grid_card.py): who is free when, privately and in a channel."""
from datetime import datetime, timezone

import discord

from bot import grid_card, handlers
from conftest import NOW, organizer, run_async
from test_availability_events import make

UTC = timezone.utc
TIMES = dict(first_start="17:00", last_start="21:30", slot_minutes=90)       # 17:00, 18:30, 20:00, 21:30 ET


def tick(ctx, run, uid, keys, name=None):
    ctx.db.upsert_player(uid, name or f"P{uid}", now=NOW)
    for day in sorted({k[:10] for k in keys}):
        ctx.db.set_day_availability(run["id"], uid, day, [k for k in keys if k[:10] == day])


def field(embed, name):
    return next(f.value for f in embed.fields if f.name == name)


def mixed(ctx, size=4):
    run = make(ctx, party_size=size, **TIMES)
    for uid in range(1, 5):
        tick(ctx, run, uid, ["2026-11-02T17:00"] + (["2026-11-02T18:30"] if uid <= 2 else [])
             + (["2026-11-02T20:00"] if uid == 1 else []))
    return ctx.db.run(run["id"])


def test_cells_are_colored_by_group_size_and_the_best_slots_are_named(ctx):
    embed = grid_card.render(ctx, mixed(ctx), "America/New_York")
    assert field(embed, "Mon 02 Nov").split("\n") == ["`17:00` 🟩 4", "`18:30` 🟨 2", "`20:00` 🟥 1", "`21:30` ⬛"]
    assert "4 people" in embed.description and "groups of 4" in embed.description
    assert "Best: Mon 02 Nov 17:00 (4) · Mon 02 Nov 18:30 (2) · Mon 02 Nov 20:00 (1)" in embed.description


def test_group_size_one_makes_every_ticked_slot_green(ctx):
    lines = field(grid_card.render(ctx, mixed(ctx, size=1), "America/New_York"), "Mon 02 Nov").split("\n")
    assert [line.split()[1] for line in lines] == ["🟩", "🟩", "🟩", "⬛"]


def test_nobody_ticked_has_no_best_line(ctx):
    embed = grid_card.render(ctx, make(ctx, **TIMES), "America/New_York")
    assert "Best:" not in embed.description and "0 people" in embed.description


def test_times_follow_the_timezone_and_name_another_weekday(ctx):
    embed = grid_card.render(ctx, mixed(ctx), "Asia/Tokyo")
    assert field(embed, "Mon 02 Nov").split("\n")[0] == "`Tue 07:00` 🟩 4"       # 17:00 ET is 07:00 Tuesday in Tokyo
    assert "Tokyo" in embed.description


def test_started_slots_are_struck_through_but_counted(ctx, clock):
    run = mixed(ctx)
    clock["now"] = datetime(2026, 11, 2, 23, tzinfo=UTC)                         # 18:00 ET
    assert field(grid_card.render(ctx, run, "America/New_York"), "Mon 02 Nov").split("\n")[0] == "~~`17:00`~~ 🟩 4"


def test_a_card_too_long_for_discord_lists_how_many_days_are_left_out(ctx):
    run = make(ctx, days={"from": "2026-11-02", "to": "2026-11-15"}, first_start="08:00", last_start="20:00",
               slot_minutes=30)
    keys = [s["slot_key"] for s in ctx.db.run_slots(run["id"])]
    for uid in range(1, 13):                                       # every slot ticked, and Tokyo adds weekdays
        tick(ctx, run, uid, keys)
    embed = grid_card.render(ctx, ctx.db.run(run["id"]), "Asia/Tokyo")
    assert len(embed) <= 6000 and len(embed.fields) <= 25
    more = embed.fields[-1]
    assert more.name.startswith("+") and more.name.endswith("more days") and "/run status day:" in more.value


def test_a_finished_or_cancelled_event_says_so_in_the_title(ctx):
    run = mixed(ctx)
    ctx.db.set_run_status(run["id"], "closed")
    with ctx.db.conn:
        ctx.db.conn.execute("UPDATE runs SET cancelled_utc = ?, cancel_undo_until_utc = ? WHERE id = ?",
                            (NOW.isoformat(), NOW.isoformat(), run["id"]))
    assert grid_card.render(ctx, ctx.db.run(run["id"]), "America/New_York").title.endswith("(cancelled)")


def test_run_status_of_an_availability_event_is_the_card_in_the_organizers_timezone(ctx):
    run = mixed(ctx)
    it = organizer()
    ctx.db.upsert_player(it.user.id, "Org", now=NOW)
    ctx.db.set_player_tz(it.user.id, "Asia/Tokyo")
    run_async(handlers.run_status(ctx, it, run["name"]))
    sent = it.response.sent[0]
    assert isinstance(sent["embed"], discord.Embed) and "Tokyo" in sent["embed"].description
    assert isinstance(sent["view"], grid_card.GridView)


def test_picking_a_day_lists_who_is_free(ctx):
    run = mixed(ctx)
    view = grid_card.GridView(ctx, run, 1)
    view.day_select._values = ["2026-11-02"]
    it = organizer()
    run_async(view.day_select.callback(it))
    text = it.response.edits[0]["content"]
    assert "17:00: P1, P2, P3, P4" in text and "20:00: P1" in text and "21:30" not in text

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
    assert field(embed, "Mon 02 Nov").split("\n") == ["`5:00 PM` 🟩 4", "`6:30 PM` 🟨 2", "`8:00 PM` 🟥 1", "`9:30 PM` ⬛"]
    assert "4 people" in embed.description and "groups of 4" in embed.description
    assert "Best: Mon 02 Nov 5:00 PM ET (4) · Mon 02 Nov 6:30 PM ET (2) · Mon 02 Nov 8:00 PM ET (1)" in embed.description


def test_group_size_one_makes_every_ticked_slot_green(ctx):
    lines = field(grid_card.render(ctx, mixed(ctx, size=1), "America/New_York"), "Mon 02 Nov").split("\n")
    assert [line.split("` ")[1].split()[0] for line in lines] == ["🟩", "🟩", "🟩", "⬛"]


def test_nobody_ticked_has_no_best_line(ctx):
    embed = grid_card.render(ctx, make(ctx, **TIMES), "America/New_York")
    assert "Best:" not in embed.description and "0 people" in embed.description


def test_times_follow_the_timezone_and_name_another_weekday(ctx):
    embed = grid_card.render(ctx, mixed(ctx), "Asia/Tokyo")
    assert field(embed, "Mon 02 Nov").split("\n")[0] == "`5:00 PM` 🟩 4"         # ET for everyone
    assert "Times in ET" in embed.description and "your time is ET +14h" in embed.description


def test_started_slots_are_struck_through_but_counted(ctx, clock):
    run = mixed(ctx)
    clock["now"] = datetime(2026, 11, 2, 23, tzinfo=UTC)                         # 18:00 ET
    assert field(grid_card.render(ctx, run, "America/New_York"), "Mon 02 Nov").split("\n")[0] == "~~`5:00 PM`~~ 🟩 4"


def test_a_card_too_long_for_discord_lists_how_many_days_are_left_out(ctx, monkeypatch):
    monkeypatch.setattr(grid_card, "MAX_LENGTH", 3000)            # ET cells are short: shrink the limit instead
    run = make(ctx, days={"from": "2026-11-02", "to": "2026-11-15"}, first_start="08:00", last_start="20:00",
               slot_minutes=30)
    keys = [s["slot_key"] for s in ctx.db.run_slots(run["id"])]
    for uid in range(1, 13):                                       # every slot ticked
        tick(ctx, run, uid, keys)
    embed = grid_card.render(ctx, ctx.db.run(run["id"]), "Asia/Tokyo")
    assert len(embed) <= 3000 and len(embed.fields) <= 25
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
    assert isinstance(sent["embed"], discord.Embed) and "ET +14h" in sent["embed"].description
    assert isinstance(sent["view"], grid_card.GridView)


def test_picking_a_day_lists_who_is_free(ctx):
    run = mixed(ctx)
    view = grid_card.GridView(ctx, run, 1)
    view.day_select._values = ["2026-11-02"]
    it = organizer()
    run_async(view.day_select.callback(it))
    text = it.response.edits[0]["content"]
    assert "5:00 PM ET: P1, P2, P3, P4" in text and "8:00 PM ET: P1" in text and "9:30 PM" not in text


# ---------------------------------------------------------------- the live grid in a channel

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

from bot import retries, run_edit  # noqa: E402
from test_panel import FakeChannel, FakeMessage, forbidden  # noqa: E402


class Msg(FakeMessage):
    blocked = False

    async def edit(self, **kwargs):
        if self.blocked:
            raise forbidden()
        self.edits.append(kwargs)


class Chan(FakeChannel):
    def __init__(self, id, guild_id=100):
        super().__init__(id)
        self.guild = SimpleNamespace(id=guild_id)

    async def send(self, content=None, **kwargs):
        msg = await super().send(content, **kwargs)
        real = Msg(msg.id, self)
        self.messages[msg.id] = real
        return real


@pytest.fixture
def chans(ctx):
    found = {11: Chan(11), 12: Chan(12, guild_id=200)}

    async def get_channel(cid):
        return found[cid]
    ctx.get_channel = get_channel
    return found


def live(ctx, chans):
    run = mixed(ctx)
    text = run_async(grid_card.post_live(ctx, run, 11))
    return ctx.db.run(run["id"]), text


def shown(chans, run):
    msg = chans[11].messages[int(run["grid_message_id"])]
    return (msg.edits[-1] if msg.edits else chans[11].sent[0])["embed"]


def test_posting_a_live_grid_stores_it_and_a_tick_updates_it(ctx, chans):
    run, text = live(ctx, chans)
    assert "<#11>" in text and run["grid_channel_id"] == "11" and run["grid_message_id"] and run["grid_hash"]
    assert "Times in ET" in shown(chans, run).description and "your time" not in shown(chans, run).description
    tick(ctx, run, 9, ["2026-11-02T21:30"])
    assert run_async(grid_card.refresh_live_grids(ctx)) == 1
    assert "`9:30 PM` 🟥 1" in field(shown(chans, ctx.db.run(run["id"])), "Mon 02 Nov")


def test_an_unchanged_grid_is_not_edited(ctx, chans):
    live(ctx, chans)
    assert run_async(grid_card.refresh_live_grids(ctx)) == 0


def test_stop_deletes_the_message_and_clears_it(ctx, chans):
    run, _ = live(ctx, chans)
    msg = chans[11].messages[int(run["grid_message_id"])]
    run_async(grid_card.stop_live(ctx, run))
    run = ctx.db.run(run["id"])
    assert msg.deleted and run["grid_message_id"] is None and run["grid_channel_id"] is None


def test_a_channel_of_another_server_is_refused(ctx, chans):
    run = mixed(ctx)
    text = run_async(grid_card.post_live(ctx, run, 12))
    assert "not a channel of this server" in text and chans[12].sent == []
    assert ctx.db.run(run["id"])["grid_message_id"] is None


def test_a_refused_post_says_which_permission(ctx, chans):
    run = mixed(ctx)
    chans[11].cannot_send = True
    assert "missing a permission" in run_async(grid_card.post_live(ctx, run, 11))


def test_a_finished_event_gets_a_last_update_and_then_stops(ctx, chans, clock):
    from datetime import timedelta
    run, _ = live(ctx, chans)
    ctx.db.set_run_status(run["id"], "closed")
    clock["now"] = ctx.db.run_last_slot_end(run["id"]) + timedelta(minutes=1)
    assert run_async(grid_card.refresh_live_grids(ctx)) == 1
    msg = chans[11].messages[int(run["grid_message_id"])]
    assert msg.edits[-1]["embed"].title.endswith("(finished)")
    assert ctx.db.run(run["id"])["grid_message_id"] is None
    assert run_async(grid_card.refresh_live_grids(ctx)) == 0


def test_a_deleted_grid_message_stops_the_updates_quietly(ctx, chans):
    run, _ = live(ctx, chans)
    chans[11].messages.clear()
    tick(ctx, run, 9, ["2026-11-02T21:30"])
    assert run_async(grid_card.refresh_live_grids(ctx)) == 0
    assert ctx.db.run(run["id"])["grid_message_id"] is None


def test_a_refused_edit_is_retried(ctx, chans):
    run, _ = live(ctx, chans)
    chans[11].messages[int(run["grid_message_id"])].blocked = True
    tick(ctx, run, 9, ["2026-11-02T21:30"])
    assert run_async(grid_card.refresh_live_grids(ctx)) == 0
    assert [r["kind"] for r in ctx.db.retries_of(100)] == ["grid_edit"]
    chans[11].messages[int(run["grid_message_id"])].blocked = False
    run_async(retries.run_due(ctx, 100, force=True))
    assert ctx.db.retries_of(100) == [] and ctx.db.run(run["id"])["grid_hash"] == grid_card.card_hash(
        grid_card.render(ctx, ctx.db.run(run["id"]), "America/New_York"))


def test_the_panel_offers_live_grid_and_then_stop_live_grid(ctx, chans):
    run = mixed(ctx)
    labels = lambda: [getattr(c, "label", None) for c in run_edit.RunEditView(ctx, run["id"], 1).children]  # noqa: E731
    assert "Live grid" in labels() and "Stop live grid" not in labels()
    run_async(grid_card.post_live(ctx, run, 11))
    assert "Stop live grid" in labels()


def test_a_raid_event_has_no_live_grid_button(ctx, make_run):
    run = make_run()
    assert "Live grid" not in [getattr(c, "label", None) for c in run_edit.RunEditView(ctx, run["id"], 1).children]


def test_the_live_grid_button_asks_for_a_channel_and_posts_there(ctx, chans):
    run = mixed(ctx)
    panel = run_edit.RunEditView(ctx, run["id"], 1)
    it = organizer()
    run_async(panel.live_grid(it))
    picker = it.response.sent[0]["view"]
    picker.channel._values = [SimpleNamespace(id=11)]
    pick = organizer()
    run_async(picker.picked(pick))
    assert "Live grid posted in <#11>" in pick.response.edits[0]["content"] and len(chans[11].sent) == 1


def test_one_broken_live_grid_does_not_stop_the_others(ctx, chans, monkeypatch):
    a = mixed(ctx)
    b = make(ctx, name="Game night 2", **TIMES)
    run_async(grid_card.post_live(ctx, a, 11))
    run_async(grid_card.post_live(ctx, b, 11))
    tick(ctx, ctx.db.run(b["id"]), 9, ["2026-11-02T21:30"])
    real = grid_card.render

    def render(ctx_, run, tz):
        if run["id"] == a["id"]:
            raise RuntimeError("broken event")
        return real(ctx_, run, tz)
    monkeypatch.setattr(grid_card, "render", render)
    assert run_async(grid_card.refresh_live_grids(ctx)) == 1


# ---------------------------------------------------------------- final review fixes

def test_a_day_whose_slots_have_all_started_still_has_a_menu(ctx, clock):
    from bot.views import AvailabilityView
    run = mixed(ctx)
    clock["now"] = datetime(2026, 11, 3, 5, tzinfo=UTC)                          # every 11-02 slot has started
    view = AvailabilityView(ctx, ctx.db.run(run["id"]), 1, "P1")
    view.day = "2026-11-02"
    view.sync()
    assert view.slot_select.options and view.slot_select.disabled                # Discord refuses an empty menu


def test_run_close_day_and_run_extend_refuse_an_availability_event(ctx):
    run = mixed(ctx)
    before = [(r["day"], r["cutoff_utc"], r["snapshot_utc"]) for r in ctx.db.run_days(run["id"])]
    it = organizer()
    run_async(handlers.run_close(ctx, it, run["name"], "2026-11-03"))
    assert "no closing time" in it.text
    it = organizer()
    run_async(handlers.run_extend(ctx, it, "2026-11-03", "2026-11-02 20:00", run["name"]))
    assert "no closing time" in it.text
    assert [(r["day"], r["cutoff_utc"], r["snapshot_utc"]) for r in ctx.db.run_days(run["id"])] == before


def test_a_refused_edit_waits_for_its_retry_instead_of_trying_every_minute(ctx, chans):
    run, _ = live(ctx, chans)
    msg = chans[11].messages[int(run["grid_message_id"])]
    msg.blocked = True
    fetched = []
    real = chans[11].fetch_message

    async def fetch(mid):
        fetched.append(mid)
        return await real(mid)
    chans[11].fetch_message = fetch
    tick(ctx, run, 9, ["2026-11-02T21:30"])
    for _ in range(3):
        run_async(grid_card.refresh_live_grids(ctx))
    assert len(fetched) == 1 and ctx.db.retries_of(100)[0]["attempts"] == 1


def test_the_offset_line_follows_a_daylight_saving_change(ctx):
    run = make(ctx, name="DST", days={"from": "2026-10-26", "to": "2026-11-03"}, first_start="17:00", last_start="17:00")
    embed = grid_card.render(ctx, run, "Europe/London")
    assert "your time is ET +4h, and ET +5h from Sun 01 Nov" in embed.description

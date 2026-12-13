"""The announcement card: buttons, kept up to date by editing, missing permissions retried (bot/announce_card.py)."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from bot import announce_card, handlers, retries, run_edit
from conftest import organizer, player, run_async
from test_events import spec
from test_panel import FakeChannel, FakeMessage, forbidden

UTC = timezone.utc


class Msg(FakeMessage):
    blocked = False

    async def edit(self, **kwargs):
        if self.blocked:
            raise forbidden()
        self.edits.append(kwargs)


class Chan(FakeChannel):
    async def send(self, content=None, **kwargs):
        msg = await super().send(content, **kwargs)
        real = Msg(msg.id, self)
        self.messages[msg.id] = real
        return real


@pytest.fixture
def chan(ctx):
    c = Chan(11)

    async def get_channel(cid):
        return c
    ctx.get_channel = get_channel
    return c


def opened(ctx, name="UWU week 1"):
    run_async(handlers.submit_event(ctx, organizer(), spec(name=name, announce={"channel_id": "11"})))
    run = ctx.db.get_run(100, name)
    run_async(handlers.run_open(ctx, organizer(), run["name"]))
    return ctx.db.run(run["id"])


def ids(view):
    return [c.custom_id for c in view.children] if view else []


def last_card(chan, run):
    msg = chan.messages[int(run["announce_message_id"])]
    return msg.edits[-1] if msg.edits else chan.sent[0]


def test_opening_posts_buttons_and_stores_the_hash(ctx, chan):
    run = opened(ctx)
    post = chan.sent[0]
    assert ids(post["view"]) == [f"ann:signup:{run['id']}", f"ann:sched:{run['id']}"]
    assert "Sign up" in post["embeds"][1].description and run["card_hash"]


def test_unchanged_card_is_not_edited(ctx, chan):
    run = opened(ctx)
    assert run_async(announce_card.refresh_card(ctx, run)) is False
    assert chan.messages[int(run["announce_message_id"])].edits == []


def test_card_follows_close_reopen_cancel(ctx, chan, clock):
    run = opened(ctx)
    run_edit.close_event(ctx, run, 1)
    assert run_async(announce_card.refresh_card(ctx, ctx.db.run(run["id"])))
    card = last_card(chan, ctx.db.run(run["id"]))
    assert card["embeds"][0].title.endswith("— signups closed") and ids(card["view"]) == [f"ann:sched:{run['id']}"]
    assert all(f.value == "closed" for f in card["embeds"][0].fields)
    run_edit.reopen_event(ctx, ctx.db.run(run["id"]), 1)
    run_async(announce_card.refresh_card(ctx, ctx.db.run(run["id"])))
    assert last_card(chan, ctx.db.run(run["id"]))["embeds"][0].title.endswith("signups are open!")
    run_edit.cancel_event(ctx, ctx.db.run(run["id"]), 1)
    run_async(announce_card.refresh_card(ctx, ctx.db.run(run["id"])))
    card = last_card(chan, ctx.db.run(run["id"]))
    assert card["embeds"][0].title.endswith("— cancelled") and card["view"] is None
    assert all(f.value == "cancelled" for f in card["embeds"][0].fields)


def test_refused_edit_is_retried_with_the_current_card(ctx, chan, clock):
    run = opened(ctx)
    msg = chan.messages[int(run["announce_message_id"])]
    msg.blocked = True
    run_edit.close_event(ctx, run, 1)
    run_async(announce_card.refresh_card(ctx, ctx.db.run(run["id"])))
    run_edit.reopen_event(ctx, ctx.db.run(run["id"]), 1)
    run_edit.cancel_event(ctx, ctx.db.run(run["id"]), 1)
    run_async(announce_card.refresh_card(ctx, ctx.db.run(run["id"])))
    assert [(r["kind"], r["key"]) for r in ctx.db.retries_of(str(run["guild_id"]))] == [("announce_edit", str(run["id"]))]
    msg.blocked = False
    assert run_async(retries.RUNNERS["announce_edit"](ctx, {"run_id": run["id"]})) is True
    assert msg.edits[-1]["embeds"][0].title.endswith("— cancelled")


def test_deleted_announcement_clears_the_message_id(ctx, chan):
    run = opened(ctx)
    chan.messages.clear()
    run_edit.close_event(ctx, run, 1)
    assert run_async(announce_card.refresh_card(ctx, ctx.db.run(run["id"]))) is False
    assert ctx.db.run(run["id"])["announce_message_id"] is None


def test_old_announcement_gets_buttons_on_refresh(ctx, chan):
    run = opened(ctx)
    ctx.db.set_card_hash(run["id"], None)                            # posted before cards were kept up to date
    run_async(announce_card.refresh_card(ctx, ctx.db.run(run["id"])))
    assert ids(last_card(chan, ctx.db.run(run["id"]))["view"])[0] == f"ann:signup:{run['id']}"


def test_sign_up_button_opens_that_event_without_a_picker(ctx, chan):
    first = opened(ctx)
    second = opened(ctx, "Other event")
    it = player(5)
    it.client = SimpleNamespace(ctx=ctx)
    run_async(announce_card.AnnounceButton("signup", second["id"]).callback(it))
    sent = it.response.sent[0]
    assert sent["view"].run_id == second["id"] and "Which" not in (sent["content"] or "")
    assert first["id"] != second["id"]


def test_parties_posted_after_approve(ctx, chan):
    from conftest import add_party_players, confirm, draft_for_day
    from bot.solver_io import import_draft
    run = opened(ctx)
    ctx.db.set_cutoff(run["id"], "2026-11-02", datetime(2026, 10, 25, tzinfo=UTC))
    slot = ctx.db.run_slots(run["id"])[0]["slot_key"]
    who = add_party_players(ctx, run, [slot])
    import_draft(ctx.db, run, draft_for_day(ctx, run, "2026-11-02", slot, who), ctx.cfg, "2026-11-02")
    confirm(ctx, run, "2026-11-02")
    _, (embed, *_), _ = announce_card.render_card(ctx, ctx.db.run(run["id"]))
    assert embed.fields[0].value == "parties posted"


def test_panel_actions_refresh_the_card(ctx, chan):
    from test_run_edit import click, panel, yes
    run = opened(ctx)
    _, view, _ = panel(ctx)
    yes(click(None, view.toggle))                                   # close the event from the panel
    assert last_card(chan, ctx.db.run(run["id"]))["embeds"][0].title.endswith("— signups closed")


def test_approve_refreshes_the_card(ctx, make_run, monkeypatch):
    from test_approve import approve, setup_day
    calls = []

    async def spy(ctx, run):
        calls.append(run["id"])
        return True
    monkeypatch.setattr(announce_card, "refresh_card", spy)
    run, _ = setup_day(ctx, make_run)
    approve(ctx, None, "2026-11-02")
    assert calls == [run["id"]]


def test_a_retry_that_is_still_refused_stays_queued(ctx, chan):
    run = opened(ctx)
    msg = chan.messages[int(run["announce_message_id"])]
    msg.blocked = True
    run_edit.close_event(ctx, run, 1)
    run_async(announce_card.refresh_card(ctx, ctx.db.run(run["id"])))
    assert run_async(retries.RUNNERS["announce_edit"](ctx, {"run_id": run["id"]})) is False
    chan.messages.clear()                                            # then the message is deleted by hand
    assert run_async(retries.RUNNERS["announce_edit"](ctx, {"run_id": run["id"]})) is None


def test_an_announce_channel_of_another_server_is_refused(ctx, chan):
    from types import SimpleNamespace
    chan.guild = SimpleNamespace(id=999)                               # the event file named someone else's channel
    run_async(handlers.submit_event(ctx, organizer(), spec(name="Elsewhere", announce={"channel_id": "11"})))
    it = organizer()
    run_async(handlers.run_open(ctx, it, "Elsewhere"))
    assert chan.sent == [] and "not a channel of this server" in it.text
    assert ctx.db.get_run(100, "Elsewhere")["announce_message_id"] is None


def test_the_minute_loop_does_not_load_events_long_over(ctx, make_run):
    from datetime import datetime, timedelta, timezone
    old, live = make_run("Long ago"), make_run("This week")
    for run in (old, live):
        ctx.db.set_announce_message(run["id"], 1)
    with ctx.db.conn:
        ctx.db.conn.execute("UPDATE slots SET start_utc = '2026-01-01T20:00:00+00:00' WHERE run_id = ?", (old["id"],))
        ctx.db.conn.execute("UPDATE runs SET status = 'closed' WHERE id = ?", (old["id"],))
    since = datetime(2026, 11, 1, tzinfo=timezone.utc) - timedelta(days=1)
    assert [r["id"] for r in ctx.db.announced_runs(since)] == [live["id"]]
    assert {r["id"] for r in ctx.db.announced_runs()} == {old["id"], live["id"]}


# ---------------------------------------------------------------- two cards: dates, then the message

def lyric_card(text="♪ hold on"):
    import discord
    return discord.Embed(description="x").set_footer(text=text)


def test_an_edit_keeps_the_lyric_on_the_message_card(ctx, chan):
    run = opened(ctx)
    msg = chan.messages[int(run["announce_message_id"])]
    msg.embeds = [chan.sent[0]["embeds"][0], lyric_card()]
    run_async(run_edit.close_event(ctx, run, organizer().user.id) and announce_card.refresh_card(ctx, ctx.db.run(run["id"])))
    dates, card = msg.edits[-1]["embeds"]
    assert dates.title.endswith("— signups closed") and dates.footer.text is None
    assert card.footer.text == "♪ hold on"


def test_a_card_posted_before_the_split_moves_its_lyric_to_the_message_card(ctx, chan):
    run = opened(ctx)
    msg = chan.messages[int(run["announce_message_id"])]
    msg.embeds = [lyric_card("♪ old one")]                                # one embed: the old layout
    ctx.db.set_card_hash(run["id"], None)
    run_async(announce_card.refresh_card(ctx, ctx.db.run(run["id"])))
    dates, card = msg.edits[-1]["embeds"]
    assert dates.fields and dates.footer.text is None and card.footer.text == "♪ old one"


def test_a_closed_event_without_message_or_lyric_has_only_the_dates_card(ctx, chan):
    run = opened(ctx)
    run_edit.close_event(ctx, run, organizer().user.id)
    _, embeds, view = announce_card.render_card(ctx, ctx.db.run(run["id"]))
    assert len(embeds) == 1 and embeds[0].fields
    _, embeds, _ = announce_card.render_card(ctx, ctx.db.run(run["id"]), "♪ hold on")
    assert len(embeds) == 2 and embeds[1].footer.text == "♪ hold on"
    assert announce_card.card_hash(None, embeds, view) == announce_card.card_hash(None, embeds[:1], view)

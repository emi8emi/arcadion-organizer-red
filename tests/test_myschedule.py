"""/myschedule: one card per event, grouped by day."""
from datetime import date, datetime, timezone

from bot import handlers
from bot.solver_io import import_draft
from conftest import S2, S3, SLOT, add_party_players, add_player, confirm, draft_for_day, player, run_async, shown

UTC = timezone.utc


def schedule(ctx, uid=1, **kw):
    it = player(uid)
    run_async(handlers.myschedule(ctx, it, **kw))
    return it


def embeds(it):
    return it.response.sent[0].get("embeds") or []


def test_schedule_is_one_card_per_event_grouped_by_day(ctx, make_run):
    run = make_run("Event A")
    add_player(ctx, run, 1, ["melee"], 0, [S2, "2026-11-02T18:30", S3])
    [card] = embeds(schedule(ctx))
    assert card.title == "Event A · signups open"
    names = [f.name for f in card.fields]
    assert names[0].startswith("📅 Mon 02 Nov") and names[1].startswith("📅 Tue 03 Nov") and len(names) == 2
    assert card.fields[0].value == "ticked 5:00 PM ET, 6:30 PM ET"
    assert "Roles: Melee" in card.description


def test_party_line_comes_first_with_thread_link(ctx, make_run):
    run = make_run("Event A")
    ids = add_party_players(ctx, run, [S2])
    import_draft(ctx.db, run, draft_for_day(ctx, run, "2026-11-02", S2, ids), ctx.cfg, "2026-11-02")
    confirm(ctx, run, "2026-11-02")
    party = ctx.db.parties(run["id"])[0]
    ctx.db.set_party_thread(party["id"], 901)
    [card] = embeds(schedule(ctx))
    day = card.fields[0]
    assert "parties posted" in day.name
    first, second = day.value.split("\n")
    assert first.startswith("✅ 5:00 PM ET (your time: <t:") and "as Main tank" in first and "<#901>" in first and second.startswith("ticked")


def test_cancelled_and_closed_days_show_their_state(ctx, make_run, clock):
    from bot import run_edit
    run = make_run("Event A")
    add_player(ctx, run, 1, ["melee"], 0, ["2026-11-01T17:00", S3])
    clock["now"] = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
    run_edit.cancel_event(ctx, run, 7)
    [card] = embeds(schedule(ctx))
    states = {f.name.split(" · ")[0]: f.name.split(" · ")[1] for f in card.fields}
    assert states == {"📅 Sun 01 Nov": "closed", "📅 Tue 03 Nov": "cancelled"}
    assert card.title == "Event A · cancelled"


def test_availability_event_has_no_roles_line(ctx):
    from test_availability_events import make
    run = make(ctx)
    ctx.db.upsert_player(1, "P1", now=datetime(2026, 10, 25, tzinfo=UTC))
    ctx.db.set_day_availability(run["id"], 1, "2026-11-02", [SLOT])
    [card] = embeds(schedule(ctx))
    assert "Roles" not in (card.description or "") and "availability only" in card.description


def test_more_than_ten_events_are_listed_by_name(ctx, make_run):
    for i in range(12):
        run = make_run(f"Event {i:02}", start=date(2026, 11, 1), end=date(2026, 11, 1))
        add_player(ctx, run, 1, ["melee"], 0, ["2026-11-01T17:00"])
    it = schedule(ctx)
    assert len(embeds(it)) == 10 and it.response.sent[0]["content"] == "+2 more: Event 10, Event 11"


def test_long_tick_list_is_cut_cleanly():
    text = "ticked " + ", ".join(f"<t:{1793600000 + i}:t>" for i in range(80))
    cut = handlers._cut(text)
    assert len(cut) <= 1024 and cut.endswith(" …") and cut[:-2].endswith(":t>")
    assert handlers._cut("ticked <t:1:t>") == "ticked <t:1:t>"


def test_schedule_button_shows_only_that_event(ctx, make_run):
    a = make_run("Event A")
    b = make_run("Event B", start=date(2026, 11, 1), end=date(2026, 11, 3))
    add_player(ctx, a, 1, ["melee"], 0, [S2])
    add_player(ctx, b, 1, ["melee"], 0, [S3])
    assert [e.title for e in embeds(schedule(ctx, run_id=b["id"]))] == ["Event B · signups open"]


def test_nothing_ticked_anywhere(ctx, make_run):
    make_run("Event A")
    assert "You haven't signed up for anything yet." in shown(schedule(ctx))


def test_ticks_read_et_and_the_card_says_how_the_players_clock_differs(ctx, make_run):
    run = make_run("Event A")
    add_player(ctx, run, 1, ["melee"], 0, [S2])
    ctx.db.set_player_tz(1, "Asia/Tokyo")
    card = embeds(schedule(ctx))[0]
    assert card.fields[0].value.startswith("ticked 5:00 PM ET") and "your time:" not in card.fields[0].value
    assert "your time is ET +14h" in card.description

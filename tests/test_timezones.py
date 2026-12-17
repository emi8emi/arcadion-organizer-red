"""Per-user timezones: the player's own → the server's /settings timezone → New York (migration 0025)."""
from datetime import datetime, timedelta, timezone

import pytest

from bot.grid import parse_local_datetime
from bot.services import shared_tz, user_tz, valid_timezone

UTC = timezone.utc


def test_the_players_own_then_the_servers_then_new_york(ctx):
    ctx.db.upsert_player(1, "Ann")
    assert user_tz(ctx, 1, 100) == "America/New_York"                   # nothing set anywhere
    ctx.db.set_guild_setting(100, "timezone", "Europe/Berlin")
    assert user_tz(ctx, 1, 100) == "Europe/Berlin"                      # the server's default
    assert user_tz(ctx, 1, 200) == "America/New_York"                   # ...only on that server
    assert user_tz(ctx, 2, 100) == "Europe/Berlin"                      # a stranger too
    ctx.db.upsert_player(1, "Ann", tz="Australia/Sydney")
    assert user_tz(ctx, 1, 100) == "Australia/Sydney" == user_tz(ctx, 1, 200)
    assert shared_tz(ctx) == "America/New_York"


def test_old_default_timezone_column_is_not_a_choice(ctx):
    ctx.db.set_guild_setting(100, "timezone", "Europe/London")
    ctx.db.upsert_player(1, "Ann")                                      # players.timezone holds New York by default
    assert user_tz(ctx, 1, 100) == "Europe/London"


@pytest.mark.parametrize("name", ["EST", "Mars/Base", "", "   ", None, "america/new_york"])
def test_only_real_zone_names_are_timezones(name):
    assert not valid_timezone(name)


def test_real_zone_names_are_timezones():
    assert valid_timezone("Europe/London") and valid_timezone("America/Chicago") and valid_timezone("UTC")


def test_typed_times_use_the_given_clock_for_today_and_tomorrow():
    now = datetime(2026, 11, 2, 14, 0, tzinfo=UTC)                     # already 3 Nov 01:00 in Sydney
    assert parse_local_datetime("tomorrow 18:00", "Australia/Sydney", now) == datetime(2026, 11, 4, 7, 0, tzinfo=UTC)
    assert parse_local_datetime("today 18:00", "America/New_York", now) == datetime(2026, 11, 2, 23, 0, tzinfo=UTC)


def test_a_time_that_does_not_exist_is_refused():
    now = datetime(2027, 3, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="doesn't exist"):
        parse_local_datetime("2027-03-14 02:30", "America/New_York", now)   # clocks jump from 02:00 to 03:00
    # the repeated hour in November is the first one
    assert parse_local_datetime("2026-11-01 01:30", "America/New_York", now) == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)


# ---------------------------------------------------------------- /availability

from bot import handlers                                                  # noqa: E402
from bot.views import AvailabilityView, slot_option                       # noqa: E402
from bot.services import tz_display                                       # noqa: E402
from conftest import player, run_async                                    # noqa: E402


def test_slot_options_read_et_with_the_players_own_time_underneath():
    late = datetime(2026, 3, 17, 0, 0, tzinfo=UTC)                        # Mon 16 Mar 20:00 EDT; London still on GMT
    assert slot_option(late, "2026-03-16", "Europe/London") == ("8:00 PM ET", "your time: Tue 12:00 AM")
    early = datetime(2026, 11, 2, 22, 0, tzinfo=UTC)                      # Mon 2 Nov 17:00 EST
    assert slot_option(early, "2026-11-02", "Europe/London") == ("5:00 PM ET", "your time: 10:00 PM")
    assert slot_option(early, "2026-11-02", "America/Los_Angeles") == ("5:00 PM ET", "your time: 2:00 PM")
    assert slot_option(early, "2026-11-02", "Australia/Sydney") == ("5:00 PM ET", "your time: Tue 9:00 AM")
    july = datetime(2026, 7, 6, 21, 0, tzinfo=UTC)                        # Mon 6 Jul 17:00 EDT
    assert slot_option(july, "2026-07-06", "Australia/Sydney") == ("5:00 PM ET", "your time: Tue 7:00 AM")


def test_an_eastern_player_gets_no_second_line():
    early = datetime(2026, 11, 2, 22, 0, tzinfo=UTC)
    assert slot_option(early, "2026-11-02", "America/New_York") == ("5:00 PM ET", None)


def test_a_slot_past_midnight_in_new_york_names_its_weekday():
    after = datetime(2026, 11, 3, 5, 30, tzinfo=UTC)                      # Tue 00:30 EST, on Monday's grid
    assert slot_option(after, "2026-11-02", "America/New_York") == ("Tue 12:30 AM ET", None)


def test_the_picker_shows_a_sydney_player_et_times_with_theirs_underneath(ctx, make_run):
    run = make_run()
    ctx.db.upsert_player(1, "P1", tz="Australia/Sydney")
    view = AvailabilityView(ctx, run, 1, "P1")
    options = view.slot_select.options
    assert options and all(o.label.endswith(" ET") for o in options)
    next_day = (datetime.fromisoformat(view.day) + timedelta(days=1)).strftime("%a")
    assert all(o.description.startswith(f"your time: {next_day} ") for o in options)      # the next day there
    assert "ET" in view.slot_select.placeholder and "Eastern Australia (Sydney)" in view.slot_select.placeholder
    assert any(" ET · yours " in (o.description or "") for o in view.day_select.options)


def test_an_eastern_player_sees_et_only(ctx, make_run):
    run = make_run()
    view = AvailabilityView(ctx, run, 1, "P1")                            # no timezone anywhere: New York
    assert all(o.description is None for o in view.slot_select.options)
    assert all("yours" not in (o.description or "") for o in view.day_select.options)


# ---------------------------------------------------------------- friendly timezone names

def test_every_common_timezone_has_a_friendly_name():
    from bot.panel import COMMON_TZ
    assert all(tz_display(tz) != tz for tz in COMMON_TZ)
    assert tz_display("America/Los_Angeles") == "Pacific (US)"
    assert tz_display("America/Bogota") == "America/Bogota"               # typed, not in the list: as typed


def test_the_timezone_picker_shows_friendly_names_with_the_zone_underneath(ctx):
    from bot.panel import TimezoneView
    view = TimezoneView(ctx, 1, 100)
    la = next(o for o in view.select.options if o.value == "America/Los_Angeles")
    assert la.label.startswith("Pacific (US) · now ") and la.description == "America/Los_Angeles"


def test_the_timezone_text_names_the_zone_kindly(ctx):
    from bot.panel import timezone_text
    ctx.db.upsert_player(1, "P1", tz="Europe/London")
    assert "**UK & Ireland**" in timezone_text(ctx, player(1))


def test_availability_saves_a_real_timezone_and_refuses_a_fake_one(ctx, make_run):
    make_run()
    it = player(1)
    run_async(handlers.availability(ctx, it, "EST"))
    assert "not a timezone" in it.text and ctx.db.get_player("1") is None
    it = player(1)
    run_async(handlers.availability(ctx, it, "Europe/London"))
    assert ctx.db.get_player("1")["tz"] == "Europe/London" and "UK & Ireland (Europe/London)" in it.text


def test_a_timezone_is_saved_even_when_no_event_is_open(ctx):
    it = player(1)
    run_async(handlers.availability(ctx, it, "Europe/London"))
    assert ctx.db.get_player("1")["tz"] == "Europe/London"
    assert "UK & Ireland (Europe/London)" in it.text and "No run is open" in it.text


def ask_first(ctx):
    ctx.cfg["ask_timezone_first"] = True


def pick(view, value):
    """Choose `value` in a TimezoneView's menu; returns the interaction that answered."""
    view.select._values = [value]
    view.select._selected_values = [value]
    it = player(1)
    run_async(view.chosen(it))
    return it


def test_first_signup_asks_the_timezone_first(ctx, make_run):
    from bot.panel import TimezoneView
    ask_first(ctx)
    make_run()
    it = player(1)
    run_async(handlers.availability(ctx, it))
    first = it.response.sent[0]
    assert "Before you sign up" in first["content"] and isinstance(first["view"], TimezoneView)
    answered = pick(first["view"], "Europe/London")
    assert ctx.db.get_player("1")["tz"] == "Europe/London" and ctx.db.get_player("1")["tz_asked_utc"]
    assert isinstance(answered.response.edits[-1]["view"], AvailabilityView)


def test_keeping_the_default_counts_as_asked(ctx, make_run):
    ask_first(ctx)
    make_run()
    it = player(1)
    run_async(handlers.availability(ctx, it))
    view = it.response.sent[0]["view"]
    assert any(o.label.startswith("Keep Eastern (US)") for o in view.select.options)
    pick(view, "-")
    assert ctx.db.get_player("1")["tz"] is None and ctx.db.get_player("1")["tz_asked_utc"]
    again = player(1)
    run_async(handlers.availability(ctx, again))
    assert isinstance(again.response.sent[0]["view"], AvailabilityView)


def test_players_with_a_timezone_are_not_asked(ctx, make_run):
    ask_first(ctx)
    make_run()
    ctx.db.upsert_player(1, "P1", tz="Europe/Paris", now=datetime(2026, 10, 25, tzinfo=timezone.utc))
    it = player(1)
    run_async(handlers.availability(ctx, it))
    assert isinstance(it.response.sent[0]["view"], AvailabilityView)


def test_signup_view_has_a_timezone_button(ctx, make_run):
    run = make_run()
    view = AvailabilityView(ctx, run, 1, "P1")
    assert any(getattr(c, "label", "") == "🕒 Timezone" for c in view.children)


def test_changing_timezone_lists_open_ticks_and_keeps_them(ctx, make_run, clock):
    from bot.panel import TimezoneView
    from conftest import add_player
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["melee"], 0, ["2026-11-02T17:00", "2026-11-03T17:00"])
    clock["now"] = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)      # 11-02 closed, 11-03 still open
    owner = AvailabilityView(ctx, run, 1, "P1")
    view = TimezoneView(ctx, 1, 100, owner=owner)
    it = pick(view, "Europe/London")
    text = it.response.edits[-1]["content"].split("\n")[0]                    # the line above the redrawn signup
    assert "Still the times you meant?" in text and "your time: Tue 10:00 PM." in text and "Mon" not in text
    assert isinstance(it.response.edits[-1]["view"], AvailabilityView)
    assert ctx.db.ticked_keys(run["id"], 1) == ["2026-11-02T17:00", "2026-11-03T17:00"]


def test_a_long_tick_list_never_pushes_the_signup_out_of_the_message(ctx, make_run, clock):
    from bot.panel import TimezoneView
    from conftest import add_player
    run = make_run(per_day=True)
    keys = [s["slot_key"] for s in ctx.db.run_slots(run["id"])]
    add_player(ctx, run, 1, ["melee"], 0, keys)                             # every slot of every day
    owner = AvailabilityView(ctx, run, 1, "P1")
    it = pick(TimezoneView(ctx, 1, 100, owner=owner), "Europe/London")
    content = it.response.edits[-1]["content"]
    body = it.response.edits[-1]["view"].render()
    assert len(content) <= 2000 and content.endswith(body) and "more" in content.split("\n")[0]


def test_ticks_on_closed_days_are_not_listed(ctx, make_run, clock):
    from bot.panel import TimezoneView
    from conftest import add_player
    run = make_run()                                                        # every cutoff passed on 10-30
    add_player(ctx, run, 1, ["melee"], 0, ["2026-11-02T17:00"])
    clock["now"] = datetime(2026, 10, 31, tzinfo=timezone.utc)
    it = pick(TimezoneView(ctx, 1, 100, owner=AvailabilityView(ctx, run, 1, "P1")), "Europe/London")
    assert "Still the times" not in it.response.edits[-1]["content"]


# ---------------------------------------------------------------- /settings timezone

def test_a_server_sets_and_clears_its_default_timezone(ctx):
    from types import SimpleNamespace
    from conftest import organizer
    it = organizer()
    it.guild = SimpleNamespace(me=None)
    run_async(handlers.settings_set(ctx, it, timezone="Europe/Paris"))
    assert ctx.db.guild_setting(100, "timezone") == "Europe/Paris"
    assert "Timezone:** Europe/Paris" in it.text
    it = organizer()
    it.guild = SimpleNamespace(me=None)
    run_async(handlers.settings_set(ctx, it, timezone="CET"))
    assert "not a timezone" in it.text and ctx.db.guild_setting(100, "timezone") == "Europe/Paris"
    it = organizer()
    run_async(handlers.settings_clear(ctx, it, "timezone"))
    assert ctx.db.guild_setting(100, "timezone") is None and "America/New_York (bot default)" in it.text


# ---------------------------------------------------------------- Change cutoff (typed times)

def test_a_typed_cutoff_is_read_in_the_organizers_own_timezone(ctx, make_run, clock):
    from conftest import at, organizer
    run = make_run(per_day=True)
    at(clock, "2026-11-01T04:30")
    ctx.db.upsert_player(500, "Org", tz="Europe/London")
    it = organizer(user_id=500)
    run_async(handlers.run_extend(ctx, it, "2026-11-01", "2026-11-01 07:00"))
    assert ctx.db.run_day(run["id"], "2026-11-01")["cutoff_utc"] == "2026-11-01T07:00:00+00:00"   # 07:00 GMT


def test_a_typed_timezone_that_is_not_real_is_refused_not_replaced(ctx, make_run, clock):
    from conftest import at, organizer
    run = make_run(per_day=True)
    at(clock, "2026-11-01T04:30")
    before = ctx.db.run_day(run["id"], "2026-11-01")["cutoff_utc"]
    it = organizer()
    run_async(handlers.run_extend(ctx, it, "2026-11-01", "2026-11-01 07:00", timezone="Eastern"))
    assert "not a timezone" in it.text and ctx.db.run_day(run["id"], "2026-11-01")["cutoff_utc"] == before


def test_the_cutoff_form_shows_and_reads_the_organizers_timezone(ctx, make_run):
    from bot import run_edit
    from test_run_edit import panel
    make_run("Event A")
    ctx.db.upsert_player(500, "Org", tz="Asia/Tokyo")
    _, view, _ = panel(ctx)
    view.user_id = 500
    modal = run_edit.CutoffModal(view)
    current = run_edit.cutoff_of(view.row()).astimezone(__import__("zoneinfo").ZoneInfo("Asia/Tokyo"))
    assert modal.cutoff.default == current.strftime("%Y-%m-%d %H:%M")
    assert modal.tz.placeholder == "Asia/Tokyo"


# ---------------------------------------------------------------- the event form

def test_the_event_form_reads_times_in_the_organizers_timezone(ctx):
    from bot import event_form
    from conftest import organizer
    ctx.db.upsert_player(500, "Org", tz="Europe/Berlin")
    it = organizer(user_id=500)
    run_async(event_form.start(ctx, it))
    view = it.response.sent[0]["view"]
    assert view.draft.cutoff_timezone == "Europe/Berlin"                # saved in the spec as cutoff_timezone
    assert event_form.CutoffModal(view).tz.default == "Europe/Berlin"
    it = organizer()                                                     # a New York organizer: nothing to add
    run_async(event_form.start(ctx, it))
    assert it.response.sent[0]["view"].draft.cutoff_timezone == ""


def test_an_event_spec_with_a_legacy_timezone_name_is_refused(ctx):
    from bot import events
    from test_events import spec
    _, errors = events.resolve(spec(cutoff_timezone="EST"), ctx.cfg, ctx.grid, ctx.db, NOW_FIXED)
    assert any("not a timezone" in e for e in errors)


NOW_FIXED = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------- organizer panels

def slot_row(start="2026-11-02T22:00:00+00:00", key="2026-11-02T17:00"):
    return {"slot": {"slot_key": key, "start_utc": start, "id": 1}, "ticks": [1, 2], "approved": 0, "draft": 0}


def test_hub_slot_labels_read_et_then_the_organizers_clock():
    from bot import hub
    row = slot_row()
    assert hub.row_label(row, "Europe/London").startswith("5:00 PM ET · yours 10:00 PM · 2 ticked")
    assert hub.row_label(row, "America/New_York").startswith("5:00 PM ET · 2 ticked")
    assert hub.row_label(row).startswith("5:00 PM ET · 2 ticked")             # in message text: the header gives the offset


def test_dashboard_party_labels_use_the_organizers_clock():
    from bot import dashboard
    row = {"party": {"party_index": 0}, "slot": slot_row()["slot"]}
    assert dashboard.row_label(row, "Australia/Sydney") == "5:00 PM ET · yours Tue 9:00 AM · Party 1"
    assert dashboard.row_label(row) == "5:00 PM ET · Party 1"


def test_holdback_reports_show_the_slot_in_et_and_each_readers_time(ctx):
    from bot import holdbacks
    r = {"reporter_id": "1", "target_id": "2", "slot_key": "2026-11-02T17:00", "start_utc": "2026-11-02T22:00:00+00:00",
         "party_index": 0, "reason": next(iter(holdbacks.HOLDBACK_REASONS)), "note": None, "dismissed_utc": None}
    assert "Mon 02 Nov 5:00 PM ET (your time: <t:1793656800:t>) party 1" in holdbacks.report_line(ctx, r)


# ---------------------------------------------------------------- review fixes: skipped hours and old specs

@pytest.mark.parametrize("field", ["cutoff_at", "open_at"])
def test_an_event_spec_refuses_a_time_the_clocks_skip(ctx, field):
    from bot import events
    from test_events import spec
    later = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)
    if field == "cutoff_at":
        s = spec(cutoff_timezone="Europe/London", days=[{"date": "2027-03-29", "cutoff_at": "2027-03-28 01:30"}])
    else:
        s = spec(cutoff_timezone="Europe/London", days=["2027-03-30"], announce={"open_at": "2027-03-28 01:30"})
    _, errors = events.resolve(s, ctx.cfg, ctx.grid, ctx.db, later)
    assert any("doesn't exist in Europe/London" in e for e in errors), errors


def test_a_cutoff_time_the_clocks_skip_is_refused(ctx):
    from bot import events
    from test_events import spec
    later = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)
    s = spec(days=["2027-03-15"], cutoff={"time": "02:30", "days_before": 1})      # NY skips 02:00-03:00 on 14 Mar
    _, errors = events.resolve(s, ctx.cfg, ctx.grid, ctx.db, later)
    assert any("doesn't exist in America/New_York" in e for e in errors), errors


def test_an_event_saved_with_an_old_timezone_name_can_still_get_days(ctx):
    from bot import run_edit
    from test_availability_events import make
    from test_run_edit import panel, submit_days
    run = make(ctx)
    ctx.db.set_spec(run["id"], {**ctx.db.run(run["id"])["spec"], "cutoff_timezone": "EST"})
    _, view, _ = panel(ctx)
    assert "added 1 day(s)" in submit_days(view, "2026-11-20")


def test_notice_above_keeps_the_body_whole():
    from bot.services import notice_above
    body = "B" * 1900
    out = notice_above("N" * 500, body)
    assert len(out) <= 2000 and out.endswith(body) and out.startswith("N")


# ---------------------------------------------------------------- ET first, then the reader's own time

from bot.services import et_clock, et_dated, et_msg, et_offset, et_plain, key_clock    # noqa: E402

EVENING = datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc)          # Mon 28 Dec 8:00 PM in New York


def test_et_clock_is_new_york_twelve_hour():
    assert et_clock(EVENING) == "8:00 PM ET"
    assert et_dated(EVENING) == "Mon 28 Dec, 8:00 PM ET"


def test_message_text_adds_a_discord_tag_for_each_readers_clock():
    ts = int(EVENING.timestamp())
    assert et_msg(EVENING) == f"Mon 28 Dec, 8:00 PM ET (your time: <t:{ts}:f>)"
    assert et_msg(EVENING, dated=False) == f"8:00 PM ET (your time: <t:{ts}:t>)"


def test_plain_text_names_the_readers_weekday_when_it_differs():
    assert et_plain(EVENING, "Asia/Tokyo") == "8:00 PM ET · yours Tue 10:00 AM"
    assert et_plain(EVENING, "America/Los_Angeles") == "8:00 PM ET · yours 5:00 PM"
    assert et_plain(EVENING, "America/Los_Angeles", dated=True) == "Mon 28 Dec, 8:00 PM ET · yours 5:00 PM"


def test_a_new_york_reader_gets_et_only():
    assert et_plain(EVENING, "America/New_York") == "8:00 PM ET"
    assert et_offset(EVENING, "America/New_York") is None


def test_offsets_read_in_hours_and_half_hours():
    assert et_offset(EVENING, "Asia/Tokyo") == "your time is ET +14h"
    assert et_offset(EVENING, "America/Los_Angeles") == "your time is ET −3h"
    assert et_offset(EVENING, "Asia/Kolkata") == "your time is ET +10h30"
    assert et_offset(EVENING, "America/Toronto") is None                 # Eastern under another name


def test_a_reader_on_eastern_time_by_another_name_gets_et_only():
    assert et_plain(EVENING, "America/Toronto") == "8:00 PM ET"


def test_an_offset_that_changes_during_the_event_says_from_when():
    from bot.services import offset_summary
    oct26 = datetime(2026, 10, 26, 21, 0, tzinfo=timezone.utc)            # 5 PM EDT; London is already on GMT
    nov02 = datetime(2026, 11, 2, 22, 0, tzinfo=timezone.utc)             # 5 PM EST
    points = [("Mon 26 Oct", oct26), ("Mon 02 Nov", nov02)]
    assert offset_summary(points, "Europe/London") == "your time is ET +4h, and ET +5h from Mon 02 Nov"
    assert offset_summary(points[1:], "Europe/London") == "your time is ET +5h"
    assert offset_summary(points, "America/New_York") is None


def test_slot_keys_read_twelve_hour_et():
    assert key_clock("2026-12-28T20:00") == "8:00 PM ET"
    assert key_clock("2026-12-28T00:30") == "12:30 AM ET"

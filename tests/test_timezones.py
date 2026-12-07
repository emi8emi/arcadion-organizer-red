"""Per-user timezones: the player's own → the server's /settings timezone → New York (migration 0025)."""
from datetime import datetime, timezone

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
from bot.views import AvailabilityView, slot_option_label                 # noqa: E402
from conftest import player, run_async                                    # noqa: E402


def test_slot_labels_follow_the_players_clock_and_say_the_day_when_it_differs():
    late = datetime(2026, 3, 17, 0, 0, tzinfo=UTC)                        # Mon 16 Mar 20:00 EDT; London still on GMT
    assert slot_option_label(late, "2026-03-16", "Europe/London") == "Tue 00:00 GMT"
    early = datetime(2026, 11, 2, 22, 0, tzinfo=UTC)                      # Mon 2 Nov 17:00 EST
    assert slot_option_label(early, "2026-11-02", "Europe/London") == "22:00 GMT"
    assert slot_option_label(early, "2026-11-02", "America/New_York") == "17:00 ET"
    assert slot_option_label(early, "2026-11-02", "Australia/Sydney") == "Tue 09:00 AEDT"
    july = datetime(2026, 7, 6, 21, 0, tzinfo=UTC)                        # Mon 6 Jul 17:00 EDT
    assert slot_option_label(july, "2026-07-06", "Australia/Sydney") == "Tue 07:00 AEST"


def test_the_picker_shows_a_sydney_player_their_own_times_under_new_york_days(ctx, make_run):
    run = make_run()
    ctx.db.upsert_player(1, "P1", tz="Australia/Sydney")
    view = AvailabilityView(ctx, run, 1, "P1")
    labels = [o.label for o in view.slot_select.options]
    ny_weekday = datetime.fromisoformat(view.day).strftime("%a")
    assert labels and all(lbl.endswith("AEDT") and lbl[:3] not in (ny_weekday, "") for lbl in labels)  # next day there
    assert "New York day" in view.slot_select.placeholder and "Australia/Sydney" in view.slot_select.placeholder
    assert any("AEDT" in (o.description or "") for o in view.day_select.options)


def test_availability_saves_a_real_timezone_and_refuses_a_fake_one(ctx, make_run):
    make_run()
    it = player(1)
    run_async(handlers.availability(ctx, it, "EST"))
    assert "not a timezone" in it.text and ctx.db.get_player("1") is None
    it = player(1)
    run_async(handlers.availability(ctx, it, "Europe/London"))
    assert ctx.db.get_player("1")["tz"] == "Europe/London" and "Europe/London" in it.text


def test_availability_tells_a_player_without_a_timezone_how_to_set_one(ctx, make_run):
    make_run()
    it = player(1)
    run_async(handlers.availability(ctx, it))
    assert "timezone:" in it.text and "America/New_York" in it.text

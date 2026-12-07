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

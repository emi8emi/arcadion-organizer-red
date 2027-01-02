"""Some hours before a day closes the organizers hear who is missing for one more party."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bot import shortage
from bot.db import parse_iso
from conftest import S2, add_party_players, add_player, run_async

D2 = "2026-11-02"
CUTOFF = datetime(2026, 11, 2, 4, 59, tzinfo=timezone.utc)
SOLVER_DIR = Path(__file__).resolve().parent.parent.parent / "raid-solver"
TANK, CASTER = ({"role": r, "index": 0, "name": "P1 Fresh"} for r in ("main_tank", "caster"))


class Chan:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kw):
        self.sent.append(content)


@pytest.fixture
def world(ctx, make_run, clock, tmp_path):
    """Monday closes in five hours; seven of the eight seats are taken (no caster)."""
    run = make_run(per_day=True)
    add_party_players(ctx, run, [S2])
    ctx.db.conn.execute("DELETE FROM availability WHERE discord_id = '8'")
    (tmp_path / "solver").mkdir()
    ctx.cfg["solver_dir"], ctx.chan = str(tmp_path / "solver"), Chan()
    answer(ctx, {"parties": 0, "options": [{"slot": S2, "needs": [[CASTER]]}]})

    async def channel(_):
        return ctx.chan
    ctx.get_channel = channel
    ctx.db.set_guild_setting(100, "reminder_channel_id", 9)
    clock["now"] = CUTOFF - timedelta(hours=5)
    return run


def answer(ctx, found):
    """A stand-in for missing.py that always finds this."""
    (Path(ctx.cfg["solver_dir"]) / "missing.py").write_text(
        f"import sys\nopen(sys.argv[3], 'w').write({json.dumps(found)!r})")


def check(ctx):
    return run_async(shortage.check_due(ctx))


def test_says_who_is_missing_once(ctx, world):
    assert check(ctx) == 1 and check(ctx) == 0
    (text,) = ctx.chan.sent
    start = next(int(parse_iso(s["start_utc"]).timestamp()) for s in ctx.db.run_slots(world["id"]) if s["slot_key"] == S2)
    assert text == (f"**UWU week 1**, Mon 02 Nov: signups close <t:{int(CUTOFF.timestamp())}:R>. 0 parties can fill so far. "
                    f"One more could run with:\n• <t:{start}:t>: a caster (P1 Fresh)")


def test_only_in_the_last_hours(ctx, world, clock):
    clock["now"] = CUTOFF - timedelta(hours=7)
    assert check(ctx) == 0
    clock["now"] = CUTOFF + timedelta(minutes=1)
    assert check(ctx) == 0
    clock["now"] = CUTOFF - timedelta(hours=6)
    assert check(ctx) == 1


@pytest.mark.parametrize("off", ["manual", "zero", "no script"])
def test_off(ctx, world, off):
    if off == "manual":
        ctx.db.set_solver_settings("manual", 60)
    elif off == "zero":
        ctx.cfg["shortage_hours"] = 0
    else:
        (Path(ctx.cfg["solver_dir"]) / "missing.py").unlink()
    assert check(ctx) == 0 and not ctx.chan.sent


def test_nothing_to_say_says_nothing(ctx, world):
    answer(ctx, {"parties": 1, "options": []})
    assert check(ctx) == 0 and not ctx.chan.sent and ctx.db.run_day(world["id"], D2)["shortage_utc"]


def test_an_error_is_tried_once(ctx, world):
    (Path(ctx.cfg["solver_dir"]) / "missing.py").write_text("raise SystemExit(3)")
    assert check(ctx) == 0 and ctx.db.run_day(world["id"], D2)["shortage_utc"]


def test_waits_for_a_channel(ctx, world):
    ctx.db.set_guild_setting(100, "reminder_channel_id", None)
    assert check(ctx) == 0
    ctx.db.set_guild_setting(100, "reminder_channel_id", 9)
    assert check(ctx) == 1


def test_wording():
    d = {"run_name": "UWU", "day": D2, "cutoff_utc": "2026-11-02T04:59:00+00:00"}
    slots = [{"id": S2, "start": "2026-11-02T20:00:00-05:00"}]
    later = {"role": "regen", "index": 5, "name": "P2 Fresh"}

    def line(*needs):
        return shortage.message(d, {"parties": 1, "options": [{"slot": S2, "needs": needs}]}, slots).split(">: ")[1]
    assert line([TANK], [later]) == "a main tank (P1 Fresh) or a regen healer (P2 Fresh)"
    assert line([TANK, CASTER]) == "a main tank and a caster (P1 Fresh)"
    assert line([TANK, later]) == "a main tank (P1 Fresh) and a regen healer (P2 Fresh)"
    text = shortage.message(d, {"parties": 1, "options": [{"slot": S2, "needs": [[TANK]]}] * 60}, slots, 1)
    assert len(text) <= 1900 and text.endswith("1 player picked times but still needs to set roles or prog.")


@pytest.mark.skipif(not (SOLVER_DIR / "missing.py").exists(), reason="raid-solver (with missing.py) not next to raid-bot")
def test_with_the_real_solver(ctx, world):
    ctx.cfg["solver_dir"] = str(SOLVER_DIR)
    add_player(ctx, world, 20, ["melee"], 0, [S2], name="Iris")
    assert check(ctx) == 1
    assert "0 parties can fill so far" in ctx.chan.sent[0] and ": a caster (P1 Fresh)" in ctx.chan.sent[0]

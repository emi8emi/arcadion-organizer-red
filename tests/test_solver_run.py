"""The bot runs the solver: asking the host, the waiting time, running it, and what goes wrong."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bot import solver_run as sr
from bot.db import parse_iso
from bot.handlers import draft_approve, myschedule
from bot.reminders import due_reminders
from bot.snapshots import take_due_snapshots
from bot.solver_io import fingerprint
from conftest import ROLES_8, S2, add_party_players, add_player, draft_for_day, organizer, player, run_async

D2, HOST = "2026-11-02", 555
CUTOFF = datetime(2026, 11, 2, 4, 59, tzinfo=timezone.utc)
SOLVER_DIR = Path(__file__).resolve().parent.parent.parent / "raid-solver"

# stands in for solve.py: seats the first player per seat in the first slot, everyone else has no party
FAKE = '''
import hashlib, json, sys
d = json.load(open(sys.argv[1]))
e = {**d, "players": [{k: v for k, v in p.items() if k != "scores"} for p in d["players"]]}
fp = hashlib.sha256(json.dumps(e, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
left, members = list(d["players"]), []
for r in %r:
    p = next(p for p in left if r in p["roles"])
    left.remove(p)
    members.append({"player": p["id"], "role": r, "helper": False, "placed_down": False, "distance": 0})
slot = members and next(p for p in d["players"])["available"][0]
json.dump({"version": 1, "input_fingerprint": fp, "unfilled_slots": [],
           "parties": [{"slot": slot, "party": 0, "target": {"index": 0}, "members": members}],
           "unmatched_players": [{"player": p["id"], "reason": "8 of the 9 players said they don't like playing with them",
                                  "why": {"code": "seats", "roles": p["roles"]}} for p in left]}, open(sys.argv[3], "w"))
''' % (ROLES_8,)


class Chan:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kw):
        self.sent.append(content)


@pytest.fixture
def world(ctx, make_run, clock, tmp_path):
    """Monday closed a minute ago with a full party and one melee too many; the host's DMs are in ctx.dms."""
    run = make_run(per_day=True)
    add_party_players(ctx, run, [S2])
    add_player(ctx, run, 20, ["melee"], 0, [S2], name="Iris")
    (tmp_path / "solver").mkdir()
    (tmp_path / "solver" / "solve.py").write_text(FAKE)
    ctx.cfg.update(solver_dir=str(tmp_path / "solver"), export_dir=str(tmp_path / "exports"))
    ctx.owner_id, ctx.dms, ctx.chan = HOST, [], Chan()

    async def dm(user_id, text, view=None):
        ctx.dms.append((user_id, text, view))

    async def channel(_):
        return ctx.chan
    ctx.send_dm, ctx.get_channel = dm, channel
    ctx.db.set_guild_setting(100, "reminder_channel_id", 9)
    clock["now"] = CUTOFF + timedelta(minutes=1)
    take_due_snapshots(ctx.db, ctx.now(), ctx.cfg)                      # the minute loop does this first
    return run


def tick(ctx, clock, minutes=0):
    clock["now"] += timedelta(minutes=minutes)
    ctx.solver_seen = ctx.solver_seen and clock["now"] - timedelta(minutes=1)      # the loop kept running
    run_async(sr.ask(ctx))
    return run_async(sr.run_due(ctx))


def press(ctx, run, action, who=HOST):
    it = player(who)
    run_async(sr.press(ctx, it, action, run["id"], D2))
    return it


def state(ctx, run):
    q = ctx.db.solver_request(run["id"], D2)
    return q and (q["state"], q["due_utc"] and parse_iso(q["due_utc"]))


def test_by_default_the_host_is_asked_once_and_silence_means_yes(ctx, world, clock):
    asked_at = clock["now"]
    assert tick(ctx, clock) == 0
    (who, text, view), = ctx.dms
    due = asked_at + timedelta(minutes=60)
    assert who == str(HOST) and text == ("**UWU week 1**, Mon 02 Nov: signups closed, 9 players.\n"
                                         f"Running the solver at <t:{int(due.timestamp())}:t>.")
    assert [b.item.label for b in view.children] == ["Run now", "Later", "Don't run"]
    assert due_reminders(ctx.db, ctx.now(), ctx.cfg) == []              # the export reminder keeps quiet meanwhile
    assert tick(ctx, clock, 59) == 0 and len(ctx.dms) == 1
    assert tick(ctx, clock, 1) == 1
    assert ctx.db.day_party_counts(world["id"], D2) == (1, 0)           # a draft: organizers still approve it
    assert ctx.dms[-1][1] == ("**UWU week 1**, Mon 02 Nov: 1 party, 1 player without one.\n• Iris: melee seats taken")
    assert [b.item.label for b in ctx.dms[-1][2].children] == ["See the draft", "Approve", "Files"]
    assert ctx.chan.sent == ["Draft ready for **UWU week 1**, Mon 02 Nov: 1 party, 1 player without one."]
    assert tick(ctx, clock, 5) == 0 and len(ctx.dms) == 2


def test_run_now_later_hold_and_no(ctx, world, clock):
    tick(ctx, clock)
    later = press(ctx, world, "later").response.edits[-1]["view"]
    assert [b.item.label for b in later.children] == ["Run now", "In 1 hour", "In 3 hours", "In 6 hours",
                                                      "Only when I press Run", "Don't run"]
    press(ctx, world, "h3")
    assert state(ctx, world) == ("waiting", clock["now"] + timedelta(hours=3))
    press(ctx, world, "hold")
    assert state(ctx, world) == ("waiting", None) and tick(ctx, clock, 120) == 0
    assert len(due_reminders(ctx.db, ctx.now(), ctx.cfg)) == 1          # nobody set a time: organizers still hear of it
    press(ctx, world, "no")
    assert state(ctx, world)[0] == "manual" and tick(ctx, clock, 120) == 0 and len(ctx.dms) == 1
    press(ctx, world, "run")
    assert tick(ctx, clock, 1) == 1


def test_later_never_goes_past_the_first_slot(ctx, world, clock):
    tick(ctx, clock)
    clock["now"] = datetime(2026, 11, 2, 11, 30, tzinfo=timezone.utc)   # the first slot is at 13:00
    assert [b.item.label for b in press(ctx, world, "later").response.edits[-1]["view"].children][1:3] == [
        "In 1 hour", "Only when I press Run"]
    assert "after the first slot" in press(ctx, world, "h3").text


def test_only_the_host_decides(ctx, world, clock):
    tick(ctx, clock)
    before = state(ctx, world)
    assert "Only the bot's host" in press(ctx, world, "run", who=1).text and state(ctx, world) == before
    it = organizer()
    run_async(sr.command(ctx, it, "auto"))
    assert "Only the bot's host" in it.text and ctx.db.solver_settings().mode == "request"
    ctx.cfg["solver_user_id"] = 1                                       # someone else named in .env
    it = player(1)
    run_async(sr.command(ctx, it, None, 30))
    assert "No answer in 30 minutes" in it.text and ctx.db.solver_settings() == ("request", 30)


def test_auto_runs_without_asking_and_manual_never_does(ctx, world, clock):
    ctx.db.set_solver_settings("manual", 60)
    assert tick(ctx, clock) == 0 and ctx.dms == [] and len(due_reminders(ctx.db, ctx.now(), ctx.cfg)) == 1
    ctx.db.set_solver_settings("auto", 60)
    assert tick(ctx, clock, 1) == 1 and len(ctx.dms) == 1               # only the result


def test_switching_to_manual_stops_a_day_that_was_waiting(ctx, world, clock):
    tick(ctx, clock)
    ctx.db.set_solver_settings("manual", 60)
    assert tick(ctx, clock, 90) == 0 and state(ctx, world) is None


def test_no_dm_means_no_run(ctx, world, clock):
    async def closed(*_a, **_k):
        raise RuntimeError("Cannot send messages to this user")
    ctx.send_dm = closed
    assert tick(ctx, clock) == 0 and tick(ctx, clock, 120) == 0
    assert len(due_reminders(ctx.db, ctx.now(), ctx.cfg)) == 1


def test_a_time_that_passed_while_the_computer_was_off_is_asked_again(ctx, world, clock):
    tick(ctx, clock)
    clock["now"] += timedelta(hours=3)                                  # asleep: the loop did not run
    run_async(sr.ask(ctx))
    assert run_async(sr.run_due(ctx)) == 0 and state(ctx, world) is None
    assert tick(ctx, clock, 1) == 0 and len(ctx.dms) == 2
    assert state(ctx, world) == ("waiting", clock["now"] + timedelta(minutes=60))


def test_a_solve_cut_short_by_a_restart_is_asked_again(ctx, world, clock):
    ctx.db.set_solver_request(world["id"], D2, "running", ctx.now())
    assert tick(ctx, clock, 1) == 0 and ctx.dms == []
    sr.recover(ctx)
    tick(ctx, clock, 1)
    assert len(ctx.dms) == 1


def test_it_leaves_a_day_with_a_draft_or_an_export_alone(ctx, world, clock):
    tick(ctx, clock)
    from bot.solver_io import import_draft
    import_draft(ctx.db, world, draft_for_day(ctx, world, D2, S2, [str(i) for i in range(1, 9)]), ctx.cfg, D2)
    assert tick(ctx, clock, 90) == 0 and state(ctx, world) is None
    assert "nothing to run any more" in press(ctx, world, "run").text


@pytest.mark.parametrize("code, says", [("import sys; sys.exit(1)", "stopped with an error"),
                                        ("import time; time.sleep(30)", "took too long")])
def test_a_failed_solve_goes_back_to_the_organizers(ctx, world, clock, code, says):
    (sr.solver_dir(ctx) / "solve.py").write_text(code)
    ctx.cfg["solver_timeout_seconds"] = 1
    ctx.db.set_solver_settings("auto", 60)
    assert tick(ctx, clock) == 0
    assert says in ctx.dms[-1][1] and state(ctx, world)[0] == "manual"
    assert ctx.db.run_day(world["id"], D2)["exported_utc"] is None
    assert len(due_reminders(ctx.db, ctx.now(), ctx.cfg)) == 1
    assert tick(ctx, clock, 5) == 0 and len(ctx.dms) == 1               # not tried over and over


def test_signups_that_change_while_it_runs_are_refused(ctx, world, clock, monkeypatch):
    async def slow(_ctx, data):
        ctx.db.set_export_role_helpers(world["id"], D2, [])
        return {"version": 1, "input_fingerprint": fingerprint({**data, "slots": []}), "parties": []}
    monkeypatch.setattr(sr, "solve", slow)
    ctx.db.set_solver_settings("auto", 60)
    assert tick(ctx, clock) == 0 and "different signups" in ctx.dms[-1][1]


def test_without_the_solver_everything_stays_manual(ctx, world, clock):
    ctx.cfg["solver_dir"] = "/nowhere"
    assert tick(ctx, clock) == 0 and ctx.dms == [] and len(due_reminders(ctx.db, ctx.now(), ctx.cfg)) == 1
    it = player(HOST)
    run_async(sr.command(ctx, it))
    assert "can't find the solver" in it.text


def test_a_draft_nobody_approves_is_reminded_about(ctx, world, clock):
    ctx.db.set_solver_settings("auto", 60)
    tick(ctx, clock)
    assert run_async(sr.remind_drafts(ctx)) == 0
    clock["now"] += timedelta(minutes=30)
    assert run_async(sr.remind_drafts(ctx)) == 1 and ctx.chan.sent[-1] == ctx.chan.sent[0]
    ctx.db.confirm_day(world["id"], D2)
    clock["now"] += timedelta(minutes=30)
    assert run_async(sr.remind_drafts(ctx)) == 0


def test_the_player_reads_why_once_the_day_is_approved(ctx, world, clock):
    def schedule(uid):
        it = player(uid)
        run_async(myschedule(ctx, it))
        return "\n".join(f.value for m in it.response.sent for e in m["embeds"] for f in e.fields)
    ctx.db.set_solver_settings("auto", 60)
    tick(ctx, clock)
    assert "No party" not in schedule(20)
    run_async(draft_approve(ctx, organizer()))
    text = schedule(20)
    assert "No party this time: all the melee seats were taken. You'll get priority next time." in text
    assert "like" not in text and "No party" not in schedule(1)


@pytest.mark.skipif(not (SOLVER_DIR / "solve.py").exists(), reason="raid-solver not next to raid-bot")
def test_with_the_real_solver(ctx, world, clock):
    ctx.cfg["solver_dir"] = str(SOLVER_DIR)
    ctx.db.set_solver_settings("auto", 60)
    assert tick(ctx, clock) == 1
    assert ctx.db.day_party_counts(world["id"], D2) == (1, 0) and len(ctx.db.no_party_rows(world["id"], D2)) == 1


@pytest.mark.skipif(not (SOLVER_DIR / "solve.py").exists() or "almost_full" not in (SOLVER_DIR / "solve.py").read_text(),
                    reason="raid-solver (with almost-full parties) not next to raid-bot")
def test_the_real_solver_suggests_an_almost_full_party(ctx, world, clock):
    from bot import draft_view
    ctx.db.conn.execute("DELETE FROM availability WHERE discord_id = '8'")          # the only caster
    ctx.db.conn.execute("DELETE FROM day_snapshots WHERE discord_id = '8'")
    ctx.cfg["solver_dir"] = str(SOLVER_DIR)
    ctx.db.set_solver_settings("auto", 60)
    assert tick(ctx, clock) == 1, ctx.dms
    assert ctx.chan.sent == ["Draft ready for **UWU week 1**, Mon 02 Nov: 0 parties, 1 almost full, 8 players without one."]
    (text,) = draft_view.pages(ctx, world, D2)
    assert "7 of 8, needs a caster" in text
    (a,) = ctx.db.almost_full(world["id"], D2)
    assert ctx.db.add_almost_full(world["id"], D2, [a["id"]]) == 1
    assert ctx.db.day_party_counts(world["id"], D2) == (1, 0) and len(ctx.db.no_party_rows(world["id"], D2)) == 1

"""/fflogs test: a player's own party checked like a real one, in a hidden test event."""
from datetime import timedelta

from bot import services
from bot.db import iso
from conftest import NOW


def ended_test_party(ctx, uid=1, fight_id=1):
    rid = ctx.db.create_test_run(100, fight_id, NOW)
    slot = ctx.db.add_test_slot(rid, NOW, 240)
    pid = ctx.db.create_manual_party(slot, uid, NOW, None)
    ctx.db.add_party_members(pid, [(uid, "melee")])
    ctx.db.conn.execute("UPDATE parties SET status = 'done', ended_utc = ?, ended_by = ? WHERE id = ?",
                        (iso(NOW + timedelta(hours=1)), str(uid), pid))
    ctx.db.conn.commit()
    ctx.db.set_party_fflogs(pid, "checked", 3, 1, 1, NOW + timedelta(hours=2))
    return rid, pid


def test_a_test_run_is_invisible(ctx, make_run):
    real = make_run()
    rid, pid = ended_test_party(ctx)
    later = iso(NOW + timedelta(days=1))
    assert [r["id"] for r in ctx.db.guild_runs(100)] == [real["id"]]
    assert ctx.db.get_run(100)["id"] == real["id"]                         # the newest event is the real one
    assert ctx.db.get_run(100, ctx.db.run(rid)["name"]) is None
    assert [r["id"] for r in services.organizer_runs(ctx, 100)] == [real["id"]]
    assert ctx.db.member_parties(1) == []                                  # /myschedule
    assert pid not in [r["id"] for r in ctx.db.parties_to_auto_end()]
    assert pid not in [r["id"] for r in ctx.db.parties_awaiting_rating()]
    assert ctx.db.parties_ended_after(1, 1, "", later) == []
    assert ctx.db.last_party_end([1], 1, later) == {}
    assert ctx.db.grace_inputs([1], 1, later, ["not_ready"], 1) == {}
    assert ctx.db.previous_unmatched(real) == set()


# ---------------------------------------------------------------- the command

import pytest                                                               # noqa: E402

from bot import fflogs_test, prog_map                                       # noqa: E402
from conftest import player, run_async                                      # noqa: E402
from test_progscore import add_char, synced                                 # noqa: E402


class Channel:
    def __init__(self):
        self.sent, self.ids = [], []

    async def send(self, content=None, **kw):
        self.sent.append(content)


@pytest.fixture
def ready(ctx):
    synced(ctx)
    ctx.fflogs = object()
    add_char(ctx, uid=1, name="Me Main", fflogs_id=11)
    add_char(ctx, uid=1, name="Me Alt", fflogs_id=12)
    for uid in (2, 3, 4):
        add_char(ctx, uid=uid, name=f"Pal {uid}", fflogs_id=20 + uid)
    ctx.db.upsert_player(5, "No Char", now=NOW)
    ctx.cfg["home_guild_id"], ctx.cfg["parties_channel_id"] = 100, 600
    chan = Channel()

    async def get_channel(cid):
        chan.ids.append(int(cid))
        return chan
    ctx.get_channel = get_channel
    return chan


def open_setup(ctx, uid=1):
    it = player(uid, channel_id=900)
    run_async(fflogs_test.start(ctx, it))
    return it, it.response.sent[0].get("view")


def test_nothing_without_fflogs(ctx):
    it = player(1)
    run_async(fflogs_test.start(ctx, it))
    assert it.response.sent[0]["content"] == "FFLogs checks are off right now."


def test_nothing_without_a_fight_with_fflogs_data(ctx, monkeypatch):
    ctx.fflogs = object()
    ctx.cfg["home_guild_id"], ctx.cfg["parties_channel_id"] = 100, 600
    monkeypatch.setattr(prog_map, "load_targets", lambda ctx: [])
    it = player(1)
    run_async(fflogs_test.start(ctx, it))
    assert it.response.sent[0]["content"] == "No fight has FFLogs data yet."


def test_the_setup_starts_with_you_on_your_main(ctx, ready):
    it, view = open_setup(ctx)
    text = it.response.sent[0]["content"]
    assert text.startswith("🧪 **FFLogs test**: set up who's playing, press **▶ Starting now** when you pull, "
                           "and **🏁 We're done** when you stop. I'll look for the log once, about 15 minutes after, so upload it right away.")
    me_main = ctx.db.conn.execute("SELECT id FROM characters WHERE name = 'Me Main'").fetchone()["id"]
    assert view.members == {"1": me_main} and view.fight_id is not None
    assert "Me Main @ Exodus" in text


def test_the_command_brings_back_a_running_test(ctx, ready):
    """Private messages get dismissed or lost; typing the command again shows the running test and its buttons."""
    _, view = open_setup(ctx)
    pid = fflogs_test.begin(ctx, view, NOW)
    it = player(1)
    run_async(fflogs_test.start(ctx, it))
    sent = it.response.sent[0]
    assert sent["content"] == fflogs_test.running_text(ctx, pid) and sent["ephemeral"] is True
    assert [c.item.custom_id for c in sent["view"].children] == [f"fftdone:{pid}", f"fftcancel:{pid}"]
    run_async(fflogs_test.press_done(ctx, player(1), pid))
    _, again = open_setup(ctx)
    assert isinstance(again, fflogs_test.TestSetupView)                     # ended: a new setup


def test_a_leftover_setup_cannot_start_a_second_test(ctx, ready):
    _, view = open_setup(ctx)
    _, leftover = open_setup(ctx)
    fflogs_test.begin(ctx, view, NOW)
    with pytest.raises(ValueError, match="You already have a test running. Type /fflogs test to get its buttons back."):
        fflogs_test.begin(ctx, leftover, NOW)


def test_starting_makes_a_hidden_test_party(ctx, ready):
    _, view = open_setup(ctx)
    me_alt = ctx.db.conn.execute("SELECT id FROM characters WHERE name = 'Me Alt'").fetchone()["id"]
    view.set_members({"2": "Pal 2", "3": "Pal 3", "5": "No Char"})
    view.members["1"] = me_alt                                              # playing an alt this time
    view.pf.append(("Pf Pal", "Exodus", "4242"))
    view.scenario = "alt"
    pid = fflogs_test.begin(ctx, view, NOW)
    party = ctx.db.party(pid)
    run = ctx.db.run(party["run_id"])
    assert run["is_test"] == 1 and run["fight_id"] == view.fight_id
    assert party["status"] == "confirmed" and party["started_utc"] is not None
    assert sorted(m["discord_id"] for m in ctx.db.party_members(pid)) == ["1", "2", "3", "5"]
    chars = ctx.db.party_member_characters(pid)
    assert chars["1"]["id"] == me_alt and chars["2"]["name"] == "Pal 2" and chars["5"] is None
    assert [(s["char_name"], s["lodestone_id"]) for s in ctx.db.party_pf(pid)] == [("Pf Pal", "4242")]
    test = ctx.db.fflogs_test(pid)
    assert (test["tester_id"], test["channel_id"], test["scenario"]) == ("1", "900", "alt")
    assert ctx.db.guild_runs(100) == []


def test_a_party_nobody_can_be_looked_up_for_is_refused(ctx, ready):
    _, view = open_setup(ctx, uid=5)
    with pytest.raises(ValueError, match="Nobody in this party has a linked character"):
        fflogs_test.begin(ctx, view, NOW)


def test_finishing_queues_the_search_without_play_time(ctx, ready):
    _, view = open_setup(ctx)
    view.set_members({"2": "Pal 2", "3": "Pal 3", "4": "Pal 4"})
    pid = fflogs_test.begin(ctx, view, NOW)
    fflogs_test.finish(ctx, pid, NOW + timedelta(hours=1))
    party = ctx.db.party(pid)
    assert party["status"] == "done" and party["ended_utc"] is not None
    assert ctx.db.conn.execute("SELECT COUNT(*) FROM play_log").fetchone()[0] == 0
    assert len(ctx.db.queued_prog_jobs_of_party(pid)) == 1
    assert ctx.db.open_fflogs_test(1) is None


def test_a_forgotten_test_ends_itself_after_four_hours(ctx, ready):
    _, view = open_setup(ctx)
    pid = fflogs_test.begin(ctx, view, NOW)
    ctx.now = lambda: NOW + timedelta(hours=3)
    assert run_async(fflogs_test.auto_end(ctx)) == []
    ctx.now = lambda: NOW + timedelta(hours=4, minutes=1)
    assert run_async(fflogs_test.auto_end(ctx)) == [pid]
    assert ready.ids == [600]                                               # the parties channel, not where it was typed
    assert ready.sent == ["<@1> ⏰ Your FFLogs test ran for 4 hours, so I ended it. I'll look for the log once, in about "
                          "15 minutes. Already uploaded? Press **🔎 Look now**."]


def test_members_picked_earlier_stay_ticked_in_the_member_select(ctx, ready):
    _, view = open_setup(ctx)
    view.set_members({"2": "Pal 2", "3": "Pal 3"})
    view.sync()
    assert sorted(o.id for o in view.people.default_values) == [2, 3]


from bot.lodestone import Profile                                           # noqa: E402
from test_characters import FakeLodestone                                   # noqa: E402


def test_a_pf_player_who_is_a_members_character_is_refused(ctx, ready):
    _, view = open_setup(ctx)
    view.set_members({"2": "Pal 2"})
    add_char(ctx, uid=2, name="Pal Second", fflogs_id=32)                  # their alt, not the one they bring
    ctx.lodestone = FakeLodestone(Profile("L2Pal Second", "Pal Second", "Exodus", ""))
    assert run_async(fflogs_test.add_pf_player(ctx, view, "Pal Second@Exodus")) == (
        "Pal Second@Exodus is <@2>'s character, and they're already in this party.")
    assert view.pf == []


def test_the_same_pf_player_twice_is_refused(ctx, ready):
    _, view = open_setup(ctx)
    ctx.lodestone = FakeLodestone(Profile("4242", "Pf Pal", "Exodus", ""))
    assert run_async(fflogs_test.add_pf_player(ctx, view, "Pf Pal@Exodus")) == "Added Pf Pal@Exodus."
    assert run_async(fflogs_test.add_pf_player(ctx, view, "Pf Pal@Exodus")) == (
        "Pf Pal@Exodus is already in this party.")
    assert view.pf == [("Pf Pal", "Exodus", "4242")]


def test_pf_players_can_be_removed(ctx, ready):
    _, view = open_setup(ctx)
    labels = lambda: [getattr(c, "label", None) for c in view.children]      # noqa: E731
    assert "➖ PF player" not in labels()
    view.pf += [("Pf Pal", "Exodus", "4242"), ("Pf Two", "Exodus", "4343")]
    view.sync()
    assert "➖ PF player" in labels()
    assert fflogs_test.remove_pf_players(view, ["0"]) == "Removed Pf Pal@Exodus."
    assert view.pf == [("Pf Two", "Exodus", "4343")]


def test_a_member_added_after_their_pf_entry_stops_the_start(ctx, ready):
    _, view = open_setup(ctx)
    view.pf.append(("Pal 2", "Exodus", "L2Pal 2"))
    view.set_members({"2": "Pal 2"})
    with pytest.raises(ValueError, match=r"Pal 2@Exodus is <@2>'s character, and they're already in this party\. "
                                         r"Remove the PF player \(➖ PF player\)\."):
        fflogs_test.begin(ctx, view, NOW)


def test_picking_someone_in_a_running_test_warns_but_still_starts(ctx, ready):
    _, first = open_setup(ctx, uid=2)
    first.set_members({"3": "Pal 3", "4": "Pal 4"})
    fflogs_test.begin(ctx, first, NOW)
    _, view = open_setup(ctx, uid=1)
    assert "already in" not in view.render()
    view.set_members({"3": "Pal 3", "4": "Pal 4"})
    assert ("⚠ <@3> and <@4> are already in <@2>'s running test. One test per group is enough: two post two "
            "results for the same log.") in view.render()
    assert fflogs_test.begin(ctx, view, NOW)                                # a warning, not a block
    fflogs_test.finish(ctx, ctx.db.open_fflogs_test(2)["party_id"], NOW)
    _, later = open_setup(ctx, uid=5)
    later.set_members({"3": "Pal 3"})
    assert "⚠ <@3> is already in <@1>'s running test." in later.render()   # ended tests don't count
    _, mine = open_setup(ctx, uid=4)
    assert "⚠ You're already in <@1>'s running test." in mine.render()
    mine.set_members({"3": "Pal 3"})
    assert "⚠ You and <@3> are already in <@1>'s running test." in mine.render()


def test_no_parties_channel_no_test(ctx, ready):
    ctx.cfg["parties_channel_id"] = None
    it = player(1, channel_id=900)
    run_async(fflogs_test.start(ctx, it))
    assert it.response.sent[0]["content"] == ("Test results go to the parties channel, and this server doesn't have "
                                              "one. Ask an organizer to set it with /settings.")


def test_a_cancelled_test_leaves_nothing_to_search(ctx, ready):
    _, view = open_setup(ctx)
    view.set_members({"2": "Pal 2", "3": "Pal 3", "4": "Pal 4"})
    pid = fflogs_test.begin(ctx, view, NOW)
    assert fflogs_test.cancel(ctx, pid) is True
    assert ctx.db.party(pid) is None and ctx.db.fflogs_test(pid) is None
    assert ctx.db.queued_prog_jobs_of_party(pid) == []
    assert ctx.db.open_fflogs_test(1) is None                               # free to start another
    assert ctx.db.running_tests_with(["2"]) == []
    assert fflogs_test.cancel(ctx, pid) is False


def test_a_finished_test_cannot_be_cancelled(ctx, ready):
    _, view = open_setup(ctx)
    view.set_members({"2": "Pal 2", "3": "Pal 3", "4": "Pal 4"})
    pid = fflogs_test.begin(ctx, view, NOW)
    fflogs_test.finish(ctx, pid, NOW + timedelta(hours=1))
    assert fflogs_test.cancel(ctx, pid) is False
    assert len(ctx.db.queued_prog_jobs_of_party(pid)) == 1


def test_the_running_message_has_done_and_cancel(ctx, ready):
    _, view = open_setup(ctx)
    pid = fflogs_test.begin(ctx, view, NOW)
    labels = [c.item.label for c in fflogs_test.RunningView(pid).children]
    assert labels == ["🏁 We're done", "✖ Cancel test"]


def test_cancelling_by_button(ctx, ready):
    _, view = open_setup(ctx)
    pid = fflogs_test.begin(ctx, view, NOW)
    stranger = player(9)
    run_async(fflogs_test.press_cancel(ctx, stranger, pid))
    assert stranger.response.sent[0]["content"] == "Only the player who started this test can cancel it."
    assert ctx.db.party(pid) is not None
    it = player(1)
    run_async(fflogs_test.press_cancel(ctx, it, pid))
    assert it.response.edits[0]["content"] == "✖ Test cancelled. Nothing will be looked up or posted."
    assert ctx.db.party(pid) is None


def test_done_says_the_result_goes_to_the_parties_channel(ctx, ready):
    _, view = open_setup(ctx)
    pid = fflogs_test.begin(ctx, view, NOW)
    it = player(1)
    run_async(fflogs_test.press_done(ctx, it, pid))
    assert it.response.edits[0]["content"] == ("🏁 Done. Upload your log now: I'll look for it once, in about 15 minutes, and post the "
                                                "result in <#600>. Already uploaded? Press **🔎 Look now**.")


def test_not_uploading_logs_is_a_test_option(ctx, ready):
    from bot import prog_queue
    assert prog_queue.SCENARIOS["no_upload"] == "Nobody uploads logs"
    _, view = open_setup(ctx)
    options = [o.label for c in view.children if getattr(c, "placeholder", "") == "What are you testing? (optional)"
               for o in c.options]
    assert "Nobody uploads logs" in options


def test_a_member_without_a_character_gets_their_own_warning(ctx, ready):
    _, view = open_setup(ctx)
    view.set_members({"2": "Pal 2", "5": "No Char"})
    assert "⚠ <@5> has no linked character, so I can't find them in the log." in view.render()
    _, mine = open_setup(ctx, uid=5)
    assert "⚠ You have no linked character, so I can't find you in the log." in mine.render()


def test_starting_with_too_few_known_players_asks_once(ctx, ready):
    _, view = open_setup(ctx)
    view.fight_id = view.fights[0][0]
    view.set_members({"2": "Pal 2", "5": "No Char"})
    labels = lambda: [getattr(c, "label", None) for c in view.children]      # noqa: E731
    run_async(view.go(player(1)))
    assert ctx.db.open_fflogs_test(1) is None
    assert "**Start anyway?**" in view.render() and "▶ Start anyway" in labels()
    view.set_members({"2": "Pal 2", "3": "Pal 3"})                           # changed: asks again
    view.sync()
    assert "▶ Starting now" in labels() and "Start anyway?" not in view.render()
    run_async(view.go(player(1)))
    run_async(view.go(player(1)))
    assert ctx.db.open_fflogs_test(1) is not None


def test_enough_known_players_start_right_away(ctx, ready):
    _, view = open_setup(ctx)
    view.fight_id = view.fights[0][0]
    view.set_members({"2": "Pal 2", "3": "Pal 3", "4": "Pal 4"})
    run_async(view.go(player(1)))
    assert ctx.db.open_fflogs_test(1) is not None


def test_tests_are_logged(ctx, ready, caplog):
    import logging
    _, view = open_setup(ctx)
    view.set_members({"2": "Pal 2", "5": "No Char"})
    with caplog.at_level(logging.INFO, logger="raidbot"):
        pid = fflogs_test.begin(ctx, view, NOW)
        fflogs_test.cancel(ctx, pid)
        pid2 = fflogs_test.begin(ctx, view, NOW)
        ctx.now = lambda: NOW + timedelta(hours=4, minutes=1)
        run_async(fflogs_test.auto_end(ctx))
    lines = [r.getMessage() for r in caplog.records]
    assert any(s.startswith(f"FFLogs test party {pid} started by 1:") and s.endswith("3 players, 2 known") for s in lines)
    assert f"FFLogs test party {pid} cancelled" in lines
    assert f"FFLogs test party {pid2} ended by itself after 4 hours" in lines


def _custom_ids(view):
    return [c.item.custom_id for c in view.children]


def test_look_now_runs_the_search_right_away(ctx, ready):
    from bot.db import iso
    _, view = open_setup(ctx)
    pid = fflogs_test.begin(ctx, view, NOW)
    it = player(1)
    run_async(fflogs_test.press_done(ctx, it, pid))
    assert it.response.edits[0]["content"].endswith("Already uploaded? Press **🔎 Look now**.")
    assert _custom_ids(it.response.edits[0]["view"]) == [f"fftnow:{pid}"]
    stranger = player(9)
    run_async(fflogs_test.press_look_now(ctx, stranger, pid))
    assert stranger.response.sent[0]["content"] == "Only the player who started this test can rush it."
    assert ctx.db.prog_job(ctx.db.queued_prog_jobs_of_party(pid)[0]["id"])["due_utc"] > iso(ctx.now())
    it = player(1)
    run_async(fflogs_test.press_look_now(ctx, it, pid))
    assert it.response.edits[0]["content"] == "🔎 Looking for your log now. I'll post the result in <#600> in a minute or two."
    assert it.response.edits[0]["view"] is None
    assert ctx.db.prog_job(ctx.db.queued_prog_jobs_of_party(pid)[0]["id"])["due_utc"] == iso(ctx.now())


def test_look_now_after_the_search_says_so(ctx, ready):
    _, view = open_setup(ctx)
    pid = fflogs_test.begin(ctx, view, NOW)
    fflogs_test.finish(ctx, pid, NOW)
    job = ctx.db.queued_prog_jobs_of_party(pid)[0]
    ctx.db.finish_prog_job(job["id"], "no_logs", NOW)
    it = player(1)
    run_async(fflogs_test.press_look_now(ctx, it, pid))
    assert it.response.edits[0]["content"] == "I already looked for this log. The result is in <#600>."


def test_picking_another_character_replaces_the_one_ticked_before(ctx, ready):
    """The menu starts with your main ticked, and Discord sends every ticked character, in no useful order."""
    _, view = open_setup(ctx)
    main = view.members["1"]
    alt = ctx.db.conn.execute("SELECT id FROM characters WHERE name = 'Me Alt'").fetchone()["id"]
    for values in ([main, alt], [alt, main]):
        view.members["1"] = main
        it = player(1)
        view.sync()
        view.chars._values = [f"1:{c}" for c in values]
        run_async(view.chars.callback(it))
        assert view.members["1"] == alt


@pytest.mark.parametrize("env, there", [({}, False), ({"FFLOGS_TEST_COMMAND": "0"}, False),
                                        ({"FFLOGS_TEST_COMMAND": "1"}, True)])
def test_the_command_is_only_registered_when_switched_on(ctx, env, there):
    import discord
    from discord import app_commands
    from bot.commands import register
    from bot.config import load_config
    ctx.cfg["fflogs_test_command"] = load_config(env=env)["fflogs_test_command"]
    tree = app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    register(tree, ctx)
    assert (tree.get_command("fflogs") is not None) is there
    assert tree.get_command("rate") is not None

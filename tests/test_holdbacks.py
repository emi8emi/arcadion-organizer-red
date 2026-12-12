"""Expectation reports: who may send them, the private prompt, organizer review and dismissal, scores, suggestions."""
from datetime import timedelta

from bot import handlers, hub, scores
from bot.holdbacks import ReviewView
from bot.views import HoldbackModal, open_rating
from bot.votes import (holdback_counts, holdback_penalties, submit_holdbacks, submit_nobody, support_suggestions,
                       votes_for_export)
from conftest import NOW, organizer, player, run_async
from test_votes import ENDED, at, two_parties


def send(ctx, reporter, party, targets, reason, note=""):
    return submit_holdbacks(ctx, reporter, party, targets, reason, note)


def test_a_report_names_party_members_including_yourself_and_replaces_the_earlier_one(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    assert send(ctx, 1, pa, [2, 3], "not_ready", " new to it ") == (True, "")
    assert send(ctx, 1, pa, [1], "tired") == (True, "")                       # naming yourself is fine
    rows = ctx.db.holdbacks_by(pa, 1)
    assert [(r["target_id"], r["reason"], r["note"]) for r in rows] == [
        ("2", "not_ready", "new to it"), ("3", "not_ready", "new to it"), ("1", "tired", "")]
    assert send(ctx, 1, pa, [2], "needed_helpers") == (True, "")              # the same player again replaces
    assert sorted((r["target_id"], r["reason"]) for r in ctx.db.holdbacks_by(pa, 1)) == [
        ("1", "tired"), ("2", "needed_helpers"), ("3", "not_ready")]
    assert "not in your party" in send(ctx, 1, pa, [9], "tired")[1]
    assert "not in that party" in send(ctx, 9, pa, [2], "tired")[1]
    assert "Pick what" in send(ctx, 1, pa, [2], "rude")[1]
    assert "Pick who" in send(ctx, 1, pa, [], "tired")[1]
    at(clock, "2026-11-20T00:00")
    assert "window closed" in send(ctx, 1, pa, [2], "tired")[1]
    assert len(ctx.db.holdbacks_by(pa, 1)) == 3


def test_nobody_clears_the_reporters_reports_and_records_the_answer(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    send(ctx, 1, pa, [2], "tired")
    send(ctx, 3, pa, [2], "tired")
    assert submit_nobody(ctx, 1, pa) == (True, "")
    assert ctx.db.holdbacks_by(pa, 1) == [] and ctx.db.wrapup(pa, 1)["nobody"] is True
    assert len(ctx.db.holdbacks_by(pa, 3)) == 1                              # others untouched
    send(ctx, 1, pa, [2], "tired")                                           # answering yes later flips it back
    assert ctx.db.wrapup(pa, 1)["nobody"] is False
    assert "not in that party" in submit_nobody(ctx, 9, pa)[1]


def test_the_prompt_view_and_modal(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)

    async def scenario():
        it = player(1)
        await open_rating(ctx, it, pa)
        view = it.response.sent[0]["view"]
        assert "Click **All good** if everything went well" in it.text
        yes = player(1)
        await view.children[1].callback(yes)
        [modal] = yes.response.modals
        assert isinstance(modal, HoldbackModal) and len(modal.children) == 3
        assert len(modal.players.options) == 8 and "(you)" in [o.label for o in modal.players.options if o.value == "1"][0]
        modal.players._values, modal.reason._values, modal.note._value = ["2", "1"], ["tired"], "long day"
        sub = player(1)
        await modal.on_submit(sub)
        assert "Thanks" in sub.text
        again = player(1)
        await view.children[1].callback(again)
        assert sorted(o.value for o in again.response.modals[0].players.options if o.default) == ["1", "2"]
        no = player(1)
        await view.children[0].callback(no)                                       # reports exist: asks first
        assert "Replace them?" in no.response.edits[-1]["content"] and ctx.db.holdbacks_by(pa, 1)
        assert [c.label for c in view.children if hasattr(c, "label")] == ["Yes, replace my reports", "Keep my reports"]
        keep = player(1)
        await view.children[1].callback(keep)
        assert "Kept your reports" in keep.response.edits[-1]["content"] and ctx.db.holdbacks_by(pa, 1)
        await view.children[0].callback(player(1))
        sure = player(1)
        await view.children[0].callback(sure)
        assert "✅ Saved: the party met your expectations" in sure.response.edits[-1]["content"]
        assert [c.label for c in view.children if hasattr(c, "label")][:2] == ["All good", "I have notes"]
        first = player(3)                                                         # no reports yet: saved straight away
        await open_rating(ctx, first, pa)
        v3 = first.response.sent[0]["view"]
        done = player(3)
        await v3.children[0].callback(done)
        assert "✅ Saved" in done.response.edits[-1]["content"] and ctx.db.wrapup(pa, 3)["nobody"]
        assert await view.interaction_check(player(2)) is False
    run_async(scenario())
    assert ctx.db.holdbacks_by(pa, 1) == [] and ctx.db.wrapup(pa, 1)["nobody"]


def test_scores_need_several_other_players_and_ignore_self_reports_and_dismissed_ones(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    now = clock["now"]
    send(ctx, 2, pa, [2], "not_ready")                                        # self report: never counts against you
    send(ctx, 1, pa, [2], "not_ready")
    assert holdback_penalties(ctx.db, ctx.cfg, now) == {}                     # only one other reporter so far
    send(ctx, 3, pa, [2], "not_ready")
    assert holdback_penalties(ctx.db, ctx.cfg, now)["2"]["skill"] == 0.2
    send(ctx, 4, pa, [2], "tired")
    send(ctx, 5, pa, [2], "late_noshow")
    pen = holdback_penalties(ctx.db, ctx.cfg, now)["2"]
    assert pen["skill"] == 0.2 and pen["consistency"] == 0.03 and pen["reliability"] == 0.1
    got = scores.for_players(ctx.db, ["2", "1"], ctx.cfg, now)
    assert got["2"]["skill"] == 0.3 and got["1"] == scores.neutral() | {"reliability": got["1"]["reliability"]}
    assert scores.for_players(ctx.db, ["2"])["2"]["skill"] == 0.5             # no cfg: untouched
    [row] = [r for r in ctx.db.holdback_rows(now) if r["reporter_id"] == "1"]
    ctx.db.dismiss_holdback(row["id"], 99, now)
    assert holdback_penalties(ctx.db, ctx.cfg, now)["2"]["skill"] == 0.1 or "skill" not in holdback_penalties(ctx.db, ctx.cfg, now)["2"]
    ctx.db.restore_holdback(row["id"])
    assert holdback_penalties(ctx.db, ctx.cfg, now)["2"]["skill"] == 0.2
    later = now + timedelta(days=45)                                          # linear fade over 90 days
    assert holdback_penalties(ctx.db, ctx.cfg, later)["2"]["skill"] == 0.1
    assert holdback_penalties(ctx.db, ctx.cfg, now + timedelta(days=91)) == {}


def test_old_ratings_are_not_exported_unless_switched_on(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    from bot.votes import submit_feedback
    submit_feedback(ctx, 1, pa, [2], "toxic")
    ids = [str(i) for i in range(1, 9)]
    assert votes_for_export(ctx.db, ctx.cfg, ids, clock["now"]) == []
    ctx.cfg["export_votes"] = True
    assert votes_for_export(ctx.db, ctx.cfg, ids, clock["now"]) != []


def test_summary_and_review_never_show_reporters_and_dismissal_works(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    now = clock["now"]
    for who in (1, 2, 3):
        ctx.db.upsert_player(who, f"P{who}", now=NOW)
    send(ctx, 1, pa, [2], "not_ready", "kept dying to the first mechanic")
    send(ctx, 3, pa, [2], "not_ready")
    send(ctx, 2, pa, [2], "needed_helpers", "I need a guide")
    assert holdback_counts(ctx.db, ctx.cfg, now)["2"] == {"not_ready": {"others": 2, "self": False},
                                                         "needed_helpers": {"others": 0, "self": True}}
    it = organizer()
    run_async(handlers.feedback_summary(ctx, it))
    assert "**P2**" in it.text and "not ready (didn't know the fight) ×2" in it.text and "said by themselves" in it.text
    assert "P1" not in it.text.replace("P2", "") and "P3" not in it.text

    async def scenario():
        o = organizer()
        await handlers.feedback_player(ctx, o, type("M", (), {"id": 2})())
        view = o.response.sent[0]["view"]
        assert isinstance(view, ReviewView) and "kept dying" in o.text and "said it themselves" in o.text
        assert "P1" not in o.text and "P3" not in o.text
        pick = organizer()
        view.children[0]._values = [str(view.rows[-1]["id"])]
        await view.children[0].callback(pick)
        await view.children[1].callback(organizer())                          # dismiss the selected one
        assert sum(1 for r in ctx.db.holdback_rows(now)) == 2
        assert "dismissed" in view.text()
        await view.children[1].callback(organizer())                          # now "Restore"
        assert sum(1 for r in ctx.db.holdback_rows(now)) == 3
    run_async(scenario())
    stranger = player(9)
    run_async(handlers.feedback_player(ctx, stranger, None))
    assert "organizer" in stranger.text.lower() and "kept dying" not in stranger.text


def test_the_hub_suggests_a_support_flag_after_enough_reports(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    now = clock["now"]
    send(ctx, 1, pa, [2], "needed_helpers")
    assert support_suggestions(ctx.db, ctx.cfg, now) == {}
    send(ctx, 3, pa, [2], "early_wipes")
    assert support_suggestions(ctx.db, ctx.cfg, now) == {"2": (2, False)}
    send(ctx, 4, pa, [4], "not_ready")                                       # one self report is enough
    assert support_suggestions(ctx.db, ctx.cfg, now)["4"] == (0, True)
    send(ctx, 5, pa, [6], "tired")                                           # tired is not a support reason
    assert "6" not in support_suggestions(ctx.db, ctx.cfg, now)
    text = "\n".join(hub.support_suggestion_lines(ctx, run))
    assert "<@2>" in text and "<@4>" in text and "they said so themselves" in text
    ctx.db.set_support_need(run["fight_id"], 100, "2", 1, False, "99", clock["now"])      # already flagged: not suggested again
    text = "\n".join(hub.support_suggestion_lines(ctx, run))
    assert "<@2>" not in text and "<@4>" in text


def test_the_target_question_is_saved_apart_from_the_held_back_answer(ctx, make_run, clock):
    """'Did we reach the target?' comes from the dropdown (furthest point >= the party's target)."""
    from bot.views import FurthestSelect
    from bot.votes import submit_furthest
    run, pa, _ = two_parties(ctx, make_run)
    ctx.db.conn.execute("UPDATE parties SET target_idx = 3 WHERE id = ?", (pa,))
    ctx.db.conn.commit()
    at(clock, ENDED)

    async def pick(uid, idx):
        it = player(uid)
        await open_rating(ctx, it, pa)
        select = next(c for c in it.response.sent[0]["view"].children if isinstance(c, FurthestSelect))
        select._values = [str(idx)]
        done = player(uid)
        await select.callback(done)
        return done.response.edits[-1]["content"]

    async def scenario():
        text = await pick(1, 4)
        assert "✅ Saved." in text and "Reached the target: yes" in text
        assert ctx.db.wrapup(pa, 1)["nobody"] is None                          # the other question is still open
        assert "Reached the target: no" in await pick(1, 2)                    # changing the answer replaces it
        await pick(3, 5)
    run_async(scenario())
    assert ctx.db.reached_counts(pa) == (1, 1)
    send(ctx, 1, pa, [2], "tired")                                             # a held-back answer keeps the target one
    assert ctx.db.wrapup(pa, 1)["reached_target"] is False and ctx.db.wrapup(pa, 1)["nobody"] is False
    at(clock, "2026-11-20T00:00")
    assert submit_furthest(ctx, 1, pa, 4)[0] is False


def test_the_review_can_flag_a_player_for_support_after_the_organizer_decides(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    send(ctx, 1, pa, [2], "needed_helpers")

    async def scenario():
        o = organizer()
        await handlers.feedback_player(ctx, o, type("M", (), {"id": 2})())
        view = o.response.sent[0]["view"]
        flag = view.children[-1]
        assert flag.label == "Flag as needing support" and not flag.disabled
        await flag.callback(organizer())
        assert view.children[-1].label == "Already flagged for support" and view.children[-1].disabled
        everyone = organizer()
        await handlers.feedback_player(ctx, everyone, None)
        assert all(getattr(c, "label", "") != "Flag as needing support" for c in everyone.response.sent[0]["view"].children)
    run_async(scenario())
    assert ctx.db.support_needs(run["fight_id"], 100)["2"] == {"helpers": 1, "required": False}


# ---------------------------------------------------------------- temporary demotion

def progs(ctx, run, now):
    from bot.solver_io import build_signups
    data, warnings = build_signups(ctx.db, run, ctx.cfg, None, now)
    return {p["id"]: p["prog"] for p in data["players"]}, warnings


def party_row(ctx, party_id):
    return ctx.db.conn.execute("SELECT * FROM parties WHERE id = ?", (party_id,)).fetchone()


def test_four_reporters_in_one_party_place_a_player_one_checkpoint_lower_until_dismissed(ctx, make_run, clock):
    from bot.votes import demoted_players
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    now = clock["now"]
    ctx.db.upsert_player(2, "Player 2", prog_index=2, fight_id=1, now=NOW)
    before, _ = progs(ctx, run, now)
    assert before["2"] == 2
    for who in (1, 3, 4):
        send(ctx, who, pa, [2], "not_ready")
    assert demoted_players(ctx.db, ctx.cfg, now, run["fight_id"]) == {}          # three reporters are not enough
    send(ctx, 5, pa, [2], "early_wipes")
    assert demoted_players(ctx.db, ctx.cfg, now, run["fight_id"]) == {"2": {"reporters": 4, "parties": 1, "clean": 0, "need": 2}}
    after, warnings = progs(ctx, run, now)
    assert after["2"] == before["2"] - 1 and all(after[k] == before[k] for k in before if k != "2")
    assert any("<@" not in w and "(2) is placed one checkpoint below" in w and "4 players" in w for w in warnings)
    row = [r for r in ctx.db.holdback_rows(now) if r["reporter_id"] == "5"][0]
    ctx.db.dismiss_holdback(row["id"], 99, now)                                   # an organizer dismisses one report
    assert progs(ctx, run, now)[0]["2"] == before["2"]


def test_other_reasons_self_reports_and_helpers_do_not_demote(ctx, make_run, clock):
    from bot.votes import demoted_players
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    now = clock["now"]
    for who in (1, 3, 4, 5):
        send(ctx, who, pa, [2], "tired")                                          # not about the mechanics
    for who in (1, 3, 4, 5, 2):
        send(ctx, who, pa, [6], "late_noshow")
    for who in (6,):
        send(ctx, who, pa, [7], "not_ready")
    send(ctx, 7, pa, [7], "not_ready")                                            # self-reports never count
    assert demoted_players(ctx.db, ctx.cfg, now, run["fight_id"]) == {}


def test_two_reporters_in_each_of_two_parties_demote_and_clean_parties_lift_it(ctx, make_run, clock):
    from bot.votes import demoted_players
    run, pa, pb = two_parties(ctx, make_run)
    at(clock, ENDED)
    now = clock["now"]
    pa_row, pb_row = party_row(ctx, pa), party_row(ctx, pb)
    for who in (1, 3):
        ctx.db.replace_holdbacks(pa_row, who, [("2", "not_ready", "")], now)
    assert demoted_players(ctx.db, ctx.cfg, now, run["fight_id"]) == {}          # only one party has two reporters
    for who in (9, 10):
        ctx.db.replace_holdbacks(pb_row, who, [("2", "early_wipes", "")], now)
    assert demoted_players(ctx.db, ctx.cfg, now, run["fight_id"]) == {"2": {"reporters": 4, "parties": 2, "clean": 0, "need": 2}}
    later = now + timedelta(days=3)                                               # two clean parties of the same fight
    for i in range(2):
        with ctx.db.conn:
            ctx.db.conn.execute(
                "INSERT INTO parties (run_id, slot_id, party_index, status, target_idx, ended_utc) "
                "SELECT run_id, slot_id, ?, 'done', 0, ? FROM parties WHERE id = ?",
                (5 + i, (now + timedelta(days=1, hours=i)).strftime("%Y-%m-%dT%H:%M:%S+00:00"), pa))
        new = ctx.db.conn.execute("SELECT max(id) AS m FROM parties").fetchone()["m"]
        with ctx.db.conn:
            ctx.db.conn.execute("INSERT INTO party_members (party_id, discord_id, role) VALUES (?, '2', 'main_tank')", (new,))
        if i == 0:
            assert "2" in demoted_players(ctx.db, ctx.cfg, later, run["fight_id"])   # one clean party is not enough yet
    assert demoted_players(ctx.db, ctx.cfg, later, run["fight_id"]) == {}
    # an export made before those parties ended (its snapshot) keeps the demotion: a later party must not change it
    assert "2" in demoted_players(ctx.db, ctx.cfg, now + timedelta(hours=12), run["fight_id"])


def add_reached(ctx, fight, player_id, confirmed, latest=None):
    from bot.prog_check import _encounter
    enc = _encounter(ctx, fight) or 1
    with ctx.db.conn:
        cid = ctx.db.conn.execute(
            "INSERT INTO characters (discord_id, lodestone_id, name, world, verified_utc) VALUES (?, ?, 'Alt Name', 'Odin', ?) "
            "RETURNING id", (str(player_id), f"lode{player_id}", "2026-11-01T00:00:00+00:00")).fetchone()["id"]
        ctx.db.conn.execute(
            "INSERT INTO prog_scores (character_id, encounter, state, updated_utc, confirmed_idx, latest_idx) "
            "VALUES (?, ?, '{}', ?, ?, ?)", (cid, enc, "2026-11-01T00:00:00+00:00", confirmed, latest))


def test_the_hub_lists_demoted_players_and_the_prog_check_shows_selected_reached_and_expected(ctx, make_run, clock):
    from bot.prog_check import report_lines
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    now = clock["now"]
    fight = ctx.db.fight(run["fight_id"])
    ctx.db.upsert_player(2, "Player 2", prog_index=2, fight_id=1, now=NOW)
    add_reached(ctx, fight, 2, confirmed=1)
    assert hub.demotion_lines(ctx, run) == []
    before = "\n".join(report_lines(ctx, 2, fight, 100))
    assert "Selected:" in before and "Reached (FFLogs) Alt Name @ Odin: highest" in before
    assert "Expected (what the solver uses):" in before and "(as selected)" in before
    assert "⚠ Selected is 1 checkpoint(s) above what FFLogs shows" in before
    for who in (1, 3, 4, 5):
        send(ctx, who, pa, [2], "not_ready")
    [line] = hub.demotion_lines(ctx, run)
    assert line.startswith("⬇ <@2> is placed one checkpoint below their prog (4 reporters in 1 party; clean parties 0/2)")
    after = "\n".join(report_lines(ctx, 2, fight, 100))
    assert "one checkpoint lower: 4 players reported them in 1 party" in after and "not ready (didn't know the fight) ×4" in after
    ctx.db.upsert_player(4, "Player 4", prog_index=1, fight_id=1, now=NOW)
    add_reached(ctx, fight, 4, confirmed=3)
    assert "✅ Selected is within what FFLogs shows." in "\n".join(report_lines(ctx, 4, fight, 100))
    ctx.db.upsert_player(6, "Player 6", prog_index=1, fight_id=1, now=NOW)
    assert "no verified character" in "\n".join(report_lines(ctx, 6, fight, 100))
    it = organizer()
    run_async(handlers.prog_check(ctx, it, type("M", (), {"id": 2})(), None))
    assert "Expected" in it.text
    stranger = player(9)
    run_async(handlers.prog_check(ctx, stranger, type("M", (), {"id": 2})(), None))
    assert "organizer" in stranger.text.lower() and "Expected" not in stranger.text

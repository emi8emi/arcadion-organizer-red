"""The rate prompt in a party's thread and the private rating message (wording set by the organizers, 2026-12-06)."""
from bot import views
from bot.posting import post_rating_prompts
from conftest import player, run_async
from test_party_threads import ended_two_parties

PROMPT = ("This slot has ended. Please share your feedback on the party's quality so we can continue creating strong "
          "parties for prog.")
BODY = [
    "Click **All good** if everything went well and you have no notes.",
    "Click **I have notes** if there were things to note for future parties.",
    "This feedback should be related to gameplay not the vibes. Was anyone not at the prog point? Did anything hold "
    "the party back from reaching the prog point? Such as consistent early wipes (players not clean in mechs before "
    "the prog point), tiredness, IRL distractions or unpreparedness.",
    "These are not speed prog parties so we are only looking to verify that people are meeting the party "
    "expectations. This info is used specifically to make sure proggers are matched with other proggers at a "
    "similar prog point. All feedback given is confidential and anonymous unless you identify yourself. Only admin "
    "and organizers will read what you share.",
]


def labels(view):
    return [c.label for c in view.children if isinstance(c, __import__("discord").ui.Button)]


def test_the_prompt_in_the_thread_uses_the_new_wording(ctx, make_run, clock):
    run, ids, chan, (p1, _), end = ended_two_parties(ctx, make_run, clock)
    run_async(post_rating_prompts(ctx))
    assert chan.threads[int(p1["thread_id"])].sent[-1]["content"] == PROMPT.replace("This slot", "This party")


def test_the_rating_message_has_the_new_text_two_buttons_and_the_dropdown(ctx, make_run, clock):
    run, ids, chan, (p1, _), end = ended_two_parties(ctx, make_run, clock)
    it = player(int(ids[0][0]))
    run_async(views.open_rating(ctx, it, p1["id"]))
    sent = it.response.sent[0]
    assert all(part in sent["content"] for part in BODY)
    view = sent["view"]
    assert labels(view) == ["All good", "I have notes"]                    # no reached / didn't reach buttons
    assert any(isinstance(c, views.FurthestSelect) for c in view.children)


def test_the_dropdown_saves_how_far_and_whether_the_target_was_reached(ctx, make_run, clock):
    run, ids, chan, (p1, _), end = ended_two_parties(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE parties SET target_idx = 3 WHERE id = ?", (p1["id"],))
    ctx.db.conn.commit()
    for uid, idx in ((ids[0][0], 4), (ids[0][1], 2)):
        it = player(int(uid))
        run_async(views.open_rating(ctx, it, p1["id"]))
        view = it.response.sent[0]["view"]
        select = next(c for c in view.children if isinstance(c, views.FurthestSelect))
        select._values = [str(idx)]
        it2 = player(int(uid))
        run_async(select.callback(it2))
        assert "✅ Saved." in it2.response.edits[-1]["content"]
        assert next(o for o in next(c for c in view.children if isinstance(c, views.FurthestSelect)).options
                    if o.default).value == str(idx)                          # the redrawn dropdown shows the answer
    assert sorted(ctx.db.reached_idx_answers(p1["id"])) == [2, 4]
    assert ctx.db.reached_counts(p1["id"]) == (1, 1)                         # 4 >= target 3: yes; 2: no


def test_a_party_without_a_target_can_still_report_how_far_it_got(ctx, make_run, clock):
    from bot.votes import submit_furthest
    run, ids, chan, (p1, _), end = ended_two_parties(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE parties SET target_idx = NULL WHERE id = ?", (p1["id"],))
    ctx.db.conn.commit()
    assert submit_furthest(ctx, ids[0][0], p1["id"], 3) == (True, "")
    assert ctx.db.reached_idx_answers(p1["id"]) == [3] and ctx.db.reached_counts(p1["id"]) == (0, 0)


def test_the_prompt_in_a_partys_own_thread_says_party(ctx, make_run, clock):
    from bot.posting import RATE_PROMPT
    run, ids, chan, (p1, _), end = ended_two_parties(ctx, make_run, clock)
    run_async(post_rating_prompts(ctx))
    assert chan.threads[int(p1["thread_id"])].sent[-1]["content"] == RATE_PROMPT.format(what="party")


def test_rate_reads_the_cleanup_setting_once_per_run(ctx, make_run, clock, monkeypatch):
    from bot.votes import rateable_parties
    run, ids, chan, (p1, p2), end = ended_two_parties(ctx, make_run, clock)
    calls = []
    real = ctx.db.guild_cleanup_days
    monkeypatch.setattr(ctx.db, "guild_cleanup_days", lambda g: calls.append(g) or real(g))
    ctx.db.conn.execute("INSERT INTO party_members (party_id, discord_id, role) VALUES (?, ?, 'caster')",
                        (p2["id"], str(ids[0][0])))
    ctx.db.conn.commit()                                                  # one player in both parties
    assert len(rateable_parties(ctx, str(ids[0][0]))) == 2 and len(calls) == 1


def test_a_party_whose_window_closed_unprompted_is_not_reloaded(ctx, make_run, clock):
    from datetime import timedelta
    run, ids, chan, (p1, p2), end = ended_two_parties(ctx, make_run, clock)
    clock["now"] = end + timedelta(days=5)                               # the bot was down the whole window
    assert run_async(post_rating_prompts(ctx)) == 0
    assert ctx.db.parties_awaiting_rating() == []

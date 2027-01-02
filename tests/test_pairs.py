"""🔗 Pairs in /run hub: organizers name two players to seat together before the solver runs."""
import json
import subprocess
import sys

import pytest

from bot import draft_view, hub, pairs, solver_run
from bot.solver_io import build_signups, fingerprint, import_draft
from conftest import organizer, player, run_async
from test_handlers import SLOT, fill_one_party
from test_solver_io import SOLVER_DIR

DAY, OTHER = SLOT[:10], "2026-11-03"


@pytest.fixture
def run(ctx, make_run):
    r = make_run()
    fill_one_party(ctx, r, SLOT)                                      # 1..8, one per seat
    return r


def press(view, item, values=None):
    """(what the message says now, the view it has)"""
    if isinstance(item, str):
        item = next(c for c in view.children if getattr(c, "label", None) == item)
    else:
        item._values = values
    it = organizer(user_id=500)
    run_async(item.callback(it))
    return it.response.edits[-1]["content"], it.response.edits[-1]["view"]


def add(ctx, run, a, b, days=()):
    _, view = press(pairs.PairsView(ctx, run["id"], 500), "➕ Add a pair")
    _, view = press(view, view.who, [a])
    if days:
        _, view = press(view, view.day_select, list(days))
    return press(view, view.who, [b])


def exported(ctx, run, day=DAY):
    return build_signups(ctx.db, run, ctx.cfg, day, ctx.now())[0]


def test_the_hub_opens_it_for_organizers_only(ctx, run):
    view = hub.HubView(ctx, run["id"], 500, 100)
    it = organizer(user_id=500)
    run_async(next(c for c in view.children if isinstance(c, hub.PairsButton)).callback(it))
    page = it.response.sent[0]["view"]
    assert "None yet" in it.text and it.response.sent[0]["ephemeral"]
    assert run_async(page.interaction_check(organizer(user_id=500)))
    assert not run_async(page.interaction_check(organizer(user_id=501)))
    assert not run_async(page.interaction_check(player(500)))             # no longer an organizer


def test_a_pair_is_exported_changes_the_fingerprint_and_can_be_removed(ctx, run):
    before = exported(ctx, run)
    text, view = add(ctx, run, "3", "1")
    assert "Saved" in text and "⚠" not in text and exported(ctx, run)["pairs"] == [["1", "3"]]
    assert fingerprint(exported(ctx, run)) != fingerprint(before)
    add(ctx, run, "1", "3")                                          # again, the other way round: still one
    assert len(ctx.db.pairs(run["id"])) == 1
    text, _ = press(view, view.remove, [str(ctx.db.pairs(run["id"])[0]["id"])])
    assert "None yet" in text and exported(ctx, run) == before


def test_a_pair_for_some_days_only(ctx, run):
    for uid in ("1", "3"):
        ctx.db.set_day_availability(run["id"], uid, OTHER, [OTHER + SLOT[10:]])
    add(ctx, run, "1", "3", [OTHER])
    assert "pairs" not in exported(ctx, run) and exported(ctx, run, OTHER)["pairs"] == [["1", "3"]]
    add(ctx, run, "1", "3")                                          # every day again
    assert exported(ctx, run)["pairs"] and exported(ctx, run, OTHER)["pairs"]


def test_what_stands_in_the_way_is_said(ctx, run):
    ctx.db.set_day_availability(run["id"], "2", DAY, [DAY + "T18:30" if SLOT[10:] != "T18:30" else DAY + "T20:00"])
    assert "no time in common" in add(ctx, run, "1", "2")[0]
    ctx.db.upsert_player(4, "Player 4", roles=["regen"])
    assert "they only play the same role" in add(ctx, run, "3", "4")[0]
    ctx.db.upsert_player(7, "Player 7", prog_index=9, fight_id=1)
    ctx.db.set_limits(run["id"], 7, ctx.cfg, drop_checkpoints=0)
    assert "their progs are too far apart" in add(ctx, run, "7", "8")[0]
    ctx.db.grant_helper(1, 100, 7, 500, ctx.now())                    # a helper plays any target below their prog
    line = next(x for x in pairs.PairsView(ctx, run["id"], 500).lines if "Player 7" in x)
    assert "⚠" not in line


def test_who_fits_comes_first_and_a_big_event_has_pages(ctx, run):
    ctx.db.upsert_player(2, "Aaa", roles=["main_tank"])               # player 1's role: cannot sit together
    for uid in range(100, 140):
        ctx.db.upsert_player(uid, f"Zed {uid}", roles=["melee"], prog_index=0, fight_id=1)
        ctx.db.set_day_availability(run["id"], uid, DAY, [SLOT])
    view = pairs.AddPairView(ctx, run["id"], 500, first="1")
    assert view.last == 1 and len(view.who.options) == 25 and view.who.options[0].label != "Aaa"
    _, view = press(view, "▶")
    assert view.who.options[-1].label == "Aaa" and "same role" in view.who.options[-1].description
    assert view.first == "1"


def test_someone_who_left_is_named_and_not_exported(ctx, run):
    add(ctx, run, "1", "3")
    ctx.db.set_day_availability(run["id"], "3", DAY, [])
    assert "not signed up" in pairs.PairsView(ctx, run["id"], 500).text() and "pairs" not in exported(ctx, run)


def many(ctx, run, n):
    for i in range(n):
        a, b = 1000 + 2 * i, 1001 + 2 * i
        for uid in (a, b):
            ctx.db.upsert_player(uid, f"P{uid}", roles=["melee"], prog_index=0, fight_id=1)
            ctx.db.set_day_availability(run["id"], uid, DAY, [SLOT])
        ctx.db.add_pair(run["id"], a, b, [], 500, ctx.now())


def test_more_than_25_pairs_all_stay_reachable(ctx, run):
    many(ctx, run, 31)
    view, seen = pairs.PairsView(ctx, run["id"], 500), []
    while True:
        assert len(view.text()) < 2000
        seen += [o.value for o in view.remove.options]
        if view.at == view.last:
            break
        _, view = press(view, "▶")
    assert len(set(seen)) == 31 == len(exported(ctx, run)["pairs"]) and "page 4 of 4" in view.text()
    text, view = press(view, view.remove, [seen[-1]])                # the last one of its page
    assert "Removed" in text and "page 3 of 3" in text
    assert "**Player 1** + **Player 3**" in add(ctx, run, "1", "3")[0]          # saving shows the new pair's page


def test_clear_all_asks_first_and_spares_a_pair_added_meanwhile(ctx, run):
    many(ctx, run, 30)
    text, sure = press(pairs.PairsView(ctx, run["id"], 500), "Clear all pairs")
    assert "Remove all 30 pairs" in text and len(ctx.db.pairs(run["id"])) == 30
    press(sure, "Keep them")
    assert len(ctx.db.pairs(run["id"])) == 30
    add(ctx, run, "1", "3")
    text, _ = press(sure, "Yes, remove them")
    assert "Removed 30 pairs" in text and [p["a_id"] for p in ctx.db.pairs(run["id"])] == ["1"]
    ctx.db.remove_pairs(run["id"], [p["id"] for p in ctx.db.pairs(run["id"])])
    empty = pairs.PairsView(ctx, run["id"], 500)
    assert next(c for c in empty.children if getattr(c, "label", None) == "Clear all pairs").disabled


def test_the_host_hears_how_many_pairs_are_set(ctx, run):
    d = {"run_name": "UWU", "day": DAY}
    assert "8 players, 2 pairs set." in solver_run.request_text(d, 8, ctx.now(), 2)
    assert "8 players.\n" in solver_run.request_text(d, 8, ctx.now())


@pytest.mark.skipif(not (SOLVER_DIR / "solve.py").exists() or "made_pairs" not in (SOLVER_DIR / "solve.py").read_text(),
                    reason="raid-solver (with pairs) not next to raid-bot")
def test_the_real_solver_seats_a_pair_and_a_dislike_stays_secret(ctx, run, tmp_path):
    for uid, name, role in ((20, "Ann", "melee"), (21, "Cas", "caster"), (22, "Bob", "ranged")):
        ctx.db.upsert_player(uid, name, roles=[role], prog_index=0, fight_id=1)
        ctx.db.set_day_availability(run["id"], uid, DAY, [SLOT])
    ctx.db.set_run_status(run["id"], "closed")
    ctx.db.take_snapshot(run["id"], DAY, ctx.cfg, ctx.now())
    add(ctx, run, "20", "21")                                        # after the cutoff: pairs are not frozen

    def solve(votes=()):
        data = exported(ctx, run)
        (tmp_path / "s.json").write_text(json.dumps({**data, "votes": list(votes)}))
        subprocess.run([sys.executable, "solve.py", str(tmp_path / "s.json"), "-o", str(tmp_path / "d.json")],
                       cwd=SOLVER_DIR, check=True, capture_output=True)
        draft = json.loads((tmp_path / "d.json").read_text())
        import_draft(ctx.db, run, {**draft, "input_fingerprint": fingerprint(data)}, ctx.cfg, DAY, ctx.now())
        return draft, "\n".join(draft_view.pages(ctx, run, DAY)), draft_view.text_file(ctx, run, DAY, data)
    draft, text, file = solve()
    assert draft["stats"]["made_pairs_together"] == 1
    assert "Ann" in text and "🔗 with Cas" in text and "🔗 with Ann" in file and "couldn't be seated" not in text
    assert "already went to the solver" in add(ctx, run, "20", "22")[0]
    ctx.db.remove_pair(run["id"], ctx.db.pairs(run["id"])[-1]["id"])
    likes = [{"from": "20", "to": str(u), "vote": "like"} for u in (1, 2, 3)]
    draft, text, file = solve([{"from": "20", "to": "21", "vote": "dislike"}, *likes])
    assert draft["stats"]["made_pairs_together"] == 0
    assert "couldn't be seated together:**\n• Ann + Cas" in text and "PAIRS NOT SEATED TOGETHER" in file
    assert "dislike" not in (text + file).lower()

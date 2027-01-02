"""Helpers say who they'd like to support; organizers can ignore one helper's picks or all of a fight's."""
import json
from types import SimpleNamespace

import pytest

from bot import draft_view, helper_panel, views
from bot.solver_io import build_signups, fingerprint
from conftest import organizer, player, run_async
from test_handlers import SLOT, fill_one_party
from test_solver_io import SOLVER_DIR

DAY = SLOT[:10]


@pytest.fixture
def run(ctx, make_run):
    r = make_run()
    fill_one_party(ctx, r, SLOT)
    ctx.db.grant_helper(1, 100, 1, 500, ctx.now())
    return r


def supports(ctx, run, day=None, uid="1"):
    data = build_signups(ctx.db, run, ctx.cfg, day, ctx.now())[0]
    return next(p for p in data["players"] if p["id"] == uid).get("supports")


def menu(ctx, run, uid=1):
    return views.AvailabilityView(ctx, run, uid, f"Player {uid}")


def labels(view):
    return [getattr(c, "label", None) for c in view.children]


def choose(ctx, run, who, uid=1):
    page = views.SupportPage(menu(ctx, run, uid))
    page.who._values = [SimpleNamespace(id=who, bot=who == 99)]
    it = player(uid)
    run_async(page.choose(it))
    return it


def test_only_helpers_of_the_fight_get_the_button(ctx, run):
    assert "🤝 Support" in labels(menu(ctx, run)) and "🤝 Support" not in labels(menu(ctx, run, 2))
    it = choose(ctx, run, 3, uid=2)                                  # a page left open after losing helper
    assert "not available" in it.text and ctx.db.support_picks(1, 100) == {}


def test_a_pick_is_exported_and_can_change(ctx, run):
    before = build_signups(ctx.db, run, ctx.cfg, None, ctx.now())[0]
    assert supports(ctx, run) is None
    assert "Now: <@3>" in choose(ctx, run, 3).text and supports(ctx, run) == "3"
    assert fingerprint(build_signups(ctx.db, run, ctx.cfg, None, ctx.now())[0]) != fingerprint(before)
    choose(ctx, run, 4)
    assert supports(ctx, run) == "4"
    page = views.SupportPage(menu(ctx, run))
    run_async(page.forget(player(1)))
    assert build_signups(ctx.db, run, ctx.cfg, None, ctx.now())[0] == before


def test_not_themselves_not_a_bot_and_only_people_who_signed_up(ctx, run):
    for who in (1, 99):
        assert "Pick another player" in choose(ctx, run, who).text
    assert ctx.db.support_picks(1, 100) == {}
    choose(ctx, run, 12345)
    assert supports(ctx, run) is None and "12345" in ctx.db.support_picks(1, 100)["1"]["player"]
    ctx.db.set_support_pick(1, 100, 2, 3, ctx.now())                 # not a helper (any more)
    assert supports(ctx, run, uid="2") is None


def test_the_pick_is_frozen_at_the_cutoff_but_ignoring_is_not(ctx, run):
    choose(ctx, run, 3)
    ctx.db.take_snapshot(run["id"], DAY, ctx.cfg, ctx.now())
    ctx.db.set_support_pick(1, 100, 1, 4, ctx.now())
    assert supports(ctx, run, DAY) == "3"
    ctx.db.ignore_picker(1, 100, 1, True, 500, ctx.now())
    assert supports(ctx, run, DAY) is None


def test_an_ignored_helper_stays_ignored_after_a_new_pick(ctx, run):
    choose(ctx, run, 3)
    page = helper_panel.HelperPage(ctx, organizer(user_id=500), "1")
    page.ignore._values = ["1"]
    it = organizer(user_id=500)
    run_async(page.ignore_picked(it))
    assert "**ignored**" in it.text and supports(ctx, run) is None
    text = choose(ctx, run, 4).text
    assert supports(ctx, run) is None and "ignore" not in text.lower()
    page = it.response.edits[-1]["view"]
    page.ignore._values = []
    run_async(page.ignore_picked(organizer(user_id=500)))
    assert supports(ctx, run) == "4"


def test_picks_can_be_switched_off_for_a_fight_in_one_server(ctx, run):
    choose(ctx, run, 3)
    page = helper_panel.FightSettings(ctx, 1, 500, 100)
    it = organizer(user_id=500)
    run_async(page.switch_picks(it))
    assert "**off**" in it.text and supports(ctx, run) is None and "🤝 Support" not in labels(menu(ctx, run))
    assert ctx.db.support_picks_on(1, 200)
    run_async(page.switch_picks(organizer(user_id=500)))
    assert supports(ctx, run) == "3"


def test_the_hub_shows_the_pick_and_its_age(ctx, run):
    choose(ctx, run, 3)
    text = helper_panel.HelpersHub(ctx, organizer(user_id=500)).text()
    assert "<@1> · UWU" in text and "🤝 supports <@3> (picked <t:" in text


@pytest.mark.skipif(not (SOLVER_DIR / "solve.py").exists() or "supports" not in (SOLVER_DIR / "solve.py").read_text(),
                    reason="raid-solver (with support picks) not next to raid-bot")
def test_the_real_solver_reads_the_pick_and_the_draft_shows_it(ctx, run, tmp_path):
    import subprocess
    from bot.solver_io import import_draft
    choose(ctx, run, 3)
    ctx.db.set_run_status(run["id"], "closed")
    ctx.db.take_snapshot(run["id"], DAY, ctx.cfg, ctx.now())
    data = build_signups(ctx.db, ctx.db.run(run["id"]), ctx.cfg, DAY, ctx.now())[0]
    (tmp_path / "s.json").write_text(json.dumps(data))
    subprocess.run(["uv", "run", "python", "solve.py", str(tmp_path / "s.json"), "-o", str(tmp_path / "d.json")],
                   cwd=SOLVER_DIR, check=True, capture_output=True)
    draft = json.loads((tmp_path / "d.json").read_text())
    assert (draft["stats"]["support_picks"], draft["stats"]["support_picks_together"]) == (1, 1)
    import_draft(ctx.db, run, draft, ctx.cfg, DAY, ctx.now())
    (text,) = draft_view.pages(ctx, run, DAY)
    assert "helper · 🤝 supports " in text

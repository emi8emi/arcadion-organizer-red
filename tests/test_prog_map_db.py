"""Storage of the FFLogs prog map: per-character progress keyed by Lodestone id, cached after an unlink."""
from datetime import timedelta

from bot import characters as ch
from conftest import NOW

FIGHT = 1                                                    # the fixture database's UWU


def add_char(ctx, uid, lodestone):
    ctx.db.upsert_player(uid, f"P{uid}", now=NOW)
    return ctx.db.conn.execute(
        "INSERT INTO characters (discord_id, lodestone_id, name, world, verified_utc) VALUES (?, ?, ?, 'Exodus', 'x') "
        "RETURNING id", (str(uid), lodestone, f"Char {lodestone}")).fetchone()["id"]


def row(**kw):
    base = {"kills": 0, "cleared": 0, "best_report": None, "best_fight_id": None, "best_encounter": None,
            "best_phase": None, "best_phase_abs": None, "best_intermission": None, "best_boss_pct": None,
            "best_at_utc": None, "checkpoint_idx": None, "last_played_utc": None, "last_kill_utc": None}
    return {**base, **kw}


def test_progress_only_goes_up(ctx):
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(best_phase_abs=3, best_boss_pct=40.0, best_report="A", kills=7,
                                        checkpoint_idx=5, cleared=1), NOW)
    db.upsert_progress("L1", FIGHT, row(best_phase_abs=2, best_boss_pct=10.0, best_report="B", kills=3,
                                        checkpoint_idx=4, cleared=0), NOW)
    r = db.progress_of("L1")[FIGHT]
    assert (r["best_phase_abs"], r["best_boss_pct"], r["best_report"]) == (3, 40.0, "A")
    assert (r["kills"], r["checkpoint_idx"], r["cleared"]) == (7, 5, 1)
    db.upsert_progress("L1", FIGHT, row(best_phase_abs=3, best_boss_pct=20.0, best_report="C"), NOW)
    r = db.progress_of("L1")[FIGHT]
    assert (r["best_phase_abs"], r["best_boss_pct"], r["best_report"]) == (3, 20.0, "C")


def test_a_partial_row_leaves_the_other_fields(ctx):
    ctx.db.upsert_progress("L1", FIGHT, row(best_phase_abs=3, best_boss_pct=40.0, kills=2), NOW)
    ctx.db.upsert_progress("L1", FIGHT, {"checkpoint_idx": 6}, NOW)
    r = ctx.db.progress_of("L1")[FIGHT]
    assert (r["best_phase_abs"], r["kills"], r["checkpoint_idx"]) == (3, 2, 6)


def test_player_reach_uses_only_linked_characters(ctx):
    a, b = add_char(ctx, 7, "LA"), add_char(ctx, 7, "LB")
    ctx.db.upsert_progress("LA", FIGHT, row(cleared=1, kills=4, checkpoint_idx=20), NOW)
    ctx.db.upsert_progress("LB", FIGHT, row(best_phase_abs=2, best_boss_pct=50.0, checkpoint_idx=9), NOW)
    assert ctx.db.player_reach(7)[FIGHT]["cleared"] == 1
    assert ch.delete_character(ctx.db, 7, a, now=NOW)
    reach = ctx.db.player_reach(7)[FIGHT]
    assert (reach["cleared"], reach["checkpoint_idx"]) == (0, 9)
    assert ctx.db.progress_of("LA")[FIGHT]["cleared"] == 1                 # cached, just not the player's any more
    assert ctx.db.player_reach(8) == {}


def test_unlinking_marks_the_scan_only_when_no_link_is_left(ctx):
    a = add_char(ctx, 7, "LA")
    ctx.db.save_scan("LA", 900, 1000.0, NOW)
    assert ctx.db.character_scan("LA")["unlinked_utc"] is None
    ch.delete_character(ctx.db, 7, a, now=NOW)
    assert ctx.db.character_scan("LA")["unlinked_utc"] is not None
    assert ctx.db.mark_unlinked_if_orphaned("nobody", NOW) is False


def test_purge_removes_only_old_unlinked_rows(ctx):
    for lid, days in (("OLD", 31), ("NEW", 29)):
        ctx.db.save_scan(lid, None, None, NOW)
        ctx.db.upsert_progress(lid, FIGHT, row(kills=1), NOW)
        add = add_char(ctx, 50 + days, lid)
        ch.delete_character(ctx.db, 50 + days, add, now=NOW - timedelta(days=days))
    add_char(ctx, 9, "LINKED")
    ctx.db.save_scan("LINKED", None, None, NOW)
    ctx.db.upsert_progress("LINKED", FIGHT, row(kills=1), NOW)
    assert ctx.db.purge_unlinked_progress(NOW - timedelta(days=30)) == 1
    assert ctx.db.character_scan("OLD") is None and ctx.db.progress_of("OLD") == {}
    assert ctx.db.progress_of("NEW") and ctx.db.progress_of("LINKED")


def test_relink_clears_unlinked(ctx):
    a = add_char(ctx, 7, "LA")
    ctx.db.save_scan("LA", 900, None, NOW)
    ch.delete_character(ctx.db, 7, a, now=NOW)
    assert ctx.db.relink_scan("LA") is True
    assert ctx.db.character_scan("LA")["unlinked_utc"] is None
    assert ctx.db.relink_scan("unknown") is False


def test_characters_due_refresh(ctx):
    old, fresh, queued, never = (add_char(ctx, i, f"L{i}") for i in (1, 2, 3, 4))
    ctx.db.save_scan("L1", None, None, NOW - timedelta(days=8))
    ctx.db.save_scan("L2", None, None, NOW - timedelta(days=1))
    ctx.db.save_scan("L3", None, None, NOW - timedelta(days=8))
    ctx.db.enqueue_prog_job(queued, "refresh", NOW, NOW)
    due = {r["id"] for r in ctx.db.characters_due_refresh(NOW - timedelta(days=7))}
    assert due == {old, never}


def test_progress_dates_only_move_forward(ctx):
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(last_played_utc="2026-11-01T00:00:00+00:00"), NOW)
    db.upsert_progress("L1", FIGHT, row(last_played_utc="2026-10-01T00:00:00+00:00",
                                        last_kill_utc="2026-09-01T00:00:00+00:00"), NOW)
    r = db.progress_of("L1")[FIGHT]
    assert (r["last_played_utc"], r["last_kill_utc"]) == ("2026-11-01T00:00:00+00:00", "2026-09-01T00:00:00+00:00")


def test_fight_dates_include_the_newest_report(ctx):
    ctx.db.upsert_progress("L1", FIGHT, row(last_played_utc="2026-11-01T00:00:00+00:00"), NOW)
    ctx.db.save_scan("L1", 900, 5000.0, NOW)
    got = ctx.db.fight_dates(["L1", "L2"], FIGHT)
    assert got == {"L1": {"last_played_utc": "2026-11-01T00:00:00+00:00", "last_kill_utc": None,
                          "best_at_utc": None, "kills": 0, "newest_report_start": 5000.0}}


def test_trust_override_set_clear(ctx):
    ctx.db.set_trust_override("7", FIGHT, "low", "500", NOW)
    ctx.db.set_trust_override("7", FIGHT, "high", "500", NOW)
    assert ctx.db.trust_overrides(["7", "8"]) == {("7", FIGHT): "high"}
    assert ctx.db.clear_trust_override("7", FIGHT) and ctx.db.trust_overrides(["7"]) == {}
    assert not ctx.db.clear_trust_override("7", FIGHT)


def test_a_full_read_with_new_prog_points_replaces_the_checkpoint_instead_of_keeping_the_max(ctx):
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(checkpoint_idx=7, kills=1), NOW, points_hash="old", full=True)
    assert db.progress_of("L1")[FIGHT]["points_hash"] == "old"
    assert db.upsert_progress("L1", FIGHT, row(checkpoint_idx=6), NOW, points_hash="new", full=True) is True
    r = db.progress_of("L1")[FIGHT]
    assert (r["checkpoint_idx"], r["points_hash"], r["kills"]) == (6, "new", 1)     # kills are not prog points
    assert db.upsert_progress("L1", FIGHT, row(checkpoint_idx=4), NOW, points_hash="new", full=True) is False
    assert db.progress_of("L1")[FIGHT]["checkpoint_idx"] == 6                       # same points: only goes up


def test_an_incremental_read_with_new_points_keeps_the_max_and_the_old_mark(ctx):
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(checkpoint_idx=7), NOW, points_hash="old", full=True)
    assert db.upsert_progress("L1", FIGHT, row(checkpoint_idx=3), NOW, points_hash="new") is False
    r = db.progress_of("L1")[FIGHT]
    assert (r["checkpoint_idx"], r["points_hash"]) == (7, "old")                   # still due a full read


def test_rows_from_before_the_mark_are_replaced_by_the_next_full_read(ctx):
    ctx.db.upsert_progress("L1", FIGHT, row(checkpoint_idx=7), NOW)
    assert ctx.db.progress_of("L1")[FIGHT]["points_hash"] is None
    assert ctx.db.upsert_progress("L1", FIGHT, row(checkpoint_idx=5), NOW, points_hash="new", full=True) is True
    assert ctx.db.progress_of("L1")[FIGHT]["checkpoint_idx"] == 5


def test_a_full_read_lowers_only_when_it_re_read_the_old_best_report(ctx):
    """The 500 newest reports may not reach an old best pull (or it is archived): then the old reach is kept, and the
    row is marked as looked at with the new points so it is not asked about again."""
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(checkpoint_idx=7, best_report="OLD", best_phase_abs=3, best_boss_pct=10.0), NOW,
                       points_hash="old", full=True)
    assert db.upsert_progress("L1", FIGHT, row(checkpoint_idx=4), NOW, points_hash="new", full=True,
                              seen_reports={"NEWER"}) is False
    r = db.progress_of("L1")[FIGHT]
    assert (r["checkpoint_idx"], r["points_hash"]) == (7, "new")
    db.upsert_progress("L2", FIGHT, row(checkpoint_idx=7, best_report="OLD", best_phase_abs=3, best_boss_pct=10.0), NOW,
                       points_hash="old", full=True)
    assert db.upsert_progress("L2", FIGHT, row(checkpoint_idx=4), NOW, points_hash="new", full=True,
                              seen_reports={"OLD", "NEWER"}) is True
    assert db.progress_of("L2")[FIGHT]["checkpoint_idx"] == 4


def test_a_full_read_that_found_no_pull_still_marks_the_row_with_the_new_points(ctx):
    ctx.db.upsert_progress("L1", FIGHT, row(checkpoint_idx=7), NOW, points_hash="old", full=True)
    ctx.db.upsert_progress("L1", FIGHT, {"kills": 0, "cleared": 0}, NOW, points_hash="new", full=True)
    r = ctx.db.progress_of("L1")[FIGHT]
    assert (r["checkpoint_idx"], r["points_hash"]) == (7, "new")


# ---------------------------------------------------------------- cleanup passes

def test_passes_are_stored_once_per_pull(ctx):
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(checkpoint_idx=6), NOW)
    db.save_cleanup_passes("L1", FIGHT, {5: [("R1", 1), ("R1", 2)]}, "h1", full=True)
    db.save_cleanup_passes("L1", FIGHT, {5: [("R1", 2), ("R2", 3)]}, "h1", full=False)
    assert db.cleanup_passes(["L1"], FIGHT, "h1") == {"L1": {5: 3}}


def test_passes_are_unknown_until_a_full_count(ctx):
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(checkpoint_idx=6), NOW)
    db.save_cleanup_passes("L1", FIGHT, {5: [("R1", 1)]}, "h1", full=False)
    assert db.cleanup_passes(["L1"], FIGHT, "h1") == {}
    assert db.pass_pulls("L1", FIGHT) == (None, {5: {("R1", 1)}})


def test_a_full_count_with_new_points_starts_over(ctx):
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(checkpoint_idx=6), NOW)
    db.save_cleanup_passes("L1", FIGHT, {5: [("R1", 1), ("R1", 2)]}, "h1", full=True)
    db.save_cleanup_passes("L1", FIGHT, {5: [("R9", 1)]}, "h2", full=True)
    assert db.cleanup_passes(["L1"], FIGHT, "h2") == {"L1": {5: 1}}
    assert db.cleanup_passes(["L1"], FIGHT, "h1") == {}


def test_a_full_count_with_nothing_found_still_marks_the_fight_counted(ctx):
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(checkpoint_idx=6), NOW)
    db.save_cleanup_passes("L1", FIGHT, {}, "h1", full=True)
    assert db.cleanup_passes(["L1"], FIGHT, "h1") == {"L1": {}}

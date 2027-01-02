import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from bot.db import DraftConflict
from bot.solver_io import DraftError, build_signups, drop_units, fingerprint, import_draft, phase_positions
from conftest import NOW, SLOT, confirm, add_player, draft_for, fill_one_party

SOLVER_DIR = Path(__file__).resolve().parent.parent.parent / "raid-solver"


@pytest.fixture
def world(ctx, make_run):
    """A run with one full party's worth of players, all ticked on the same slot."""
    run = make_run()
    ids = fill_one_party(ctx, run, SLOT)
    return run, [str(i) for i in ids]


# ---------------------------------------------------------------- export shape

def test_export_has_the_shape_the_solver_reads(ctx, world):
    run, ids = world
    data, warnings = build_signups(ctx.db, run, ctx.cfg)
    assert warnings == []
    assert set(data) == {"version", "run", "fight", "slots", "players", "votes"} and data["votes"] == []
    assert data["run"] == {"name": "UWU week 1", "timezone": "America/New_York"}
    assert len(data["fight"]["checkpoints"]) == 20
    assert data["fight"]["checkpoints"][4] == {"index": 4, "phase": "P1", "name": "Enrage"}
    s = next(s for s in data["slots"] if s["id"] == SLOT)
    assert s == {"id": SLOT, "start": "2026-11-02T17:00:00-05:00", "minutes": 90}
    p = data["players"][0]
    assert set(p) == {"id", "name", "roles", "helper", "prog", "max_per_day", "max_per_run", "drop",
                      "unmatched_last_run", "available", "scores"}
    assert p["scores"] == {"reliability": 0.5, "consistency": 0.5, "skill": 0.5, "verified_prog": None,
                           "ready_prog": 0, "max_prog": 0, "drop_checkpoints": 0}   # no logs: claim stands
    assert p["id"] == "1" and p["roles"] == ["main_tank"] and p["available"] == [SLOT]
    assert p["drop"] == {"opt_in": False, "max_drop": 0}


def test_export_carries_checkpoint_tags_from_the_prog_point_file(ctx, world, monkeypatch):
    from bot import progscore
    run, ids = world
    before, _ = build_signups(ctx.db, run, ctx.cfg)
    doc = {"points": [{"idx": c["idx"], "phase": c["phase"], "name": c["name"],
                       "tags": ["enrage"] if c["idx"] == 4 else []} for c in ctx.db.checkpoints(run["fight_id"])]}
    monkeypatch.setattr(progscore, "load_doc", lambda cfg, fight: doc)
    data, _ = build_signups(ctx.db, run, ctx.cfg)
    assert data["fight"]["checkpoints"][4] == {"index": 4, "phase": "P1", "name": "Enrage", "tags": ["enrage"]}
    assert "tags" not in data["fight"]["checkpoints"][3]            # untagged points keep the old shape
    assert fingerprint(data) != fingerprint(before)                 # a new tag changes what the solver may do
    doc["points"].pop()                                             # file and checkpoints disagree: no tags at all
    assert all("tags" not in c for c in build_signups(ctx.db, run, ctx.cfg)[0]["fight"]["checkpoints"])


def test_export_is_deterministic_and_fingerprint_follows_the_data(ctx, world):
    run, ids = world
    a, _ = build_signups(ctx.db, run, ctx.cfg)
    b, _ = build_signups(ctx.db, run, ctx.cfg)
    assert fingerprint(a) == fingerprint(b)
    ctx.db.set_day_availability(run["id"], 1, "2026-11-02", [SLOT, "2026-11-02T18:30"])
    c, _ = build_signups(ctx.db, run, ctx.cfg)
    assert fingerprint(c) != fingerprint(a)
    ctx.db.upsert_player(1, "Player 1", prog_index=5, fight_id=1)
    d, _ = build_signups(ctx.db, run, ctx.cfg)
    assert fingerprint(d) != fingerprint(c)


def test_helper_grant_shows_up_in_the_export(ctx, world):
    run, ids = world
    ctx.db.grant_helper(1, 100, 3, 1, NOW)
    data, _ = build_signups(ctx.db, run, ctx.cfg)
    assert {p["id"]: p["helper"] for p in data["players"]}["3"] is True
    assert sum(p["helper"] for p in data["players"]) == 1


def test_players_without_roles_or_prog_are_left_out_with_a_warning(ctx, world):
    run, ids = world
    ctx.db.upsert_player(50, "No Profile")
    ctx.db.set_day_availability(run["id"], 50, "2026-11-02", [SLOT])
    data, warnings = build_signups(ctx.db, run, ctx.cfg)
    assert "50" not in {p["id"] for p in data["players"]}
    assert len(warnings) == 1 and "No Profile" in warnings[0]


def test_drop_distance_uses_phase_aware_units(ctx):
    cps = ctx.db.checkpoints(1)
    pos = phase_positions(cps, 3)
    assert pos[0] == 0 and pos[5] == 5 + 3 and pos[18] == 18 + 12       # +3 per phase crossed
    assert drop_units(pos, 11, 2) == 2          # P3 Gaols cleanup -> P3 Fresh: same phase
    assert drop_units(pos, 9, 1) == 4           # P3 Fresh -> P2 Enrage: crosses a phase boundary
    assert drop_units(pos, 1, 5) == 1           # cannot drop below checkpoint 0
    assert drop_units(pos, 7, 0) == 0


def test_opted_in_drop_is_exported_in_solver_units(ctx, make_run):
    run = make_run()
    add_player(ctx, run, 1, ["melee"], 9, [SLOT], drop=1)
    data, _ = build_signups(ctx.db, run, ctx.cfg)
    assert data["players"][0]["drop"] == {"opt_in": True, "max_drop": 4}


def test_unmatched_last_run_flag_comes_from_the_previous_run(ctx, make_run):
    old = make_run("Old", status="closed")
    ids = fill_one_party(ctx, old, SLOT)
    add_player(ctx, old, 99, ["melee"], 0, ["2026-11-02T20:00"])
    draft = draft_for(ctx, old, [str(i) for i in ids])
    import_draft(ctx.db, old, draft, ctx.cfg)
    confirm(ctx, old)
    new = make_run("New")
    add_player(ctx, new, 99, ["melee"], 0, [SLOT])
    add_player(ctx, new, 1, ["main_tank"], 0, [SLOT])
    flags = {p["id"]: p["unmatched_last_run"] for p in build_signups(ctx.db, new, ctx.cfg)[0]["players"]}
    assert flags == {"1": False, "99": True}


# ---------------------------------------------------------------- fingerprint

def test_fingerprint_ignores_key_order_and_whitespace():
    a = {"b": [1, 2], "a": {"y": 1, "x": 2}}
    b = json.loads(json.dumps({"a": {"x": 2, "y": 1}, "b": [1, 2]}, indent=4))
    assert fingerprint(a) == fingerprint(b)


@pytest.mark.skipif(not (SOLVER_DIR / "solve.py").exists(), reason="raid-solver not next to raid-bot")
def test_fingerprint_matches_the_solvers(ctx, world):
    sys.path.insert(0, str(SOLVER_DIR))
    try:
        import solve
    finally:
        sys.path.remove(str(SOLVER_DIR))
    data, _ = build_signups(ctx.db, world[0], ctx.cfg)
    assert fingerprint(data) == solve.fingerprint(data)
    assert fingerprint(data) == solve.fingerprint(json.loads(json.dumps(data, indent=1)))   # via the file


# ---------------------------------------------------------------- import

def test_import_accepts_a_matching_draft(ctx, world):
    run, ids = world
    s = import_draft(ctx.db, run, draft_for(ctx, run, ids), ctx.cfg)
    assert (s["parties"], s["slots"], s["seated"], s["no_party"]) == (1, 1, 8, 0)
    parties = ctx.db.parties(run["id"])
    assert len(parties) == 1 and parties[0]["status"] == "draft" and parties[0]["slot_key"] == SLOT
    assert len(ctx.db.party_members(parties[0]["id"])) == 8
    assert [(n["kind"], n["ref"]) for n in ctx.db.draft_notes(run["id"])] == [("slot", "2026-11-02T18:30")]


def test_import_twice_replaces_the_draft_instead_of_duplicating(ctx, world):
    run, ids = world
    draft = draft_for(ctx, run, ids)
    import_draft(ctx.db, run, draft, ctx.cfg)
    import_draft(ctx.db, run, draft, ctx.cfg)
    assert len(ctx.db.parties(run["id"])) == 1


def test_import_refuses_a_draft_when_signups_changed_after_export(ctx, world):
    run, ids = world
    draft = draft_for(ctx, run, ids)
    ctx.db.set_day_availability(run["id"], 8, "2026-11-02", [])            # someone untick their slot
    with pytest.raises(DraftError, match="different signups"):
        import_draft(ctx.db, run, draft, ctx.cfg)
    assert ctx.db.parties(run["id"]) == []


def test_import_refuses_when_a_profile_changed(ctx, world):
    run, ids = world
    draft = draft_for(ctx, run, ids)
    ctx.db.upsert_player(4, "Player 4", prog_index=9, fight_id=1)
    with pytest.raises(DraftError, match="different signups"):
        import_draft(ctx.db, run, draft, ctx.cfg)


def test_import_refuses_a_draft_for_another_run(ctx, world, make_run):
    run, ids = world
    draft = draft_for(ctx, run, ids)
    other = make_run("Other")
    with pytest.raises(DraftError, match="different signups"):
        import_draft(ctx.db, other, draft, ctx.cfg)


@pytest.mark.parametrize("mutate, message", [
    (lambda d: d.update(version=2), "Unsupported draft version"),
    (lambda d: d.pop("input_fingerprint"), "does not look like"),
    (lambda d: d["parties"][0].update(slot="2026-11-02T03:00"), "unknown slot"),
    (lambda d: d["parties"][0]["members"].pop(), "roles do not match"),
    (lambda d: d["parties"][0]["members"][0].update(role="melee"), "roles do not match"),
    (lambda d: d["parties"][0]["members"][0].update(player="12345"), "not in the current signups"),
    (lambda d: d["parties"][0]["members"][2].update(role="main_tank"), "roles do not match"),
    (lambda d: d["parties"][0]["target"].update(index=99), "bad target"),
    (lambda d: d["parties"].append(copy.deepcopy(d["parties"][0])), "appears twice"),
])
def test_import_refuses_drafts_that_break_the_signups(ctx, world, mutate, message):
    run, ids = world
    draft = draft_for(ctx, run, ids)
    mutate(draft)
    with pytest.raises(DraftError, match=message):
        import_draft(ctx.db, run, draft, ctx.cfg)
    assert ctx.db.parties(run["id"]) == []


def test_import_refuses_a_player_in_a_slot_they_did_not_tick(ctx, world):
    run, ids = world
    add_player(ctx, run, 60, ["main_tank"], 0, ["2026-11-02T20:00"])           # ticked another slot only
    draft = draft_for(ctx, run, ids)
    draft["input_fingerprint"] = fingerprint(build_signups(ctx.db, run, ctx.cfg)[0])
    draft["parties"][0]["members"][0]["player"] = "60"
    with pytest.raises(DraftError, match="did not tick"):
        import_draft(ctx.db, run, draft, ctx.cfg)


def test_import_will_not_overwrite_confirmed_parties(ctx, world):
    run, ids = world
    draft = draft_for(ctx, run, ids)
    import_draft(ctx.db, run, draft, ctx.cfg)
    with ctx.db.conn:
        ctx.db.conn.execute("UPDATE parties SET status = 'confirmed'")
    with pytest.raises(DraftConflict):
        import_draft(ctx.db, run, draft, ctx.cfg)


# ---------------------------------------------------------------- the real solver

@pytest.mark.skipif(not (SOLVER_DIR / "solve.py").exists(), reason="raid-solver not next to raid-bot")
def test_end_to_end_with_the_real_solver(ctx, world, tmp_path):
    """Export -> run raid-solver/solve.py as a subprocess -> import its draft."""
    run, ids = world
    data, _ = build_signups(ctx.db, run, ctx.cfg)
    signups = tmp_path / "signups.json"
    signups.write_text(json.dumps(data, indent=1))
    solver_cfg = json.loads((SOLVER_DIR / "config.json").read_text())
    solver_cfg["pass1"]["time_limit_s"] = 30
    solver_cfg["pass2"]["time_limit_s"] = 15
    cfg_path = tmp_path / "solver_config.json"
    cfg_path.write_text(json.dumps(solver_cfg))
    assert solver_cfg["phase_cross_cost"] == ctx.cfg["solver_phase_cross_cost"]   # the two configs must agree

    out = tmp_path / "draft.json"
    done = subprocess.run([sys.executable, str(SOLVER_DIR / "solve.py"), str(signups), "-o", str(out),
                           "--config", str(cfg_path)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    draft = json.loads(out.read_text())
    assert draft["input_fingerprint"] == fingerprint(data)

    summary = import_draft(ctx.db, run, draft, ctx.cfg)
    assert summary["parties"] == 1 and summary["seated"] == 8
    assert len(ctx.db.parties(run["id"])) == 1


# ---------------------------------------------------------------- prog trust

def lowered(ctx, uid=1, claim=9, shown=2, played=True):
    """Player uid claims `claim` (FFLogs confirms what the test inserts); with `played` they pulled the fight 3 days ago."""
    from datetime import timedelta
    from bot import progscore
    from bot.db import iso
    ctx.db.upsert_player(uid, f"Player {uid}", prog_index=claim, fight_id=1)
    cid = ctx.db.conn.execute(
        "INSERT INTO characters (discord_id, lodestone_id, name, world, fflogs_id, verified_utc) "
        "VALUES (?, ?, 'Char', 'Exodus', 900, 'x') RETURNING id", (str(uid), f"L{uid}")).fetchone()["id"]
    if played:
        ctx.db.upsert_progress(f"L{uid}", 1, {"last_played_utc": iso(NOW - timedelta(days=3))}, NOW)
    return cid, progscore.load_doc(ctx.cfg, ctx.db.fight(1))["encounter_id"], iso(NOW)


def test_export_carries_ready_and_max(ctx, world):
    run, ids = world
    data, _ = build_signups(ctx.db, run, ctx.cfg)
    assert all({"ready_prog", "max_prog"} <= set(p["scores"]) for p in data["players"])


def test_a_lowered_player_is_listed_and_the_fingerprint_does_not_move(ctx, world):
    run, ids = world
    cid, enc, now = lowered(ctx)
    before, warn0 = build_signups(ctx.db, run, ctx.cfg, now=NOW)
    assert not any(w.startswith("Trust:") for w in warn0)
    ctx.db.conn.execute("INSERT INTO prog_scores (character_id, encounter, state, updated_utc, confirmed_idx, confirmed_utc) "
                        "VALUES (?, ?, '{}', ?, 2, ?)", (cid, enc, now, now))
    ctx.db.conn.commit()
    data, warnings = build_signups(ctx.db, run, ctx.cfg, now=NOW)
    p1 = next(p for p in data["players"] if p["id"] == "1")
    assert p1["prog"] == 9 and p1["scores"]["ready_prog"] == 3 and p1["scores"]["max_prog"] == 9    # new: in grace
    note = next(w for w in warnings if w.startswith("Trust:"))
    assert "Player 1" in note and "medium trust" in note and "grace" in note
    assert fingerprint(data) == fingerprint(before)


def _lowered_to(ctx, shown, claim=9):
    cid, enc, now = lowered(ctx, claim=claim)
    _confirm(ctx, cid, enc, shown, NOW)


def _p1(ctx, run):
    data, warnings = build_signups(ctx.db, run, ctx.cfg, now=NOW)
    return next(p for p in data["players"] if p["id"] == "1"), data


def test_after_grace_medium_is_capped_two_past_the_logs(ctx, world):
    run, ids = world
    _lowered_to(ctx, 2)
    ctx.cfg["trust_grace_parties"] = 0
    p1, _ = _p1(ctx, run)
    assert (p1["scores"]["ready_prog"], p1["scores"]["max_prog"]) == (3, 4)


@pytest.mark.parametrize("hash_ok, expected", [(True, (5, 6)), (False, (7, 8))])
def test_counted_cleanup_passes_cap_the_export(ctx, world, hash_ok, expected):
    """Fixture UWU: Nails (5) is a cleanup. Logs at 6 with 1 pass counted under the current prog points: seated as
    progging Nails. Counted under other points: not counted, so seated as before."""
    from bot import cleanup_passes, progscore
    run, ids = world
    _lowered_to(ctx, 6)
    ctx.cfg["trust_grace_parties"] = 0
    doc = progscore.load_doc(ctx.cfg, ctx.db.fight(1))
    ctx.db.save_cleanup_passes("L1", 1, {5: [("R1", 1)]}, cleanup_passes.counted_with(doc) if hash_ok else "old",
                               full=True)
    p1, _ = _p1(ctx, run)
    assert (p1["scores"]["ready_prog"], p1["scores"]["max_prog"]) == expected


def test_high_trust_exports_a_cheaper_try(ctx, world):
    run, ids = world
    _lowered_to(ctx, 2)
    ctx.db.set_trust_override("1", 1, "high", "500", NOW)
    p1, data = _p1(ctx, run)
    assert p1["scores"]["unready_scale"] == 0.5
    assert all("unready_scale" not in p["scores"] for p in data["players"] if p["id"] != "1")


def test_without_fflogs_the_bot_parties_reach_counts(ctx, world, monkeypatch):
    run, ids = world
    ctx.db.upsert_player(1, "Player 1", prog_index=9, fight_id=1)
    from datetime import timedelta
    from bot.db import iso
    monkeypatch.setattr(ctx.db, "grace_inputs", lambda *a: {"1": {"parties": 3, "reported": False, "reached": 1}})
    monkeypatch.setattr(ctx.db, "last_party_end", lambda *a: {"1": iso(NOW - timedelta(days=3))})
    p1, _ = _p1(ctx, run)
    assert (p1["scores"]["ready_prog"], p1["scores"]["max_prog"]) == (2, 3)     # L = 1, medium, out of grace


def test_a_report_ends_grace_after_one_party(ctx, world, monkeypatch):
    run, ids = world
    _lowered_to(ctx, 2)
    monkeypatch.setattr(ctx.db, "grace_inputs", lambda *a: {"1": {"parties": 1, "reported": True, "reached": 2}})
    p1, _ = _p1(ctx, run)
    assert (p1["scores"]["ready_prog"], p1["scores"]["max_prog"]) == (3, 4)


def test_export_without_a_prog_point_file_has_no_trust_fields(ctx, world, monkeypatch):
    from bot import progscore
    run, ids = world

    def missing(cfg, fight):
        raise progscore.ProgPointError("no file")
    monkeypatch.setattr(progscore, "load_doc", missing)
    data, _ = build_signups(ctx.db, run, ctx.cfg)
    assert all("ready_prog" not in p["scores"] for p in data["players"])


@pytest.mark.skipif(not (SOLVER_DIR / "solve.py").exists(), reason="raid-solver is not next to raid-bot")
def test_end_to_end_with_trust_and_the_real_solver(ctx, world, tmp_path):
    """Player 1 claims 3 but FFLogs shows 0: alone that claim fits no party with the others (all at 0); low trust
    after grace seats them at 0, so the real solver fills the party, and their target stays within max_prog."""
    run, ids = world
    cid, enc, now = lowered(ctx, claim=3)
    ctx.db.conn.execute("INSERT INTO prog_scores (character_id, encounter, state, updated_utc, confirmed_idx, confirmed_utc) "
                        "VALUES (?, ?, '{}', ?, 0, ?)", (cid, enc, now, now))
    ctx.db.conn.commit()
    ctx.db.set_trust_override("1", 1, "low", "500", NOW)
    ctx.cfg["trust_grace_parties"] = 0
    data, _ = build_signups(ctx.db, run, ctx.cfg, now=NOW)
    p1 = next(p for p in data["players"] if p["id"] == "1")
    assert (p1["prog"], p1["scores"]["ready_prog"], p1["scores"]["max_prog"]) == (3, 0, 1)
    signups = tmp_path / "signups.json"
    signups.write_text(json.dumps(data))
    out = tmp_path / "draft.json"
    done = subprocess.run([sys.executable, str(SOLVER_DIR / "solve.py"), str(signups), "-o", str(out),
                           "--config", str(SOLVER_DIR / "config.json")], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    draft = json.loads(out.read_text())
    assert len(draft["parties"]) == 1 and draft["parties"][0]["target"]["index"] == 0
    summary = import_draft(ctx.db, run, draft, ctx.cfg)
    assert summary["parties"] == 1 and summary["seated"] == 8


def _confirm(ctx, cid, enc, idx, when):
    from bot.db import iso
    ctx.db.conn.execute("INSERT INTO prog_scores (character_id, encounter, state, updated_utc, confirmed_idx, confirmed_utc) "
                        "VALUES (?, ?, '{}', ?, ?, ?)", (cid, enc, iso(when), idx, iso(when)))
    ctx.db.conn.commit()


def test_a_scan_time_confirmation_is_not_a_sign_of_playing(ctx, world):
    """A veteran mirrored at their first scan (confirmed_utc = scan time) whose last kill was a year ago is rusty."""
    from datetime import timedelta
    from bot.db import iso
    run, ids = world
    cid, enc, _ = lowered(ctx, claim=2, played=False)
    _confirm(ctx, cid, enc, 2, NOW)
    ctx.db.upsert_progress("L1", 1, {"kills": 30, "cleared": 1, "last_kill_utc": iso(NOW - timedelta(days=400))}, NOW)
    data, _ = build_signups(ctx.db, run, ctx.cfg, now=NOW)
    p1 = next(p for p in data["players"] if p["id"] == "1")
    assert p1["scores"]["ready_prog"] == 1


def test_playing_after_the_snapshot_counts_as_playing_at_it(ctx, world):
    """The only date stored is after the export's as-of time: clamp it, do not drop it (no false momentum)."""
    from datetime import timedelta
    from bot.db import iso
    run, ids = world
    cid, enc, _ = lowered(ctx, claim=3, played=False)
    _confirm(ctx, cid, enc, 2, NOW + timedelta(days=1))
    ctx.db.upsert_progress("L1", 1, {"last_played_utc": iso(NOW + timedelta(days=1))}, NOW)
    data, _ = build_signups(ctx.db, run, ctx.cfg, now=NOW)
    p1 = next(p for p in data["players"] if p["id"] == "1")
    assert (p1["scores"]["ready_prog"], p1["scores"]["max_prog"]) == (3, 3)      # small gap, medium trust: the claim


@pytest.mark.skipif(not (SOLVER_DIR / "solve.py").exists(), reason="raid-solver is not next to raid-bot")
@pytest.mark.parametrize("claim,shown,override,ready,allowed", [
    (7, 5, None, 5, {5, 6}),          # medium trust sits at 5, may try 6; they picked 6 as the lowest: never below 5
    (9, 8, "low", 8, {8, 9}),         # low trust sits at 8, may try 9; 8 is also the lowest they picked
])
def test_trust_never_moves_the_lowest_checkpoint_a_player_picked(ctx, world, claim, shown, override, ready, allowed):
    """The lowest checkpoint is the one they picked at signup (here 1 below their claim), wherever trust seats them."""
    sys.path.insert(0, str(SOLVER_DIR))
    try:
        import solve
    finally:
        sys.path.remove(str(SOLVER_DIR))
    run, ids = world
    cid, enc, now = lowered(ctx, claim=claim)
    _confirm(ctx, cid, enc, shown, NOW)
    ctx.db.set_limits(run["id"], 1, ctx.cfg, drop_checkpoints=1)
    ctx.cfg["trust_grace_parties"] = 0                   # out of grace, so max is the table's, not the claim
    if override:
        ctx.db.set_trust_override("1", 1, override, "500", NOW)
    data, _ = build_signups(ctx.db, run, ctx.cfg, now=NOW)
    p1 = next(p for p in data["players"] if p["id"] == "1")
    assert p1["scores"]["ready_prog"] == ready and p1["scores"]["drop_checkpoints"] == 1
    cfg = json.loads((SOLVER_DIR / "config.json").read_text())
    assert set(solve.compatible_targets(p1, solve.Fight(data["fight"], cfg["phase_cross_cost"]), cfg)) == allowed


def test_renaming_the_event_after_an_export_does_not_make_its_draft_stale(ctx, make_run):
    from bot import run_edit
    run = make_run("Typo week 1")
    add_player(ctx, run, 1, ["melee"], 3, [SLOT])
    day = SLOT[:10]
    before, _ = build_signups(ctx.db, run, ctx.cfg, day)
    ctx.db.mark_exported(run["id"], day, NOW)
    ok, _ = run_edit.edit_details(ctx, run, "Fixed week 1", None)
    after, _ = build_signups(ctx.db, ctx.db.run(run["id"]), ctx.cfg, day)
    assert ok and fingerprint(after) == fingerprint(before)



def test_a_lowered_player_keeps_the_lowest_checkpoint_they_picked(ctx, world, monkeypatch):
    """Reports seat them one checkpoint lower; what they accepted at signup does not move with it."""
    run, _ = world
    ctx.db.upsert_player(1, "Player 1", prog_index=7, fight_id=1)
    ctx.db.set_limits(run["id"], 1, ctx.cfg, drop_checkpoints=2)                 # claims 7, accepts down to 5
    monkeypatch.setattr("bot.solver_io.demoted_players", lambda *a, **k: {"1": {"reporters": 2, "parties": 2}})
    data, _ = build_signups(ctx.db, run, ctx.cfg, now=NOW)
    p1 = next(p for p in data["players"] if p["id"] == "1")
    assert p1["prog"] == 6 and p1["prog"] - p1["scores"]["drop_checkpoints"] == 5

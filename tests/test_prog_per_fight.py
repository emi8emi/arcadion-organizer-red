"""Prog is per fight: a checkpoint picked in one fight's event never shows up in another fight's event."""
from bot import solver_io
from bot.views import AvailabilityView
from conftest import NOW, SLOT, add_player


def other_fight(ctx, run):
    """A four-checkpoint fight (so a prog from the run's 20-point fight is out of range there)."""
    with ctx.db.conn:
        fid = ctx.db.conn.execute("INSERT INTO fights (name, short_name) VALUES ('Small', 'SML') RETURNING id"
                                  ).fetchone()[0]
        for i in range(4):
            ctx.db.conn.execute("INSERT INTO checkpoints (fight_id, idx, phase, name) VALUES (?, ?, 'P1', ?)",
                                (fid, i, f"Point {i}"))
    return ctx.db.fight(fid)


def test_prog_picked_in_one_fight_is_not_the_prog_of_another(ctx, make_run):
    uwu = make_run("UWU")
    small = other_fight(ctx, uwu)
    other = make_run("Small", fight_id=small["id"])
    add_player(ctx, uwu, 1, ["melee"], 12, [SLOT])
    assert ctx.db.get_player("1", uwu["fight_id"])["prog_index"] == 12
    assert ctx.db.get_player("1", other["fight_id"])["prog_index"] is None
    assert ctx.db.get_player("1")["prog_index"] is None                  # no fight, no prog


def test_each_fight_keeps_its_own_prog(ctx, make_run):
    uwu = make_run("UWU")
    other = make_run("Small", fight_id=other_fight(ctx, uwu)["id"])
    add_player(ctx, uwu, 1, ["melee"], 12, [SLOT])
    add_player(ctx, other, 1, ["melee"], 2, [SLOT])
    assert ctx.db.get_player("1", uwu["fight_id"])["prog_index"] == 12
    assert ctx.db.get_player("1", other["fight_id"])["prog_index"] == 2


def test_the_other_events_export_is_not_broken_by_a_high_prog(ctx, make_run):
    uwu = make_run("UWU")
    other = make_run("Small", fight_id=other_fight(ctx, uwu)["id"])
    add_player(ctx, other, 1, ["melee"], 1, [SLOT], drop=1)
    add_player(ctx, uwu, 1, ["melee"], 12, [SLOT])
    ctx.db.take_snapshot(other["id"], SLOT[:10], ctx.cfg, NOW)
    data, _ = solver_io.build_signups(ctx.db, other, ctx.cfg, SLOT[:10])
    assert [p["prog"] for p in data["players"]] == [1]


def test_an_out_of_range_prog_in_an_old_snapshot_is_left_out_not_a_crash(ctx, make_run):
    uwu = make_run("UWU")
    other = make_run("Small", fight_id=other_fight(ctx, uwu)["id"])
    add_player(ctx, other, 1, ["melee"], 1, [SLOT], drop=1)
    ctx.db.take_snapshot(other["id"], SLOT[:10], ctx.cfg, NOW)
    ctx.db.conn.execute("UPDATE day_snapshots SET prog_index = 40 WHERE run_id = ?", (other["id"],))
    data, warnings = solver_io.build_signups(ctx.db, other, ctx.cfg, SLOT[:10])
    assert data["players"] == [] and any("prog" in w and "this fight" in w for w in warnings)


def test_the_signup_menu_shows_this_fights_prog(ctx, make_run):
    uwu = make_run("UWU")
    other = make_run("Small", fight_id=other_fight(ctx, uwu)["id"])
    add_player(ctx, uwu, 1, ["melee"], 2, [SLOT])                    # in range for both fights
    view = AvailabilityView(ctx, other, 1, "P1")
    assert not any(o.default for o in view.prog_select.options)
    assert "not set" in view.render()


def test_migration_gives_the_old_prog_to_the_fight_of_the_newest_event(unmigrated_url, tmp_path):
    import shutil
    import psycopg
    from conftest import dashboard_migrate as mig
    folder = tmp_path / "upto_0028"
    folder.mkdir()
    for f in mig.MIGRATIONS_DIR.glob("[0-9]*.sql"):
        if int(f.name[:4]) <= 28:
            shutil.copy(f, folder)
    with psycopg.connect(unmigrated_url, autocommit=True) as conn:
        mig.apply_migrations(conn, folder)
        conn.execute("INSERT INTO fights (id, name, short_name) VALUES (1, 'Big', 'B'), (2, 'Small', 'S')")
        conn.execute("INSERT INTO checkpoints (fight_id, idx, phase, name) SELECT 1, g, 'P', 'x' "
                     "FROM generate_series(0, 19) g")
        conn.execute("INSERT INTO checkpoints (fight_id, idx, phase, name) SELECT 2, g, 'P', 'x' "
                     "FROM generate_series(0, 3) g")
        for rid, fight in ((1, 1), (2, 2)):
            conn.execute("INSERT INTO runs (id, guild_id, name, fight_id, start_date, end_date, signup_deadline_utc, "
                         "status, created_by, created_utc) VALUES (?, '1', ?, ?, '2026-11-01', '2026-11-01', 'x', "
                         "'open', '1', 'x')".replace("?", "%s"), (rid, f"r{rid}", fight))
            conn.execute("INSERT INTO slots (id, run_id, slot_key, start_utc, minutes) VALUES (%s, %s, 'k', 'x', 90)",
                         (rid, rid))
        conn.execute("INSERT INTO players (discord_id, display_name, prog_index) VALUES "
                     "('1', 'A', 12), ('2', 'B', 2), ('3', 'C', 12)")
        # A ticked the big fight only; B ticked both (newest: small); C ticked the small one (12 is not a checkpoint)
        conn.execute("INSERT INTO availability (run_id, discord_id, slot_id) VALUES "
                     "(1, '1', 1), (1, '2', 1), (2, '2', 2), (2, '3', 2)")
        mig.apply_migrations(conn)
        rows = conn.execute("SELECT discord_id, fight_id, prog_index FROM player_prog ORDER BY discord_id").fetchall()
        assert rows == [("1", 1, 12), ("2", 2, 2)]

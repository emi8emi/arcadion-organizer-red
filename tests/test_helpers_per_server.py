"""Helper grants and support needs belong to one server: they are part of that server's solver input."""
from bot import helper_panel, solver_io
from conftest import NOW, SLOT, add_player


def test_a_grant_in_one_server_is_not_a_helper_in_another(ctx, make_run):
    a = make_run("A", guild_id=100)
    b = make_run("B", guild_id=200)
    add_player(ctx, a, 1, ["melee"], 3, [SLOT])
    add_player(ctx, b, 1, ["melee"], 3, [SLOT])
    ctx.db.grant_helper(1, 100, 1, 7, NOW)
    assert ctx.db.helper_ids(1, 100) == {"1"} and ctx.db.helper_ids(1, 200) == set()
    da, _ = solver_io.build_signups(ctx.db, a, ctx.cfg, SLOT[:10])
    db_, _ = solver_io.build_signups(ctx.db, b, ctx.cfg, SLOT[:10])
    assert da["players"][0]["helper"] is True and db_["players"][0]["helper"] is False


def test_support_needs_are_per_server(ctx, make_run):
    ctx.db.set_support_need(1, 100, 5, 2, True, 7, NOW)
    assert ctx.db.support_needs(1, 100) == {"5": {"helpers": 2, "required": True}}
    assert ctx.db.support_needs(1, 200) == {}
    assert ctx.db.clear_support_need(1, 200, 5) is False                    # another server can't clear it
    assert ctx.db.clear_support_need(1, 100, 5) is True


def test_the_helper_panel_only_lists_this_servers_grants(ctx, make_run):
    fight = ctx.db.fight(1)
    ctx.db.grant_helper(1, 100, 1, 7, NOW)
    assert "<@1>" in helper_panel.render(ctx, fight, 100)
    assert "<@1>" not in helper_panel.render(ctx, fight, 200)
    assert "was not a granted helper" in helper_panel.revoke(ctx, fight, 200, "1")
    assert ctx.db.helper_ids(1, 100) == {"1"}


def test_migration_keeps_each_grant_in_every_server_that_ran_the_fight(unmigrated_url, tmp_path):
    import shutil
    import psycopg
    from conftest import dashboard_migrate as mig
    folder = tmp_path / "upto_0029"
    folder.mkdir()
    for f in mig.MIGRATIONS_DIR.glob("[0-9]*.sql"):
        if int(f.name[:4]) <= 29:
            shutil.copy(f, folder)
    with psycopg.connect(unmigrated_url, autocommit=True) as conn:
        mig.apply_migrations(conn, folder)
        conn.execute("INSERT INTO fights (id, name, short_name) VALUES (1, 'F', 'F'), (2, 'G', 'G')")
        for rid, guild, fight in ((1, '100', 1), (2, '200', 1), (3, '300', 2)):
            conn.execute("INSERT INTO runs (id, guild_id, name, fight_id, start_date, end_date, signup_deadline_utc, "
                         "status, created_by, created_utc) VALUES (%s, %s, %s, %s, '2026-11-01', '2026-11-01', 'x', "
                         "'open', '1', 'x')", (rid, guild, f"r{rid}", fight))
        conn.execute("INSERT INTO helper_grants (fight_id, discord_id, granted_utc) VALUES (1, '7', 'x')")
        conn.execute("INSERT INTO support_needs (fight_id, discord_id, helpers, set_utc) VALUES (1, '8', 2, 'x')")
        mig.apply_migrations(conn)
        grants = conn.execute("SELECT guild_id, discord_id FROM server_helper_grants ORDER BY guild_id").fetchall()
        needs = conn.execute("SELECT guild_id, discord_id FROM server_support_needs ORDER BY guild_id").fetchall()
        assert grants == [("100", "7"), ("200", "7")] and needs == [("100", "8"), ("200", "8")]

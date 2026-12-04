"""Prog check: for one player and fight, what they selected, what FFLogs shows they reached, and what the solver
will expect of them. Read-only; organizers use it to see why someone is placed where they are."""
from . import characters as ch
from . import progscore
from .holdbacks import _name
from .services import checkpoint_label
from .votes import demoted_players, holdback_counts


def _encounter(ctx, fight):
    try:
        return progscore.load_doc(ctx.cfg, fight)["encounter_id"]
    except Exception:                                       # no prog point file: show every stored encounter
        return None


def reached_rows(ctx, player_id, fight):
    """[(character, prog_scores row or None)] for the player's verified characters. The row is the fight's encounter."""
    encounter = _encounter(ctx, fight)
    out = []
    for c in ch.list_characters(ctx.db, player_id):
        if encounter is not None:
            out.append((c, progscore.get_scores(ctx.db, c["id"], encounter)))
        else:
            rows = ctx.db.conn.execute("SELECT * FROM prog_scores WHERE character_id = ? ORDER BY encounter",
                                       (c["id"],)).fetchall()
            out.extend((c, r) for r in rows or [None])
    return out


def expected_prog(ctx, player_id, fight, claimed):
    """(prog the solver uses, why). Mirrors solver_io.build_signups: helpers are never demoted."""
    if claimed is None:
        return None, "no prog selected yet"
    helper = str(player_id) in ctx.db.helper_ids(fight["id"])
    demoted = demoted_players(ctx.db, ctx.cfg, ctx.now(), fight["id"]).get(str(player_id))
    if demoted and not helper and claimed > 0:
        return claimed - 1, (f"one checkpoint lower: {demoted['reporters']} players reported them in "
                             f"{demoted['parties']} part{'y' if demoted['parties'] == 1 else 'ies'}; back after "
                             f"{demoted['need']} clean parties ({demoted['clean']} so far), or dismiss the reports")
    return claimed, "helper, so never moved by reports" if helper and demoted else "as selected"


def report_lines(ctx, player_id, fight):
    cps = ctx.db.checkpoints(fight["id"])
    show = lambda idx: checkpoint_label(cps, idx) if idx is not None else "none"       # noqa: E731
    player = ctx.db.get_player(player_id)
    claimed = player["prog_index"] if player else None
    lines = [f"**{_name(ctx, player_id)}** · {fight['short_name'] or fight['name']}",
             f"Selected: {show(claimed)}"]
    best = None
    rows = reached_rows(ctx, player_id, fight)
    if not rows:
        lines.append("Reached (FFLogs): no verified character (/character add)")
    for char, row in rows:
        if row is None:
            lines.append(f"Reached (FFLogs) {ch.label(char)}: not scored yet (/debug score)")
            continue
        conf, latest = row["confirmed_idx"], row["latest_idx"]
        best = conf if best is None or (conf is not None and conf > best) else best
        lines.append(f"Reached (FFLogs) {ch.label(char)}: highest {show(conf)}"
                     + (f", latest run {show(latest)}" if latest != conf else ""))
    exp, why = expected_prog(ctx, player_id, fight, claimed)
    lines.append(f"Expected (what the solver uses): {show(exp)} ({why})")
    if claimed is not None and best is not None:
        lines.append("✅ Selected is within what FFLogs shows." if best >= claimed else
                     f"⚠ Selected is {claimed - best} checkpoint(s) above what FFLogs shows. Their claim is unverified.")
    elif claimed is not None:
        lines.append("ℹ Nothing from FFLogs to check the selection against.")
    mine = holdback_counts(ctx.db, ctx.cfg, ctx.now()).get(str(player_id), {})
    if mine:
        from .votes import HOLDBACK_REASONS
        lines.append("Reports: " + ", ".join(
            f"{HOLDBACK_REASONS[r][0].lower()} ×{c['others']}" + (" (+ themselves)" if c["self"] else "")
            for r, c in mine.items()) + " · /feedback player to read or dismiss them")
    needs = ctx.db.support_needs(fight["id"]).get(str(player_id))
    if needs:
        lines.append(f"Flagged for support: {needs['helpers']} supporter(s)" + (", required" if needs["required"] else ""))
    return lines

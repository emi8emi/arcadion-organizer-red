"""Prog check: for one player and fight, what they selected, what FFLogs shows they reached, and what the solver
will expect of them. Read-only; organizers use it to see why someone is placed where they are."""
from datetime import timedelta

from . import characters as ch
from . import progscore
from .holdbacks import _name
from .services import checkpoint_label
from .db import parse_iso
from .votes import demoted_players, holdback_counts, party_furthest, party_validation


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


def outage_line(ctx):
    """A warning line while FFLogs is failing (service_status), else None."""
    st = ctx.db.service_status("fflogs")
    if st and st["fail_since_utc"]:
        return (f"⚠ FFLogs has not been answering since {st['fail_since_utc'][:16].replace('T', ' ')} UTC "
                f"({st['last_error'] or 'no details'}). Reached prog is not updating.")
    return None


def age_days(ctx, iso_text):
    return (ctx.now() - parse_iso(iso_text)).total_seconds() / 86400 if iso_text else None


JOB_WORDS = {"register": "new character", "refresh": "weekly refresh", "party_end": "party that ended"}


def queued_lines(ctx, player_id, fight):
    """A warning per character with an FFLogs lookup still waiting: what is shown may change once it runs.
    Party-end lookups count only for the fight being looked at."""
    out = []
    for job in ctx.db.queued_prog_jobs_of_player(player_id):
        if job["reason"] == "party_end" and job["fight_id"] != fight["id"]:
            continue
        due = parse_iso(job["due_utc"])
        why = [JOB_WORDS.get(job["reason"], job["reason"])]
        if due > ctx.now():
            why.append(f"due in {max(1, round((due - ctx.now()).total_seconds() / 60))} min")
        if job["reason"] != "party_end":
            why.append(f"{job['ahead']} ahead in the queue")
        if job["attempts"]:
            why.append("retrying after an FFLogs error")
        out.append(f"⏳ FFLogs check queued for {job['name']} @ {job['world']} ({', '.join(why)}): "
                   "the FFLogs numbers below may still change.")
    return out


def map_lines(ctx, player_id):
    """The FFLogs prog map for a player, over the characters they have linked now: one line per fight."""
    from .prog_map import load_targets
    reach = ctx.db.player_reach(player_id)
    lines = ["FFLogs map:"]
    for t in load_targets(ctx):
        row = reach.get(t.fight_id)
        if row is not None and row["cleared"]:
            lines.append(f"{t.short}: cleared (×{row['kills']})")
        elif row is not None and row["checkpoint_idx"] is not None:
            pt = next((p for p in t.doc["points"] if p["idx"] == row["checkpoint_idx"]), None)
            where = f"{pt['phase']} · {pt['name']}" if pt else f"checkpoint {row['checkpoint_idx']}"
            pct = f"{row['best_boss_pct']:g}%" if row["best_boss_pct"] is not None else None
            when = (row["best_at_utc"] or "")[:10] or None
            extra = ", ".join(x for x in (pct, when) if x)
            link = (f" https://www.fflogs.com/reports/{row['best_report']}#fight={row['best_fight_id']}"
                    if row["best_report"] else "")
            lines.append(f"{t.short}: {where}" + (f" ({extra})" if extra else "") + link)
        else:
            lines.append(f"{t.short}: no logs")
    return lines


def report_lines(ctx, player_id, fight):
    cps = ctx.db.checkpoints(fight["id"])
    show = lambda idx: checkpoint_label(cps, idx) if idx is not None else "none"       # noqa: E731
    player = ctx.db.get_player(player_id)
    claimed = player["prog_index"] if player else None
    lines = [f"**{_name(ctx, player_id)}** · {fight['short_name'] or fight['name']}",
             f"Selected: {show(claimed)}"]
    best, stale = None, False
    outage = outage_line(ctx)
    if outage:
        lines.append(outage)
    lines += queued_lines(ctx, player_id, fight)
    rows = reached_rows(ctx, player_id, fight)
    if not rows:
        lines.append("Reached (FFLogs): no verified character (/character add)")
    for char, row in rows:
        if row is None:
            lines.append(f"Reached (FFLogs) {ch.label(char)}: not scored yet (/debug score)")
            continue
        conf, latest = row["confirmed_idx"], row["latest_idx"]
        best = conf if best is None or (conf is not None and conf > best) else best
        checked = max(filter(None, (row["latest_utc"], row["updated_utc"])), default=None)
        old = age_days(ctx, checked)
        is_stale = old is not None and old > ctx.cfg.get("fflogs_stale_days", 3)
        stale = stale or is_stale
        lines.append(f"Reached (FFLogs) {ch.label(char)}: highest {show(conf)}"
                     + (f", latest run {show(latest)}" if latest != conf else "")
                     + (f" · ⚠ stale, last checked {old:.0f} days ago" if is_stale else
                        f" · checked {checked[:10]}" if checked else ""))
    exp, why = expected_prog(ctx, player_id, fight, claimed)
    lines.append(f"Expected (what the solver uses): {show(exp)} ({why})")
    last = max(ctx.db.parties_ended_after(player_id, fight["id"], ""), default=None)
    far = party_furthest(ctx.db, last) if last else None
    if far:
        tag = {"mixed": "⚠ answers differ, not trusted", "single": "one answer, unchecked", "agreed": "players agree, unchecked"}
        lines.append(f"Their latest party: players reported furthest {show(far['idx'])} ({tag[far['trust']]})")
    val = party_validation(ctx.db, last) if last else None
    if val and val["status"] == "checked" and val["fflogs"] is not None:
        lines.append(f"Their latest party, by FFLogs: {show(val['fflogs'])} ({val['members'][0]} of {val['members'][1]} members checked)")
    if claimed is not None and best is not None and stale:
        lines.append("ℹ FFLogs data is stale, so the selection is unverified for now"
                     + (" (the latest party's player-reported progress is shown above)." if far else "."))
    elif claimed is not None and best is not None:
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
    map_ = map_lines(ctx, player_id)
    if len(map_) > 1:
        lines += map_
    return lines

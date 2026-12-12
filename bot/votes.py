"""Ratings of a party and feedback about its players: who may send them, what the solver is told, aggregates.

Players rate the party as a whole (like / dislike) and may send feedback that names players, with a category.
Compatibility for the solver is built from three sources, all per directed pair (voter -> player):
  * the old per-player votes (still read until they expire; no new ones are made),
  * a like or dislike *inferred* from a voter's party ratings: how much better (or worse) they rate parties that
    contain the player than parties that do not, shrunk towards 0 when there is little data,
  * tagged feedback: a dislike whose weight depends on the category (toxicity counts more than lateness).

Privacy: nothing here is shown to other players. Organizers get totals and anonymised notes (/feedback). The
solver export does contain from/to entries, because the solver reads them.
"""
from collections import Counter, defaultdict
from datetime import timedelta

from .db import iso, parse_iso

# category -> (label, default compatibility weight); cfg["feedback_weights"] overrides the weights
FEEDBACK_CATEGORIES = {"toxic": ("Toxic or hostile behaviour", 1.0),
                       "communication": ("Poor communication", 0.5),
                       "late_no_show": ("Late or no-show", 0.2),
                       "performance": ("Mechanics or performance", 0.0),
                       "other": ("Something else", 0.0)}
# Held-back reports: (label, score axis it feeds). Anyone in a party may say who held it back, themselves included.
HOLDBACK_REASONS = {"not_ready": ("Not ready (didn't know the fight)", "skill"),
                    "tired": ("Tired / not focused", "consistency"),
                    "late_noshow": ("Late, left early or no-show", "reliability"),
                    "needed_helpers": ("Needed more helpers", "skill"),
                    "early_wipes": ("Caused a lot of early wipes", "skill"),
                    "other": ("Something else", None)}
SUPPORT_REASONS = ("not_ready", "needed_helpers", "early_wipes")    # what could mean "put them with more helpers"
HOLDBACK_STEP, HOLDBACK_CAPS = 0.1, {"skill": 0.35, "consistency": 0.3, "reliability": 0.3}
PARTY_RATINGS = ("like", "dislike")
MAX_NOTE = 800
LIKE_CAP, DISLIKE_CAP = 1.0, 3.0     # largest weight one exported entry can carry


def slot_end(row):
    """UTC end of a slot: its start plus the actual length if it ended early, else the scheduled length."""
    minutes = row["actual_minutes"] if row["actual_minutes"] else row["minutes"]
    return parse_iso(row["start_utc"]) + timedelta(minutes=minutes)


def _col(row, name):
    return row[name] if name in row.keys() else None


def expected_end(row):
    """When the party ends by itself: its "We started" time plus the slot's length when it was pressed (even past
    the slot's end), else the slot's end."""
    started = _col(row, "started_utc")
    if not started:
        return slot_end(row)
    return parse_iso(started) + timedelta(minutes=row["actual_minutes"] or row["minutes"])


def party_end(row):
    """When ratings open: the moment the party was marked ended if it was (never later than its automatic end),
    else its automatic end. Rows without an `ended_utc` column count as not ended."""
    ended = _col(row, "ended_utc")
    return min(parse_iso(ended), expected_end(row)) if ended else expected_end(row)


def cleanup_days(db, cfg, guild_id):
    """After how many days a party's thread is deleted on this server (/settings thread_cleanup_days); 0 = never."""
    own = db.guild_cleanup_days(guild_id)
    return int(cfg.get("thread_cleanup_days", 2) if own is None else own)


def run_cleanup_days(db, cfg, run_id):
    run = db.run(run_id)
    return cleanup_days(db, cfg, run["guild_id"]) if run else 0


def thread_gone(row):
    """When the party's thread was deleted (cleanup or /debug cleanup), or None. Rows without the column: None."""
    gone = row["thread_gone_utc"] if "thread_gone_utc" in row.keys() else None
    return parse_iso(gone) if gone else None


def window_closes(row, cfg, days=0):
    """Ratings close when the party's thread is deleted (`days` after the party ended, or earlier if it was deleted
    early), or `vote_window_hours` after it when threads are kept (days = 0)."""
    if days:
        closes = party_end(row) + timedelta(days=days)
    else:
        closes = party_end(row) + timedelta(hours=cfg["vote_window_hours"])
    gone = thread_gone(row)
    return min(closes, gone) if gone else closes


def rating_open(row, cfg, now, days=0):
    """The party has ended and the rating window after it is still open."""
    gone = thread_gone(row)
    return party_end(row) <= now <= window_closes(row, cfg, days) and not (gone and now >= gone)


def time_reason(row, cfg, now, days=0):
    """Why ratings are closed for this party right now, or '' when they are open."""
    if now < party_end(row):
        return "That party has not ended yet. Ratings open when it does."
    if now > window_closes(row, cfg, days) or (thread_gone(row) and now >= thread_gone(row)):
        if thread_gone(row):
            return "The rating window closed when the party's thread was deleted."
        if days:
            return f"The rating window closed when the party's thread was deleted, {days} days after the party ended."
        return f"The rating window closed {cfg['vote_window_hours']} hours after the slot ended."
    return ""


def feedback_weight(cfg, category):
    """How strongly a feedback category counts as a dislike towards the player named."""
    return float((cfg.get("feedback_weights") or {}).get(category, FEEDBACK_CATEGORIES[category][1]))


def check_rater(db, cfg, now, voter_id, party_id):
    """(party, '') when `voter_id` may rate this party now, else (None, reason)."""
    party = db.party(party_id)
    if party is None or party["status"] not in ("confirmed", "done"):
        return None, "That party is not confirmed."
    if str(voter_id) not in {m["discord_id"] for m in db.party_members(party_id)}:
        return None, "You were not in that party."
    why = time_reason(party, cfg, now, run_cleanup_days(db, cfg, party["run_id"]))
    return (None, why) if why else (party, "")


def cast_party_rating(ctx, voter_id, party_id, vote):
    """Store a rating of the whole party if allowed. Returns (ok, message)."""
    if vote not in PARTY_RATINGS:
        return False, "That is not a rating."
    party, why = check_rater(ctx.db, ctx.cfg, ctx.now(), voter_id, party_id)
    if party is None:
        return False, why
    ctx.db.add_party_rating(party, voter_id, vote, ctx.now())
    return True, ""


def submit_feedback(ctx, reporter_id, party_id, targets, category, note=""):
    """Save this reporter's feedback of one category for a party: one row per player named (or one row naming
    nobody). It replaces their earlier feedback of the same category for the party; other categories stay.
    Returns (ok, message)."""
    if category not in FEEDBACK_CATEGORIES:
        return False, "Pick what happened."
    party, why = check_rater(ctx.db, ctx.cfg, ctx.now(), reporter_id, party_id)
    if party is None:
        return False, why
    members = {m["discord_id"] for m in ctx.db.party_members(party_id)}
    targets = sorted({str(t) for t in targets})
    if str(reporter_id) in targets:
        return False, "You cannot send feedback about yourself."
    if any(t not in members for t in targets):
        return False, "That player was not in your party."
    note = (note or "").strip()[:MAX_NOTE]
    ctx.db.replace_party_feedback(party, reporter_id, category, [(t, note) for t in targets or [None]], ctx.now())
    return True, ""


def rateable_parties(ctx, user_id):
    """Approved parties of this player whose slot has ended and whose rating window is open, newest first."""
    now = ctx.now()
    out, days = [], {}
    for p in ctx.db.member_parties(user_id):
        if party_end(p) > now:                                  # cheap check first: no setting lookup needed
            continue
        if p["run_id"] not in days:
            days[p["run_id"]] = run_cleanup_days(ctx.db, ctx.cfg, p["run_id"])
        if rating_open(p, ctx.cfg, now, days[p["run_id"]]) and len(ctx.db.party_members(p["party_id"])) > 1:
            out.append(p)
    return out


def inferred_scores(db, cfg, as_of, since):
    """{(voter, target): score in (-1, 1)} inferred from party ratings.

    For each voter and each player seen in their rated parties: how much better they rated the parties that
    had the player than the ones that did not ((mean with - mean without) / 2, likes +1 and dislikes -1),
    times n / (n + compat_prior) where n combines both sample sizes, so thin data stays near 0. Needs
    `compat_min_parties` rated parties together and at least one without. Someone who rates every party
    the same way, or who only ever played with the same people, gets 0: nothing can be told apart.
    """
    ratings = db.latest_party_ratings(as_of, since)
    members = db.party_member_ids({r["party_id"] for r in ratings})
    by_voter = defaultdict(list)                                  # voter -> [(score, members of that party)]
    for r in ratings:
        by_voter[r["voter_id"]].append((1 if r["vote"] == "like" else -1, set(members.get(r["party_id"], ()))))
    out = {}
    for voter, rated in by_voter.items():
        rated = [(s, m) for s, m in rated if voter in m]
        for target in sorted(set().union(*(m for _, m in rated)) - {voter}):
            with_ = [s for s, m in rated if target in m]
            without = [s for s, m in rated if target not in m]
            if len(with_) < cfg["compat_min_parties"] or not without:
                continue
            diff = (sum(with_) / len(with_) - sum(without) / len(without)) / 2
            n = len(with_) * len(without) / (len(with_) + len(without))
            score = diff * n / (n + cfg["compat_prior"])
            if abs(score) >= 0.05:
                out[(voter, target)] = score
    return out


def tag_penalties(db, cfg, as_of, since):
    """{(reporter, target): total weight} of tagged feedback, fading linearly to 0 over `vote_expiry_days`."""
    span = timedelta(days=cfg["vote_expiry_days"])
    out = defaultdict(float)
    for r in db.feedback_rows(as_of, since):
        if r["target_id"] is None:
            continue
        fade = max(0.0, 1 - (as_of - parse_iso(r["created_utc"])) / span)
        out[(r["reporter_id"], r["target_id"])] += feedback_weight(cfg, r["category"]) * fade
    return out


def votes_for_export(db, cfg, player_ids, as_of):
    """The solver's "votes" list: {"from", "to", "vote": like|dislike, "weight"?} per directed pair.

    Each pair's net score adds the old per-player vote (+1 / -1), the inferred score from party ratings and
    minus the tagged-feedback penalties. The sign picks like or dislike; "weight" is the size (a like is capped
    at 1, a dislike at 3) and is left out when it is exactly 1, so data without ratings or feedback exports
    exactly as before. Votes older than `vote_expiry_days` before `as_of` are dropped, and so is any pair where
    one side is not in this export. Everything is read as of `as_of`. Sorted by player id, so the same data
    always gives the same list.
    """
    if not cfg.get("export_votes"):                               # like/dislike compatibility is parked for now
        return []
    ids = {str(i) for i in player_ids}
    since = as_of - timedelta(days=cfg["vote_expiry_days"])
    net = defaultdict(float)
    for r in db.latest_votes(as_of, since):
        if r["vote"] != "neutral":
            net[(r["voter_id"], r["target_id"])] += 1 if r["vote"] == "like" else -1
    for pair, score in inferred_scores(db, cfg, as_of, since).items():
        net[pair] += score
    for pair, penalty in tag_penalties(db, cfg, as_of, since).items():
        net[pair] -= penalty
    key = lambda x: (len(x), x)                                   # noqa: E731  (same order as the export's players)
    out = []
    for (voter, target), score in sorted(net.items(), key=lambda kv: (key(kv[0][0]), key(kv[0][1]))):
        if voter not in ids or target not in ids or abs(score) < 0.05:
            continue
        weight = round(min(abs(score), LIKE_CAP if score > 0 else DISLIKE_CAP), 2)
        entry = {"from": voter, "to": target, "vote": "like" if score > 0 else "dislike"}
        if weight != 1:
            entry["weight"] = weight
        out.append(entry)
    return out


def summary_counts(db, cfg, now):
    """{player_id: (likes, dislikes)} received, from current non-neutral votes inside the expiry window."""
    since = now - timedelta(days=cfg["vote_expiry_days"])
    counts = {}
    for r in db.latest_votes(now, since):
        if r["vote"] == "neutral":
            continue
        likes, dislikes = counts.get(r["target_id"], (0, 0))
        counts[r["target_id"]] = (likes + (r["vote"] == "like"), dislikes + (r["vote"] == "dislike"))
    return counts




def party_rating_counts(db, cfg, now):
    """{player_id: (likes, dislikes)}: how many current party ratings were like / dislike for parties the player
    was in, inside the expiry window. The player's own rating does not count."""
    since = now - timedelta(days=cfg["vote_expiry_days"])
    ratings = db.latest_party_ratings(now, since)
    members = db.party_member_ids({r["party_id"] for r in ratings})
    counts = {}
    for r in ratings:
        for pid in members.get(r["party_id"], ()):
            if pid == r["voter_id"]:
                continue
            likes, dislikes = counts.get(pid, (0, 0))
            counts[pid] = (likes + (r["vote"] == "like"), dislikes + (r["vote"] == "dislike"))
    return counts


def feedback_counts(db, cfg, now):
    """{player_id: {category: number of different reporters}}, and the number of general reports that name nobody."""
    since = now - timedelta(days=cfg["vote_expiry_days"])
    who = defaultdict(lambda: defaultdict(set))
    general = 0
    for r in db.feedback_rows(now, since):
        if r["target_id"] is None:
            general += 1
        else:
            who[r["target_id"]][r["category"]].add(r["reporter_id"])
    return {t: {c: len(rs) for c, rs in cats.items()} for t, cats in who.items()}, general


# ---------------------------------------------------------------- held-back reports

def submit_holdbacks(ctx, reporter_id, party_id, targets, reason, note=""):
    """Save this reporter's "held back" reports for a party: one per player named (themselves allowed). A player named
    again replaces the earlier report. Returns (ok, message)."""
    if reason not in HOLDBACK_REASONS:
        return False, "Pick what fell short."
    party, why = check_rater(ctx.db, ctx.cfg, ctx.now(), reporter_id, party_id)
    if party is None:
        return False, why
    members = {m["discord_id"] for m in ctx.db.party_members(party_id)}
    targets = sorted({str(t) for t in targets})
    if not targets:
        return False, "Pick who fell short."
    if any(t not in members for t in targets):
        return False, "That player was not in your party."
    note = (note or "").strip()[:MAX_NOTE]
    ctx.db.replace_holdbacks(party, reporter_id, [(t, reason, note) for t in targets], ctx.now())
    return True, ""


def submit_nobody(ctx, reporter_id, party_id):
    """'Yes, it did': clears this reporter's reports for the party and records that they answered."""
    party, why = check_rater(ctx.db, ctx.cfg, ctx.now(), reporter_id, party_id)
    if party is None:
        return False, why
    ctx.db.clear_holdbacks(party, reporter_id, ctx.now())
    return True, ""


def _fade(cfg, as_of, created):
    days = cfg["vote_expiry_days"]
    age = (as_of - parse_iso(created)).total_seconds() / 86400
    return max(0.0, 1 - age / days) if days else 1.0


def holdback_counts(db, cfg, now):
    """{target: {reason: {"others": different other reporters, "self": reported themselves}}} for live reports
    inside the expiry window. Dismissed reports are left out."""
    since = now - timedelta(days=cfg["vote_expiry_days"])
    who = defaultdict(lambda: defaultdict(lambda: {"others": set(), "self": False}))
    for r in db.holdback_rows(now, since):
        slot = who[r["target_id"]][r["reason"]]
        if r["reporter_id"] == r["target_id"]:
            slot["self"] = True
        else:
            slot["others"].add(r["reporter_id"])
    return {t: {rs: {"others": len(v["others"]), "self": v["self"]} for rs, v in reasons.items()}
            for t, reasons in who.items()}


def holdback_penalties(db, cfg, as_of):
    """{target: {"skill"|"consistency"|"reliability": penalty 0..cap}} to subtract from the neutral score.

    Only reports from OTHER players count (a self-report never lowers your own score), a player needs reports from
    at least `holdback_min_reporters` different players first, each report counts its reason's weight, fading
    linearly to nothing over `vote_expiry_days`, and dismissed reports are ignored."""
    since = as_of - timedelta(days=cfg["vote_expiry_days"])
    weights = cfg.get("holdback_weights") or {}
    rows = [r for r in db.holdback_rows(as_of, since) if r["reporter_id"] != r["target_id"]]
    reporters = defaultdict(set)
    for r in rows:
        reporters[r["target_id"]].add(r["reporter_id"])
    raw = defaultdict(lambda: defaultdict(float))
    for r in rows:
        axis = HOLDBACK_REASONS[r["reason"]][1]
        if axis and len(reporters[r["target_id"]]) >= cfg.get("holdback_min_reporters", 2):
            raw[r["target_id"]][axis] += float(weights.get(r["reason"], 0)) * _fade(cfg, as_of, r["created_utc"])
    return {t: {a: round(min(HOLDBACK_CAPS[a], HOLDBACK_STEP * v), 3) for a, v in axes.items() if v > 0}
            for t, axes in raw.items()}


def support_suggestions(db, cfg, now):
    """{player_id: (other reporters, reported themselves)} for players the hub may suggest flagging as needing support:
    enough different other players named them for a support reason, or they said so themselves."""
    need = cfg.get("holdback_suggest_reporters", 2)
    out = {}
    for t, reasons in holdback_counts(db, cfg, now).items():
        others, mine = set(), False
        since = now - timedelta(days=cfg["vote_expiry_days"])
        for r in db.holdback_rows(now, since):
            if r["target_id"] == t and r["reason"] in SUPPORT_REASONS:
                if r["reporter_id"] == t:
                    mine = True
                else:
                    others.add(r["reporter_id"])
        if mine or len(others) >= need:
            out[t] = (len(others), mine)
    return out


def demoted_players(db, cfg, as_of, fight_id):
    """{player_id: {"reporters": n, "parties": n}} for players the export places one checkpoint below the prog they chose.

    A player is demoted when, for this fight, different OTHER players reported them for a `demote_reasons` reason
    (not ready / early wipes: the mechanics, before the goal) in one party (`demote_one_party_reporters`) or in several
    parties (`demote_multi_party_reporters` in each of `demote_multi_party_count`). Dismissed reports do not count.
    They go back to their chosen prog after `demote_recover_parties` parties of this fight that ended after the last
    such report, which got no such report."""
    since = as_of - timedelta(days=cfg["vote_expiry_days"])
    reasons = set(cfg.get("demote_reasons") or [])
    rows = [r for r in db.holdback_rows(as_of, since) if r["fight_id"] == fight_id and r["reason"] in reasons
            and r["reporter_id"] != r["target_id"]]
    by_target = defaultdict(lambda: defaultdict(set))
    last = {}
    for r in rows:
        by_target[r["target_id"]][r["party_id"] if r["party_id"] is not None else f"gone{r['id']}"].add(r["reporter_id"])
        last[r["target_id"]] = max(last.get(r["target_id"], ""), r["created_utc"])
    out = {}
    one, many, parties_needed = (cfg.get("demote_one_party_reporters", 4), cfg.get("demote_multi_party_reporters", 2),
                                 cfg.get("demote_multi_party_count", 2))
    for target, parties in by_target.items():
        big = sum(1 for who in parties.values() if len(who) >= many)
        if not (any(len(who) >= one for who in parties.values()) or big >= parties_needed):
            continue
        flagged = set(parties)
        clean = [p for p in db.parties_ended_after(target, fight_id, last[target], iso(as_of)) if p not in flagged]
        if len(clean) >= cfg.get("demote_recover_parties", 2):
            continue
        out[target] = {"reporters": len(set().union(*parties.values())), "parties": len(parties), "clean": len(clean),
                       "need": cfg.get("demote_recover_parties", 2)}
    return out


def party_furthest(db, party_id):
    """What the party's players say was the furthest checkpoint they reached, and how far to trust it.

    Returns None without answers, else {"idx": most common answer (a tie goes to the lower checkpoint), "counts":
    {idx: n}, "trust": "mixed" | "single" | "agreed"}. Players' answers are never validated against FFLogs yet, so even
    "agreed" is only a claim; "mixed" (the answers differ) is the one to look at when checking for misuse."""
    answers = db.reached_idx_answers(party_id)
    if not answers:
        return None
    counts = dict(sorted(Counter(answers).items()))
    top = max(counts.values())
    idx = min(i for i, n in counts.items() if n == top)
    trust = "mixed" if len(counts) > 1 else ("single" if len(answers) == 1 else "agreed")
    return {"idx": idx, "counts": counts, "trust": trust}


def submit_furthest(ctx, reporter_id, party_id, idx):
    """Save this player's answer to "how far did the party get?" (a checkpoint of the party's fight)."""
    party, why = check_rater(ctx.db, ctx.cfg, ctx.now(), reporter_id, party_id)
    if party is None:
        return False, why
    fight = ctx.db.run(party["run_id"])["fight_id"]
    if int(idx) not in {c["idx"] for c in ctx.db.checkpoints(fight)}:
        return False, "That checkpoint is not part of this fight."
    ctx.db.set_reached_idx(party, reporter_id, idx, ctx.now())
    if party["target_idx"] is not None:                                     # the dashboard's 🎯 line
        ctx.db.set_reached_target(party, reporter_id, int(idx) >= party["target_idx"], ctx.now())
    return True, ""


def party_validation(db, party_id):
    """FFLogs' view of how far the party got next to what the players said, or None before FFLogs was checked.

    {"status": "checked" | "no_logs", "fflogs": idx | None, "members": (checked, total), "players": party_furthest or None,
     "verdict": "match" | "players_higher" | "players_lower" | "unchecked", "answers": {idx: "ok" | "high" | "low"}}.
    A player answer above FFLogs is the one to watch for misuse; an answer below it is just modest or unsure."""
    row = db.party_fflogs(party_id)
    if row is None:
        return None
    players = party_furthest(db, party_id)
    out = {"status": row["status"], "fflogs": row["reached_idx"], "members": (row["members_checked"], row["members_total"]),
           "players": players, "verdict": "unchecked", "answers": {}}
    if row["reached_idx"] is not None:
        mark = lambda i: "ok" if i == row["reached_idx"] else ("high" if i > row["reached_idx"] else "low")   # noqa: E731
        out["answers"] = {i: mark(i) for i in (players["counts"] if players else {})}
        if players:
            out["verdict"] = {"ok": "match", "high": "players_higher", "low": "players_lower"}[mark(players["idx"])]
    return out

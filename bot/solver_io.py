"""Hand-off to raid-solver: export current signups, import a finished draft.

The export is the exact JSON that raid-solver/solve.py reads (see gen_fake.py there).
The solver stamps its draft with a fingerprint of that input. On import we rebuild the
signups from the database, fingerprint them the same way and refuse the draft if the two
differ, so a draft made from outdated signups can never be applied.
"""
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import no_party, progscore, scores, trust
from .db import parse_iso, split_roles
from .config import ROLES
from .votes import demoted_players, votes_for_export

EXPORT_VERSION = 1
# Warnings that start like this are notes about the export, not players who were left out.
NOT_COUNTED = "Not counted:"
TRUST_NOTE = "Trust:"                  # a player trust seats below their claim (see bot/trust.py)
NOTE_PREFIXES = ("Snapshot taken late", NOT_COUNTED, TRUST_NOTE)


def _cp_name(checkpoints_by_idx, idx):
    from .services import checkpoint_name
    return checkpoint_name(list(checkpoints_by_idx.values()), idx)


def is_note(warning):
    return warning.startswith(NOTE_PREFIXES)


class DraftError(Exception):
    """The draft file cannot be applied; the message is shown to the organizer."""


def fingerprint(obj):
    """Same recipe as solve.py: SHA-256 of canonical JSON, so key order and whitespace never matter.
    `players[].scores` are left out (passive measures must not make a draft stale), as in the solver."""
    if isinstance(obj, dict) and isinstance(obj.get("players"), list):
        obj = {**obj, "players": [{k: v for k, v in p.items() if k != "scores"} for p in obj["players"]]}
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def phase_positions(checkpoints, cross_cost):
    """Checkpoint idx -> position on the solver's line (moving into a later phase costs cross_cost extra)."""
    phases = []
    for c in checkpoints:
        if c["phase"] not in phases:
            phases.append(c["phase"])
    return {c["idx"]: c["idx"] + cross_cost * phases.index(c["phase"]) for c in checkpoints}


def drop_units(pos, prog, n_checkpoints):
    """'OK with N checkpoints below my prog' -> the solver's distance units for that player."""
    if n_checkpoints <= 0:
        return 0
    return abs(pos[prog] - pos[max(prog - n_checkpoints, 0)])


def _export_name(db, run, day):
    """The event's name as the day was first exported (a rename since must not make its draft stale)."""
    row = db.run_day(run["id"], day) if day else None
    return (row["export_name"] if row is not None and row["export_name"] else None) or run["name"]


def _player_sort_key(discord_id):
    return (len(discord_id), discord_id)


def export_checkpoints(cfg, fight, checkpoints):
    """The fight's checkpoints for the solver. A point with tags in the prog point file carries them (`enrage` lets
    the solver bump a player from it into the next phase); untagged points, and fights without a file that matches
    the checkpoints, keep the plain {index, phase, name}."""
    from . import progscore
    try:
        doc = progscore.load_doc(cfg, fight)
        tags = {p["idx"]: p.get("tags") or [] for p in doc["points"]} if progscore.checkpoints_match_rows(
            checkpoints, doc) else {}
    except progscore.ProgPointError:
        tags = {}
    out = []
    for c in checkpoints:
        row = {"index": c["idx"], "phase": c["phase"], "name": c["name"]}
        if tags.get(c["idx"]):
            row["tags"] = list(tags[c["idx"]])
        out.append(row)
    return out


def build_signups(db, run, cfg, day=None, now=None, extra_helpers=()):
    """Current signups for `run` as solver input. Returns (data, warnings).

    With `day` ('2026-11-02') only that day's slots and the players who ticked them are exported, and two
    things carry over from earlier days of the same run, so the solver needs no change:
    * each player's max_per_run drops by the parties they already have on earlier days (players with none
      left are left out and listed in `warnings`);
    * "unmatched last run" also looks at the latest earlier day that has approved (confirmed) parties; an
    earlier day that still has an unapproved draft is listed in `warnings` instead.

    The "votes" list holds each player pair's current like or dislike (see votes.votes_for_export). Votes
    are read as of the day's snapshot time, so a vote cast after the cutoff does not change the export;
    for a day without a snapshot (forced export of an open day) and for the whole-run export it is `now`.

    Deterministic: for a snapshotted day nothing depends on the clock, so the same database state always
    gives the same fingerprint. Players who ticked slots but have no roles or prog yet are
    left out and listed in `warnings`.
    """
    tz = ZoneInfo(cfg["timezone"])
    now = now or datetime.now(timezone.utc)
    checkpoints = db.checkpoints(run["fight_id"])
    pos = phase_positions(checkpoints, cfg["solver_phase_cross_cost"])
    helpers = db.helper_ids(run["fight_id"], run["guild_id"]) | {str(d) for d in extra_helpers}     # grants + holders of the helper role
    needs = db.support_needs(run["fight_id"], run["guild_id"])
    picks_on = db.support_picks_on(run["fight_id"], run["guild_id"])       # who each helper would like to support
    picks, ignored = db.support_picks(run["fight_id"], run["guild_id"]), db.ignored_pickers(run["fight_id"], run["guild_id"])
    unmatched = db.previous_unmatched(run, day)
    played = db.played_counts(run["id"], day) if day else {}

    slot_rows = [s for s in db.run_slots(run["id"]) if day is None or s["slot_key"][:10] == day]
    keys_in_scope = {s["slot_key"] for s in slot_rows}
    slots = [{"id": s["slot_key"],
              "start": parse_iso(s["start_utc"]).astimezone(tz).isoformat(),
              "minutes": s["minutes"]} for s in slot_rows]

    ticks = {}
    day_row = db.run_day(run["id"], day) if day else None
    snap = db.snapshot_rows(run["id"], day) if day_row and day_row["snapshot_utc"] else {}
    for r in db.tick_rows(run["id"], snapshots=day is not None):
        if r["slot_key"] not in keys_in_scope:
            continue
        ticks.setdefault(r["discord_id"], {"row": r, "keys": []})["keys"].append(r["slot_key"])

    as_of = parse_iso(day_row["snapshot_utc"]) if day_row and day_row["snapshot_utc"] else now
    score_of = scores.for_players(db, list(ticks), cfg, now or datetime.now(timezone.utc))
    demoted = demoted_players(db, cfg, as_of, run["fight_id"])
    fight_row = db.fight(run["fight_id"])
    verified_of, char_of = {}, {}                          # FFLogs' highest checkpoint for the character they bring
    for did, tk in ticks.items():
        for d in sorted({k[:10] for k in tk["keys"]}):
            char = db.chosen_character(run["id"], d, did)
            if char:
                char_of[did] = char
                verified_of[did] = progscore.reached_idx(db, cfg, fight_row, char["id"])
                break
    players, warnings = [], []
    for did in sorted(ticks, key=_player_sort_key):
        row = ticks[did]["row"]
        roles = [r for r in ROLES if r in split_roles(row["roles"])]
        if not roles or row["prog_index"] is None:
            warnings.append(f"{row['display_name']} ({did}) left out: set roles and prog with /availability")
            continue
        s_row = snap.get(did)
        lim = ({"max_per_day": s_row["max_per_day"], "max_per_run": s_row["max_per_run"],
                "drop_checkpoints": s_row["drop_checkpoints"]} if s_row else db.get_limits(run["id"], did, cfg))
        remaining = lim["max_per_run"] - played.get(did, 0)
        if remaining <= 0:
            warnings.append(f"{row['display_name']} ({did}) left out: already has {played[did]} "
                            f"part{'y' if played[did] == 1 else 'ies'} earlier in this run (their max is {lim['max_per_run']})")
            continue
        prog = row["prog_index"]
        if prog not in pos:                                # a prog saved for another fight (old snapshots)
            warnings.append(f"{row['display_name']} ({did}) left out: their prog is not a checkpoint of this fight; "
                            "they need to pick it again with /availability")
            continue
        if did in demoted and did not in helpers and prog > 0:
            prog -= 1                                      # reports say they keep holding parties back: one checkpoint lower
            warnings.append(f"{row['display_name']} ({did}) is placed one checkpoint below their prog because "
                            f"{demoted[did]['reporters']} players reported them in {demoted[did]['parties']} part"
                            f"{'y' if demoted[did]['parties'] == 1 else 'ies'}. "
                            f"They go back after {cfg.get('demote_recover_parties', 2)} clean parties, or dismiss the reports in /feedback.")
        pick = (s_row["supports"] if s_row else picks.get(did, {}).get("player")) if (
            picks_on and did in helpers and did not in ignored) else None
        pick = pick if pick in ticks else None             # only someone who signed up too
        # lowered by a report above: the lowest checkpoint they picked stays where it is
        n_drop = min(max(lim["drop_checkpoints"] - (row["prog_index"] - prog), 0), prog)
        players.append({
            "id": did,
            "name": row["display_name"],
            "roles": roles,
            "helper": did in helpers,
            "prog": prog,
            "max_per_day": lim["max_per_day"],
            "max_per_run": remaining,
            "drop": {"opt_in": n_drop > 0, "max_drop": drop_units(pos, prog, n_drop)},
            "unmatched_last_run": did in unmatched,
            "available": sorted(set(ticks[did]["keys"])),
            # drop_checkpoints: the plain count, so the solver can measure drops from the ready prog trust gives
            # (max_drop above is in units from the claim and stays in the fingerprint as it was)
            "scores": {**score_of[did], "verified_prog": verified_of.get(did), "drop_checkpoints": n_drop},
            **({"needs_support": needs[did]} if did in needs else {}),
            **({"supports": pick} if pick else {}),
        })

    placed = trust.placements(db, cfg, run, {p["id"]: p["prog"] for p in players},
                              {p["id"]: char_of.get(p["id"]) for p in players},
                              {p["id"] for p in players if p["helper"]}, verified_of,
                              as_of or datetime.now(timezone.utc))
    if placed:
        names = {c["idx"]: c for c in db.checkpoints(run["fight_id"])}
        label = lambda i: _cp_name(names, i)                                          # noqa: E731
        for p in players:
            pl = placed[p["id"]]
            p["scores"]["ready_prog"], p["scores"]["max_prog"] = pl.ready, pl.max
            if pl.unready_scale != 1:
                p["scores"]["unready_scale"] = pl.unready_scale
            if pl.max < p["prog"] or pl.ready < p["prog"]:
                upto = f" (up to {label(pl.max)})" if pl.max > pl.ready else ""
                warnings.append(f"{TRUST_NOTE} {p['name']}: claims {label(p['prog'])}, seated at {label(pl.ready)}"
                                f"{upto}: {pl.why}")

    if day:
        for earlier in db.days_with_draft(run["id"]):
            if earlier < day:
                warnings.append(f"{NOT_COUNTED} {earlier} has a draft that is not approved yet, so its parties are "
                                f"not counted towards per-run limits (/draft approve day:{earlier}).")
    if day_row and day_row["snapshot_utc"] and day_row["snapshot_late"]:
        warnings.insert(0, "Snapshot taken late: profile edits between the cutoff and now may be included.")
    fight = db.fight(run["fight_id"])
    data = {
        "version": EXPORT_VERSION,
        "run": {"name": _export_name(db, run, day), "timezone": cfg["timezone"]},
        "fight": {"name": fight["name"],
                  "checkpoints": export_checkpoints(cfg, fight, checkpoints)},
        "slots": slots,
        "players": players,
        "votes": votes_for_export(db, cfg, [p["id"] for p in players], as_of),
    }
    return data, warnings


def import_draft(db, run, draft, cfg, day=None, now=None, extra_helpers=()):
    """Validate a solver draft against the current signups and store it as 'draft' parties.

    With `day`, the draft is checked against that day's export and replaces only that day's draft parties.

    Raises DraftError (bad or stale file) or db.DraftConflict (run already has confirmed parties).
    Returns a summary dict.
    """
    if not isinstance(draft, dict) or "parties" not in draft or "input_fingerprint" not in draft:
        raise DraftError("That file does not look like a solver draft (no parties or fingerprint).")
    if draft.get("version") != 1:
        raise DraftError(f"Unsupported draft version {draft.get('version')!r}; this bot reads version 1.")

    data, warnings = build_signups(db, run, cfg, day, now, extra_helpers)
    current = fingerprint(data)
    if draft["input_fingerprint"] != current:
        scope = f" for {day}" if day else ""
        raise DraftError(
            f"This draft was built from different signups than the current ones{scope} "
            f"(draft {str(draft['input_fingerprint'])[:12]}, now {current[:12]}). "
            "Someone changed their signup, or the draft is for another day or run. "
            "Run /draft export again, re-run the solver, and import the new draft.")

    players = {p["id"]: p for p in data["players"]}
    slot_ids = {s["id"] for s in data["slots"]}
    n_checkpoints = len(data["fight"]["checkpoints"])
    seat_plan = cfg["party"]

    parties, almost, seen_party, seen_in_slot = [], [], set(), set()
    # the almost-full suggestions obey the same rules, next to the full parties: an organizer may add them all
    for pa, short in [(pa, False) for pa in draft["parties"]] + [(pa, True) for pa in draft.get("almost_full") or []]:
        slot, idx = pa.get("slot"), pa.get("party")
        label = f"{slot} #{idx}" + (" (almost full)" if short else "")
        if slot not in slot_ids:
            if day and any(sl["slot_key"] == slot for sl in db.run_slots(run["id"])):
                raise DraftError(f"Party {label}: that slot is on a different day than {day}.")
            raise DraftError(f"Party {label}: unknown slot.")
        if (slot, idx, short) in seen_party:
            raise DraftError(f"Party {label} appears twice.")
        seen_party.add((slot, idx, short))
        target = (pa.get("target") or {}).get("index")
        if not isinstance(target, int) or not 0 <= target < n_checkpoints:
            raise DraftError(f"Party {label}: bad target checkpoint.")
        members = pa.get("members") or []
        lacking = [r for r in ROLES for _ in range((pa.get("open_roles") or []).count(r))] if short else []
        if dict(Counter([m.get("role") for m in members] + lacking)) != seat_plan or (short and not lacking):
            raise DraftError(f"Party {label}: roles do not match the party plan {seat_plan}.")
        out = []
        for m in members:
            pid = m.get("player")
            p = players.get(pid)
            if p is None:
                raise DraftError(f"Party {label}: player {pid} is not in the current signups.")
            if slot not in p["available"]:
                raise DraftError(f"Party {label}: {p['name']} did not tick that slot.")
            if m["role"] not in p["roles"]:
                raise DraftError(f"Party {label}: {p['name']} cannot play {m['role']}.")
            if (slot, pid) in seen_in_slot:
                raise DraftError(f"{p['name']} is in two parties of slot {slot}.")
            seen_in_slot.add((slot, pid))
            out.append({"discord_id": pid, "role": m["role"], "helper": bool(m.get("helper")),
                        "placed_down": bool(m.get("placed_down")), "distance": int(m.get("distance") or 0)})
        if short:
            almost.append({"slot_key": slot, "target_idx": target, "members": out, "open_roles": lacking})
        else:
            parties.append({"slot_key": slot, "party_index": idx, "target_idx": target, "members": out})

    notes = [("slot", s["slot"], s.get("reason") or "") for s in draft.get("unfilled_slots", []) if s.get("slot")]
    notes += [("player", u["player"], u.get("reason") or "") for u in draft.get("unmatched_players", [])
              if u.get("player")]
    seated = {m["discord_id"] for pa in parties for m in pa["members"]}
    why = {u["player"]: u.get("why") for u in draft.get("unmatched_players", []) if u.get("player")}
    db.replace_draft(run["id"], parties, notes, day=day,      # everyone left out, even if the file doesn't say why
                     no_party=[(pid, *no_party.clean(why.get(pid))) for pid in players if pid not in seated],
                     almost=almost)

    return {
        "day": day,
        "parties": len(parties),
        "almost_full": len(almost),
        "slots": len({pa["slot_key"] for pa in parties}),
        "seated": len(seated),
        "no_party": len(set(players) - seated),
        "placed_down": sum(1 for pa in parties for m in pa["members"] if m["placed_down"]),
        "warnings": warnings,
        "slot_notes": [n for n in notes if n[0] == "slot"],
    }

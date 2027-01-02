"""Config loading: config.json for tunables, .env / environment for secrets and overrides."""
import json
import os
from pathlib import Path

# The seven seats of a party: two tanks (main and off), two healers (regen and shield), four DPS (two melee,
# one ranged, one caster). Players pick every role they can play; the solver fills exactly one seat per role below.
ROLES = ("main_tank", "off_tank", "regen", "shield", "melee", "ranged", "caster")
ROLE_LABELS = {"main_tank": "Main tank", "off_tank": "Off tank", "regen": "Regen healer", "shield": "Shield healer",
               "melee": "Melee", "ranged": "Ranged", "caster": "Caster"}
ROLE_SHORT = {"main_tank": "MT", "off_tank": "OT", "regen": "RG", "shield": "SH",
              "melee": "ML", "ranged": "RN", "caster": "CS"}
# The bot application's emojis (uploaded in the Discord developer portal) shown for each role, by emoji name.
ROLE_EMOJI = {"main_tank": "MT", "off_tank": "OT", "regen": "REGEN", "shield": "SHIELD", "melee": "MELEE",
              "ranged": "PRANGE", "caster": "CASTER"}


def role_label(role):
    return ROLE_LABELS.get(role, role)


def parse_role(text):
    """'Main tank', 'main-tank' or 'MAIN_TANK' -> 'main_tank'; None if it is not one of ROLES."""
    key = "_".join((text or "").strip().lower().replace("-", " ").replace("_", " ").split())
    return key if key in ROLES else None


ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "timezone": "America/New_York",
    "slot_minutes": 90,
    "day_start": "08:00",
    "last_start": "23:00",
    "lodestone_region": "na",
    "default_max_per_day": 2,
    "default_max_per_run": 4,
    "max_run_days": 14,
    "party": {"main_tank": 1, "off_tank": 1, "regen": 1, "shield": 1, "melee": 2, "ranged": 1, "caster": 1},
    "solver_phase_cross_cost": 3,   # must equal phase_cross_cost in raid-solver/config.json
    "cutoff_time": "23:59",          # each day's signups close at this local time ...
    "cutoff_days_before": 1,         # ... this many days before the day (1 = the evening before)
    "members_intent": False,         # MEMBERS_INTENT=1: read who holds the helper role (privileged intent, enable it in the Developer Portal)
    "reminder_channel_id": None,     # where the bot nags organizers to run /draft export
    "reminder_interval_minutes": 30,
    "dm_on_confirm": True,           # DM a player the party time and thread link when they press "I'll be there"
    "parties_channel_id": None,      # where /draft approve posts the parties (one thread per party)
    "vote_window_hours": 72,         # how long after a slot ends its players may rate each other (thread cleanup off)
    "thread_cleanup_days": 2,        # delete a party's thread this many days after it ended (0 = never; /settings)
    "retry_minutes": 10,             # retry a Discord action that failed for a missing permission this often
    "retry_days": 7,                 # ... and give up on it after this many days
    "lyrics_cache": "data/luneby.db",  # luneby's cache for announcement lyrics (/settings set lyrics)
    "lyrics_timeout_seconds": 3,     # an announcement waits at most this long for a lyric, then goes without
    "vote_expiry_days": 90,          # older votes stop counting (export and /votes summary)
    "vote_floor": 3,                 # /votes summary and /feedback summary hide ratings of players with fewer votes than this
    # How strongly tagged feedback counts as a dislike from the reporter towards the player named (0 = not at all);
    # lateness and no-shows belong mostly to reliability, performance to skill. Missing keys use these numbers.
    "feedback_weights": {"toxic": 1.0, "communication": 0.5, "late_no_show": 0.2, "performance": 0.0, "other": 0.0},
    "holdback_weights": {"not_ready": 1.0, "early_wipes": 1.0, "needed_helpers": 0.5, "tired": 0.3, "late_noshow": 1.0,
                         "other": 0.0},   # how much one report counts towards the reporter-neutral score of the player
    "holdback_min_reporters": 2,     # a report only changes scores once this many different OTHER players made it
    "holdback_suggest_reporters": 2, # the hub suggests a support flag after this many different other reporters (1 if self)
    "demote_reasons": ["not_ready", "early_wipes"],   # reports about the mechanics before the goal, not tiredness or lateness
    "demote_one_party_reporters": 4,  # a player is "consistently" holding parties back with this many different reporters in 1 party...
    "demote_multi_party_reporters": 2,  # ...or this many different reporters in each of...
    "demote_multi_party_count": 2,      # ...this many different parties
    "demote_recover_parties": 2,        # clean parties after the last report that put them back on their chosen prog
    "fflogs_stale_days": 3,           # FFLogs data older than this is shown as stale in /feedback prog
    "fflogs_alert_minutes": 60,       # FFLogs failing this long: tell the organizers in the reminder channel once
    "fflogs_probe_minutes": 10,       # while it is failing, try it again this often to notice when it is back
    "prog_jobs_enabled": True,          # look characters up on FFLogs by themselves (needs the FFLogs client id and secret)
    "prog_register_per_minute": 1,      # characters looked up per minute, so a burst of registrations is spread out
    "prog_party_delay_minutes": 15,     # a party's members are looked up this long after it ended (logs get uploaded late)
    "prog_party_min_members": 4,       # a report is a party's only with this many of its expected players (members, PF characters)
    "prog_party_sure_members": 6,      # ...and the result is "sure" from this many; fewer is "unsure" (asks for the log link)
    "prog_party_retry_minutes": [120, 720],   # no logs for the slot yet: try again after these delays, then give up
    "prog_window_margin_minutes": 30,   # pulls this close to the slot's start / end still count as the party's
    "prog_cache_days": 30,              # a character nobody has linked any more keeps its FFLogs progress this long
    "prog_refresh_days": 0,             # scan every linked character again (only new reports) this often; 0 = never
    "prog_register_budget_share": 0.5,  # registrations and refreshes run only under this share of the hourly points
    "prog_party_budget_share": 0.9,     # party-end lookups run only under this share
    "prog_party_search_points": 30,     # rough cost of one party search: alts are tried only if the budget covers the queue
    "prog_job_max_errors": 12,          # FFLogs failures in a row before a lookup is given up (waits grow to 2 h)
    "prog_best_pull_candidates": 25,    # reports whose players are read (1 point each) to find the furthest pull the character was in
    # Prog trust (docs/feedback-and-scoring.md): where the export says a player is ready to be seated
    "trust_band_low": 0.4,              # trust below this is low
    "trust_band_high": 0.7,             # at or above this is high
    "trust_prior_weight": 3,            # how many events the player's record on other fights is worth
    "trust_momentum_days": 30,          # a claim above the logs is judged one band lower after this long away from the fight
    "trust_confirm_days": 30,           # FFLogs has this long after a snapshot to back a claim (or show it was not)
    "trust_easy_claim_below": 2,        # a claim more than this many checkpoints below the logs earns no trust
    "trust_grace_parties": 3,           # until this many finished parties on a fight (1 if reported in one) the claim is never capped
    "trust_high_unready_scale": 0.5,    # high trust: the solver's charge for a seat above ready is multiplied by this
    "rust_days": [45, 90, 180],         # days away from the fight for 1, 2, 3 checkpoints of rust
    "rust_inactive_days": 14,           # no logs of anything for this long: one more checkpoint on every fight
    "rust_cap_experienced": [10, 1],    # this many kills or more: rust is at most this many checkpoints
    "rust_cap_some": 2,                 # 1 kill or more (below the line above): at most this many
    "cleanup_passes_needed": 3,         # a cleanup prog point is proven after getting past it this many times
    "cleanup_proven_distance": 3,       # ...or when the logs are this many checkpoints past it (a clear proves them all)
    "cleanup_score_cap": 10,            # most pulls a scan scores (casts) per fight to count cleanup passes
    "export_votes": False,           # the old like/dislike compatibility is kept but no longer sent to the solver
    "compat_min_parties": 3,         # a like/dislike is inferred for a pair only after this many rated parties together
    "compat_prior": 2,               # shrinks inferred scores towards 0: score = diff * n / (n + prior)
    "ask_timezone_first": True,      # a player without a timezone is asked for it before their first signup
    "cancel_undo_minutes": 15,       # a cancelled event can be undone this long (less if a cancelled party starts sooner)
    "confirm_reminder_hours": 3,     # unconfirmed players in an approved party are pinged again this long before the slot
    "prog_fetch_hours": 48,          # /debug score reads FFLogs reports from this many hours back (0 = no limit)
    "organizer_role_id": None,
    # The server the env/config defaults above (organizer role, channels) belong to: GUILD_ID. Every other server
    # starts with nothing set and is configured with /settings; defaults never leak into another server.
    "home_guild_id": None,
    "database_url": None,            # the Postgres database shared with the dashboard; set DATABASE_URL in .env
    "export_dir": "exports",
    "solver_dir": "../raid-solver",  # where solve.py is (env SOLVER_DIR); without it every day is solved by hand
    "solver_user_id": None,          # who decides when the solver runs (env SOLVER_USER_ID); None: the bot's owner
    "solver_timeout_seconds": 1800,   # a solve that takes longer is stopped
    "shortage_hours": 6,             # this long before a day closes, say who is missing for one more party (0 = never)
    "debug_commands": 0,
    "fflogs_test_command": False,    # register /fflogs test for everyone (env FFLOGS_TEST_COMMAND=1)
    "enable_per_run_limit": False,   # show "Max parties per run" in the Limits form (env ALLOW_MAX_PER_RUN=1)
    "fflogs_client_id": None,
    "fflogs_client_secret": None
}


def load_config(path=None, env=None):
    """Defaults, then config.json, then environment overrides (ORGANIZER_ROLE_ID, REMINDER_CHANNEL_ID, PARTIES_CHANNEL_ID, DATABASE_URL)."""
    env = os.environ if env is None else env
    cfg = dict(DEFAULTS)
    path = Path(path) if path else ROOT / "config.json"
    if path.exists():
        cfg.update(json.loads(path.read_text()))
    if env.get("ORGANIZER_ROLE_ID"):
        cfg["organizer_role_id"] = int(env["ORGANIZER_ROLE_ID"])
    if env.get("MEMBERS_INTENT"):
        cfg["members_intent"] = env["MEMBERS_INTENT"].strip().lower() in ("1", "true", "yes", "on")
    if env.get("REMINDER_CHANNEL_ID"):
        cfg["reminder_channel_id"] = int(env["REMINDER_CHANNEL_ID"])
    if env.get("PARTIES_CHANNEL_ID"):
        cfg["parties_channel_id"] = int(env["PARTIES_CHANNEL_ID"])
    if env.get("GUILD_ID"):
        cfg["home_guild_id"] = int(env["GUILD_ID"])
    if env.get("DATABASE_URL"):
        cfg["database_url"] = env["DATABASE_URL"]
    if env.get("FFLOGS_CLIENT_ID"):
        cfg["fflogs_client_id"] = env["FFLOGS_CLIENT_ID"]
    if env.get("FFLOGS_CLIENT_SECRET"):
        cfg["fflogs_client_secret"] = env["FFLOGS_CLIENT_SECRET"]
    if env.get("SOLVER_DIR"):
        cfg["solver_dir"] = env["SOLVER_DIR"]
    if env.get("SOLVER_USER_ID"):
        cfg["solver_user_id"] = int(env["SOLVER_USER_ID"])
    if env.get("DEBUG_COMMANDS"):
        cfg["debug_commands"] = env["DEBUG_COMMANDS"]
    if env.get("FFLOGS_TEST_COMMAND"):
        cfg["fflogs_test_command"] = env["FFLOGS_TEST_COMMAND"].strip().lower() in ("1", "true", "yes", "on")
    if env.get("ALLOW_MAX_PER_RUN"):
        cfg["enable_per_run_limit"] = env["ALLOW_MAX_PER_RUN"].strip().lower() in ("1", "true", "yes", "on")
    return cfg

"""Where a player is seated: gap to what FFLogs shows, roadblocks, trust band, momentum and rust."""
from datetime import datetime, timedelta, timezone

import pytest

from bot.config import DEFAULTS
from bot.trust import Evidence, band_of, gap_kind, place, rust_steps

AT = datetime(2026, 12, 1, tzinfo=timezone.utc)
CFG = dict(DEFAULTS)
# UWU-like: Garuda 0-3, Ifrit 4-7 (5 = Nails, a consistency check), Titan 8-12.
CPS = ([{"idx": i, "phase": "Garuda", "name": f"G{i}", "tags": []} for i in range(4)]
       + [{"idx": i, "phase": "Ifrit", "name": "Nails" if i == 5 else f"I{i}", "tags": ["cleanup"] if i == 5 else []}
          for i in range(4, 8)]
       + [{"idx": i, "phase": "Titan", "name": f"T{i}", "tags": []} for i in range(8, 13)])


def fresh(shown, kills=0):
    return Evidence(shown, AT - timedelta(days=3), AT - timedelta(days=1), kills)


def test_gap_kinds():
    assert gap_kind(CPS, 6, 6) == "none" and gap_kind(CPS, 6, 4) == "none"
    assert gap_kind(CPS, 6, 7) == "small"
    assert gap_kind(CPS, 7, 8) == "small"                       # enrage -> next phase fresh
    assert gap_kind(CPS, 5, 6) == "stretch"                     # crosses Nails (shown at it)
    assert gap_kind(CPS, 4, 6) == "stretch"
    assert gap_kind(CPS, 2, 8) == "far" and gap_kind(CPS, 1, 12) == "far"
    assert gap_kind(CPS, 9, 12) == "stretch"                    # last phase: nothing is far


def test_bands():
    assert [band_of(v, CFG) for v in (0.1, 0.4, 0.69, 0.7, 1.0)] == ["low", "medium", "medium", "high", "high"]


@pytest.mark.parametrize("band,shown,claim,ready,mx", [
    ("low", 2, 9, 2, 3), ("medium", 2, 9, 3, 4), ("high", 2, 9, 3, 4),      # no cleanup on the way
    ("low", 6, 7, 6, 7), ("medium", 6, 7, 7, 7),                              # claim = L+1
    ("low", 5, 9, 5, 5), ("medium", 5, 9, 5, 6), ("high", 5, 9, 6, 7),      # L is Nails: low/medium pay a step
    ("low", 4, 9, 4, 5), ("medium", 4, 9, 5, 5), ("high", 4, 9, 5, 6),      # Nails is L+1: passing it to L+2 costs
    ("medium", 11, 12, 12, 12), ("high", 12, 12, 12, 12),                    # clipped at the last checkpoint / claim
])
def test_the_table(band, shown, claim, ready, mx):
    p = place(CPS, claim, fresh(shown), band, AT, CFG)
    assert (p.ready, p.max) == (ready, mx)


def test_high_trust_pays_less_for_a_try():
    assert place(CPS, 9, fresh(2), "high", AT, CFG).unready_scale == 0.5
    assert place(CPS, 9, fresh(2), "medium", AT, CFG).unready_scale == 1.0


def test_grace_never_caps_the_claim_but_keeps_the_normal_seat():
    p = place(CPS, 12, fresh(1), "medium", AT, CFG, grace=True)
    assert (p.ready, p.max) == (2, 12) and "grace" in p.why


def test_grace_does_not_touch_a_backed_claim():
    assert place(CPS, 6, fresh(9), "medium", AT, CFG, grace=True) == place(CPS, 6, fresh(9), "medium", AT, CFG)


def test_a_backed_claim_stands_and_says_nothing():
    p = place(CPS, 6, fresh(9), "low", AT, CFG)
    assert (p.ready, p.max, p.why) == (6, 6, "")


def test_unknown_shown_keeps_the_claim():
    p = place(CPS, 9, Evidence(None, None, None, 0), "low", AT, CFG)
    assert (p.ready, p.max) == (9, 9)


def test_momentum_lowers_the_band():                       # 25 days: no rust yet (under 30), momentum at 20
    p = place(CPS, 7, Evidence(6, AT - timedelta(days=25), AT, 0), "medium", AT, {**CFG, "trust_momentum_days": 20})
    assert (p.ready, p.max) == (6, 7)                    # judged as low: the claim is only a try


@pytest.mark.parametrize("days,inactive,kills,steps", [
    (10, 1, 0, 0), (40, 1, 0, 0), (50, 1, 0, 1), (100, 1, 0, 2), (200, 1, 0, 3), (10, 20, 0, 1),
    (400, 400, 30, 1), (400, 1, 5, 2), (None, None, 0, 0)])
def test_rust_steps(days, inactive, kills, steps):
    def ago(d):
        return None if d is None else AT - timedelta(days=d)
    assert rust_steps(Evidence(9, ago(days), ago(inactive), kills), AT, CFG) == steps


def test_rust_lowers_the_logs_the_table_starts_from():   # away 30+ days also drops medium to low (momentum)
    ev = Evidence(12, AT - timedelta(days=400), AT - timedelta(days=400), 30)    # 30 clears: rust capped at 1, L = 11
    p = place(CPS, 12, ev, "medium", AT, CFG)
    assert (p.ready, p.max) == (11, 12)
    ev2 = Evidence(12, AT - timedelta(days=100), AT - timedelta(days=1), 0)      # rust 2: L = 10
    p = place(CPS, 12, ev2, "medium", AT, CFG)
    assert (p.ready, p.max) == (10, 11) and "rust" in p.why


def test_rust_never_goes_below_the_first_checkpoint():
    p = place(CPS, 1, Evidence(1, AT - timedelta(days=400), AT - timedelta(days=400), 0), "medium", AT, CFG)
    assert (p.ready, p.max) == (0, 1)


def test_helpers_keep_their_claim():
    p = place(CPS, 9, Evidence(2, None, None, 0), "low", AT, CFG, helper=True)
    assert (p.ready, p.max) == (9, 9)


def test_why_names_the_cleanup_and_the_band():
    assert place(CPS, 9, fresh(5), "medium", AT, CFG).why == "past Nails, medium trust"
    assert place(CPS, 9, fresh(2), "high", AT, CFG).why == "high trust"


def test_why_names_only_a_cleanup_that_held_them_back():
    # L = 3, claim 6: medium sits at 4 and may try 5 either way; Nails (5) is past the furthest seat, so it is not why
    p = place(CPS, 6, fresh(3), "medium", AT, CFG)
    assert (p.ready, p.max) == (4, 5) and p.why == "medium trust"


# ------------------------------------------------------------------ cleanup passes

def counted(shown, passes, kills=0):
    return Evidence(shown, AT - timedelta(days=3), AT - timedelta(days=1), kills, passes)


def test_an_unproven_cleanup_caps_the_logs():
    p = place(CPS, 9, counted(6, {5: 1}), "medium", AT, CFG)
    assert (p.ready, p.max) == (5, 6) and p.why == "Nails passed 1/3, medium trust"


def test_a_proven_cleanup_costs_no_step():
    assert (lambda p: (p.ready, p.max))(place(CPS, 9, counted(4, {5: 3}), "medium", AT, CFG)) == (5, 6)
    assert (lambda p: (p.ready, p.max))(place(CPS, 9, counted(4, None), "medium", AT, CFG)) == (5, 5)    # v2


def test_distance_proves_a_cleanup():
    p = place(CPS, 9, counted(8, {}), "medium", AT, CFG)
    assert (p.ready, p.max) == (9, 9)


def test_a_clear_proves_every_cleanup():
    cleared = place(CPS, 9, counted(6, {}, kills=1), "medium", AT, CFG)
    proven = place(CPS, 9, counted(6, {5: 3}, kills=1), "medium", AT, CFG)
    assert (cleared.ready, cleared.max) == (proven.ready, proven.max) == (7, 8)


def test_high_trust_ignores_the_cap():
    a, b = place(CPS, 9, counted(6, {5: 0}), "high", AT, CFG), place(CPS, 9, counted(6, None), "high", AT, CFG)
    assert (a.ready, a.max, a.why) == (b.ready, b.max, b.why)


def test_unknown_passes_keep_v2():
    p = place(CPS, 9, counted(6, None), "medium", AT, CFG)
    assert (p.ready, p.max) == (7, 8)


def test_low_trust_is_capped_too():
    p = place(CPS, 9, counted(6, {5: 1}), "low", AT, CFG)
    assert (p.ready, p.max) == (5, 5)


@pytest.mark.parametrize("band", ["low", "medium", "high"])
@pytest.mark.parametrize("kills", [0, 3])
def test_time_away_lowers_one_checkpoint_at_a_time(band, kills):
    """Playing other fights meanwhile: no day of waiting costs more than one checkpoint, normal seat or furthest."""
    from bot.config import DEFAULTS
    cps = [{"idx": i, "phase": "P1", "name": str(i), "tags": []} for i in range(20)]

    def seats(days):
        p = place(cps, 14, Evidence(9, AT - timedelta(days=days), AT, kills), band, AT, DEFAULTS)
        return p.ready, p.max
    seen = [seats(d) for d in range(0, 200)]
    assert all(0 <= a - b <= 1 for x, y in zip(seen, seen[1:]) for a, b in zip(x, y))
    assert seen[0][0] > seen[-1][0]

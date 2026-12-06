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


@pytest.mark.parametrize("band,claim,ready,mx", [
    ("low", 7, 6, 6), ("medium", 7, 7, 7), ("high", 7, 7, 7),          # small gap from 6
    ("low", 8, 5, 5), ("medium", 8, 5, 5), ("high", 8, 5, 8),          # stretch from Nails (5) to Titan fresh
])
def test_the_table(band, claim, ready, mx):
    shown = 6 if claim == 7 else 5
    p = place(CPS, claim, fresh(shown), band, AT, CFG)
    assert (p.ready, p.max) == (ready, mx)


def test_far_with_low_or_medium_trust_is_what_they_showed():
    for band in ("low", "medium"):
        p = place(CPS, 12, fresh(1), band, AT, CFG)
        assert (p.ready, p.max) == (1, 1)


def test_high_trust_far_goes_to_the_phase_after_what_they_showed():
    p = place(CPS, 12, fresh(1), "high", AT, CFG)
    assert (p.ready, p.max) == (4, 7)


def test_a_backed_claim_stands_and_says_nothing():
    p = place(CPS, 6, fresh(9), "low", AT, CFG)
    assert (p.ready, p.max, p.why) == (6, 6, "")


def test_unknown_shown_keeps_the_claim():
    p = place(CPS, 9, Evidence(None, None, None, 0), "low", AT, CFG)
    assert (p.ready, p.max) == (9, 9)


def test_momentum_lowers_the_band():                       # 25 days: no rust yet (under 30), momentum at 20
    p = place(CPS, 7, Evidence(6, AT - timedelta(days=25), AT, 0), "medium", AT, {**CFG, "trust_momentum_days": 20})
    assert (p.ready, p.max) == (6, 6)


@pytest.mark.parametrize("days,inactive,kills,steps", [
    (10, 1, 0, 0), (40, 1, 0, 1), (100, 1, 0, 2), (200, 1, 0, 3), (10, 20, 0, 1),
    (400, 400, 30, 1), (400, 1, 5, 2), (None, None, 0, 0)])
def test_rust_steps(days, inactive, kills, steps):
    def ago(d):
        return None if d is None else AT - timedelta(days=d)
    assert rust_steps(Evidence(9, ago(days), ago(inactive), kills), AT, CFG) == steps


def test_rust_beats_trust_but_high_trust_may_try_at_what_they_reached():
    ev = Evidence(12, AT - timedelta(days=400), AT - timedelta(days=400), 30)      # 30 clears, a year away
    med, high = place(CPS, 12, ev, "medium", AT, CFG), place(CPS, 12, ev, "high", AT, CFG)
    assert (med.ready, med.max) == (11, 11) and (high.ready, high.max) == (11, 12)
    assert "rust" in med.why


def test_rust_never_goes_below_the_first_checkpoint():
    p = place(CPS, 1, Evidence(1, AT - timedelta(days=400), AT - timedelta(days=400), 0), "medium", AT, CFG)
    assert (p.ready, p.max) == (0, 0)


def test_helpers_keep_their_claim():
    p = place(CPS, 9, Evidence(2, None, None, 0), "low", AT, CFG, helper=True)
    assert (p.ready, p.max) == (9, 9)


def test_why_names_the_roadblock_and_the_band():
    assert place(CPS, 8, fresh(5), "medium", AT, CFG).why == "stretch past Nails, medium trust"

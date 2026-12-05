# -*- coding: utf-8 -*-
"""Throttling listing volume to the zero-insertion-fee allowance.

check_limits.py tunes MAX_URLS against the quantity and dollar limits with a
floor of URLS_MIN=300, so it could never reduce insertion consumption at all.
This guard owns that third limit, and it measures the burn from eBay's own
counter rather than modelling the pipeline -- the pipeline's numbers do not
reconcile with the counter (~344 reported listings/day against ~503 counted).
"""
import os, sys, json, datetime
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pytest
import insertion_guard as G

DEC3 = datetime.date(2026, 12, 3)
HUB = {"used": 1508, "left": 8492, "total": 10000,
       "start": datetime.date(2026, 12, 1), "end": datetime.date(2027, 1, 1),
       "burn_per_day": 1508 / 3}


def hist(*pairs, start="2026-12-01"):
    return [{"date": d, "used": u, "left": 10000 - u, "total": 10000,
             "period_start": start, "period_end": "2027-01-01"} for d, u in pairs]


# ---- budget ---------------------------------------------------------------
def test_budget_spreads_what_is_left_over_the_days_left():
    b = G.budget(HUB, today=DEC3)
    assert b == pytest.approx(8492 * 0.95 / 29, abs=0.5)


def test_budget_is_none_without_a_period_end():
    assert G.budget({"left": 100, "used": 0, "total": 100}, today=DEC3) is None


# ---- measured burn --------------------------------------------------------
def test_burn_measured_between_two_snapshots():
    h = hist(("2026-12-02", 1000), ("2026-12-03", 1500))
    assert G.measured_burn(h, "2026-12-01") == 500


def test_burn_is_none_with_one_snapshot():
    assert G.measured_burn(hist(("2026-12-03", 1500)), "2026-12-01") is None


def test_burn_ignores_a_period_rollover():
    """Counter resets at month end; a negative delta must not read as burn."""
    h = hist(("2026-12-31", 9800), ("2027-01-01", 120), start="2026-12-01")
    assert G.measured_burn(h, "2026-12-01") is None


def test_burn_only_uses_snapshots_from_the_current_period():
    h = hist(("2026-11-29", 9000), start="2026-11-01") + \
        hist(("2026-12-02", 1000), ("2026-12-03", 1500), start="2026-12-01")
    assert G.measured_burn(h, "2026-12-01") == 500


# ---- the plan -------------------------------------------------------------
def test_throttles_when_burning_faster_than_budget():
    h = hist(("2026-12-02", 1000), ("2026-12-03", 1503))   # 503/day
    p = G.plan(HUB, h, today=DEC3, cfg={"MAX_URLS": 300, "RELIST_MAX": 100})
    assert p["action"] == "throttle"
    assert p["burn_source"] == "measured"
    assert p["MAX_URLS"] < 300
    assert p["RELIST_MAX"] < 100


def test_leaves_volume_alone_when_inside_budget():
    h = hist(("2026-12-02", 1000), ("2026-12-03", 1100))    # 100/day
    p = G.plan(HUB, h, today=DEC3, cfg={"MAX_URLS": 300, "RELIST_MAX": 100})
    assert p["action"] == "ok"
    assert p["MAX_URLS"] == 300


def test_never_raises_volume_on_this_signal():
    """Raising volume is check_limits' job -- it knows the other two limits."""
    h = hist(("2026-12-02", 1000), ("2026-12-03", 1010))    # very slow
    p = G.plan(HUB, h, today=DEC3, cfg={"MAX_URLS": 300, "RELIST_MAX": 100})
    assert p["MAX_URLS"] == 300, "must not increase MAX_URLS"


def test_falls_back_to_period_average_with_no_history():
    p = G.plan(HUB, [], today=DEC3, cfg={"MAX_URLS": 300, "RELIST_MAX": 100})
    assert p["burn_source"] == "period average"
    assert p["burn_per_day"] == pytest.approx(1508 / 3, abs=0.1)
    assert p["action"] == "throttle"


def test_respects_the_floor_and_says_so():
    """A wild overburn must not throttle sourcing to zero silently."""
    h = hist(("2026-12-02", 0), ("2026-12-03", 9000))       # 9000/day
    p = G.plan(HUB, h, today=DEC3, cfg={"MAX_URLS": 300, "RELIST_MAX": 100})
    assert p["MAX_URLS"] == G.URLS_FLOOR
    assert p["at_floor"] is True


def test_insufficient_data_is_reported_not_guessed():
    p = G.plan({"used": 0, "left": 10, "total": 10}, [], today=DEC3,
               cfg={"MAX_URLS": 300, "RELIST_MAX": 100})
    assert p["action"] == "insufficient data"
    assert "MAX_URLS" not in p


# ---- config writing -------------------------------------------------------
def test_apply_config_touches_only_its_own_knobs(tmp_path):
    cfg = tmp_path / "listing_config.bat"
    cfg.write_text("@echo off\nset MAX_URLS=300\nset RELIST_MAX=100\n"
                   "set MIN_PRICE=55\nREM a comment\nset PAUSE_SCRAPE=0\n")
    G.apply_config({"MAX_URLS": 180, "RELIST_MAX": 60}, path=str(cfg))
    out = cfg.read_text()
    assert "set MAX_URLS=180" in out
    assert "set RELIST_MAX=60" in out
    assert "set MIN_PRICE=55" in out          # untouched
    assert "set PAUSE_SCRAPE=0" in out        # untouched
    assert "REM a comment" in out             # comments survive


def test_apply_config_refuses_an_absent_knob(tmp_path):
    cfg = tmp_path / "listing_config.bat"
    cfg.write_text("@echo off\nset MAX_URLS=300\n")
    with pytest.raises(RuntimeError, match="not present"):
        G.apply_config({"NOPE": 1}, path=str(cfg))


def test_snapshot_appends_a_line(tmp_path):
    p = tmp_path / "insertion_history.jsonl"
    G.snapshot(HUB, today=DEC3, path=str(p))
    G.snapshot(HUB, today=DEC3 + datetime.timedelta(days=1), path=str(p))
    rows = [json.loads(l) for l in p.read_text().splitlines() if l.strip()]
    assert len(rows) == 2
    assert rows[0]["used"] == 1508
    assert rows[0]["period_start"] == "2026-12-01"


# --- measured-zero burn (2026-12-05) ---------------------------------------
# `if not b or not burn` treated a MEASURED 0.0/day as missing data, so the
# guard reported "insufficient data" and left a manual MAX_URLS frozen.
def _hub(used=1000, left=9000, total=10000, start="2026-12-01", end="2027-01-01"):
    import datetime as _dt
    return {"used": used, "left": left, "total": total,
            "start": _dt.date.fromisoformat(start),
            "end": _dt.date.fromisoformat(end),
            "burn_per_day": None}


def test_measured_zero_burn_is_ok_not_insufficient():
    import datetime as _dt
    import insertion_guard as G
    hist = [{"date": "2026-12-03", "used": 1509, "period_start": "2026-12-01"},
            {"date": "2026-12-04", "used": 1509, "period_start": "2026-12-01"}]
    assert G.measured_burn(hist, "2026-12-01") == 0.0
    p = G.plan(_hub(used=1509, left=8491), hist, today=_dt.date(2026, 12, 4),
               cfg={"MAX_URLS": 300, "RELIST_MAX": 100})
    assert p["burn_per_day"] == 0.0
    assert p["burn_source"] == "measured"
    assert p["action"] == "ok", p
    assert p["MAX_URLS"] == 300


def test_truly_missing_burn_still_insufficient():
    import datetime as _dt
    import insertion_guard as G
    p = G.plan(_hub(), [], today=_dt.date(2026, 12, 4),
               cfg={"MAX_URLS": 300, "RELIST_MAX": 100})
    assert p["action"] == "insufficient data"


def test_real_burn_still_throttles():
    import datetime as _dt
    import insertion_guard as G
    hist = [{"date": "2026-12-04", "used": 1509, "period_start": "2026-12-01"},
            {"date": "2026-12-05", "used": 2148, "period_start": "2026-12-01"}]
    assert G.measured_burn(hist, "2026-12-01") == 639.0
    p = G.plan(_hub(used=2148, left=7852), hist, today=_dt.date(2026, 12, 5),
               cfg={"MAX_URLS": 300, "RELIST_MAX": 100})
    assert p["action"] == "throttle", p
    assert p["MAX_URLS"] < 300

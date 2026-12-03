# -*- coding: utf-8 -*-
"""Parsing the Seller Hub 'Monthly limits' block.

This is the replacement path for GetMyeBaySelling's AmountLimitRemaining, which
dies with the Trading API. A silent None here would read as "no limits", so the
parser raises instead -- that empty-result-looks-like-success confusion is the
bug class that has cost this pipeline the most.
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pytest
import ebay_limits_hub as L

# Verbatim from /sh/ovw on 2026-12-03.
REAL = ("Next evaluation Dec 20\nMonthly limits\n7,714more items\n\n"
        "4,978listed and sold / 12,692 limit on quantity of items\n\n"
        "$83,198.63 more\n\n$401,683.37listed and sold / $484,882.00 limit\n\n"
        "Learn more\nMonthly limits\nopens in a new window or tab\nRequest to list more")


def test_parses_the_real_page():
    h = L.parse(REAL)
    assert h["qty_remaining"] == 7714
    assert h["qty_used"] == 4978
    assert h["qty_limit"] == 12692
    assert h["amount_remaining"] == 83198.63
    assert h["amount_used"] == 401683.37
    assert h["amount_limit"] == 484882.00


def test_amount_used_is_the_figure_the_api_never_gives():
    """getPrivileges returns only the ceiling; this gives used AND remaining."""
    h = L.parse(REAL)
    assert h["amount_used"] + h["amount_remaining"] == pytest.approx(h["amount_limit"], abs=1.0)


def test_missing_block_raises_not_returns_none():
    with pytest.raises(ValueError, match="no 'Monthly limits' block"):
        L.parse("Overview - eBay Seller Hub\nTraffic\nOrders")


def test_empty_body_raises():
    for bad in ("", None):
        with pytest.raises(ValueError):
            L.parse(bad)


def test_block_present_but_unparseable_raises():
    with pytest.raises(ValueError, match="could not parse"):
        L.parse("Monthly limits\nsomething eBay changed\nRequest to list more")


def test_non_reconciling_amounts_raise():
    """Guards against grabbing the wrong numbers off a redesigned page."""
    bad = REAL.replace("$401,683.37listed and sold", "$99,999.00listed and sold")
    with pytest.raises(ValueError, match="amounts do not reconcile"):
        L.parse(bad)


def test_non_reconciling_quantities_raise():
    bad = REAL.replace("4,978listed and sold", "1,000listed and sold")
    with pytest.raises(ValueError, match="quantities do not reconcile"):
        L.parse(bad)


def test_rounding_slack_is_tolerated():
    ok = REAL.replace("$484,882.00 limit", "$484,882.50 limit")
    assert L.parse(ok)["amount_limit"] == 484882.50


def test_cross_check_flags_a_wide_gap(monkeypatch):
    import types
    fake = types.SimpleNamespace(get_limits=lambda: (7714, 10000.00))
    monkeypatch.setitem(sys.modules, "ebay_limits", fake)
    r = L.cross_check(hub=L.parse(REAL))
    assert r["agree"] is False
    assert r["delta_amount"] == pytest.approx(73198.63, abs=0.01)


def test_cross_check_agrees_when_close(monkeypatch):
    import types
    fake = types.SimpleNamespace(get_limits=lambda: (7714, 83198.63))
    monkeypatch.setitem(sys.modules, "ebay_limits", fake)
    r = L.cross_check(hub=L.parse(REAL))
    assert r["agree"] is True
    assert r["delta_pct"] == pytest.approx(0.0, abs=0.001)


# =============================================================================
# Zero-insertion-fee allowance. This is the THIRD limit on the store and the
# only one nothing in the pipeline tracked: check_limits.py watches quantity
# and dollars, so sourcing volume has been set with no reference to insertions.
# Premium Store covers 10,000 fixed-price insertions a month; past that eBay
# charges per insertion.
# =============================================================================
import datetime

INSERTIONS = (
    "Start:Sep 28, 2026 at 12:00am PDTEnd:Dec 31, 2026 at 11:59pm PSTUsed/Left:Available\n"
    "Premium Store Subscription – 10,000 Fixed Price Listings\n\n"
    "Pay no insertion fees for 10,000 listings.\n"
    "opens in a new window or tab\n\n"
    "Start:Dec 1, 2026 at 12:00am PSTEnd:Jan 1, 2027 at 12:00am PSTUsed/Left:1,508\n"
    "Promotional offers, 1508 used, 8492 left.\n"
)
DEC3 = datetime.date(2026, 12, 3)


def test_parses_used_and_left():
    d = L.parse_insertions(INSERTIONS, today=DEC3)
    assert d["used"] == 1508
    assert d["left"] == 8492
    assert d["total"] == 10000


def test_reads_the_plan_and_its_allowance():
    d = L.parse_insertions(INSERTIONS, today=DEC3)
    assert d["plan"] == "Premium Store Subscription"
    assert d["plan_allowance"] == 10000


def test_reads_the_right_window_not_the_earlier_one():
    """Two offers are listed; the allowance window is the one next to it."""
    d = L.parse_insertions(INSERTIONS, today=DEC3)
    assert d["start"] == datetime.date(2026, 12, 1)
    assert d["end"] == datetime.date(2027, 1, 1)


def test_burn_rate_and_exhaustion():
    d = L.parse_insertions(INSERTIONS, today=DEC3)
    assert d["days_elapsed"] == 3            # Dec 1,2,3 inclusive
    assert d["days_total"] == 31
    assert d["burn_per_day"] == pytest.approx(1508 / 3, abs=0.1)
    assert d["sustainable_per_day"] == pytest.approx(10000 / 31, abs=0.1)
    assert d["over_rate_pct"] == pytest.approx(55.8, abs=1.0)
    # 8492 left at 502.7/day exhausts mid-December, well before Jan 1
    assert d["exhaust_date"] < datetime.date(2026, 12, 25)


def test_projects_billable_overage():
    d = L.parse_insertions(INSERTIONS, today=DEC3)
    assert d["projected_total"] == pytest.approx(15583, abs=5)
    assert d["projected_billable"] == pytest.approx(5583, abs=5)


def test_no_overage_when_burn_is_under_the_allowance():
    slow = INSERTIONS.replace("Used/Left:1,508", "Used/Left:600") \
                     .replace("1508 used, 8492 left", "600 used, 9400 left")
    d = L.parse_insertions(slow, today=DEC3)
    assert d["projected_billable"] == 0
    assert d["over_rate_pct"] < 0


def test_missing_allowance_line_raises_not_returns_zero():
    """A silent 0 would read as 'no insertions used' -- the worst wrong answer."""
    with pytest.raises(ValueError, match="no zero-insertion-fee allowance"):
        L.parse_insertions("Monthly limits\n7,714more items\n")

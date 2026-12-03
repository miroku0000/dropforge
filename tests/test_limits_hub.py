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

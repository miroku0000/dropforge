# -*- coding: utf-8 -*-
"""Scrape-time FCC gate: RF products are decided before the listing exists.

Verified against production cases on 2026-12-05: of 9 RF products eBay hid for
a missing FCC ID, the old radio_filter caught 0 and this gate's RF scope
catches 9. The UNIKOO 4G walkie-talkie (FCC ID 2BQXTP150N on its Amazon page)
is ALLOWED rather than blocked -- that is the point of the gate.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fcc_gate
import listing_prefilter as PF

# Real titles of listings eBay hid for a missing FCC ID.
HIDDEN_RF = [
    "MIEBELY 1:16 Licensed Lamborghini Sian RC Car 2.4G Remote Control",
    "WiFi Weather Station with Rain Gauge and Wind Speed Sensor",
    "BLACKDOG Military Dog Shock Collar 2 Dogs (5-150lbs) Remote",
    "DEERC 9312E 1/18 Scale Fast RC Cars, 42+ KPH 4WD Off Road",
    "Sainlogic Wireless Smart Weather Station 12-in-1 with Sensor",
]
NON_RF = [
    "Stanley 20oz Insulated Stainless Steel Tumbler Pink",
    "WORKPRO 263-Piece Pink Tool Kit with Wide Mouth Storage Bag",
    "Sheba Perfect Portions Wet Cat Food 24 Count",
    "Rolife DIY Miniature Forest Tiny House Kit",
    "kate spade new york Women's Zippy Smooth Leather Wallet",
    "ONCE FOR ALL Safe Mandoline Slicer Pro",
]

PAGE_WITH_ID = "<html><body>Legal: FCC ID: 2BQXTP150N . Made in China</body></html>"
PAGE_NO_ID = "<html><body>Great product. Batteries included.</body></html>"


def test_hidden_rf_products_are_all_in_scope():
    for t in HIDDEN_RF:
        assert fcc_gate.in_scope(t) is True, t


def test_ordinary_products_are_not_in_scope():
    for t in NON_RF:
        assert fcc_gate.in_scope(t) is False, t


def test_non_rf_never_fetches_the_source_page():
    def boom(asin):
        raise AssertionError("non-RF item triggered a fetch: %s" % asin)
    for t in NON_RF:
        allow, why = fcc_gate.check("B0TEST00001", t, fetch=boom)
        assert allow is True
        assert why == "not RF"


def test_rf_with_published_fcc_id_is_allowed():
    allow, why = fcc_gate.check("B0GTK941H2",
                                "UNIKOO 4G LTE Walkie Talkies - 2 Pack Long Range Radios",
                                fetch=lambda a: PAGE_WITH_ID)
    assert allow is True
    assert "2BQXTP150N" in why


def test_rf_without_fcc_id_is_rejected():
    for t in HIDDEN_RF:
        allow, why = fcc_gate.check("B0TESTRF01", t, fetch=lambda a: PAGE_NO_ID)
        assert allow is False, t
        assert "no FCC ID" in why


def test_fetch_failure_fails_closed():
    def boom(asin):
        raise RuntimeError("crawlbase 520")
    allow, why = fcc_gate.check("B0TESTRF02", HIDDEN_RF[0], fetch=boom)
    assert allow is False
    assert "unverified" in why


def test_split_partitions_and_reports_reasons(tmp_path):
    cands = {"B0AAAAAAAA": NON_RF[0], "B0BBBBBBBB": HIDDEN_RF[0]}
    ok, bad = fcc_gate.split(cands, fetch=lambda a: PAGE_NO_ID,
                             log_path=str(tmp_path / "gate.jsonl"))
    assert list(ok) == ["B0AAAAAAAA"]
    assert list(bad) == ["B0BBBBBBBB"]
    assert "no FCC ID" in bad["B0BBBBBBBB"]


# ---- prefilter wiring -----------------------------------------------------
def test_prefilter_blocks_rf_without_an_id(monkeypatch):
    monkeypatch.setattr(PF, "_fcc_cache", {})
    monkeypatch.setattr("fcc_gate.check",
                        lambda a, t, **kw: (False, "RF device, no FCC ID on source page"))
    why = PF._gate_decision("B0TESTRF03", HIDDEN_RF[0])
    assert why and why.startswith("rf:")


def test_prefilter_lets_through_rf_with_an_id(monkeypatch):
    monkeypatch.setattr(PF, "_fcc_cache", {})
    monkeypatch.setattr("fcc_gate.check", lambda a, t, **kw: (True, "FCC ID 2BQXTP150N"))
    assert PF._gate_decision("B0GTK941H2", HIDDEN_RF[0]) is None


def test_prefilter_fcc_off_keeps_the_blanket_block(monkeypatch):
    monkeypatch.setattr(PF, "_fcc_cache", {})
    why = PF._gate_decision("B0TESTRF04", HIDDEN_RF[0], fcc=False)
    assert why and why.startswith("rf:")


def test_prefilter_non_rf_reasons_are_untouched(monkeypatch):
    monkeypatch.setattr(PF, "_fcc_cache", {})
    why = PF._gate_decision("B0TESTPEST", "Ortho Home Defense Insect Killer Spray")
    assert why is None or not why.startswith("rf:")

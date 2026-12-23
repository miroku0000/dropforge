# -*- coding: utf-8 -*-
"""RF evidence checks and the unconditional radio restriction."""
import pytest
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

@pytest.fixture(autouse=True)
def isolated_log(tmp_path, monkeypatch):
    monkeypatch.setattr(fcc_gate, "GATE_LOG", tmp_path / "decisions.jsonl")


def page(asin, detail="Batteries included."):
    return (f'<input name="ASIN" value="{asin}"><h1 id="productTitle">Bluetooth Earbuds K60</h1>'
            f'<div id="feature-bullets">Item model number: K60 {detail}</div>')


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
                                "Bluetooth Earbuds K60",
                                fetch=lambda a: page(a, "FCC ID: 2BQXTP150N"))
    assert allow is True
    assert "2BQXTP150N" in why


def test_rf_without_fcc_id_is_rejected():
    for t in HIDDEN_RF:
        allow, why = fcc_gate.check("B0TESTRF01", t, fetch=page)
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
    ok, bad = fcc_gate.split(cands, fetch=page,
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

@pytest.mark.parametrize("title", [
    "FRS handheld two-way radio", "GMRS transceiver", "PoC radio",
    "Replacement transmitting key fob for Ford", "UNIKOO 4G LTE Walkie Talkies",
])
def test_radio_ban_even_with_id(title):
    ok, why = fcc_gate.check("B0TEST1234", title, fetch=lambda _: pytest.fail("fetch"))
    assert not ok and why.startswith("radio:")


@pytest.mark.parametrize("title", [
    "Wired headphones", "Infrared remote control", "IR-only remote",
    "Silicone case for key fob", "Key fob shell only", "Walkie talkie carrying case",
    "Wireless charger", "GPS receiver only", "Smart garden kit", "LED desk light",
    "Passive case for Bluetooth earbuds", "Replacement band for smart watch",
])
def test_safe_products(title):
    assert fcc_gate.check("B0TEST1234", title, stage="publish", fetch=lambda _: pytest.fail("fetch"))[0]


@pytest.mark.parametrize("title", [
    "Wireless CarPlay adapter", "RC toy truck", "Bluetooth earbuds", "Smart watch",
    "Wireless keyboard", "Wireless weather station", "Remote training collar",
    "2.4GHz drone", "Z-Wave remote", "Zigbee smart plug", "Wireless microphone",
])
def test_no_id_blocks_publication(title):
    ok, why = fcc_gate.check("B0TEST1234", title, stage="publish", fetch=page)
    assert not ok and "no FCC ID" in why


def test_exact_variant_and_publication_boundary(tmp_path):
    import json
    asin = "B0TEST1234"
    def decide(**kwargs):
        return fcc_gate.check(asin, "Bluetooth earbuds K60", fetch=lambda a: page(a, "FCC ID: 2AHFT-K60"), **kwargs)
    assert decide(model="K60") == (True, "FCC ID 2AHFT-K60")
    assert not decide(model="K61")[0]
    assert not decide(stage="publish")[0]
    assert decide(stage="publish", specific="2AHFT-K60")[0]
    assert not fcc_gate.check(asin, "Bluetooth earbuds", fetch=lambda _: page("B0TEST1235", "FCC ID: 2AHFT-K60"))[0]
    records = [json.loads(line) for line in fcc_gate.GATE_LOG.read_text().splitlines()]
    assert [r["decision"] for r in records] == ["pass", "hold", "hold", "pass", "hold"]
    assert records[2]["fcc_id"] == "2AHFT-K60"


@pytest.mark.parametrize("html", [
    "https://example.org/FCC ID: 2AHFT-K60", "offerListingId=%2BjfCC4tMTIrBxFYCelczRB2J",
    "<script>FCC ID: 2AHFT-K60</script>", "FCC Part 15", "FCC 2AHFT-K60",
    "FCC ID: 2AHFT-K60 and FCC ID: 2AHFT-K61",
])
def test_parser_rejects_noise(html):
    assert fcc_gate._guard().find_fcc_id(html)[0] is None


def test_submission_routes_do_not_send_rf(monkeypatch):
    import batch_uploader, batch_uploader_newegg, batch_uploader_homedepot, ai_relist_proven_sellers
    import requests
    calls = []
    def post(url, **kwargs):
        calls.append(kwargs["json"]["product_ids"])
        return requests.Response()
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(PF, "active_asins", lambda _: set())
    monkeypatch.setattr(fcc_gate, "_fetch", lambda a, _: page(a, "FCC ID: 2AHFT-K60"))
    ids = ["B0TEST1234", "B0TEST1235", "B0TEST1236", "B0TEST1237"]
    titles = dict(zip(ids, ["Bluetooth earbuds K60", "Walkie talkie", "Wired headphones"]))
    for uploader in [batch_uploader, batch_uploader_newegg, batch_uploader_homedepot]:
        uploader.upload_batch_to_priceyak(ids, "mock", titles)
    monkeypatch.setattr(ai_relist_proven_sellers, "_TITLES", titles)
    ai_relist_proven_sellers.submit_to_priceyak(ids, "mock")
    assert calls == [[ids[2]]] * 4


def test_ambiguous_remote_and_infrared():
    title = "180W LED Flood Light Outdoor with Remote"
    assert fcc_gate.in_scope(title)
    ok, reason = fcc_gate.check("B0TEST1234", title, fetch=lambda a: page(a, "Connectivity Protocol Zigbee").replace("Bluetooth Earbuds", "Lamp"))
    assert not ok and "no FCC ID" in reason
    ok, reason = fcc_gate.check("B0TEST1234", title, fetch=lambda a: page(a, "IR remote control").replace("Bluetooth Earbuds", "Lamp"))
    assert ok


def test_today_regression():
    import csv
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "FCC_227666278753_20261217.csv"
    if not path.exists():
        pytest.skip("Local Dec 17 sweep unavailable")
    with path.open(encoding="utf-8-sig") as stream:
        titles = [row["Title"] for row in csv.DictReader(stream)]
    assert len(titles) == 62
    assert not [t for t in titles if not fcc_gate.in_scope(t)]


def test_product_spec_only_trigger():
    html = page("B0TEST1234", "Connectivity Protocol Zigbee").replace("Bluetooth Earbuds", "Lamp")
    assert not fcc_gate.check("B0TEST1234", "Lamp", product_page=html)[0]
    assert not fcc_gate.check("B0TEST1234", "", fetch=lambda a: html, stage="publish")[0]
    assert not fcc_gate.check("B0TEST1235", "Lamp", product_page=html)[0]

# -*- coding: utf-8 -*-
"""Brand-agnostic ban on plug-in "energy saver" boxes (EU Safety Gate 26393).

Four Stopwatt ASINs were hidden across 2026-12-02/03 and every one was caught
only by the literal brand name, so the same device under a new name would have
gone straight through. The rule requires BOTH a saving claim AND a plug/box form
factor, which is the line between the recalled device and ordinary goods.
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pytest
import title_gate as T

# The four real titles, verbatim from GetItem.
REAL = [
    "Stopwatt SmartPlug Device, Electricity Saving Box, Stop Watt Device Plug-in B",
    "Stopwatt 8 Pack Smart Plug Device, Stop watt Power Plug Pro for Household, Of",
    "Stopwatt 8Pack Plug-in Voltage Protector for Home Appliance, Electricity Savi",
    "Stopwatt 6 Pack Plug-in Voltage Protector for Home Appliance, Electricity Sav",
]
# Same products with the brand removed -- the whole point of the extension.
BRANDLESS = [
    "SmartPlug Device, Electricity Saving Box, Plug-in Breaker 90V-250V",
    "8 Pack Smart Plug Device, Power Plug Pro for Household, Office",
    "8Pack Plug-in Voltage Protector for Home Appliance, Electricity Saving",
    "6 Pack Plug-in Voltage Protector for Home Appliance, Electric Saver",
]
OTHER_BRANDS = [
    "Energy Saver Device Plug in Power Saving Box 90-250V Household",
    "Power Saver Pro Electricity Saving Device for Home 30KW",
    "Watt Stopper Electricity Saver Plug 2 Pack",
    "Pro Power Save Device Reduce Electricity Bill Household 90-250V",
    "ElectriSaver Plug-in Energy Saving Module for Home",
    "Voltage Optimizer Plug Save Energy Up To 30%",
    "EcoWatt Power Saving Box Plug In Electricity Saver",
]


@pytest.mark.parametrize("title", REAL)
def test_the_four_hidden_stopwatt_titles_are_blocked(title):
    assert T.blocked(title) is True


@pytest.mark.parametrize("title", BRANDLESS)
def test_blocked_without_the_brand_name(title):
    """The gap this closes: two of these passed every rule before."""
    r = T.why(title)
    assert r is not None, "brandless variant slipped through: %r" % title


@pytest.mark.parametrize("title", OTHER_BRANDS)
def test_other_brands_of_the_same_device_are_blocked(title):
    assert T.blocked(title) is True


# --- collateral: ordinary electrical goods must be untouched -----------------
LEGIT = [
    "SMALLRT 16 Outlet Power Strip Tower USB Charger 2 Pack",
    "Outlet Extender Surge Protector - 6 Outlet Splitter with 4 USB Ports",
    "Ortis Voltage Protector for Refrigerator Surge Protector 1800W",
    "Extension Cord with Multiple Outlets, Power Strip Tower, 10 FT",
    "Energy Saving LED Light Bulbs 60W Equivalent E26 Base 4-Pack",
    "NS 700W Equivalent 10500LM Corn Bulbs (1-Set) - 90% Energy Saving, IP6",
    "Energy Star Certified Dehumidifier 50 Pint for Basement",
    "Energy Saving Dehumidifier for Home 30 Pint Quiet",
    "9070C Spark Plug Wire Set Accel Extreme 9000 Compatible with LS",
    "Xuhal 200 Pairs Corded Ear Plugs Bulk NRR 29dB Reusable",
    "Capri Blue Pura Smart Home Plug-in Diffuser Refills",
    "BASEPORT Premium HDMI Outlet Wall Plate, Media Outlet Double Gang",
]


@pytest.mark.parametrize("title", LEGIT)
def test_ordinary_electrical_goods_not_blocked_as_power_savers(title):
    r = T.why(title)
    assert not (r and "power-saver" in r), "false positive: %r -> %s" % (title, r)


def test_powersaves_cheat_cartridge_is_not_a_power_saver():
    """Found in the 7,510-title cache sweep: "Powersaves" here means game SAVES.
    power + sav + "device" matched and this was blocked before the exclusion."""
    t = "Action Replay Powersaves Cheat Device for 3ds Games"
    assert T.POWER_SAVER.search(t), "pattern should still match the raw words"
    assert T.POWER_SAVER_EXCLUDE.search(t), "exclusion should fire"
    r = T.why(t)
    assert not (r and "power-saver" in r), "cheat cartridge blocked as a power saver"


def test_saving_claim_alone_is_not_enough():
    """An energy-saving claim with no plug/box form factor must not block."""
    assert not (T.why("Energy Saving Washing Machine 4.5 cu ft") or "").startswith("banned: power-saver")


def test_form_factor_alone_is_not_enough():
    """A plug with no saving claim must not block on this rule."""
    r = T.why("6 Outlet Wall Plug Adapter Tap White")
    assert not (r and "power-saver" in r)


# --- gaps found by the Issue Resolution Center triage (2026-12-05) ----------
# 117 ended listings in the IRC; today's gate blocked 68. Two single-case gaps
# were closed here. Real titles from the IRC.
IRC_GAPS = [
    "Range Technology RA007 DFM Module Compatible with GM Refresh V8 Trucks and SUV",
    "Magnetic Flashing Strobe Lights/w Controller, R/B 2-Pcs 2pin",
]
IRC_GAP_VARIANTS = [
    "AFM DFM Disabler Device for Chevy Silverado 5.3L",
    "Police Strobe Light Bar Red Blue Emergency",
]
# Must stay listable -- these share words with the rules above.
IRC_COLLATERAL = [
    "Range Kleen Burner Drip Pans 4 Pack Chrome",
    "Range Rover Sport Floor Mats All Weather Black",
    "LED Light Bar 52 inch Off Road Driving Lamp White",
    "Blue and Red Christmas String Lights 100 Count",
    "Strobe Light Party Disco DJ Stage Lighting White",
    "Rain Guards for Chevy Silverado in-Channel Extra Durable",
    "Dr. Teals Epsom Salt Lavender 3 lb",
]


def test_irc_emissions_and_police_gaps_now_blocked():
    import title_gate
    for t in IRC_GAPS + IRC_GAP_VARIANTS:
        assert title_gate.why(t), t


def test_irc_rules_do_not_catch_ordinary_goods():
    import title_gate
    for t in IRC_COLLATERAL:
        assert title_gate.why(t) is None, "%s -> %s" % (t, title_gate.why(t))

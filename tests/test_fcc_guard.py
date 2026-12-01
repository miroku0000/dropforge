"""The FCC guard: what counts as an RF listing, and what counts as an FCC ID.

Both halves decide whether a live listing gets revised or ENDED, so a false
positive on either side costs real inventory and a false negative lets eBay
remove the listing instead.
"""
import pytest

import ai_ebay_fcc_guard as G


# ------------------------------------------------------------------ FCC ID
@pytest.mark.parametrize("page,expected", [
    ("<p>FCC ID: 2BKPL-T3</p>", "2BKPL-T3"),
    ("<div>FCC ID 2AHFT-K60</div>", "2AHFT-K60"),
    ("Legal Disclaimer FCC ID: A3LSMG990U compliance", "A3LSMG990U"),
    # label and value split across table cells -- tags are stripped first
    ("<td>FCC ID</td><td>2A2TS-RT68</td>", "2A2TS-RT68"),
    ("fcc id: 2bkpl-t3", "2BKPL-T3"),
    ("<li>FCC ID # ZCL-WM200</li>", "ZCL-WM200"),
    ("<b>FCC Identifier: 2AB9N-X1</b>", "2AB9N-X1"),
    ("FCC No. 2AKPL-9Z", "2AKPL-9Z"),
])
def test_real_fcc_ids_are_found(page, expected):
    val, _where = G.find_fcc_id(page)
    assert val == expected


@pytest.mark.parametrize("page", [
    "This device complies with FCC rules part 15",
    "FCC Part 15 Subpart B",
    "FCC Part15 Class B digital device",
    "Complies with FCC CFR47",
    "<span>Item model number: K60</span>",
    "no mention at all here",
    "",
])
def test_boilerplate_and_absence_never_yield_an_id(page):
    """Regulatory text is not an ID. Returning one here would stamp a bogus FCC ID
    onto a live listing, which is worse than the missing specific."""
    val, _where = G.find_fcc_id(page)
    assert val is None


def test_absence_is_distinguished_from_unparseable():
    _v, why = G.find_fcc_id("no mention at all here")
    assert "no 'FCC' string" in why
    _v, why2 = G.find_fcc_id("Complies with FCC rules")
    assert "mentions FCC" in why2


# -------------------------------------------------------------- RF scoping
@pytest.mark.parametrize("title", [
    "Retevis RT68 Business FRS Walkie Talkies Long Range 6 Pack",
    "Wireless Microphones, Professional Dual Karaoke Microphone for Singing",
    "2 in 1 Wireless Lavalier Lapel Microphone for iPhone",
    "DIY Key Fob Replacement Kit Fits for Lexus RX350",
    "Baofeng Two Way Radio UHF VHF Dual Band",
    "VTech Baby Monitor with 5 inch Screen",
])
def test_rf_emitters_are_in_scope(title):
    ok, _why = G.in_rf_scope(title, None)
    assert ok is True


@pytest.mark.parametrize("title", [
    "Wireless Charger 15W Fast Charging Pad for iPhone",
    "Stainless Steel Water Bottle 32oz Insulated",
    "USB C Charger Block 65W 3-Port Wall Charger",
    "Pee Pads for Dogs 36x48 100 Count",
])
def test_non_rf_is_out_of_scope(title):
    """The guard ends listings, so anything it cannot justify as an RF emitter must
    fall outside scope -- 'wireless' alone is not enough. A wireless CHARGER is
    inductive, not a transmitter, and stays out."""
    ok, _why = G.in_rf_scope(title, None)
    assert ok is False


def test_bluetooth_speaker_is_now_in_scope():
    """SCOPE CHANGE 2026-12-01 (change order 2026-12-01-FCC-SCOPE).

    Previously this case asserted a Bluetooth speaker was OUT of scope, back
    when the guard covered only two-way radios. Randy's comprehensive RF review
    defines scope as "anything with a radio transmitter/receiver (cellular, GPS,
    WiFi, Bluetooth, RF remote)", and a Bluetooth speaker is a 2.4 GHz
    transmitter that eBay expects an FCC ID for. The expectation is inverted
    deliberately -- this is a policy change, not a regression.
    """
    ok, why = G.in_rf_scope("Bluetooth Speaker Waterproof Portable", None)
    assert ok is True
    assert "bluetooth" in why.lower()


@pytest.mark.parametrize("title", [
    "Antenna for Walkie Talkie SMA-F Dual Band",
    "Carrying Case for Two Way Radio, Nylon Pouch",
    "Windscreen Pop Filter for Wireless Microphone",
    "Belt Clip for Walkie Talkie Replacement",
])
def test_passive_accessories_are_excluded_even_when_rf_words_appear(title):
    ok, why = G.in_rf_scope(title, None)
    assert ok is False
    # The reason now names the matched word ("excluded: 'Antenna'") instead of
    # the bare "excluded accessory", so the diagnostic says WHICH word fired.
    # Behaviour is unchanged -- only the message is more specific.
    assert why.startswith("excluded")


def test_rf_category_alone_is_review_not_action():
    """SCOPE CHANGE 2026-12-01 (change order 2026-12-01-FCC-SCOPE).

    This previously asserted that an RF category qualified a listing on its own.
    It no longer does, deliberately. The dry run of the widened guard proposed
    ENDING 31 listings on category membership alone -- motor oil, gear oil,
    beach towels, sunscreen, dog toys, a door handle -- because this store's
    eBay categories are unreliable (Step 0-CAT2 exists to repair them). Since
    the guard ends listings, a destructive action now requires title evidence
    of a radio; category-only matches surface via needs_rf_review() instead.
    """
    ok, why = G.in_rf_scope("Generic handheld unit, 6 pack", "119110")
    assert ok is False
    assert "119110" in why and "review only" in why
    assert G.needs_rf_review("Generic handheld unit, 6 pack", "119110")[0] is True


def test_empty_title_is_not_in_scope():
    assert G.in_rf_scope(None, None)[0] is False
    assert G.in_rf_scope("", "")[0] is False

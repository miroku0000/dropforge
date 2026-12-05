# -*- coding: utf-8 -*-
"""Scope tests for the FCC guard after the 2026-12-01 comprehensive RF review."""
import os, sys
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_ebay_fcc_guard as G


def scope(title, cat=""):
    return G.in_rf_scope(title, cat)[0]


# ---- the hide that triggered the review -------------------------------------
def test_souyie_gps_smart_watch_now_in_scope():
    t = 'SOUYIE GPS Smart Watch for Men, 1.43" AMOLED Display Rugged Fitness Tracker'
    assert scope(t, "111289") is True


# ---- the analogue/quartz carve-out must survive ------------------------------
def test_quartz_watch_not_in_scope():
    assert scope("Invicta Pro Diver Women's 8943 Quartz Watch - Gold", "111289") is False


def test_mechanical_watch_not_in_scope():
    assert scope("Seiko 5 Automatic Self-Winding Mechanical Watch", "15277") is False


def test_watch_with_no_radio_evidence_not_in_scope():
    assert scope("Leather Dress Watch, Roman Numerals", "15277") is False


def test_gps_watch_in_scope():
    assert scope("GPS Running Watch for Men & Women, Distance Tracking", "15277") is True


def test_kids_cellular_phone_watch_in_scope():
    assert scope("4G GPS Smart Watch for Kids, Children Cell Phone Watch", "1277") is True


# ---- false positives found during the review --------------------------------
def test_protein_shake_5g_fiber_not_rf():
    t = "Ensure Plant-Based Protein Shake With 20g Protein, 5g Fiber, Ready to Drink"
    assert scope(t, "11776") is False


def test_wired_earbuds_not_rf():
    t = "Linsoul KZ ZS10 Pro, 4BA+1DD 5 Driver in Ear Monitor, HiFi Wired Earbuds"
    assert scope(t, "112529") is False


def test_wood_router_not_rf():
    assert scope("GALAX PRO Router Tool, Wood Router with Fixed Base", "122829") is False


def test_outlet_extender_not_rf():
    assert scope("Outlet Extender Surge Protector - 6 Outlet Splitter", "67779") is False


def test_airtag_wallet_is_passive_accessory():
    assert scope("Airtag Wallet for Men Smart Wallet for Air Tag RFID", "164795") is False


# ---- newly covered RF families ----------------------------------------------
def test_drone_in_scope():
    assert scope("2K HD Drone with Camera, Foldable FPV RC Quadcopter", "123847") is True


def test_wifi_picture_frame_in_scope():
    assert scope('10.1 inch Smart WiFi Digital Picture Frame', "150044") is True


def test_gps_vehicle_tracker_in_scope():
    assert scope("Hidden GPS Tracker for Vehicles | 4G Real-Time", "156955") is True


def test_garage_door_remote_in_scope():
    assert scope("Genie 40658R Universal 4-Button Garage Door Opener Remote", "115699") is True


def test_doorbell_camera_in_scope():
    assert scope("aosu Video Doorbell Camera Wireless, 2K QHD", "88433") is True


def test_bluetooth_device_in_mixed_category_in_scope():
    # Mixed leaf: carried by title, not category.
    assert scope("Alcedo Smart Body Fat Scale, Bluetooth, White", "108298") is True


def test_bluetooth_meat_thermometer_in_scope():
    assert scope("TempPro Bluetooth Meat Thermometer Digital, Wireless", "117026") is True


def test_walkie_talkie_still_in_scope():
    assert scope("Retevis RT22 Long Range Walkie Talkies for Adults", "119110") is True


# ---- mixed categories are NOT blanket-covered -------------------------------
def test_mixed_audio_category_not_blanket_covered():
    assert "112491" not in G.RF_CATEGORIES
    assert "102491" not in G.RF_CATEGORIES


def test_never_rf_category_beats_title_match():
    # Even an explicit radio word cannot pull a supplement listing into scope.
    assert scope("Protein Shake with Bluetooth app", "11776") is False


# ---- "wired" must not exclude non-audio radios (regression from the fix) -----
def test_wired_vehicle_gps_tracker_still_in_scope():
    # Hard-wired to the car battery, but still a cellular/GPS transmitter.
    t = "Optimus Wired Vehicle GPS Tracker - Car Battery Powered"
    assert scope(t, "149976") is True


def test_wired_bluetooth_headset_still_in_scope():
    # "Wired" plus an explicit radio word: the radio wins.
    assert scope("Headset with Wired and Bluetooth modes", "100224") is True


def test_wired_in_ear_monitor_still_excluded():
    t = "Linsoul KZ ZS10 Pro, in Ear Monitor, HiFi Wired Earbuds"
    assert scope(t, "112529") is False


# =============================================================================
# Category alone must NEVER be actionable. The 2026-12-01 dry run proposed
# ending 31 listings on category membership alone -- motor oil, gear oil, beach
# towels, sunscreen, dog toys, a door handle -- because this store's eBay
# categories are unreliable (Step 0-CAT2 exists to repair them). The guard ENDS
# listings, so a destructive action requires title evidence of a radio.
# =============================================================================
MISCATEGORISED = [
    ("Lucas Oil 10046 Heavy Duty 80W-90 Gear Oil - 1 gal", "88433"),
    ("Valvoline Restore & Protect Full Synthetic 5W-20 Motor Oil", "180964"),
    ("Urban Villa Set of 6 Turkish Beach Towel Oversized 36x72", "115949"),
    ("RLB-HILON Metal Right Door Handle Repair Kits", "180964"),
    ("Washable Markers Bulk, 16 Colors, 256 Count", "150044"),
    ("Peachy Tinted Facial Sunscreen SPF 50", "123847"),
    ("Sosation 10 Pcs Dog Chew Toys for Aggressive Chewers", "123847"),
    ("Simple Modern Water Bottle with Straw & Handle | 24oz", "150044"),
    ("Shower Head with Handheld Spray - Dual High Pressure", "88433"),
    ("Bagstellar Teacher Tote Bag for Women, 15.6in Laptop", "123847"),
]


@pytest.mark.parametrize("title,cat", MISCATEGORISED)
def test_miscategorised_non_radio_is_not_actionable(title, cat):
    ok, why = G.in_rf_scope(title, cat)
    assert ok is False
    assert "review only" in why


@pytest.mark.parametrize("title,cat", MISCATEGORISED)
def test_miscategorised_non_radio_goes_to_review_instead(title, cat):
    assert G.needs_rf_review(title, cat)[0] is True


def test_category_alone_is_not_actionable_even_for_smart_watches():
    """SCOPE CHANGE within 2026-12-01-FCC-SCOPE: an earlier revision of this fix
    treated category membership as sufficient. It is not -- see above."""
    ok, why = G.in_rf_scope("Generic wearable, 1.4 inch display", "111289")
    assert ok is False
    assert "review only" in why
    assert G.needs_rf_review("Generic wearable, 1.4 inch display", "111289")[0] is True


# ---- genuine radios that only category used to catch -------------------------
def test_rc_drift_car_in_scope_by_title():
    assert scope("VoleRusher RC 1/43 Scale Drift Car - 4WD Mini RC Car", "100058") is True


def test_wireless_weather_station_in_scope_by_title():
    assert scope("BOZYBO Weather Station Wireless Indoor Outdoor Thermometer", "115949") is True


def test_wwvb_weather_station_in_scope_by_title():
    assert scope("308-1417 Wireless Barometric Pressure Weather Station with WWVB", "103925") is True


def test_review_tier_is_empty_for_non_rf_categories():
    assert G.needs_rf_review("Dog Chew Toy", "11700")[0] is False


# ---- plural gap exposed when category stopped being actionable ---------------
@pytest.mark.parametrize("title", [
    "Retevis RT22 Long Range Walkie Talkies for Adults",
    "Pxton Walkie Talkies 6 Pack Long Range UHF Radios",
    "Wireless Microphones, Professional Dual Karaoke",
    "Genie Single Button Garage Door Opener Remotes (2 Pack)",
    "QFQWZR Tracker Smart Tags - Bluetooth Key Finders",
])
def test_plural_rf_nouns_match(title):
    assert scope(title, "") is True


# =============================================================================
# FCC ID extraction guards. On 2026-12-01 the extractor pulled
# "4TMTIRBXFYCELCZRB2J" out of an Amazon base64 offerListingId -- the literal
# letters "fCC" inside the token matched case-insensitively -- and that
# 19-character non-ID was written to a live eBay listing.
# =============================================================================
BASE64_BLOB = ('se,"showFractionalPartIfEmpty":true,"offerListingId":"%2BeukTmdf79Vehcj'
               'PfdmLUDyZ3N2Bkp%2BjfCC4tMTIrBxFYCelczRB2JjK9oEoq85pP0fOEySLPkHGh1ADJzew1age95yX"')


def test_base64_offer_listing_id_is_not_an_fcc_id():
    val, why = G.find_fcc_id(BASE64_BLOB)
    assert val is None, "extracted %r out of a base64 token" % val


def test_fcc_id_longer_than_17_chars_rejected():
    assert G.find_fcc_id("FCC ID: ABCDE12345678901234")[0] is None


def test_fcc_letters_inside_a_word_rejected():
    assert G.find_fcc_id("the offCC1234567 marker")[0] is None


def test_genuine_labelled_fcc_id_still_found():
    val, _why = G.find_fcc_id("Compliance info. FCC ID: 2BQXTP150N . Lifetime warranty")
    assert val == "2BQXTP150N"


def test_genuine_fcc_id_with_hyphen_still_found():
    val, _why = G.find_fcc_id("Label reads FCC ID 2AB32-X9900 on the back")
    assert val == "2AB32-X9900"


def test_regulatory_boilerplate_is_not_an_id():
    for t in ("Complies with FCC Part 15 rules",
              "This device meets FCC Class B limits",
              "FCC compliance statement included"):
        assert G.find_fcc_id(t)[0] is None, t


# ---- the three 2026-12-02 hides: caught by TITLE, not by category -----------
@pytest.mark.parametrize("title,cat", [
    ("SOUYIE Smart Bracelet for Men Women, 24/7 Health Activity Fitness Trackers", "15274"),
    ("Smart Watch Fitness Trackers for Men Women, 24/7 Health Activity Monitor", "15274"),
    ("Smart Bracelet for Women, 24/7 Wearable Health Activity Fitness Trackers", "15277"),
])
def test_dec2_wearable_hides_in_scope(title, cat):
    assert scope(title, cat) is True


def test_dec2_hides_would_be_caught_without_their_category():
    # The point of title-first evidence: 15274 was not in RF_CATEGORIES when
    # these three were hidden, and the guard still catches them.
    t = "SOUYIE Smart Bracelet for Men Women, 24/7 Health Activity Fitness Trackers"
    assert scope(t, "") is True


# --- "smart tag" false positives (2026-12-05) ------------------------------
# A bare "smart tag" token matched LEGO "SMART Play ... SMART Tags" sets --
# printed/passive NFC tags that need no FCC ID. 3 of 19 production blocks on
# 2026-12-02 were those sets.
LEGO_SMART_TAGS = [
    "LEGO Star Wars SMART Play Set with SMART Tags Collectible",
    "LEGO Star Wars 75192 Millennium Falcon SMART Tags Display",
    "LEGO SMART Play Building Set SMART Tags Bundle",
]
REAL_TRACKERS = [
    "Apple AirTag 4 Pack Bluetooth Item Finder",
    "Tile Mate Bluetooth Tracker 2024",
    "Smart Tag Bluetooth Tracker Key Finder for Luggage",
    "Samsung Galaxy SmartTag2 GPS Locator Tracker",
    "Smart Tags 4 Pack Item Locator for Keys",
]


def test_lego_smart_tags_are_not_rf():
    import ai_ebay_fcc_guard as G
    for t in LEGO_SMART_TAGS:
        ok, why = G.in_rf_scope(t, "")
        assert ok is False, "%s -> %s" % (t, why)


def test_real_trackers_still_in_rf_scope():
    import ai_ebay_fcc_guard as G
    for t in REAL_TRACKERS:
        ok, why = G.in_rf_scope(t, "")
        assert ok is True, "%s -> %s" % (t, why)

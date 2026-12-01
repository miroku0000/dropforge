# -*- coding: utf-8 -*-
"""Scope tests for the FCC guard after the 2026-12-01 comprehensive RF review."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_ebay_fcc_guard as G


def scope(title, cat=""):
    return G.in_rf_scope(title, cat)[0]


# ---- the hide that triggered the review -------------------------------------
def test_souyie_gps_smart_watch_now_in_scope():
    t = 'SOUYIE GPS Smart Watch for Men, 1.43" AMOLED Display Rugged Fitness Tracker'
    assert scope(t, "111289") is True


def test_smart_watch_category_alone_is_enough():
    assert scope("Generic wearable, 1.4 inch display", "111289") is True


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

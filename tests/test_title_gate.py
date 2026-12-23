import datetime

import pest_filter
import title_gate
import listing_prefilter
import ai_ebay_title_sweep as sweep
import ai_ebay_policy_gate as pg
import ai_ebay_fcc_guard as fcc

# Titles eBay actually hid between 24 Nov and 3 Dec 2026, by the class that must stop them.
HIDDEN = {
    "rf": ["TOZO NC9 Pro Active Noise Cancelling Wireless Earbuds, LDAC Hi-Res Audio",
           "Diamond Smart Watch for Women, 1.19\" AMOLED, Bluetooth Call, Fitness Tracker",
           "GL.iNet GL-AX1800(Flint) WiFi 6 Router -Dual Band Gigabit Wireless Internet",
           "Digital Picture Frame, 10.1 Inch Digital Photo Frame with 1280 * 800 HD",
           "2 in 1 Wireless Lavalier Lapel Microphone for iPhone iPad Android"],
    "banned": ["Stopwatt 8Pack Plug-in Voltage Protector for Home Appliance",
               "75 Watt Incandescent Light Bulbs, A19 E26 frosted bulb, warm white",
               "UltraSpa Skincare BIOLabs PRO Natural Bioidentical Estriol Beauty Cosmetic",
               "Maxi-Cosi RodiSport Kids Booster Car Seat - Stone",
               "Byrna Pepper Projectiles - Self Defense Pepper Balls",
               "VigRx Plus - Buy 3 Get 2 Free!",
               "Kojie San Skin Brightening Soap - Original Kojic Acid Soap"],
    "pest": ["Terro T300B 16-Pack Liquid Ant Baits",
             "Kate's Home & Garden Peppermint Oil Spray for Bugs, Ants, Spiders (1 Gal)"],
}

# Live on 2026-12-03 and read by hand as "could be taken for a pesticide".
WIDE = ["PetArmor Plus Flea & Tick Topical Dogs 89-132 lbs, 6-Month 6 count",
        "Broad Spectrum Dewormer for Cats for Tapeworm, Roundworm, Hookworm",
        "Airmax MuckAway Bacteria Enzyme Tablets for Ponds & Lakes, 8 Scoops",
        "Aquascape Beneficial Bacteria Water Treatment for Ponds, Pro Contractor Grade",
        "Purell LTX-12 Advanced Hand Sanitizer Gel Refill, 2ct x 1200 mL",
        "WipeEssentials Antibacterial Hand Sanitizer Wipes - 360 Count",
        "Ozone Generator 45,000mg/h, Home/Industrial O3 Car Deodorizer",
        "Smart Toilet UV-C Sanitizing &Odor-Control System",
        "Pet Spray Deterrent System Refill, CAT SSS Refill [ 4 Pack ]",
        "Magnetic Screen Door, Keep Bugs Out, Pet & Kid Friendly",
        "Dusk to Dawn Bug Light Bulb Outdoor,12 Pack Amber Bug Light Bulb",
        "Pine-Sol CloroxPro Multi-Surface Cleaner, Original Pine, 80 fl. oz.",
        "Equine Topical Care Ointment for Horses, Nitrofurazone, 1 lb",
        "In Stock - Water Preserver Concentrate For 55 Gallon Drum Storage"]

# Share a word with the rules above and must stay listable.
CLEAN = ["Non-Toxic Stainless Steel Mixing Bowls, Glass Lids, Plastic Free, 5-Pcs",
         "230W 4000 GPH Pond Pump, Ultra Quiet Heavy Duty Submersible Water Pump",
         "Giant Inflatable Kiddie Pool - Family and Kids Inflatable Rectangular Pool",
         "Heated Bird Bath, 3 Easy Ways to Mount Heavy Duty Metal Pedestal",
         "Levoit Air Purifier for Home Pets Bedroom Dorm Room",
         "Car Seat Cover for Trucks, Waterproof Front Seat Protector",
         "Spa Luxetique Gifts for Women 15pc White Jasmine Spa Gift Baskets Set",
         "Tick Tock Wall Clock 12 Inch Silent Non-Ticking",
         "Timex Men's Expedition Metal Field 37mm Watch Brown/Silver/Natural",
         "Martingale Training Collar for Dogs, Nylon, Large",
         "Ultrasonic Cleaner, Professional Ultrasonic Jewelry Cleaner for Diamond Ring",
         "RANZ 5LB Spray Millet for Birds, Natural Sun-Dried Treat for Parakeets"]


def test_every_hidden_title_is_refused_with_the_right_class():
    for cls, titles in HIDDEN.items():
        for t in titles:
            r = title_gate.why(t)
            assert r and r.startswith(cls), (cls, t, r)


def test_wide_pesticide_reading():
    for t in WIDE:
        assert pest_filter.is_pest_wide(t), t
        assert title_gate.why(t).startswith("pest"), t


def test_clean_titles_pass():
    for t in CLEAN:
        assert title_gate.why(t) is None, (t, title_gate.why(t))


def test_rf_can_be_left_to_the_fcc_guard():
    t = "Dog Shock Collar with Remote - 4200FT Dog Training Collar"
    assert title_gate.why(t).startswith("rf")
    assert title_gate.why(t, rf=False) is None
    assert fcc.in_rf_scope(t, "")[0]
    assert not fcc.in_rf_scope("Martingale Training Collar for Dogs, Nylon", "")[0]


def test_prefilter_drops_by_title(tmp_path, monkeypatch):
    monkeypatch.setattr(listing_prefilter, "DATA_DIR", str(tmp_path))
    for name in ("load_blacklist", "load_rejected", "load_pest_asins", "load_policy_quarantine", "load_overpriced"):
        monkeypatch.setattr(listing_prefilter, name, lambda: set())
    titles = {"B000000001": "Stainless Steel Mixing Bowls", "B000000002": "Wireless Earbuds Bluetooth 5.3",
              "B000000003": "Hand Sanitizer Gel 8 oz", "B000000004": "Terro Liquid Ant Baits",
              "B000000005": "Stopwatt Power Saver"}
    monkeypatch.setattr("fcc_gate.GATE_LOG", tmp_path / "fcc.jsonl")
    monkeypatch.setattr("fcc_gate._fetch", lambda *args: "")
    kept, dropped = listing_prefilter.filter_asins(list(titles) + ["B000000006"], titles=titles)
    assert kept == ["B000000001", "B000000006"]            # no title -> cannot be judged, passes
    assert dropped["pest_title"] == ["B000000003", "B000000004"]
    assert dropped["policy_title"] == ["B000000002", "B000000005"]
    log = (tmp_path / "title_gate_log.tsv").read_text(encoding="utf-8")
    assert "B000000002" in log and "rf:" in log


def test_sweep_finds_only_non_rf_classes():
    L = [{"itemid": 1, "title": "Hand Sanitizer Gel", "product": {"product_id": "b000000001"}, "price": 2500},
         {"itemid": 2, "title": "Wireless Earbuds Bluetooth", "product": {"product_id": "B000000002"}},
         {"itemid": 3, "title": "Mixing Bowls"}]
    rows = sweep.find(L)
    assert [(r["itemid"], r["cls"], r["asin"], r["price"]) for r in rows] == [("1", "pest-wide", "B000000001", 25.0)]


def test_policy_gate_seen_ledger(tmp_path):
    p = str(tmp_path / "seen.tsv")
    day = datetime.date(2026, 12, 3)
    pg.mark_seen("111", p, day - datetime.timedelta(days=30))
    pg.mark_seen("222", p, day - datetime.timedelta(days=2))
    pg.mark_seen("333", p, day)
    assert pg.load_seen(p, day) == {"222", "333"}
    assert "111" not in open(p, encoding="utf-8").read()       # old rows are pruned
    assert pg.load_seen(str(tmp_path / "missing.tsv"), day) == set()

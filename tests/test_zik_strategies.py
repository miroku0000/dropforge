import brand_flags
import priority_terms
import zik_import
import ai_zik_autopilot_scan as az

BRANDS = {"cuisinart", "john deere", "bob", "top knobs"}


def test_brand_in_leading_words_any_length():
    assert brand_flags.brand_in("Bob Stroller Rain Cover", BRANDS) == "bob"
    assert brand_flags.brand_in("John Deere Tractor Seat", BRANDS) == "john deere"


def test_brand_in_anywhere_needs_a_long_name():
    assert brand_flags.brand_in("Carafe Replacement for Cuisinart Coffeemaker", BRANDS) == "cuisinart"
    assert brand_flags.brand_in("Gift for Bob the Builder fans", BRANDS) is None
    assert brand_flags.brand_in("Cooktop Knobs Replacement", BRANDS) is None
    assert brand_flags.brand_in("", BRANDS) is None


def test_flagged_row_is_dropped():
    row = {"asin": "B0AAAAAAAA", "ebay_title": "Glass Carafe for Cuisinart 12 Cup", "amazon_title": "Glass Carafe for Cuisinart 12 Cup",
           "cost": "$30", "ebay_price": "$60", "flags": 0}
    assert brand_flags.flag_rows([row], BRANDS) == 1
    assert az.keep(row) == "blacklisted brand"


def _u(k):
    return "https://www.amazon.com/s?k=%s&rh=x" % k.replace(" ", "+")


def test_priority_urls_go_first_and_draw_size_is_kept():
    all_urls = [_u("a %d" % i) for i in range(20)] + [_u("heated blanket"), _u("dash cam")]
    drawn = all_urls[:10]
    urls, n = priority_terms.put_first(drawn, all_urls, {"heated blanket", "dash cam"}, 10)
    assert n == 2 and urls[:2] == [_u("heated blanket"), _u("dash cam")] and len(urls) == 10


def test_priority_share_is_capped_and_empty_is_a_no_op():
    all_urls = [_u("t %d" % i) for i in range(30)]
    urls, n = priority_terms.put_first(all_urls[:9], all_urls, {"t %d" % i for i in range(30)}, 9)
    assert n == 3 and len(urls) == 9
    assert priority_terms.put_first(all_urls[:9], all_urls, set(), 9) == (all_urls[:9], 0)


def test_slice_of():
    assert zik_import.slice_of("autopilot_197001_20261124_hot.txt") == "hot"
    assert zik_import.slice_of("autopilot_196953_20261122.txt") == "base"
    assert zik_import.slice_of("autopilot backlog") == "base"
    assert zik_import.slice_of("bulk_20261122_unbranded.txt") == "bulk"


def test_pool_keeps_best_sales_and_first_file(tmp_path):
    a = tmp_path / "autopilot_1_20261123_hot.txt"; a.write_text("B0AAAAAAAA:12")
    b = tmp_path / "autopilot_2_20261123.txt"; b.write_text("B0AAAAAAAA:15 B0BBBBBBBB:3")
    sales, origin = zik_import.pool([str(b), str(a)])
    assert sales == {"B0AAAAAAAA": 15, "B0BBBBBBBB": 3}
    assert zik_import.slice_of(origin["B0AAAAAAAA"]) == "hot" and zik_import.slice_of(origin["B0BBBBBBBB"]) == "base"


def test_record_takes_a_source_per_asin(tmp_path):
    p = str(tmp_path / "c.jsonl")
    zik_import.record([("B0AAAAAAAA", 5)], {"B0AAAAAAAA": "autopilot_1_20261123_hot.txt"}, path=p, day="2026-11-23")
    assert zik_import.load_cohort(p)["B0AAAAAAAA"]["source"] == "autopilot_1_20261123_hot.txt"


def test_radio_filter():
    import radio_filter as rf
    for t in ("Retevis RT22 Commercial FRS Walkie Talkies Rechargeable (6 Pack)", "Pxton Walkie Talkies 6 Pack Long Range UHF Radio Set",
              "DIY Key Fob Replacement for Jeep Cherokee 2014-2018", "4g lte poc push to talk two way radio", "keyless entry"):
        assert rf.is_radio_title(t), t
    for t in ("Karaoke Machine for Adults with 2 Wireless Microphones", "Silicone Key Fob Cover for Toyota Camry",
              "key fob kit leather", "Portable AM FM Radio with Bluetooth", "Heated Blanket Electric"):
        assert not rf.is_radio_title(t), t


def test_restricted_row_is_dropped_from_zik_scans():
    row = {"asin": "B0AAAAAAAA", "ebay_title": "Walkie Talkies 4 Pack Long Range", "amazon_title": "Walkie Talkies 4 Pack Long Range",
           "cost": "$30", "ebay_price": "$60", "flags": 0}
    assert az.keep(row) == "restricted product"

import datetime

import zik_follow as zf
import priority_terms
import ai_zik_explorer as ex
import ai_zik_turbo_scan as turbo
import zik_import


def test_add_skips_own_store_and_truncated_names_and_counts_hits():
    st = {}
    assert zf.add(st, ["a", "rafl-10", "trunc...", "", "b"], "trending", day="2026-11-23") == 2
    assert zf.add(st, {"a": 3, "c": 2}, "explorer", day="2026-11-24") == 1
    assert st["a"]["hits"] == 4 and st["a"]["source"] == "trending" and st["c"]["hits"] == 2


def test_queue_order_is_most_seen_first():
    st = {}
    zf.add(st, {"a": 1, "b": 5, "c": 2}, "x", day="2026-11-23")
    assert zf.next_to_queue(st, 2) == ["b", "c"]


def test_read_waits_a_day_then_scores():
    st = {}
    zf.add(st, ["a", "b", "c"], "x", day="2026-11-23")
    for s in "abc":
        zf.mark_queued(st, s, day="2026-11-23")
    assert zf.next_to_read(st, 5, day="2026-11-23") == []
    assert zf.next_to_read(st, 5, day="2026-11-24") == ["a", "b", "c"]
    assert zf.record_read(st, "a", 200, 12, day="2026-11-24") == "good"
    assert zf.record_read(st, "b", 38, 0, day="2026-11-24") == "dropped"
    assert zf.record_read(st, "c", 0, 0, day="2026-11-24") == "queued"        # not matched yet
    assert zf.record_read(st, "c", 0, 0, day="2026-11-27") == "dropped"       # gave up
    assert zf.summary(st) == {"good": 1, "dropped": 2}


def test_good_sellers_are_reread_after_two_weeks():
    st = {"a": {"status": "good", "read_on": "2026-11-01"}, "b": {"status": "good", "read_on": "2026-11-20"}}
    assert zf.next_to_read(st, 5, day="2026-11-23") == ["a"]


def test_state_round_trip(tmp_path):
    p = str(tmp_path / "f.json")
    st = {}
    zf.add(st, ["a"], "x", day="2026-11-23")
    zf.save(st, p)
    assert zf.load(p) == st and zf.load(str(tmp_path / "missing.json")) == {}


def test_priority_add_appends_without_duplicates(tmp_path):
    p = str(tmp_path / "p.txt")
    priority_terms.save(["Heated Blanket"], p)
    assert priority_terms.add(["heated blanket", "Dash Cam", "dash cam"], p) == 1
    assert priority_terms.load(p) == {"heated blanket", "dash cam"}


def test_explorer_helpers():
    rows = [{"title": "In Stock - Water Preserver Concentrate For 55 Gallon Drum Storage", "sales_30d": "348 $13,917", "seller": "a", "amazon": True},
            {"title": "Cool Water by Davidoff Cologne for Men 6.7 oz", "sales_30d": "253 $9,105", "seller": "b", "amazon": True},
            {"title": "Walkie Talkies 4 Pack Long Range Radios", "sales_30d": "90 $900", "seller": "a", "amazon": True},
            {"title": "Mylar Food Storage Bags Gallon Quart", "sales_30d": "134 $5,223", "seller": "c", "amazon": False},
            {"title": "Unsold thing with many words here", "sales_30d": "0 $0", "seller": "d", "amazon": True}]
    assert ex.sales_of(rows[0]) == 348
    assert ex.seller_counts(rows) == {"a": 2, "b": 1, "c": 1}
    import ai_zik_autopilot_scan as az
    assert ex.pick_terms(rows, 10, None, az._restricted) == ["water preserver concentrate for 55 gallon drum storage",
                                                            "unsold thing with many words here"]


def test_explorer_categories_rotate():
    d = datetime.date(2026, 11, 23)
    a, b = ex.todays_categories(4, d), ex.todays_categories(4, d + datetime.timedelta(days=1))
    assert len(a) == 4 and set(a) != set(b) and all(c in ex.CATEGORIES for c in a + b)


def test_turbo_keep_and_rotation():
    ok = {"asin": "B07S7SQ6VN", "amazon_title": "Down Alternative Comforter", "cost": "$36.99", "sales": "127", "rating": "4.6"}
    assert turbo.keep(ok) is None
    assert turbo.keep(dict(ok, cost="$12.00")) == "cost under $20"
    assert turbo.keep(dict(ok, rating="3.6")) == "rating under 4"
    assert turbo.keep(dict(ok, amazon_title="Walkie Talkies 4 Pack")) == "restricted product"
    assert turbo.keep(dict(ok, asin="1234567890")) == "not an ASIN"
    days = {turbo.todays_category(datetime.date(2026, 11, 23) + datetime.timedelta(days=i)) for i in range(len(turbo.CATEGORIES))}
    assert days == set(turbo.CATEGORIES)


def test_slice_of_turbo():
    assert zik_import.slice_of("turbo_129303_20261123.txt") == "turbo"

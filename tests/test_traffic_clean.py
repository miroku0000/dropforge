"""traffic_clean.py: shopper views with the new-listing burst removed."""
import datetime

import pytest

import traffic_clean as tc

D = datetime.date
DAY0, DAY1 = D(2026, 11, 10), D(2026, 11, 11)


def row(start, views, onsite, impr, promo=0.0, cat="Books"):
    return (start, cat, [float(views), float(onsite), float(impr), float(promo)])


def test_gain_between_two_reports_is_counted():
    reports = {DAY0: {"a": row(D(2026, 11, 1), 10, 6, 100, 2)},
               DAY1: {"a": row(D(2026, 11, 1), 13, 8, 130, 3)}}
    rows, cats = tc.daily(reports)
    assert len(rows) == 1
    r = rows[0]
    assert r["listings_measured"] == 1
    assert r["onsite_views_per_1000"] == 2000.0          # 2 on-eBay views, 1 listing-day
    assert r["promoted_views_per_1000"] == 1000.0
    assert r["organic_views_per_1000"] == 1000.0
    assert r["offsite_views_per_1000"] == 1000.0         # 3 total - 2 on eBay
    assert r["impr_per_listing"] == 30.0
    assert cats["Books"][:3] == [1, 3.0, 2.0]


def test_new_listing_burst_is_excluded():
    # Listed on day 0's eve: 5 "views" overnight are the burst, not shoppers.
    reports = {DAY0: {"new": row(D(2026, 11, 9), 0, 0, 10)},
               DAY1: {"new": row(D(2026, 11, 9), 5, 3, 80)}}
    rows, _ = tc.daily(reports)
    assert rows == []


def test_listing_counts_once_it_is_past_the_burst():
    start = DAY0 - datetime.timedelta(days=tc.BURST_DAYS)
    reports = {DAY0: {"x": row(start, 5, 3, 80)}, DAY1: {"x": row(start, 6, 4, 90)}}
    rows, _ = tc.daily(reports)
    assert rows[0]["listings_measured"] == 1


def test_listings_older_than_the_report_window_are_left_out():
    # Their 31-day window drops old days, so a difference is not a gain.
    old = DAY1 - datetime.timedelta(days=tc.WINDOW_DAYS + 1)
    reports = {DAY0: {"o": row(old, 50, 40, 900)}, DAY1: {"o": row(old, 60, 45, 950)}}
    assert tc.daily(reports)[0] == []


def test_views_ebay_deletes_are_reported_not_netted():
    reports = {DAY0: {"a": row(D(2026, 11, 1), 10, 6, 100), "b": row(D(2026, 11, 1), 4, 4, 50)},
               DAY1: {"a": row(D(2026, 11, 1), 2, 1, 60), "b": row(D(2026, 11, 1), 6, 6, 70)}}
    r = tc.daily(reports)[0][0]
    assert r["views_removed_by_ebay"] == 8
    assert r["onsite_views_per_1000"] == 1000.0          # b's +2 over 2 listing-days; a's drop ignored


def test_listing_missing_from_the_earlier_report_is_skipped():
    reports = {DAY0: {}, DAY1: {"a": row(D(2026, 11, 1), 9, 9, 90)}}
    assert tc.daily(reports)[0] == []


def test_reports_too_far_apart_are_not_paired():
    late = DAY0 + datetime.timedelta(days=tc.MAX_GAP + 1)
    reports = {DAY0: {"a": row(D(2026, 11, 1), 1, 1, 10)}, late: {"a": row(D(2026, 11, 1), 9, 9, 90)}}
    assert tc.daily(reports)[0] == []


def test_a_two_day_gap_is_a_per_day_rate():
    d2 = DAY0 + datetime.timedelta(days=2)
    reports = {DAY0: {"a": row(D(2026, 11, 1), 0, 0, 0)}, d2: {"a": row(D(2026, 11, 1), 4, 4, 40)}}
    r = tc.daily(reports)[0][0]
    assert r["days"] == 2 and r["onsite_views_per_1000"] == 2000.0


def test_one_hot_listing_cannot_make_a_category():
    reports = {DAY0: {"hot": row(D(2026, 11, 1), 0, 0, 0, cat="Laundry")},
               DAY1: {"hot": row(D(2026, 11, 1), 500, 500, 900, cat="Laundry")}}
    _, cats = tc.daily(reports)
    assert cats["Laundry"][2] == tc.CATEGORY_CAP


def test_category_scores_are_pulled_toward_the_store_average():
    cats = {"Big": [5000.0, 0.0, 500.0, 0.0], "Tiny": [10.0, 0.0, 5.0, 0.0],
            "Dead": [5000.0, 0.0, 0.0, 0.0]}
    t = tc.category_table(cats)["categories"]
    mean = 505.0 / 10010.0
    assert t["Big"]["score"] > 1.5
    assert t["Dead"]["score"] < 0.2
    raw_tiny = (5.0 / 10.0) / mean
    assert 1.0 < t["Tiny"]["score"] < raw_tiny / 4      # 10 listing-days barely moves it


def test_item_clean_views_start_after_the_burst():
    start = D(2026, 11, 1)
    reports = {D(2026, 11, 2): {"a": row(start, 5, 3, 50)},      # burst day: not a baseline
               D(2026, 11, 4): {"a": row(start, 6, 4, 80)},      # age 3 -> baseline 4
               D(2026, 11, 9): {"a": row(start, 12, 9, 200), "young": row(D(2026, 11, 8), 5, 4, 30)}}
    out = tc.item_clean_views(reports)
    assert out == {"a": 5.0, "young": 0.0}


def test_summary_compares_before_and_after_the_latest_event(monkeypatch):
    monkeypatch.setattr(tc, "EVENTS", [(D(2026, 11, 10), "test change")])
    rows = []
    for i in range(1, 21):                                 # Nov 1..20: 40 before, 60 after
        d = D(2026, 11, i)
        rows.append({"date": d.isoformat(), "days": 1, "listings_measured": 100,
                     "onsite_views_per_1000": 60.0 if d > D(2026, 11, 10) else 40.0,
                     "promoted_views_per_1000": 10.0, "est_store_onsite_views_per_day": 200})
    s = tc.summarize(rows)
    assert s["before_event"] == pytest.approx(40.0)
    assert s["after_event"] == pytest.approx(60.0)
    assert s["after_days"] == 10
    assert s["last7"] == pytest.approx(60.0)


def test_report_file_parsing(tmp_path):
    p = tmp_path / "eBay-ListingsTrafficReport-Nov-20-2026-07_34_15-0700-1.csv"
    p.write_text(
        "-\nDisclaimers\n\n"
        "Listing title,eBay item ID,Item Start Date,Category,Total impressions,Total page views,"
        "Page views via promoted listings impressions on eBay site,"
        "Page views via organic impressions on eBay site\n"
        'Widget,="227000000001",2026-11-01,Books,"1,234",12,2,5\n'
        "Broken,=\"227000000002\",not-a-date,Books,5,1,0,0\n", encoding="utf-8-sig")
    out = tc.load_report(str(p))
    assert out == {"227000000001": (D(2026, 11, 1), "Books", [12.0, 7.0, 1234.0, 2.0])}

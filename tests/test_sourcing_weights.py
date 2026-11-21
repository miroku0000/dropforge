"""sourcing_weights.py: lean the scrape toward eBay categories shoppers open."""
import random
from collections import Counter

import pytest

import sourcing_weights as sw

PATHS = {
    "1": [["1", "Jewelry & Watches"]],
    "11": [["1", "Jewelry & Watches"], ["11", "Wristwatches"]],
    "12": [["1", "Jewelry & Watches"], ["12", "Watch Bands"]],
    "2": [["2", "Crafts"]],
    "21": [["2", "Crafts"], ["21", "Flags"]],
}
MEAN = 0.05


def test_keyword_of_search_urls():
    assert sw.keyword_of("https://www.amazon.com/s?k=Golf+Club++Grip&rh=p_36%3A3500-&i=aps") == "golf club grip"
    assert sw.keyword_of("https://www.amazon.com/s?k=cat%26dog+toys") == "cat&dog toys"
    assert sw.keyword_of("https://www.amazon.com/gp/movers-and-shakers/appliances/") == ""
    assert sw.keyword_of("not a url") == ""


def test_category_with_plenty_of_data_gets_its_own_rate():
    node = {"1": [20000.0, 2000.0], "11": [20000.0, 2000.0]}        # 0.10 = 2x the mean
    assert sw.category_weight("11", PATHS, node, MEAN) == pytest.approx(2.0, rel=0.05)


def test_thin_category_borrows_from_its_parent():
    node = {"1": [20000.0, 2000.0]}                                   # parent 2x, leaf unseen
    assert sw.category_weight("12", PATHS, node, MEAN) == pytest.approx(2.0, rel=0.05)
    node["12"] = [10.0, 0.0]                                          # 10 listing-days, no views
    assert sw.category_weight("12", PATHS, node, MEAN) > 1.8          # barely moves it


def test_weights_are_clamped_and_nothing_is_excluded():
    node = {"2": [50000.0, 0.0], "21": [50000.0, 0.0], "1": [50000.0, 50000.0], "11": [50000.0, 50000.0]}
    assert sw.category_weight("21", PATHS, node, MEAN) == sw.MIN_W > 0
    assert sw.category_weight("11", PATHS, node, MEAN) == sw.MAX_W


def test_unknown_category_or_no_data_is_neutral():
    assert sw.category_weight("999", PATHS, {"1": [100.0, 5.0]}, MEAN) == 1.0
    assert sw.category_weight("11", PATHS, {}, MEAN) == 1.0
    assert sw.category_weight("11", PATHS, {"1": [100.0, 5.0]}, 0.0) == 1.0


def test_weighted_sample_has_no_repeats_and_keeps_the_size():
    urls = ["u%d" % i for i in range(100)]
    picked = sw.weighted_sample(urls, 30, [1.0] * 100, random.Random(1))
    assert len(picked) == 30 == len(set(picked)) and set(picked) <= set(urls)
    assert len(sw.weighted_sample(urls, 500, [1.0] * 100, random.Random(1))) == 100


def test_weighted_sample_favours_heavier_urls():
    urls = ["hi%d" % i for i in range(100)] + ["lo%d" % i for i in range(100)]
    weights = [2.5] * 100 + [0.4] * 100
    rng = random.Random(7)
    c = Counter()
    for _ in range(200):
        c.update(u[:2] for u in sw.weighted_sample(urls, 20, weights, rng))
    assert c["hi"] > 3 * c["lo"] > 0          # leans hard, but the light ones still get drawn


def test_url_weights_end_to_end(tmp_path, monkeypatch):
    import json
    import datetime
    demand = {"built": datetime.date.today().isoformat(),
              "store_onsite_views_per_listing_day": MEAN,
              "categories": {"Wristwatches": {"listing_days": 20000, "onsite_views": 2000},
                             "Flags": {"listing_days": 20000, "onsite_views": 100}}}
    paths = {"fetched": datetime.date.today().isoformat(), "paths": PATHS}
    for name, obj in (("demand.json", demand), ("paths.json", paths),
                      ("kw.json", {"mens watch": "11", "garden flag": "21", "mystery": ""})):
        (tmp_path / name).write_text(json.dumps(obj))
    monkeypatch.setattr(sw, "DEMAND_JSON", str(tmp_path / "demand.json"))
    monkeypatch.setattr(sw, "PATHS_JSON", str(tmp_path / "paths.json"))
    monkeypatch.setattr(sw, "KEYWORD_JSON", str(tmp_path / "kw.json"))
    urls = ["https://www.amazon.com/s?k=mens+watch", "https://www.amazon.com/s?k=garden+flag",
            "https://www.amazon.com/s?k=mystery", "https://www.amazon.com/s?k=never+mapped",
            "https://www.amazon.com/gp/bestsellers/"]
    w = sw.url_weights(urls)
    assert w[0] > 1.5 and w[1] < 0.7
    assert w[2:] == [1.0, 1.0, 1.0]


def test_stale_demand_falls_back_to_a_uniform_draw(tmp_path, monkeypatch):
    import json
    (tmp_path / "demand.json").write_text(json.dumps({
        "built": "2026-01-01", "store_onsite_views_per_listing_day": MEAN,
        "categories": {"Wristwatches": {"listing_days": 20000, "onsite_views": 2000}}}))
    monkeypatch.setattr(sw, "DEMAND_JSON", str(tmp_path / "demand.json"))
    assert sw.demand_by_node(PATHS) == ({}, 0.0)

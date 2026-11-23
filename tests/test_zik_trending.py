import ai_zik_trending as zt

TEXT = """Market Insights
Trending eBay Niches
Last 30 Days
US
Keywords
Revenue
Moving Boxes Corrugated
$62,627
Pressure Washer Hose,
$23,104
Men's Accessories > Wallets
$17,803
Food Beverages
$14
Lights
$54,972
Trending Dropshippers
Last 30 Days
"""


def test_parse_niches_pairs_keyword_with_revenue():
    assert zt.parse_niches(TEXT) == [("Moving Boxes Corrugated", 62627), ("Pressure Washer Hose", 23104),
                                     ("Men's Accessories > Wallets", 17803), ("Food Beverages", 14),
                                     ("Lights", 54972)]
    assert zt.parse_niches("nothing here") == []


def test_search_terms_drops_category_paths_low_revenue_and_single_words():
    assert zt.search_terms(zt.parse_niches(TEXT)) == ["Moving Boxes Corrugated", "Pressure Washer Hose"]


def test_parse_sellers_orders_by_sales():
    rows = [{"seller": "a", "cells": ["a...", "", "27,899", "$37,405"]},
            {"seller": "b", "cells": ["b...", "", "3,000", "$43,913"]}]
    assert zt.parse_sellers(rows) == [{"seller": "b", "feedback": 3000, "sales": 43913},
                                      {"seller": "a", "feedback": 27899, "sales": 37405}]

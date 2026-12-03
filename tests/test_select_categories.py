# -*- coding: utf-8 -*-
"""Sourcing rotation must favour eBay's 'select categories'.

On the Premium plan those draw a separate 50,000/month zero-insertion-fee
allowance; everything else competes for 10,000, which on 2026-12-03 was running
56% over. A listing in a select category is effectively free; one outside it is
heading for a $0.10 insertion fee.
"""
import os, sys, datetime, collections
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pytest
import ai_zik_explorer as E

DAYS = [datetime.date(2026, 12, 4) + datetime.timedelta(days=d) for d in range(30)]


def test_select_list_matches_ebays_published_set():
    for c in ("Collectibles", "Crafts", "Books & Magazines", "Music",
              "Movies & TV", "Video Games & Consoles", "Stamps"):
        assert c in E.SELECT_CATEGORIES


def test_general_merch_is_not_in_the_select_list():
    """Home & Garden is our biggest category and is NOT fee-exempt."""
    for c in ("Home & Garden", "Business & Industrial", "Pet Supplies"):
        assert c not in E.SELECT_CATEGORIES
        assert c in E.OTHER_CATEGORIES


def test_rotation_is_weighted_toward_select():
    slots = [c for d in DAYS for c in E.todays_categories(4, day=d)]
    sel = sum(1 for c in slots if c in E.SELECT_CATEGORIES)
    assert sel / len(slots) >= 0.70, "select share %.2f too low" % (sel / len(slots))


def test_every_select_category_is_visited():
    """The regression: striding by n left two categories permanently unvisited."""
    seen = {c for d in DAYS for c in E.todays_categories(4, day=d)
            if c in E.SELECT_CATEGORIES}
    missing = set(E.SELECT_CATEGORIES) - seen
    assert not missing, "never scanned: %s" % sorted(missing)


def test_other_categories_are_not_starved():
    seen = {c for d in DAYS for c in E.todays_categories(4, day=d)
            if c in E.OTHER_CATEGORIES}
    assert len(seen) >= 5, "only %d non-select categories ever scanned" % len(seen)


def test_returns_the_requested_count():
    for n in (1, 2, 3, 4, 6):
        got = E.todays_categories(n, day=DAYS[0])
        assert len(got) == n, "asked %d, got %d" % (n, len(got))


def test_no_duplicates_within_a_day():
    for d in DAYS[:12]:
        got = E.todays_categories(4, day=d)
        assert len(got) == len(set(got)), got


def test_empty_other_list_still_fills_the_day():
    got = E.todays_categories(3, day=DAYS[0], other=[])
    assert len(got) == 3
    assert all(c in E.SELECT_CATEGORIES for c in got)

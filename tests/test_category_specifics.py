"""get_category_specifics: the OAuth scope, and never caching a failure.

WHY (measured 2026-11-28)
-------------------------
The category-specifics cache held 3,294 entries and EVERY ONE was
{'required': [], 'preferred': [], 'all_available': []}, with write dates from
Oct 2025 to Nov 2026. So every listing was created with no item specifics, and
PriceYak logged 2,083 dest_error_21919303 rejections in a single day -- the
second-largest cause of creation failure.

Two independent faults, both confirmed against the live API:

1. get_oauth_token() requested `scope: ""`. That still returns HTTP 200 with an
   access token, but the token carries NO scopes, so every Taxonomy call answers
   403. On category 11776: scope="" -> 403; api_scope -> 200 with 20 aspects.
2. The 403 result was returned as an empty dict from inside an @cache'd
   function, so the failure was persisted forever and the category was never
   re-queried.

These tests pin the scope and the no-caching-of-failures contract without
touching the network.
"""
import re

import pytest


SRC = open("ebay_utils.py", encoding="utf-8").read()


# ------------------------------------------------------------------- the scope
def test_oauth_token_requests_the_public_api_scope():
    """scope="" yields a scopeless token and every Taxonomy call 403s."""
    assert '"scope": "https://api.ebay.com/oauth/api_scope"' in SRC
    assert '"scope": "",' not in SRC, "the empty-scope request is back"


def test_the_empty_scope_assumption_is_documented_as_wrong():
    assert "carries NO" in SRC or "carries no" in SRC


# ------------------------------------------------- failures must not be cached
def test_only_the_inner_fetch_is_cached():
    """The @cache decorator must sit on the raising function, not the wrapper."""
    m = re.search(r"@cache\(dir=CACHE_DIR_CATEGORY_SPECIFICS\)\s*\r?\n\s*def (\w+)", SRC)
    assert m, "the cache decorator moved"
    assert m.group(1) == "_category_specifics_cached", m.group(1)


def test_the_public_wrapper_is_not_cached():
    i = SRC.index("def get_category_specifics(category_id")
    # the 200 chars before the public def must not contain the cache decorator
    assert "@cache" not in SRC[max(0, i - 200):i]


def test_the_cached_fetch_raises_when_no_aspects_come_back():
    assert "raise CategorySpecificsUnavailable(" in SRC


def test_exception_type_exists_and_is_an_error():
    import ebay_utils
    assert issubclass(ebay_utils.CategorySpecificsUnavailable, Exception)


# --------------------------------------------------------- the Motors retry
def test_motors_marketplace_id_uses_an_underscore():
    """"EBAY-MOTORS" is not a valid X-EBAY-C-MARKETPLACE-ID."""
    assert 'fetch_specifics("EBAY_MOTORS")' in SRC
    assert 'fetch_specifics("EBAY-MOTORS")' not in SRC


def test_the_retry_only_wins_when_it_found_something():
    """It used to assign unconditionally, so a failed retry overwrote a good
    first answer with an empty dict."""
    assert re.search(r'retry = fetch_specifics\("EBAY_MOTORS"\)\s*\r?\n\s*'
                     r'if retry\.get\("all_available"\):\s*\r?\n\s*result = retry', SRC)


# ------------------------------------------------- wrapper contract for callers
def test_wrapper_returns_the_empty_dict_shape_on_failure(monkeypatch):
    """Both live callers do rules.get(...) -- the wrapper must never raise."""
    import ebay_utils

    def boom(cat, mk="EBAY_US"):
        raise ebay_utils.CategorySpecificsUnavailable("no aspects")

    monkeypatch.setattr(ebay_utils, "_category_specifics_cached", boom)
    r = ebay_utils.get_category_specifics("11776")
    assert r == {"required": [], "preferred": [], "optional": [], "all_available": []}


def test_wrapper_swallows_unexpected_errors_too(monkeypatch):
    import ebay_utils

    def boom(cat, mk="EBAY_US"):
        raise RuntimeError("socket exploded")

    monkeypatch.setattr(ebay_utils, "_category_specifics_cached", boom)
    r = ebay_utils.get_category_specifics("11776")
    assert r["all_available"] == []


def test_wrapper_passes_a_successful_result_straight_through(monkeypatch):
    import ebay_utils
    good = {"required": ["Brand"], "preferred": [], "optional": ["Color"],
            "all_available": ["Brand", "Color"]}
    monkeypatch.setattr(ebay_utils, "_category_specifics_cached",
                        lambda cat, mk="EBAY_US": good)
    assert ebay_utils.get_category_specifics("11776") == good


def test_missing_category_id_short_circuits(monkeypatch):
    import ebay_utils
    called = []
    monkeypatch.setattr(ebay_utils, "_category_specifics_cached",
                        lambda *a, **k: called.append(1) or {})
    r = ebay_utils.get_category_specifics(None)
    assert r["all_available"] == []
    assert not called, "should not hit the API or cache for a missing category"

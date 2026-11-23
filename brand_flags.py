"""
Brand flag for product titles, from our own PriceYak brand blacklist.

Zik's Autopilot marks VeRO / risky-word rows itself, but its Bulk Scanner folder has
no such column, and neither knows the ~3,200 brands we have blacklisted (complaints,
MAP enforcement, takedowns). brand_in(title) names the blacklisted brand a title
carries, so those rows are dropped before anything is submitted.

A brand matches when it is the leading words of the title (where sellers put the
brand), or, for names of 6+ characters, as whole words anywhere in it. Shorter names
("bob", "api", "cb") are only trusted in the leading position.

The list is fetched from PriceYak and cached for a day in data/zik/.
"""

import os
import re
import json
import time

CACHE = os.path.join("d:\\", "zikprocessor", "data", "zik", "brand_blacklist_cache.json")
CACHE_HOURS = 24
ANYWHERE_MIN_LEN = 6

_brands = None


def _norm(s):
    return " ".join(re.sub(r"[^a-z0-9&+' -]", " ", (s or "").lower()).split())


def load(cache=CACHE, max_age_h=CACHE_HOURS):
    """Lowercased blacklisted brand names. Falls back to a stale cache, then to none."""
    global _brands
    if _brands is not None:
        return _brands
    fresh = os.path.exists(cache) and time.time() - os.path.getmtime(cache) < max_age_h * 3600
    if not fresh:
        try:
            from priceyakblacklistadd import ACCOUNT_ID, API_KEY, login, get_blacklist
            names = sorted({_norm(b) for b in get_blacklist(login(ACCOUNT_ID, API_KEY))["brand"]} - {""})
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(names, f)
        except Exception as e:
            print("brand blacklist not refreshed (%s)" % str(e).splitlines()[0][:80])
    try:
        with open(cache, encoding="utf-8") as f:
            _brands = set(json.load(f))
    except (OSError, ValueError):
        _brands = set()
    return _brands


def brand_in(title, brands=None):
    """The blacklisted brand this title carries, or None."""
    brands = load() if brands is None else brands
    words = _norm(title).split()
    if not words or not brands:
        return None
    for n in (4, 3, 2, 1):                       # leading words: any length of brand name
        lead = " ".join(words[:n])
        if len(words) >= n and lead in brands:
            return lead
    for n in (4, 3, 2, 1):                       # anywhere: long names only
        for i in range(1, len(words) - n + 1):
            cand = " ".join(words[i:i + n])
            if len(cand) >= ANYWHERE_MIN_LEN and cand in brands:
                return cand
    return None


def flag_rows(rows, brands=None):
    """Set row['brand_flag'] on every scan row whose eBay or Amazon title carries one."""
    n = 0
    for r in rows:
        hit = brand_in(r.get("amazon_title"), brands) or brand_in(r.get("ebay_title"), brands)
        if hit:
            r["brand_flag"] = hit
            n += 1
    return n

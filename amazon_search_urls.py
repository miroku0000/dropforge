"""
Helpers for adding Amazon *search* terms to amazon_urls.txt.

amazon_urls.txt is the input for scrape_amazon_incremental.py. The scraper treats
a search/browse URL as a source of ASINs, so adding a search term here means the
next scrape harvests products matching that term.

For sourcing good resale candidates the default filters are Prime/Next-Day +
4-stars-and-up, plus an optional minimum price (a margin floor). Dedup is by the
search keyword (the ?k= param), not the exact URL, so the same term with
different filters is never added twice.

Used by add_amazon_searches.py. (The existing generators
analyze_roi_and_generate_amazon_searches.py and ai_ebay_trending_to_amazon.py
build equivalent URLs inline; this module is the standalone path.)
"""

import os
import re
import sys
from datetime import datetime
from urllib.parse import quote_plus, unquote_plus

AMAZON_URLS_FILE = "amazon_urls.txt"

# Amazon "rh" facet values
_RH_PRIME = "p_n_free_shipping_eligible%3A2944662011"   # Prime eligible / fast ship
_RH_4STAR = "p_72%3A2491149011"                          # 4 stars & up


def build_amazon_search_url(term, min_price=None, prime=True, high_rating=True):
    """Build an Amazon search URL for `term` with optional sourcing filters.

    Amazon expects a single rh= param with the facets comma-joined (%2C). The
    older inline builders emitted one rh= per facet, so only the last took
    effect; this joins them so price + Prime + rating all apply together.
    """
    url = f"https://www.amazon.com/s?k={quote_plus(term)}"
    facets = []
    if min_price and min_price > 0:
        facets.append(f"p_36%3A{int(min_price * 100)}-")   # price in cents, "min-"
    if prime:
        facets.append(_RH_PRIME)
    if high_rating:
        facets.append(_RH_4STAR)
    if facets:
        url += "&rh=" + "%2C".join(facets)
    url += "&i=aps"
    return url


def _is_pest(term):
    """True if `term` targets pest control / pool chemicals. Fails CLOSED: if the
    filter module cannot be imported we reject nothing rather than crash the
    sourcing pipeline, but we make the breakage loud."""
    try:
        from pest_filter import is_pest_term
    except Exception as e:          # pragma: no cover
        sys.stderr.write("WARNING: pest_filter unavailable (%s); pest gate is OFF\n" % e)
        return False
    return is_pest_term(term)


def _is_radio(term):
    """True for walkie-talkie / two-way radio / key-fob searches (radio_filter.py):
    eBay's electronic equipment policy flagged 19 such listings by 2026-11-23."""
    try:
        from radio_filter import is_radio_term
    except Exception as e:          # pragma: no cover
        sys.stderr.write("WARNING: radio_filter unavailable (%s); radio gate is OFF\n" % e)
        return False
    return is_radio_term(term)


def _is_gated(term):
    """True if the pre-submit title gate would refuse a product with this name
    (title_gate.py): a search for "wireless earbuds" or "hand sanitizer" only
    returns products the gate then drops, so the search is not worth keeping."""
    try:
        import title_gate
    except Exception as e:          # pragma: no cover
        sys.stderr.write("WARNING: title_gate unavailable (%s); term gate is OFF\n" % e)
        return False
    return title_gate.blocked(term)


def _log_pest_rejections(terms):
    """Append rejected terms to data/pest_terms_rejected.log so a silently
    over-aggressive rule is visible instead of invisible."""
    try:
        path = os.path.join("..", "data", "pest_terms_rejected.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        with open(path, "a", encoding="utf-8") as f:
            for t in terms:
                f.write("%s\t%s\n" % (stamp, t))
    except OSError:
        pass
    sys.stderr.write("pest gate: rejected %d search term(s) -> data/pest_terms_rejected.log\n"
                     % len(terms))


def keyword_of(url):
    """Return the lowercased search keyword from an Amazon search URL, or None."""
    m = re.search(r"[?&]k=([^&]+)", url)
    return unquote_plus(m.group(1)).strip().lower() if m else None


def add_search_terms(terms, min_price=None, prime=True, high_rating=True,
                     urls_file=AMAZON_URLS_FILE, allow_pest=False):
    """Append search URLs for `terms` to urls_file, skipping terms whose keyword
    is already present. Returns (added_terms, skipped_terms).

    STAGE 1 OF THE PESTICIDE GUARD. This function is the single chokepoint every
    term writer goes through (add_amazon_searches.py, the autocomplete expander,
    the converting-keyword miner, the Terapeak/trends/movers miners), so the pest
    gate lives here rather than in eleven callers.

    On 2026-10-15 amazon_urls.txt was found to contain 661 pest-control and
    pool-chemical search terms -- "terro ant killer", "ant bait gel advion",
    "sentricon termite bait stations", "pool shock kills algae and bacteria" --
    i.e. we were actively sourcing the exact products eBay had just penalised us
    for. Those were purged; this gate stops them coming back. Rejections are
    logged to data/pest_terms_rejected.log, never silently dropped.
    """
    existing_urls = set()
    existing_keywords = set()
    if os.path.exists(urls_file):
        with open(urls_file, "r", encoding="utf-8") as f:
            for line in f:
                u = line.strip()
                if not u:
                    continue
                existing_urls.add(u)
                kw = keyword_of(u)
                if kw:
                    existing_keywords.add(kw)

    added, skipped, new_urls, rejected = [], [], [], []
    seen_this_run = set()
    for term in terms:
        term = (term or "").strip()
        if not term:
            continue
        if not allow_pest and (_is_pest(term) or _is_radio(term) or _is_gated(term)):
            rejected.append(term)
            continue
        key = term.lower()
        if key in existing_keywords or key in seen_this_run:
            skipped.append(term)
            continue
        url = build_amazon_search_url(term, min_price, prime, high_rating)
        if url in existing_urls:
            skipped.append(term)
            continue
        new_urls.append(url)
        seen_this_run.add(key)
        added.append(term)

    if new_urls:
        # Ensure we start on a fresh line (the file may not end in one).
        needs_nl = False
        if os.path.exists(urls_file) and os.path.getsize(urls_file) > 0:
            with open(urls_file, "rb") as f:
                f.seek(-1, os.SEEK_END)
                needs_nl = f.read(1) != b"\n"
        with open(urls_file, "a", encoding="utf-8") as f:
            if needs_nl:
                f.write("\n")
            for u in new_urls:
                f.write(u + "\n")

    if rejected:
        _log_pest_rejections(rejected)

    # Returns a 2-tuple on purpose: seven callers in the daily pipeline unpack
    # exactly two values, and a pesticide guard is not worth breaking sourcing
    # over. Rejections surface via stderr + data/pest_terms_rejected.log.
    return added, skipped

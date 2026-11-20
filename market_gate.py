# -*- coding: utf-8 -*-
"""
Scrape-time eBay market gate for Amazon-sourced candidates.

The scraper already reads each search card's Amazon price. This module turns
that price into the eBay price PriceYak WOULD list it at (live pricer formula),
looks up comparable NEW fixed-price eBay offers by title, and rejects the
candidate when our projected price sits too far above the market median.

Before this, the only price check ran AFTER listing: the Sunday Step 0-PRICE
sample ended ~10-50 overpriced listings a week while the scraper added hundreds
of new ones the same way. Gating at scrape time means an overpriced item never
costs a PriceYak list attempt or eBay $-cap.

    projected = (cost + margin_fixed + ao_fee) / (1 - ebay_fee - floor_margin) + paypal_fixed

Verdicts (cached per ASIN in ../data/market_gate_cache.json):
    pass      projected <= ratio x median comparable       -> list
    fail      projected >  ratio x median (>= MIN_COMPS)   -> drop
    no_comps  fewer than MIN_COMPS comparables              -> list (nothing to
              compare against; may be an item nobody else sells)
    no_data   card had no readable price or title           -> list (parity with
              the existing price-band gate)
    deferred  daily Browse budget spent                     -> drop, NOT cached, so
              the ASIN is judged on a later run instead of slipping through
    error     Browse call failed                            -> list, not cached

STATUS: OPT-IN, OFF BY DEFAULT (scrape_amazon_incremental.py --market-gate).
The day this was built (2026-11-17) the same title-match ratio was measured on
every active listing (2,245 with >= 5 comparables) and it predicted nothing:

    ratio bucket   listings   ever sold   views/listing   views per 1k impressions
    <= 1.1            130       0.0%          3.3              25
    1.1 - 1.5         556       0.9%          3.0              23
    1.5 - 3           986       1.0%          4.0              27
    > 3               573       0.9%          3.1              25

A filter built on a number that does not separate sellers from non-sellers
would just shrink the store at random. Title-keyword comparables are too loose
(they match the product *type*, not the product). Turn this on only after the
comparable match is tightened (GTIN / brand+model) and re-validated the same way.

RE-VALIDATED WITH EXACT MATCHES 2026-11-20 -- still no gate. 1,728 listings were
matched to the SAME product via Browse get_item (GTIN, else brand+MPN), then
search by gtin= / "brand mpn", own listings excluded, shipping added:

    our price vs cheapest same item   listings  ever sold  views/30d  views per 1k imp
    no other seller                     403       0.5%       5.8          25
    we are cheapest                      61       1.6%       5.9          20
    up to 15% above                      68       2.9%       4.9          21
    15-40% above                        269       1.5%       6.4          21
    > 40% above                         442       1.1%       6.2          16
    no GTIN/MPN to match on             483       2.7%       6.6          22

72% of listings are matchable and 49% have a same-product competitor (median
listing sits 43% above the cheapest one), but views do not follow the ratio
and only 28 sampled listings have ever sold -- too few to tell buckets apart.
Also a scrape-time gate cannot use this match: an Amazon search card carries no
GTIN. Revisit when there are a few hundred sales to validate against.

CLI (read-only):
    python market_gate.py --stats                 # cache verdict counts
    python market_gate.py B0XXXXXXX 59.99 "title" # judge one candidate
"""

import os
import sys
import json
import time
import statistics

import requests

import config
from ai_ebay_price_competitiveness import query_terms, BROWSE_URL

DATA_DIR = os.path.join("..", "data")
CACHE_FILE = os.path.join(DATA_DIR, "market_gate_cache.json")
PRICER_CACHE_FILE = os.path.join(DATA_DIR, "market_gate_pricer.json")

DEFAULT_RATIO = 1.5          # projected / median comparable above which we drop
MIN_COMPS = 8                # same bar the weekly cull uses before acting
VERDICT_TTL = 21 * 86400     # re-judge after 3 weeks (prices and pricer move)
PRICER_TTL = 24 * 3600
DAILY_BROWSE_BUDGET = 3000   # of eBay's 5,000/day Browse quota; rest is for
                             # Step 0-PRICE, the category fixer and Home Depot

# Fallback if PriceYak can't be read: the live amazon pricer on 2026-11-17.
FALLBACK_PRICER = {
    "internal_ebay_fee_percent": 0.13, "internal_ao_fee": 0.4, "include_ao_fee": True,
    "internal_paypal_fee_fixed": 0.3, "enable_sales_ranges": True,
    "sales_ranges": [{"sales_count": 0, "margin_percent": 0.207}],
    "margin_ranges": [{"price_point": 0, "margin_fixed": 9.95, "margin_percent": 0.25},
                      {"price_point": 25, "margin_fixed": 5.98, "margin_percent": 0.26}],
}

_state = {"cache": None, "pricer": None, "token": None}


# ------------------------------------------------------------------ pricer
def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def amazon_pricer():
    """The live PriceYak amazon pricer, cached for a day."""
    if _state["pricer"]:
        return _state["pricer"]
    c = _load_json(PRICER_CACHE_FILE, {})
    if c.get("pricer") and time.time() - c.get("ts", 0) < PRICER_TTL:
        _state["pricer"] = c["pricer"]
        return c["pricer"]
    try:
        base = "https://www.priceyak.com/v0/account/{}".format(config.PY_ACCOUNT_ID)
        tok = requests.post(base + "/api_login", json={"api_key": config.PY_API_KEY},
                            timeout=30).json()["token"]
        acct = requests.get(base, headers={"Authorization": "Bearer " + tok}, timeout=60).json()
        acct = acct.get("data", acct)
        p = acct["pricer"]["amazon"]
        _save_json(PRICER_CACHE_FILE, {"ts": time.time(), "pricer": p})
    except Exception as e:
        p = c.get("pricer") or FALLBACK_PRICER
        print("  market gate: could not read live pricer ({}); using {}".format(
            e, "stale cache" if c.get("pricer") else "built-in fallback"))
    _state["pricer"] = p
    return p


def projected_ebay_price(cost, pricer=None):
    """What PriceYak lists a never-sold item at, given its Amazon cost."""
    p = pricer or amazon_pricer()
    rng = None
    for r in sorted(p.get("margin_ranges") or [], key=lambda r: r.get("price_point", 0)):
        if cost >= (r.get("price_point") or 0):
            rng = r
    rng = rng or {}
    margin = rng.get("margin_percent", 0.25)
    if p.get("enable_sales_ranges") and p.get("sales_ranges"):
        tiers = sorted(p["sales_ranges"], key=lambda t: t.get("sales_count", 0))
        if (tiers[0].get("sales_count") or 0) == 0:
            margin = tiers[0].get("margin_percent", margin)
    ao = p.get("internal_ao_fee", 0) if p.get("include_ao_fee") else 0
    den = 1.0 - p.get("internal_ebay_fee_percent", 0.13) - margin
    if den <= 0.05:
        den = 0.05
    return (cost + rng.get("margin_fixed", 0) + ao) / den + p.get("internal_paypal_fee_fixed", 0)


# ------------------------------------------------------------------ cache / budget
def _cache():
    if _state["cache"] is None:
        c = _load_json(CACHE_FILE, {})
        c.setdefault("asins", {})
        c.setdefault("calls", {})
        _state["cache"] = c
    return _state["cache"]


def _today():
    return time.strftime("%Y-%m-%d", time.gmtime())   # eBay quota resets on UTC-ish day


def calls_today():
    return int(_cache()["calls"].get(_today(), 0))


def save():
    c = _cache()
    now = time.time()
    c["asins"] = {a: v for a, v in c["asins"].items() if now - v.get("ts", 0) < VERDICT_TTL}
    c["calls"] = {d: n for d, n in c["calls"].items() if d >= time.strftime(
        "%Y-%m-%d", time.gmtime(now - 7 * 86400))}
    _save_json(CACHE_FILE, c)


def _browse(query):
    """(prices, ok). ok=False means the call itself failed (quota, network)."""
    if _state["token"] is None:
        from ebay_limits import _load_token   # not ebay_utils: its import takes minutes
        _state["token"] = _load_token()
    c = _cache()
    c["calls"][_today()] = calls_today() + 1
    try:
        r = requests.get(
            BROWSE_URL, timeout=40,
            headers={"Authorization": "Bearer " + _state["token"], "Accept": "application/json",
                     "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"},
            params={"q": query, "limit": 25,
                    "filter": "buyingOptions:{FIXED_PRICE},conditions:{NEW}"})
        if r.status_code != 200:
            return [], False
        out = []
        for it in (r.json().get("itemSummaries") or []):
            try:
                out.append(float((it.get("price") or {}).get("value")))
            except (TypeError, ValueError):
                pass
        return out, True
    except Exception:
        return [], False


# ------------------------------------------------------------------ verdicts
def judge(asin, cost, title, ratio=DEFAULT_RATIO, budget=DAILY_BROWSE_BUDGET):
    """Return a dict: verdict, and when known projected / median / n / ratio."""
    asin = (asin or "").strip().upper()
    if not asin or not cost or cost <= 0 or not (title or "").strip():
        return {"verdict": "no_data"}
    c = _cache()
    hit = c["asins"].get(asin)
    proj = projected_ebay_price(cost)
    if hit and time.time() - hit.get("ts", 0) < VERDICT_TTL and hit.get("median") is not None:
        # Re-decide from the cached market median with today's cost and ratio,
        # so a price drop or a threshold change takes effect without a new call.
        r = proj / hit["median"] if hit["median"] else 0
        v = "fail" if (hit.get("n", 0) >= MIN_COMPS and r > ratio) else "pass"
        return {"verdict": v, "projected": round(proj, 2), "median": hit["median"],
                "n": hit.get("n", 0), "ratio": round(r, 2), "cached": True}
    if hit and time.time() - hit.get("ts", 0) < VERDICT_TTL:
        return {"verdict": "no_comps", "projected": round(proj, 2), "n": hit.get("n", 0),
                "cached": True}
    if calls_today() >= budget:
        return {"verdict": "deferred"}
    comps, ok = _browse(query_terms(title))
    if not ok:
        return {"verdict": "error"}
    if len(comps) < MIN_COMPS:
        c["asins"][asin] = {"ts": time.time(), "n": len(comps), "median": None}
        return {"verdict": "no_comps", "projected": round(proj, 2), "n": len(comps)}
    med = statistics.median(comps)
    c["asins"][asin] = {"ts": time.time(), "n": len(comps), "median": round(med, 2)}
    r = proj / med if med else 0
    return {"verdict": "fail" if r > ratio else "pass", "projected": round(proj, 2),
            "median": round(med, 2), "n": len(comps), "ratio": round(r, 2)}


def filter_asins(asins, prices, titles, ratio=DEFAULT_RATIO, budget=DAILY_BROWSE_BUDGET):
    """Gate a page of candidates. Returns (kept, counts-by-verdict). Never raises:
    a broken gate must not stop the scrape."""
    kept, counts = [], {}
    try:
        for a in asins:
            res = judge(a, (prices or {}).get(a), (titles or {}).get(a), ratio=ratio, budget=budget)
            v = res["verdict"]
            counts[v] = counts.get(v, 0) + 1
            if v not in ("fail", "deferred"):
                kept.append(a)
        save()
    except Exception as e:
        print("  market gate skipped ({})".format(e))
        return list(asins), {"gate_error": len(asins)}
    return kept, counts


def describe(counts):
    order = ("pass", "no_comps", "no_data", "error", "fail", "deferred", "gate_error")
    return ", ".join("{} {}".format(counts[k], k) for k in order if counts.get(k))


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--stats":
        c = _cache()
        n = len(c["asins"])
        with_med = sum(1 for v in c["asins"].values() if v.get("median") is not None)
        print("cached ASINs: {}  ({} with comparables, {} without)".format(n, with_med, n - with_med))
        print("Browse calls today: {} of {} budget".format(calls_today(), DAILY_BROWSE_BUDGET))
        p = amazon_pricer()
        print("projected eBay price for $50 / $100 Amazon cost: ${:.2f} / ${:.2f}".format(
            projected_ebay_price(50, p), projected_ebay_price(100, p)))
    elif len(sys.argv) >= 4:
        print(judge(sys.argv[1], float(sys.argv[2]), " ".join(sys.argv[3:])))
        save()
    else:
        print(__doc__)

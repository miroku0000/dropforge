"""
Home Depot -> PriceYak scraper (mirror of scrape_newegg_incremental.py).

Reads search / category / product URLs from homedepot_urls.txt, fetches them
through Crawlbase, and pulls every product out of the page's embedded Apollo
state (itemId, brand, title, price, rating, reviews, category path, fulfillment).
Items that pass the filters are queued for batch_uploader_homedepot.py, which
lists them on PriceYak with source="homedepot".

SELECTION POLICY (why each filter exists -- see the Sep 2026 pricing audit):
  * price band          --min-price/--max-price ($50-$150: the cap-efficient band)
  * ship to home only   a "delivery" fulfillment option with an "sth" service;
                        store-pickup-only, express-only and truck items can't be
                        auto-ordered to a buyer address
  * proven on HD side   rating >= 4.0 and >= 20 reviews
  * exclusive brands    default allowlist of Home Depot house brands (Husky, RYOBI,
                        HDX, Everbilt, Glacier Bay, ...): on eBay the competition
                        is other HD arbitrageurs, not Amazon FBA sellers, and buyers
                        can't compare against Amazon. --any-brand disables it.
  * no bulk / multipack same is_multipack() rule as the Amazon scraper
  * category excludes   paint, appliances, flooring, lumber, doors, hazmat-ish
  * market gate         projected eBay price (HD price through the pricer) must be
                        <= --gate-ratio x the median comparable eBay offer when
                        >= 8 comparables exist. No comparables at all is ALLOWED
                        (that is the exclusive-brand upside) and tagged no_comps.
                        --no-gate skips the Browse lookups.

Usage:
    python scrape_homedepot_incremental.py --min-price 50 --max-price 150
    python scrape_homedepot_incremental.py --min-price 50 --max-price 150 --max-urls 20 --dry-run
    python scrape_homedepot_incremental.py --any-brand --no-gate --dry-run
"""

import os
import re
import sys
import csv
import json
import time
import random
import hashlib
import argparse
import statistics
from datetime import datetime

from crawlbase import CrawlingAPI

from scrape_homedepot_batch import batch_manager
from scrape_amazon_incremental import is_multipack

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

TOKEN_FILE = "crawlbase_creds.txt"
URL_FILE = "homedepot_urls.txt"
OUTPUT_DIR = os.path.join("..", "data")
OUTPUT_FILE = os.path.join(OUTPUT_DIR, "listme_homedepot.txt")
SUCCESS_FILE = os.path.join(OUTPUT_DIR, "normalizedhomedepoturls.txt")
FAILED_FILE = os.path.join(OUTPUT_DIR, "failedhomedepoturls.txt")
HD_DIR = os.path.join(OUTPUT_DIR, "homedepot")
CACHE_DIR = os.path.join(HD_DIR, "cache")
SEEN_FILE = os.path.join(OUTPUT_DIR, "homedepot_seen_items.txt")   # never queue the same item twice
CACHE_EXPIRATION = 12 * 3600
DELAY_BETWEEN_REQUESTS = 2

# Home Depot house / exclusive brands (case-insensitive match on brandName).
EXCLUSIVE_BRANDS = {
    "husky", "ryobi", "hdx", "everbilt", "glacier bay", "hampton bay", "commercial electric",
    "defiant", "vigoro", "home decorators collection", "home decorators", "lifeproof",
    "style selections", "halo", "ecosmart", "veranda", "trafficmaster", "husky tools",
}
# Top-level Home Depot categories we never list from (freight, hazmat, heavy, returns nightmares).
EXCLUDED_TOP_CATEGORIES = {
    "paint", "appliances", "flooring", "lumber & composites", "building materials",
    "doors & windows", "kitchen", "bath", "heating, venting & cooling", "plumbing fixtures",
    "outdoor structures", "furniture", "mattresses",
}
EXCLUDED_TITLE_WORDS = re.compile(r"\b(propane|butane|aerosol|lithium.?ion.*(?:2|3|4)-pack|gallon|5 gal|pallet|"
                                  r"truck delivery|mattress|refrigerator|washer|dryer|water heater)\b", re.I)
ITEM_IN_PATH = re.compile(r"/p/(?:[^/]+/)?(\d{6,12})(?:[/?#]|$)")

# Projected eBay price from Home Depot cost, mirroring PriceYak's range pricer at the
# slow-mover floor that every new listing starts at: (cost + fixed + ao) / (1 - fee - margin) + paypal_fixed
PRICER_FIXED = 5.98
PRICER_AO_FEE = 0.40
PRICER_EBAY_FEE = 0.18
PRICER_FLOOR_MARGIN = 0.10
PRICER_PAYPAL_FIXED = 0.30


def projected_ebay_price(cost):
    return (cost + PRICER_FIXED + PRICER_AO_FEE) / (1.0 - PRICER_EBAY_FEE - PRICER_FLOOR_MARGIN) + PRICER_PAYPAL_FIXED


# ------------------------------------------------------------------ IO helpers
def load_api_token(filename):
    with open(filename) as f:
        tok = f.readline().strip()
    if not tok:
        sys.exit(f"{filename} is empty")
    return tok


def load_urls(filename):
    if not os.path.exists(filename):
        print(f"{filename} not found"); return []
    with open(filename, encoding="utf-8") as f:
        return [l.strip() for l in f if l.strip() and not l.startswith("#")]


def _cache_path(url):
    return os.path.join(CACHE_DIR, hashlib.md5(url.encode()).hexdigest() + ".html")


def fetch(url, token):
    p = _cache_path(url)
    if os.path.exists(p) and time.time() - os.path.getmtime(p) < CACHE_EXPIRATION:
        return open(p, encoding="utf-8", errors="ignore").read()
    try:
        r = CrawlingAPI({"token": token}).get(url, {"country": "US"})
    except Exception as e:
        print(f"  fetch error: {e}"); return None
    if r.get("status_code") != 200:
        print(f"  fetch status {r.get('status_code')}"); return None
    body = r.get("body", b"")
    html = body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)
    os.makedirs(CACHE_DIR, exist_ok=True)
    open(p, "w", encoding="utf-8").write(html)
    return html


def load_seen():
    try:
        return set(l.strip() for l in open(SEEN_FILE, encoding="utf-8") if l.strip())
    except OSError:
        return set()


def mark_seen(item_id):
    with open(SEEN_FILE, "a", encoding="utf-8") as f:
        f.write(item_id + "\n")


# ------------------------------------------------------------------ parsing
def apollo_state(html):
    i = html.find("__APOLLO_STATE__")
    if i < 0:
        return {}
    j = html.find("{", i)
    try:
        return json.JSONDecoder().raw_decode(html[j:])[0]
    except (ValueError, IndexError):
        return {}


def _sub(p, prefix):
    """Apollo stores parametrised fields as 'pricing({...})'; return the first such value."""
    for k, v in p.items():
        if k.startswith(prefix):
            return v
    return None


def product_records(data):
    """Normalise every BaseProduct in an Apollo state into a flat dict."""
    out = []
    for v in data.values():
        if not (isinstance(v, dict) and v.get("itemId") and isinstance(v.get("identifiers"), dict)):
            continue
        ident = v["identifiers"]
        pricing = _sub(v, "pricing(") or {}
        reviews = ((v.get("reviews") or {}).get("ratingsReviews")) or {}
        info = v.get("info") or {}
        avail = v.get("availabilityType") or {}
        ful = _sub(v, "fulfillment(") or {}
        sth, ship_free, ship_charge = False, False, None
        for opt in ful.get("fulfillmentOptions") or []:
            if opt.get("type") == "delivery" and opt.get("fulfillable"):
                for s in opt.get("services") or []:
                    if s.get("type") == "sth":
                        sth = True
                        ship_charge = s.get("totalCharge")
                        # Oversized items (shelving, tool chests, cabinets) carry a $55
                        # ship-to-home charge the pricer knows nothing about.
                        ship_free = bool(s.get("hasFreeShipping")) and not ship_charge
        imgs = ((v.get("media") or {}).get("images")) or []
        img = imgs[0].get("url") if imgs else None

        def fnum(x):
            try:
                return float(x)
            except (TypeError, ValueError):
                return None

        out.append({
            "hd_item": str(v["itemId"]),
            "title": ident.get("productLabel") or "",
            "brand": ident.get("brandName") or "",
            "model": ident.get("modelNumber") or "",
            "url": "https://www.homedepot.com" + (ident.get("canonicalUrl") or f"/p/{v['itemId']}"),
            "price": fnum(pricing.get("value")),
            "original_price": fnum(pricing.get("original")),
            "rating": fnum(reviews.get("averageRating")),
            "reviews": int(fnum(reviews.get("totalReviews")) or 0),
            "categories": info.get("categoryHierarchy") or [],
            "quantity_limit": info.get("quantityLimit"),
            "discontinued": bool(avail.get("discontinued")),
            "ship_to_home": sth,
            "ship_free": ship_free,
            "ship_charge": ship_charge,
            "backordered": bool(ful.get("backordered")),
            "image_url": img,
            "source": "homedepot",
        })
    return out


# ------------------------------------------------------------------ filters
def reject_reason(rec, args, brands):
    p = rec["price"]
    if p is None:
        return "no price"
    if args.min_price > 0 and p < args.min_price:
        return f"${p:.2f} < ${args.min_price:.0f} min"
    if args.max_price > 0 and p > args.max_price:
        return f"${p:.2f} > ${args.max_price:.0f} max"
    if rec["discontinued"] or rec["backordered"]:
        return "discontinued/backordered"
    if not rec["ship_to_home"]:
        return "no ship-to-home"
    if not rec["ship_free"]:
        return f"shipping charge ${rec['ship_charge'] or '?'} (oversized)"
    if brands and rec["brand"].strip().lower() not in brands:
        return f"brand '{rec['brand']}' not in allowlist"
    if (rec["rating"] or 0) < args.min_rating:
        return f"rating {rec['rating']} < {args.min_rating}"
    if rec["reviews"] < args.min_reviews:
        return f"{rec['reviews']} reviews < {args.min_reviews}"
    top = (rec["categories"][0] if rec["categories"] else "").strip().lower()
    if top in EXCLUDED_TOP_CATEGORIES:
        return f"category '{top}' excluded"
    mp = is_multipack(rec["title"])
    if mp:
        return f"bulk/multipack '{mp}'"
    if EXCLUDED_TITLE_WORDS.search(rec["title"]):
        return "excluded title word"
    return None


def reject_bucket(why):
    """Collapse a reject reason to a short label for the run summary."""
    if why.startswith("$"):
        return "price band"
    for k in ("no ship-to-home", "shipping charge", "no price", "discontinued", "brand", "rating", "reviews",
              "category", "bulk", "excluded"):
        if why.startswith(k):
            return k
    return why


def market_gate(rec, ebay_token, args):
    """Returns (ok, note). Uses the eBay Browse comparables from the price audit."""
    from ai_ebay_price_competitiveness import query_terms, browse_prices
    # Brand + model number first: it pins the exact product (a 4-pack vs a single,
    # a 70-piece set vs a 20-piece) far better than title words. Title fallback
    # only when the model search is too thin.
    comps = []
    if rec.get("model"):
        comps = browse_prices(ebay_token, f"{rec['brand']} {rec['model']}".strip())
        rec["comp_query"] = "model"
    if len(comps) < args.gate_min_comps:
        comps = browse_prices(ebay_token, query_terms(f"{rec['brand']} {rec['title']}"))
        rec["comp_query"] = "title"
    proj = projected_ebay_price(rec["price"])
    rec["projected_ebay_price"] = round(proj, 2)
    rec["comp_n"] = len(comps)
    if len(comps) < args.gate_min_comps:
        rec["comp_median"] = None
        rec["gate"] = "no_comps"
        return True, f"no comparables ({len(comps)}) -> allowed (exclusive upside)"
    med = statistics.median(comps)
    rec["comp_median"] = round(med, 2)
    rec["ratio"] = round(proj / med, 2) if med else None
    if proj <= args.gate_ratio * med:
        rec["gate"] = "pass"
        return True, f"projected ${proj:.0f} vs market median ${med:.0f} ({proj/med:.2f}x) -> pass"
    rec["gate"] = "fail"
    return False, f"projected ${proj:.0f} vs market median ${med:.0f} ({proj/med:.2f}x) > {args.gate_ratio}x"


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description="Home Depot -> PriceYak scraper")
    ap.add_argument("--min-price", type=float, default=50)
    ap.add_argument("--max-price", type=float, default=150)
    ap.add_argument("--max-urls", type=int, default=0, help="Random subset of URLs per run (0 = all)")
    ap.add_argument("--min-rating", type=float, default=4.0)
    ap.add_argument("--min-reviews", type=int, default=20)
    ap.add_argument("--any-brand", action="store_true", help="Disable the exclusive-brand allowlist")
    ap.add_argument("--brands", help="Comma-separated brand allowlist (overrides the default)")
    ap.add_argument("--no-gate", action="store_true", help="Skip the eBay market-price gate")
    ap.add_argument("--gate-ratio", type=float, default=1.05)
    ap.add_argument("--gate-min-comps", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true", help="Report only; queue nothing for upload")
    ap.add_argument("--max-items", type=int, default=0, help="Stop after queuing this many (0 = no cap)")
    args = ap.parse_args()

    brands = set() if args.any_brand else (
        {b.strip().lower() for b in args.brands.split(",")} if args.brands else EXCLUSIVE_BRANDS)

    print("Starting Home Depot scraper" + (" [DRY RUN]" if args.dry_run else ""))
    print(f"  price ${args.min_price:.0f}-${args.max_price:.0f} | rating >= {args.min_rating} | reviews >= {args.min_reviews} | "
          f"brands: {'any' if not brands else len(brands)} | market gate: {'off' if args.no_gate else f'<= {args.gate_ratio}x median'}")

    token = load_api_token(TOKEN_FILE)
    ebay_token = None
    if not args.no_gate:
        from ebay_limits import _load_token
        ebay_token = _load_token()

    urls = load_urls(URL_FILE)
    random.shuffle(urls)
    if args.max_urls and len(urls) > args.max_urls:
        urls = urls[: args.max_urls]
    os.makedirs(HD_DIR, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)
    if not args.dry_run:
        batch_manager.cleanup_files()
        open(OUTPUT_FILE, "w").close()

    seen = load_seen()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report = os.path.join(OUTPUT_DIR, f"homedepot_scrape_{ts}.csv")
    rep = open(report, "w", newline="", encoding="utf-8")
    w = csv.writer(rep)
    w.writerow(["hd_item", "outcome", "price", "projected_ebay", "comp_median", "comp_n", "ratio", "rating", "reviews",
                "brand", "category", "title", "url"])

    ok_urls, bad_urls, queued, rejects = [], [], 0, {}
    print(f"Processing {len(urls)} URL(s)...")
    for idx, url in enumerate(urls, 1):
        print(f"\n[{idx}/{len(urls)}] {url}")
        html = fetch(url, token)
        if not html:
            bad_urls.append(url); print("  ✗ fetch failed"); continue
        recs = product_records(apollo_state(html))
        m = ITEM_IN_PATH.search(url)
        if m:   # product page: keep only that item
            recs = [r for r in recs if r["hd_item"] == m.group(1)] or recs[:1]
        if not recs:
            bad_urls.append(url); print("  ✗ no products in page"); continue
        ok_urls.append(url)
        print(f"  {len(recs)} product(s) on page")
        for rec in recs:
            if rec["hd_item"] in seen:
                rejects["already seen"] = rejects.get("already seen", 0) + 1
                continue
            from fcc_gate import check
            allowed, reason = check(rec["hd_item"], rec["title"], retailer="homedepot")
            why = reject_reason(rec, args, brands) if allowed else reason
            if why:
                b = reject_bucket(why)
                rejects[b] = rejects.get(b, 0) + 1
                w.writerow([rec["hd_item"], "reject: " + why, rec["price"], "", "", "", "", rec["rating"], rec["reviews"],
                            rec["brand"], " > ".join(rec["categories"][:2]), rec["title"][:70], rec["url"]])
                continue
            if not args.no_gate:
                ok, note = market_gate(rec, ebay_token, args)
                print(f"  {'✓' if ok else '✗'} {rec['brand']} {rec['title'][:45]} ${rec['price']:.2f}: {note}")
                if not ok:
                    rejects["market gate"] = rejects.get("market gate", 0) + 1
                    w.writerow([rec["hd_item"], "reject: market gate", rec["price"], rec.get("projected_ebay_price"),
                                rec.get("comp_median"), rec.get("comp_n"), rec.get("ratio"), rec["rating"], rec["reviews"],
                                rec["brand"], " > ".join(rec["categories"][:2]), rec["title"][:70], rec["url"]])
                    continue
            else:
                rec["projected_ebay_price"] = round(projected_ebay_price(rec["price"]), 2)
                print(f"  ✓ {rec['brand']} {rec['title'][:45]} ${rec['price']:.2f}")
            w.writerow([rec["hd_item"], "queued" if not args.dry_run else "would queue", rec["price"],
                        rec.get("projected_ebay_price"), rec.get("comp_median"), rec.get("comp_n"), rec.get("ratio"),
                        rec["rating"], rec["reviews"], rec["brand"], " > ".join(rec["categories"][:2]), rec["title"][:70], rec["url"]])
            queued += 1
            if not args.dry_run:
                with open(os.path.join(HD_DIR, f"{rec['hd_item']}.json"), "w", encoding="utf-8") as f:
                    json.dump(rec, f, indent=2)
                batch_manager.add_scraped_item(rec["url"], rec)
                with open(OUTPUT_FILE, "a") as f:
                    f.write(rec["hd_item"] + "\n")
                mark_seen(rec["hd_item"])
            seen.add(rec["hd_item"])     # in-run dedup even on --dry-run
            if args.max_items and queued >= args.max_items:
                break
        if args.max_items and queued >= args.max_items:
            print(f"\nReached --max-items {args.max_items}; stopping.")
            break
        if idx < len(urls):
            time.sleep(DELAY_BETWEEN_REQUESTS)

    rep.close()
    with open(SUCCESS_FILE, "w") as f:
        f.write("\n".join(ok_urls) + ("\n" if ok_urls else ""))
    with open(FAILED_FILE, "w") as f:
        f.write("\n".join(bad_urls) + ("\n" if bad_urls else ""))

    print("\n" + "=" * 56)
    print("HOME DEPOT SCRAPE " + ("(DRY RUN) " if args.dry_run else "") + "COMPLETE")
    print(f"  URLs ok/failed: {len(ok_urls)}/{len(bad_urls)}")
    print(f"  {'would queue' if args.dry_run else 'queued'}: {queued}")
    if rejects:
        print("  rejected: " + ", ".join(f"{k} {v}" for k, v in sorted(rejects.items(), key=lambda x: -x[1])))
    print(f"  report: {report}")
    print("=" * 56)


if __name__ == "__main__":
    main()

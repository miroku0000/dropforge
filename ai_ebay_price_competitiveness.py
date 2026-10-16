"""
Price-competitiveness diagnostic -- is the store over-priced vs the eBay market?

The store has thousands of listings but sells ~1/day, with many high-impression
zero-click listings -- the classic signature of being priced above the market.
This samples active listings, searches eBay's Browse API for the SAME product,
and measures where our price sits vs competing FIXED_PRICE/NEW offers.

Per sampled listing:
  - query eBay Browse by the (cleaned) title, collect competitor prices
  - undercut_frac = share of competitors priced BELOW us (1.0 = everyone's cheaper)
  - ratio        = our_price / median competitor price

Headline metrics across the sample:
  - % of listings priced above the market (ratio > 1.05)
  - median ratio (how far above/below the median competitor we are)
  - median undercut fraction (typically how many competitors beat our price)

Match is title-based (approximate) -- we use the MEDIAN competitor and report a
distribution, so a few mismatches don't swing the conclusion. Writes the worst
offenders to a CSV for action. Read-only; no listings are changed.

Usage:
    python ai_ebay_price_competitiveness.py --sample 80
    python ai_ebay_price_competitiveness.py --sample 150 --no-push
    python ai_ebay_price_competitiveness.py --weekly --sample 300 --end-above 1.5   # airotate Step 0-PRICE

--end-above R ends (PriceYak bulk_delist; NOT blacklisted) sampled listings that
are >= R x the median comparable offer AND undercut by >= 90% of >= 8 competitors
AND have never sold. A never-sold listing 50% above almost every comparable
offer is dead $-cap whatever the title-match quality.

Culled ASINs are appended to data/overpriced_asins.txt, which listing_prefilter
reads so the next scrape cycle does not relist the same loser. Ending alone
never stopped it coming back.
"""

import os
import re
import csv
import html
import time
import random
import argparse
import logging
import statistics
from datetime import datetime

import requests
import config
from ebay_limits import _load_token as load_ebay_token   # not ebay_utils: its import takes minutes

try:
    from notify import send as notify_send
except Exception:
    def notify_send(title, message, priority="default", tags=None):
        return False

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

DATA_DIR = os.path.join("d:\\", "zikprocessor", "data")
BROWSE_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
STOP = set("the a an for with and or of to in on new set pcs pack piece pieces size "
           "large small medium men women mens womens inch oz lb ct count".split())


OVERPRICED_FILE = os.path.join("..", "data", "overpriced_asins.txt")


def remember_overpriced(asins):
    """Append culled ASINs to the overpriced ledger, deduped. Returns how many
    were new. Uppercase to match the scrapers (the prefilter compares upper)."""
    asins = {str(a).strip().upper() for a in asins if a}
    if not asins:
        return 0
    have = set()
    if os.path.exists(OVERPRICED_FILE):
        with open(OVERPRICED_FILE, "r", encoding="utf-8") as f:
            have = {l.strip().upper() for l in f if l.strip()}
    new = sorted(asins - have)
    if new:
        os.makedirs(os.path.dirname(OVERPRICED_FILE), exist_ok=True)
        with open(OVERPRICED_FILE, "a", encoding="utf-8") as f:
            for a in new:
                f.write(a + chr(10))
    return len(new)


def get_active_listings(token):
    h = {"Authorization": "Bearer " + token}
    items, off = [], 0
    while True:
        d = requests.get(
            "https://www.priceyak.com/v0/account/{}/listings".format(config.PY_ACCOUNT_ID),
            headers=h, params={"count": 200, "offset": off}, timeout=120,
        ).json().get("data", [])
        if not d:
            break
        items += d
        off += 200
        if off > 20000:
            break
    return items


def query_terms(title, n=12):
    t = html.unescape(title or "")
    t = re.sub(r"[^A-Za-z0-9 ]+", " ", t)
    words = [w for w in t.split() if len(w) > 1]
    # keep the leading brand/model words but drop pure filler for a tighter match
    kept = [w for w in words if w.lower() not in STOP][:n]
    return " ".join(kept) if kept else " ".join(words[:n])


def browse_prices(ebay_token, query, limit=25, category_id=None):
    """Prices of comparable NEW fixed-price offers. Passing the listing's own eBay
    category_id keeps cross-category junk (a $4 accessory matching a $60 tool's
    title words) out of the comparison."""
    h = {"Authorization": "Bearer " + ebay_token, "Accept": "application/json",
         "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
    params = {"q": query, "limit": limit,
              "filter": "buyingOptions:{FIXED_PRICE},conditions:{NEW}"}
    if category_id:
        params["category_ids"] = str(category_id)
    try:
        r = requests.get(BROWSE_URL, headers=h, params=params, timeout=40)
        if r.status_code != 200:
            return []
        out = []
        for it in (r.json().get("itemSummaries") or []):
            v = (it.get("price") or {}).get("value")
            try:
                out.append(float(v))
            except (TypeError, ValueError):
                pass
        return out
    except Exception:
        return []


def main():
    ap = argparse.ArgumentParser(description="Diagnose eBay price competitiveness vs the market")
    ap.add_argument("--sample", type=int, default=80, help="Listings to sample (default 80)")
    ap.add_argument("--min-competitors", type=int, default=5, help="Skip if fewer competitor prices found")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--weekly", action="store_true", help="Only run on Sundays (for the daily pipeline)")
    ap.add_argument("--end-above", type=float, default=0.0,
                    help="End never-sold listings priced >= this x the median competitor (0 = report only)")
    ap.add_argument("--end-min-comp", type=int, default=8, help="Competitors required before ending (default 8)")
    ap.add_argument("--end-min-undercut", type=float, default=0.9,
                    help="Share of competitors that must be cheaper before ending (default 0.9)")
    ap.add_argument("--max-end", type=int, default=50, help="Max listings ended per run (default 50)")
    ap.add_argument("--end-min-age", type=int, default=30,
                    help="Only end listings older than this many days (default 30): give a new listing time to sell")
    ap.add_argument("--dry-run", action="store_true", help="With --end-above: only report what would be ended")
    args = ap.parse_args()
    if args.weekly and datetime.now().weekday() != 6:
        log.info("--weekly: not Sunday, skipping price competitiveness check.")
        return
    os.makedirs(DATA_DIR, exist_ok=True)

    py_token = requests.post(
        "https://www.priceyak.com/v0/account/{}/api_login".format(config.PY_ACCOUNT_ID),
        json={"api_key": config.PY_API_KEY}, timeout=30,
    ).json()["token"]
    listings = [it for it in get_active_listings(py_token)
                if (it.get("price") or 0) > 0 and (it.get("quantity") or 0) > 0 and it.get("title")]
    log.info("Active priced listings: %d. Sampling %d.", len(listings), min(args.sample, len(listings)))

    ebay_token = load_ebay_token()
    sample = random.sample(listings, min(args.sample, len(listings)))

    rows, ratios, undercuts = [], [], []
    assessed = 0
    for it in sample:
        our = (it.get("price") or 0) / 100.0
        q = query_terms(it.get("title"))
        comps = browse_prices(ebay_token, q)
        if len(comps) < args.min_competitors:
            continue
        assessed += 1
        med = statistics.median(comps)
        cheaper = sum(1 for c in comps if c < our)
        undercut = cheaper / len(comps)
        ratio = our / med if med else 0
        ratios.append(ratio)
        undercuts.append(undercut)
        age_d = (time.time() - (it.get("created_time") or time.time())) / 86400.0
        rows.append((it.get("itemid"), our, med, min(comps), len(comps), undercut, ratio,
                     html.unescape(it.get("title") or "")[:60], (it.get("order_count") or 0), age_d,
                     it.get("seller_sku") or (it.get("product") or {}).get("product_id")))

    if assessed == 0:
        log.warning("Could not assess any listing (no competitor matches). Try a larger sample.")
        return

    above = sum(1 for r in ratios if r > 1.05)
    at = sum(1 for r in ratios if 0.95 <= r <= 1.05)
    below = sum(1 for r in ratios if r < 0.95)
    med_ratio = statistics.median(ratios)
    med_undercut = statistics.median(undercuts)

    # buckets of how far above market
    def pct(cond):
        return 100.0 * sum(1 for r in ratios if cond(r)) / len(ratios)
    b_below = pct(lambda r: r < 0.95)
    b_at = pct(lambda r: 0.95 <= r <= 1.05)
    b_5_20 = pct(lambda r: 1.05 < r <= 1.20)
    b_20_50 = pct(lambda r: 1.20 < r <= 1.50)
    b_50p = pct(lambda r: r > 1.50)

    print("=" * 64)
    print("PRICE COMPETITIVENESS  (assessed {} of {} sampled)".format(assessed, len(sample)))
    print("  ABOVE market (>5% over median comp): {:.0f}%".format(100.0 * above / len(ratios)))
    print("  at market (+-5%):                    {:.0f}%".format(100.0 * at / len(ratios)))
    print("  BELOW market:                        {:.0f}%".format(100.0 * below / len(ratios)))
    print("  median (our / median-competitor):    {:.2f}x  ({:+.0f}%)".format(med_ratio, 100 * (med_ratio - 1)))
    print("  median competitors cheaper than us:  {:.0f}%".format(100 * med_undercut))
    print("  distribution: below {:.0f}% | at {:.0f}% | 5-20% over {:.0f}% | 20-50% over {:.0f}% | >50% over {:.0f}%".format(
        b_below, b_at, b_5_20, b_20_50, b_50p))
    print("=" * 64)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report = os.path.join(DATA_DIR, "price_competitiveness_{}.csv".format(ts))
    rows.sort(key=lambda x: -x[6])  # worst (most above market) first
    with open(report, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["item_id", "our_price", "median_comp", "min_comp", "n_comp", "undercut_frac", "ratio", "title", "orders", "age_days"])
        for iid, our, med, mn, n, uc, ratio, title, orders, age_d, asin in rows:
            w.writerow([iid, "%.2f" % our, "%.2f" % med, "%.2f" % mn, n, "%.2f" % uc, "%.2f" % ratio, title, orders, "%.0f" % age_d])
    log.info("Report -> %s", report)
    print("Worst 8 (most above market):")
    for iid, our, med, mn, n, uc, ratio, title, orders, age_d, asin in rows[:8]:
        print("  ${:7.2f} vs med ${:7.2f} ({:+.0f}%)  {} comps  {}".format(our, med, 100 * (ratio - 1), n, title))

    ended = 0
    if args.end_above > 0:
        victims = [r for r in rows
                   if r[6] >= args.end_above and r[4] >= args.end_min_comp
                   and r[5] >= args.end_min_undercut and r[8] == 0
                   and r[9] > args.end_min_age][: args.max_end]
        log.info("end-above %.2fx: %d listing(s) qualify (>=%d comps, >=%.0f%% undercut, never sold, >%dd old)",
                 args.end_above, len(victims), args.end_min_comp, 100 * args.end_min_undercut, args.end_min_age)
        for iid, our, med, mn, n, uc, ratio, title, orders, age_d, asin in victims:
            print("  {} ${:7.2f} vs med ${:7.2f} ({:.1f}x, {} comps, {:.0f}% cheaper)  {}".format(
                "[DRY] would end" if args.dry_run else "ending", our, med, ratio, n, 100 * uc, title))
        if victims and not args.dry_run:
            r = requests.post(
                "https://www.priceyak.com/v0/account/{}/listings/bulk_delist".format(config.PY_ACCOUNT_ID),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + py_token},
                json={"itemids": [str(v[0]) for v in victims], "shred": False}, timeout=120,
            )
            log.info("bulk_delist %d overpriced listing(s) -> HTTP %s: %s", len(victims), r.status_code, r.text[:200])
            ended = len(victims) if r.status_code < 300 else 0
            if ended:
                # Close the loop. Ending the listing alone never stopped the
                # relist: the next scrape finds the same ASIN on the same browse
                # page and pays for it again. listing_prefilter reads this file
                # and drops them as `overpriced`.
                banned = remember_overpriced(v[10] for v in victims)
                log.info("overpriced ledger: +%d ASIN(s) -> %s", banned, OVERPRICED_FILE)

    if not args.no_push:
        notify_send(
            "eBay price check: {:.0f}% above market".format(100.0 * above / len(ratios)),
            "Sampled {} listings: {:.0f}% priced above the median comparable eBay offer "
            "(median {:+.0f}%). Typically {:.0f}% of competitors undercut us.{}".format(
                assessed, 100.0 * above / len(ratios), 100 * (med_ratio - 1), 100 * med_undercut,
                " Ended {} never-sold listings >= {:.1f}x market.".format(ended, args.end_above) if ended else ""),
            priority="default", tags="chart_with_downwards_trend")


if __name__ == "__main__":
    main()

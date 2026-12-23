"""
Cap reclaim -- free eBay dollar-limit headroom by ending high-value SLOW-MOVERS.

The store is bound by eBay's ~$484,882 TOTAL LISTED VALUE limit, not item count
(see the dollar-limit analysis). Every listing consumes price x qty of that cap.
High-priced items that don't sell are dead weight: the $300+ band held ~26% of
the cap for ~5% of sales, and margins are flat across price bands -- so expensive
inventory earns no premium. This ends the worst offenders so the freed cap can be
redeployed into cheaper, faster-selling items (MAX_PRICE steers new scraping there).

"MODERATE" policy (union of):
  A) price >= $150, 0 lifetime orders, age > 60d
  B) price >= $300, 0 lifetime orders, age > 30d
  C) price >= $200, 0 lifetime orders, age > 45d, < 25 views, 0 watchers

Ending = PriceYak bulk_delist (same as the OOS / blacklist sweeps). NOT
blacklisted -- these are legit products, just poor cap ROI; the MAX_PRICE scrape
ceiling keeps the expensive ones from coming back. Writes a CSV, has --dry-run.

Usage:
    python ai_ebay_cap_reclaim.py --dry-run          # show what would be ended
    python ai_ebay_cap_reclaim.py                    # end + report + push
    python ai_ebay_cap_reclaim.py --max-end 500      # cap how many per run
"""

import os
import re
import io
import csv
import glob
import time
import argparse
import logging
from datetime import datetime

import requests
import config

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
TRAFFIC_GLOB = os.path.join(os.path.expanduser("~"), "Downloads", "eBay-ListingsTrafficReport-*.csv")
TRAFFIC_MAX_AGE_DAYS = 3      # ignore a stale report (Step 0a downloads a fresh one daily)
TRAFFIC_MIN_WINDOW_DAYS = 28  # "zero clicks" only means something over a full month
ZERO_CLICK_MIN_AGE_DAYS = 45  # listing must be this old (listed before the window opened)
AGGRESSIVE_BELOW = 3000       # eBay $ headroom under which the cull bars drop (see should_cull)
TARGET_HEADROOM = 8000        # ...and in that mode, end only enough to get back to this much room.
# Rules A-C end unsold listings because they are EXPENSIVE ($150+ / $200+ / $300+).
# That frees dollars, which only helps while dollars are the limit. Since late Nov 2026
# the PriceYak plan (5,000 listings) binds instead and eBay dollar room sits idle, so a
# pricey listing costs nothing to keep. Randy, 2026-12-03: pause A-C while there is
# this much room. Rule D (zero page views, any price) is unaffected.
PRICE_RULES_PAUSED_ABOVE = 20000


def price_rules_paused(headroom):
    """True when eBay $ headroom is known and plentiful, so rules A-C should not run."""
    return headroom is not None and headroom > PRICE_RULES_PAUSED_ABOVE
                              # (2026-09-21 the first aggressive run freed $38k -- far more than
                              # pricing needs; the user wants listings kept, not space.)
BULK_DELIST_URL = "https://www.priceyak.com/v0/account/{}/listings/bulk_delist".format(config.PY_ACCOUNT_ID)


def py_login():
    return requests.post(
        "https://www.priceyak.com/v0/account/{}/api_login".format(config.PY_ACCOUNT_ID),
        json={"api_key": config.PY_API_KEY}, timeout=30,
    ).json()["token"]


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


def bulk_delist(token, itemids):
    h = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    return requests.post(BULK_DELIST_URL, headers=h, json={"itemids": itemids, "shred": False}, timeout=120)


def load_traffic():
    """Latest eBay listings traffic report -> ({item_id: zero_page_views}, window_days).
    Returns ({}, 0) if there is no fresh, usable report."""
    paths = glob.glob(TRAFFIC_GLOB)
    if not paths:
        log.warning("zero-click rule skipped: no traffic report in Downloads")
        return {}, 0
    path = max(paths, key=os.path.getmtime)
    age_d = (time.time() - os.path.getmtime(path)) / 86400.0
    if age_d > TRAFFIC_MAX_AGE_DAYS:
        log.warning("zero-click rule skipped: traffic report is %.1f days old (%s)", age_d, path)
        return {}, 0
    raw = open(path, encoding="utf-8-sig", errors="ignore").read().splitlines()
    window = 0
    for line in raw[:12]:
        m = re.search(r"Report for (\w+ \d+, \d{4}) to (\w+ \d+, \d{4})", line)
        if m:
            a = datetime.strptime(m.group(1), "%b %d, %Y")
            b = datetime.strptime(m.group(2), "%b %d, %Y")
            window = (b - a).days + 1
            break
    if window < TRAFFIC_MIN_WINDOW_DAYS:
        log.warning("zero-click rule skipped: report window %d d < %d d", window, TRAFFIC_MIN_WINDOW_DAYS)
        return {}, 0
    hdr = next((i for i, l in enumerate(raw) if "Total impressions" in l), None)
    if hdr is None:
        log.warning("zero-click rule skipped: no header row in %s", path)
        return {}, 0
    rows = list(csv.DictReader(io.StringIO("\n".join(raw[hdr:]))))
    # Count page views DIRECTLY, never via the CTR column. The CTR column is
    # "Page views from eBay site / Total impressions" -- its numerator EXCLUDES
    # off-eBay page views (Promoted Offsite and external search). So "CTR == 0"
    # means "nobody viewed this from the eBay site", which is much narrower than
    # "nobody viewed this at all", and rule D meant the latter.
    #
    # Measured on the 2026-10-28 report: 1,262 rows had CTR == 0, but only 121
    # had zero TOTAL page views. Of the 1,141 difference, every single one had
    # >0 total page views and 0 on-eBay page views -- i.e. the whole gap is this
    # definitional mismatch, not rounding. Rule D was culling listings that were
    # getting real (off-eBay) traffic.
    #
    # Match the exact header: cols 25-28 are per-channel "Page views via ..."
    # breakdowns and must not be picked up here.
    pv_col = next((c for c in rows[0] if c.strip().lower() == "total page views"), None) if rows else None
    id_col = next((c for c in rows[0] if "item id" in c.lower()), None) if rows else None
    if not pv_col or not id_col:
        log.warning("zero-click rule skipped: unexpected columns in %s", path)
        return {}, 0

    def num(x):
        x = str(x or "").strip().replace(",", "").replace("%", "")
        try:
            return float(x)
        except ValueError:
            return 0.0

    out = {}
    for r in rows:
        iid = re.sub(r"[^0-9]", "", r.get(id_col) or "")
        if iid:
            out[iid] = num(r.get(pv_col)) == 0.0      # true zero page views in the window
    log.info("traffic report %s: %d listings, %d-day window, %d with zero page views",
             os.path.basename(path), len(out), window, sum(out.values()))
    return out, window


def zero_click(it, now, traffic, min_age_days=None):
    """Rule D: ANY price, 0 sales, 0 watchers, listed > min_age_days ago, and zero
    page views across the traffic-report window. 61% of the store sat in this
    bucket on 2026-09-19; each such listing holds $-cap a fresh item could use.

    min_age_days defaults to ZERO_CLICK_MIN_AGE_DAYS (45). Randy's standing
    "dead listing" definition uses 14+ days, so --zero-click-min-age exposes it.
    The zero-watchers test is part of that definition: a watched listing is not
    dead, however few clicks it has drawn.
    """
    min_age = ZERO_CLICK_MIN_AGE_DAYS if min_age_days is None else min_age_days
    price = (it.get("price") or 0) / 100.0
    if (it.get("quantity") or 0) <= 0 or price <= 0 or (it.get("order_count") or 0) > 0:
        return None
    if (it.get("watch_count") or 0) > 0:
        return None
    age_d = (now - (it.get("created_time") or now)) / 86400.0
    if age_d <= min_age:
        return None
    if traffic.get(str(it.get("itemid"))):
        return "D: 0 clicks in report window, 0 sales, 0 watchers, >%dd" % min_age
    return None


def should_cull(it, now, aggressive=False):
    """aggressive=True (eBay $ headroom inside the reserve): lower price/age bars so
    the store frees room fast enough for PriceYak to raise prices again."""
    price = (it.get("price") or 0) / 100.0
    qty = it.get("quantity") or 0
    if qty <= 0 or price <= 0:
        return None
    orders = it.get("order_count") or 0
    if orders > 0:
        return None  # it has sold -- keep proven earners
    age_d = (now - (it.get("created_time") or now)) / 86400.0
    views = it.get("view_count") or 0
    watchers = it.get("watch_count") or 0
    a_price, a_age = (100, 45) if aggressive else (150, 60)
    b_price, b_age = (200, 21) if aggressive else (300, 30)
    c_price, c_age = (120, 30) if aggressive else (200, 45)
    if price >= a_price and age_d > a_age:
        return f"A: >=${a_price}, 0 sales, >{a_age}d"
    if price >= b_price and age_d > b_age:
        return f"B: >=${b_price}, 0 sales, >{b_age}d"
    if price >= c_price and age_d > c_age and views < 25 and watchers == 0:
        return f"C: >=${c_price}, 0 sales, >{c_age}d, cold"
    return None


def main():
    ap = argparse.ArgumentParser(description="Reclaim eBay $-limit cap by ending high-value slow-movers")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-end", type=int, default=1000, help="Cap listings ended per run (default 1000)")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--max-zero-click", type=int, default=150,
                    help="Cap zero-click (rule D) listings ended per run, priciest first (default 150). "
                         "Paced so the freed cap roughly matches what one day's scrape can refill.")
    ap.add_argument("--no-zero-click", action="store_true", help="Disable rule D")
    ap.add_argument("--zero-click-min-age", type=int, default=None,
                    dest="zero_click_min_age",
                    help="Rule D minimum listing age in days (default %d). Randy's standing "
                         "dead-listing definition uses 14." % ZERO_CLICK_MIN_AGE_DAYS)
    ap.add_argument("--aggressive", action="store_true",
                    help="Lower the price/age bars (auto-enabled while eBay $ headroom < $%d)" % AGGRESSIVE_BELOW)
    args = ap.parse_args()
    os.makedirs(DATA_DIR, exist_ok=True)

    aggressive, headroom = args.aggressive, None
    try:
        from ebay_limits import get_limits
        headroom = get_limits()[1]
        aggressive = aggressive or headroom < AGGRESSIVE_BELOW
        log.info("eBay $ headroom $%.0f -> %s mode", headroom, "AGGRESSIVE" if aggressive else "normal")
    except Exception as e:
        log.warning("eBay headroom unavailable (%s); %s mode", e, "AGGRESSIVE" if aggressive else "normal")
    # In aggressive mode the extra (lower-bar) candidates are only ended until the
    # store is back at TARGET_HEADROOM; the normal rules A-C and D still apply fully.
    budget = None
    if aggressive and headroom is not None:
        budget = max(0.0, TARGET_HEADROOM - headroom)
        log.info("aggressive budget: free at most $%.0f (target headroom $%d)", budget, TARGET_HEADROOM)

    token = py_login()
    items = get_active_listings(token)
    now = time.time()
    total_cap = sum(((it.get("price") or 0) / 100.0) * (it.get("quantity") or 0) for it in items)

    traffic = {} if args.no_zero_click else load_traffic()[0]

    paused = price_rules_paused(headroom)
    if paused:
        log.info("rules A-C paused: eBay $ headroom $%.0f is above $%d, so pricey unsold "
                 "listings are kept (only rule D runs)", headroom, PRICE_RULES_PAUSED_ABOVE)

    cull, zc, extra = [], [], []
    for it in items:
        price = (it.get("price") or 0) / 100.0
        title = (it.get("title") or "")[:55]
        reason = None if paused else should_cull(it, now, False)
        if reason:
            cull.append((str(it.get("itemid")), price, reason, title))
            continue
        if aggressive:
            reason = should_cull(it, now, True)
            if reason:
                extra.append((str(it.get("itemid")), price, reason + " [aggressive]", title))
                continue
        reason = zero_click(it, now, traffic, args.zero_click_min_age) if traffic else None
        if reason:
            zc.append((str(it.get("itemid")), price, reason, title))
    cull.sort(key=lambda x: -x[1])  # end priciest first (most cap per delist)
    zc.sort(key=lambda x: -x[1])
    if zc:
        log.info("zero-click candidates: %d ($%s of cap); ending at most %d this run",
                 len(zc), "{:,.0f}".format(sum(p for _, p, _, _ in zc)), args.max_zero_click)
    cull += zc[: args.max_zero_click]
    if extra and budget is not None:
        extra.sort(key=lambda x: -x[1])
        already = sum(p for _, p, _, _ in cull)
        take, run = [], already
        for row in extra:
            if run >= budget:
                break
            take.append(row); run += row[1]
        log.info("aggressive: %d lower-bar candidates ($%s); taking %d to reach the $%d target",
                 len(extra), "{:,.0f}".format(sum(p for _, p, _, _ in extra)), len(take), TARGET_HEADROOM)
        cull += take
    freed = sum(p for _, p, _, _ in cull)

    log.info(f"Active: {len(items)} listings, ${total_cap:,.0f} cap used. Cull candidates: "
             f"{len(cull)} (${freed:,.0f} freed = {100*freed/total_cap if total_cap else 0:.1f}% of cap).")

    to_end = cull[: args.max_end]
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report = os.path.join(DATA_DIR, "cap_reclaim_{}.csv".format(ts))
    with open(report, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["item_id", "price", "reason", "title"])
        for iid, p, reason, title in to_end:
            w.writerow([iid, "%.2f" % p, reason, title])
    log.info("Report -> %s", report)

    print("=" * 64)
    print("CAP RECLAIM  (cap used ${:,.0f} / limit ~$484,882)".format(total_cap))
    print("  cull candidates: {}  (${:,.0f} freed, {:.1f}% of cap)".format(
        len(cull), freed, 100 * freed / total_cap if total_cap else 0))
    print("  ending this run: {}".format(len(to_end)))
    for iid, p, reason, title in to_end[:12]:
        print("    ${:7.2f}  {}  [{}]  {}".format(p, iid, reason.split(":")[0], title))
    print("=" * 64)

    if args.dry_run:
        log.info(f"[DRY] Would end {len(to_end)} listing(s), freeing ${sum(p for _, p, _, _ in to_end):,.0f} of cap.")
        return

    if not to_end:
        log.info("Nothing to cull.")
        return

    itemids = [iid for iid, _, _, _ in to_end]
    r = bulk_delist(token, itemids)
    freed_now = sum(p for _, p, _, _ in to_end)
    log.info("bulk_delist %d listing(s) -> HTTP %s: %s", len(itemids), r.status_code, r.text[:200])

    if not args.no_push:
        notify_send(
            "eBay cap reclaim: freed ${:,.0f}".format(freed_now),
            "Ended {} high-value slow-movers, freeing ${:,.0f} of the $484,882 limit "
            "for cheaper/faster items.".format(len(itemids), freed_now),
            priority="default", tags="money_with_wings",
        )


if __name__ == "__main__":
    main()

"""
Zik Market Insights: trending eBay niches -> Amazon searches, plus trending dropshippers.

Zik's dashboard (Market Insights tab) lists about 100 "Trending eBay Niches" (keyword,
30-day eBay revenue) and about 45 "Trending Dropshippers" (stores Zik has verified as
dropshipping, with their 30-day sales). This reads both and

  * adds each niche keyword as an Amazon search in amazon_urls.txt (the normal
    scrape input; same price floor / fast-ship / 4-star filters and pest gate as
    every other term; keywords already there are skipped), and
  * saves everything to data/zik/trending_<date>.json. ai_zik_bulk_scan.py
    --trending N scans the top N of those dropshippers.

Runs in the automation browser (signed in to Zik). Read-only on Zik and eBay.

Usage:
    python ai_zik_trending.py [--min-price 35] [--min-revenue 1000] [--dry-run]
"""

import os
import re
import sys
import json
import argparse
import datetime

import ai_zik_autopilot_scan as az

URL = "https://app.zikanalytics.com/dashboard?tab=market-insights"
OUT_DIR = az.OUT_DIR

SELLERS_JS = """() => [...document.querySelectorAll('table tbody tr')].map(r => {
  const u = ([...r.querySelectorAll('a')].map(a => a.href).find(h => /ebay\\.com\\/usr\\//.test(h)) || '').match(/usr\\/([^/?#]+)/);
  const td = [...r.querySelectorAll('td')].map(t => t.innerText.trim().replace(/\\s+/g, ' '));
  return u ? {seller: decodeURIComponent(u[1]), cells: td} : null;
}).filter(Boolean)"""


def parse_niches(text):
    """[(keyword, revenue)] from the page text between the two section headings."""
    m = re.search(r"Trending eBay Niches(.*?)Trending Dropshippers", text or "", re.S)
    if not m:
        return []
    lines = [l.strip() for l in m.group(1).splitlines() if l.strip()]
    out, seen = [], set()
    for kw, rev in zip(lines, lines[1:]):
        if re.fullmatch(r"\$[\d,]+(\.\d+)?", rev) and not kw.startswith("$"):
            key = kw.lower()
            if key not in seen:
                seen.add(key)
                out.append((kw.strip(" ,"), int(float(rev[1:].replace(",", "")))))
    return out


def search_terms(niches, min_revenue=1000):
    """Keywords usable as an Amazon search: real phrases with real revenue behind them."""
    out = []
    for kw, rev in niches:
        if rev < min_revenue or ">" in kw or len(kw.split()) < 2:
            continue                      # category paths ("Men's Accessories > Wallets"), one-word noise
        out.append(kw)
    return out


def parse_sellers(rows):
    """[{seller, feedback, sales}] best sales first."""
    out = {}
    for r in rows:
        nums = [c for c in r.get("cells") or [] if re.search(r"\d", c)]
        money = next((c for c in nums if c.startswith("$")), "")
        fb = next((c for c in nums if not c.startswith("$")), "")
        out[r["seller"]] = {"seller": r["seller"], "feedback": int(az._num(fb)), "sales": int(az._num(money))}
    return sorted(out.values(), key=lambda s: -s["sales"])


def latest_sellers(limit, out_dir=OUT_DIR):
    import glob
    files = sorted(glob.glob(os.path.join(out_dir, "trending_*.json")))
    if not files:
        return []
    with open(files[-1], encoding="utf-8") as f:
        return [s["seller"] for s in json.load(f).get("dropshippers") or []][:limit]


def main():
    ap = argparse.ArgumentParser(description="Zik trending niches -> Amazon searches")
    ap.add_argument("--min-price", type=float, default=35)
    ap.add_argument("--min-revenue", type=int, default=1000, help="skip niches with less 30-day eBay revenue")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright
    from playwright_browser import launch_ebay_browser
    with sync_playwright() as p:
        ctx = launch_ebay_browser(p, accept_downloads=False)
        page = ctx.new_page()
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(6000)
            if "/login" in page.url:
                if not az.google_sign_in(page):
                    print("ZIK NOT SIGNED IN in the automation browser")
                    return 2
                page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_function("() => /Trending Dropshippers/.test(document.body.innerText)", timeout=60000)
            page.wait_for_timeout(3000)
            text = page.evaluate("() => document.body.innerText")
            rows = page.evaluate(SELLERS_JS)
        finally:
            page.close()

    niches, sellers = parse_niches(text), parse_sellers(rows)
    terms = search_terms(niches, args.min_revenue)
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "trending_%s.json" % datetime.date.today().strftime("%Y%m%d"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"niches": niches, "dropshippers": sellers}, f, indent=1)
    print("Zik trending: %d niches (%d usable as searches), %d dropshippers -> %s" % (
        len(niches), len(terms), len(sellers), path))
    if not niches:
        print("WARNING: no niches read -- the Market Insights page may have changed")
        return 1
    if args.dry_run:
        print("[DRY] would add: " + "; ".join(terms[:15]) + (" ..." if len(terms) > 15 else ""))
        return 0
    from amazon_search_urls import add_search_terms
    added, skipped = add_search_terms(terms, min_price=args.min_price)
    print("added %d Amazon searches, %d already there or rejected" % (len(added), len(skipped)))
    # Terms the pest gate rejected never reach amazon_urls.txt, so listing them here is harmless.
    import priority_terms
    priority_terms.save(terms)
    # Zik's trending dropshippers go on the followed list (ai_zik_follow_scan.py scans them).
    import zik_follow
    state = zik_follow.load()
    # Weight 50: Zik has verified these as dropshippers, so they are scanned before the
    # sellers Product Explorer turns up (a few hits each, many of them brand stores).
    new = zik_follow.add(state, {s["seller"]: 50 for s in sellers}, "trending")
    zik_follow.save(state)
    print("followed sellers: %d new from the trending list, now %s" % (new, zik_follow.summary(state)))
    for t in added[:12]:
        print("   + " + t)
    return 0


if __name__ == "__main__":
    sys.exit(main())

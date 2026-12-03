"""
Zik Product Explorer: what dropshippers are selling right now, and who is selling it.

Product Explorer searches eBay's sold items with "Dropshippers Only" and
"Exclude VeRO/Risky Items" on. Each search returns the 100 best sellers that match.
This runs one store-wide search plus a few eBay categories a day (rotating through
CATEGORIES) and uses the rows two ways:

  * the SELLERS go on the followed-dropshipper list (zik_follow.py), where
    ai_zik_follow_scan.py scans their stores for Amazon-matched items, and
  * the best PRODUCT TITLES Zik found a similar Amazon product for become Amazon
    searches that the scrape runs first (priority_terms.py), after the usual pest /
    radio / brand checks.

Everything read is saved to data/zik/explorer_<date>.json. Read-only: it only
searches. Runs in the automation browser (signed in to Zik).

Usage:
    python ai_zik_explorer.py [--categories 4] [--terms 35] [--min-sales 5] [--dry-run]
"""

import os
import re
import sys
import json
import argparse
import datetime

import zik_follow
import ai_zik_autopilot_scan as az

URL = "https://app.zikanalytics.com/product-explorer"
OUT_DIR = az.OUT_DIR
# eBay categories worth watching for a dropshipper.
#
# SELECT_CATEGORIES are the ones eBay's Store fee schedule calls "select
# categories": on the Premium plan they draw a SEPARATE 50,000/month
# zero-insertion-fee allowance instead of the 10,000 all-categories pool.
# On 2026-12-03 the all-categories pool was running 56% over (503/day against a
# sustainable 323) while the select pool sat at roughly 4% used, so a listing
# placed here is effectively free and one placed elsewhere is heading for a
# $0.10 insertion fee. Select listings also showed a higher sales rate per
# listing in our own data -- directionally, on small numbers.
#
# Verbatim from ebay.com/help/selling/selling-fees/store-fees?id=4809.
SELECT_CATEGORIES = ["Collectibles", "Crafts", "Books & Magazines", "Music", "Movies & TV",
                     "Video Games & Consoles", "Stamps", "Toys & Hobbies"]
# Everything else competes for the 10,000 pool. Kept, but no longer the default.
OTHER_CATEGORIES = ["Home & Garden", "Business & Industrial", "Sporting Goods", "Pet Supplies",
                    "eBay Motors", "Baby", "Musical Instruments & Gear", "Consumer Electronics",
                    "Computers/Tablets & Networking", "Cameras & Photos"]
# Rotation is weighted toward the free allowance: two select slots for every
# other slot, so sourcing drifts into the categories that cost nothing to list.
CATEGORIES = SELECT_CATEGORIES + OTHER_CATEGORIES

MIN_SELLER_ROWS = 2
# Fragrance is the classic counterfeit / brand-complaint category; never search for it.
SKIP_TITLE = re.compile(r"\b(cologne|perfume|parfum|toilette|fragrance)\b", re.I)

ROWS_JS = r"""() => [...document.querySelectorAll('table tbody tr')].map(r => {
  const td = [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\s+/g, ' '));
  const item = ([...r.querySelectorAll('a')].map(a => a.href).find(h => /ebay\.com\/itm/.test(h)) || '').match(/itm\/(\d+)/);
  const sel = [...r.querySelectorAll('a')].map(a => a.getAttribute('href') || '').find(h => h.includes('competitor-research'));
  return {item: item ? item[1] : '', title: td[1], sales_30d: td[5], price: td[6],
          seller: sel ? decodeURIComponent(sel.split('search=')[1] || '').trim() : '',
          amazon: !!r.querySelector("button[data-tooltip-content*='Amazon']")};
}).filter(r => r.item)"""

TICK_JS = "(id) => { const e = document.getElementById(id); if (!e) return false; if (!e.checked) e.click(); return true; }"


def todays_categories(n, day=None, select=None, other=None):
    """n categories for today, weighted 2:1 toward the free-insertion ones.

    Both lists still rotate so nothing is starved, but two of every three slots
    go to a select category. Caught by test.
    """
    day = day or datetime.date.today()
    select = SELECT_CATEGORIES if select is None else select
    other = OTHER_CATEGORIES if other is None else other
    n_other = max(n // 3, 1) if other and n >= 3 else (0 if select else n)
    n_select = max(n - n_other, 0)
    out = []
    # Stride by the slot count, not by n: striding by n left Music and
    # Toys & Hobbies permanently unvisited (gcd(4, 8) == 4, so the walk only
    # ever landed on even offsets). Caught by test.
    if select and n_select:
        s = (day.toordinal() * max(n_select, 1)) % len(select)
        out += [select[(s + i) % len(select)] for i in range(min(n_select, len(select)))]
    if other and n_other:
        s = (day.toordinal() * max(n_other, 1)) % len(other)
        out += [other[(s + i) % len(other)] for i in range(min(n_other, len(other)))]
    return out


def sales_of(row):
    """'348 $13,917' -> 348."""
    m = re.match(r"\s*([\d,]+)", row.get("sales_30d") or "")
    return int(m.group(1).replace(",", "")) if m else 0


def term_for(title, max_words=8):
    """A short Amazon search from an eBay title: drop seller noise, keep the leading words."""
    t = re.sub(r"(?i)\b(new|sealed|free shipping|fast shipping|in stock|us stock|brand new|nib|usa)\b", " ", title or "")
    words = re.sub(r"[^A-Za-z0-9&'./ -]", " ", t).replace(" - ", " ").split()
    return " ".join(words[:max_words]).strip(" -/").lower()


def pick_terms(rows, limit, brand_in=None, restricted=None):
    """Search terms from the best-selling rows that have an Amazon match and a clean title."""
    out, seen = [], set()
    for r in sorted(rows, key=lambda x: -sales_of(x)):
        if not r.get("amazon"):
            continue
        title = r.get("title") or ""
        if SKIP_TITLE.search(title) or (brand_in and brand_in(title)) or (restricted and restricted(title)):
            continue
        term = term_for(title)
        if len(term.split()) < 3 or term in seen:
            continue
        seen.add(term)
        out.append(term)
        if len(out) >= limit:
            break
    return out


def seller_counts(rows):
    """{seller: rows with a sale}, most rows first."""
    c = {}
    for r in rows:
        if r.get("seller") and sales_of(r) > 0:
            c[r["seller"]] = c.get(r["seller"], 0) + 1
    return dict(sorted(c.items(), key=lambda x: -x[1]))


def search(page, category, args):
    page.goto(URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector("#Salesmin", timeout=45000)
    page.wait_for_timeout(2500)
    page.locator("#Salesmin").fill(str(args.min_sales))
    page.locator("#Pricemin").fill(str(args.min_price))
    page.locator("#Pricemax").fill(str(args.max_price))
    for cid in ("dropshippers-only", "excludeVero", "excludeRisky"):
        page.evaluate(TICK_JS, cid)
        page.wait_for_timeout(300)
    if category and not page.evaluate(TICK_JS, category):
        print("   no category checkbox '%s'" % category)
        return []
    page.wait_for_timeout(400)
    page.get_by_text("Search", exact=True).last.click()
    for _ in range(40):
        page.wait_for_timeout(2500)
        if page.locator("table tbody tr a[href*='ebay.com/itm']").count() or "No Data" in page.locator("body").inner_text():
            break
    page.wait_for_timeout(1500)
    rows = page.evaluate(ROWS_JS)
    for r in rows:
        r["category"] = category or "all"
    return rows


def main():
    ap = argparse.ArgumentParser(description="Zik Product Explorer: hot dropshipped products and their sellers")
    ap.add_argument("--categories", type=int, default=4, help="eBay categories to search today, besides the store-wide search")
    ap.add_argument("--terms", type=int, default=35, help="most product titles to turn into Amazon searches")
    ap.add_argument("--min-sales", type=int, default=5)
    ap.add_argument("--min-price", type=float, default=35)
    ap.add_argument("--max-price", type=float, default=225)
    ap.add_argument("--dry-run", action="store_true", help="search and save, but add no terms or sellers")
    args = ap.parse_args()
    args.min_price, args.max_price = int(args.min_price), int(args.max_price)

    from playwright.sync_api import sync_playwright
    from playwright_browser import launch_ebay_browser
    rows = {}
    with sync_playwright() as p:
        ctx = launch_ebay_browser(p, accept_downloads=False)
        page = ctx.new_page()
        page.set_viewport_size({"width": 1500, "height": 1000})
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            if "/login" in page.url and not az.google_sign_in(page):
                print("ZIK NOT SIGNED IN in the automation browser")
                return 2
            for cat in [None] + todays_categories(args.categories):
                try:
                    found = search(page, cat, args)
                except Exception as e:
                    print("  %-32s search failed: %s" % (cat or "all categories", str(e).splitlines()[0][:80]))
                    continue
                for r in found:
                    rows.setdefault(r["item"], r)
                print("  %-32s %3d rows" % (cat or "all categories", len(found)))
        finally:
            page.close()

    rows = list(rows.values())
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "explorer_%s.json" % datetime.date.today().strftime("%Y%m%d"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    sellers = seller_counts(rows)
    try:
        import brand_flags
        brand_in = brand_flags.brand_in
    except Exception:
        brand_in = None
    terms = pick_terms(rows, args.terms, brand_in, az._restricted)
    print("Product Explorer: %d products from %d sellers -> %s" % (len(rows), len(sellers), path))
    if not rows:
        print("WARNING: no rows read -- the Product Explorer page may have changed")
        return 1
    if args.dry_run:
        print("[DRY] sellers: " + ", ".join(list(sellers)[:12]))
        print("[DRY] terms: " + "; ".join(terms[:10]))
        return 0

    # Only sellers with several hot products: one-off rows are mostly brand stores and
    # liquidators that Zik's "dropshipper" label lets through.
    state = zik_follow.load()
    new = zik_follow.add(state, {s: n for s, n in sellers.items() if n >= MIN_SELLER_ROWS}, "explorer")
    zik_follow.save(state)
    print("followed sellers: %d new, now %s" % (new, zik_follow.summary(state)))

    from amazon_search_urls import add_search_terms
    import priority_terms
    added, skipped = add_search_terms(terms, min_price=args.min_price)
    priority_terms.add(terms)
    print("product searches: %d added, %d already there or rejected; %d on today's priority list" % (
        len(added), len(skipped), len(terms)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

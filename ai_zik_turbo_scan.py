"""
Zik Turbo Scanner: one Amazon category a day, products that are selling on eBay.

Autopilot gives whatever Zik picks; the Turbo Scanner takes an Amazon category and
returns its products ranked by eBay sales in the last 30 days (Amazon price,
rating, best-seller rank, review count). This runs one category per day from
CATEGORIES (rotating), reads the results and writes

    data/zik/turbo_<scan id>_<date>.json   every row
    data/zik/turbo_<scan id>_<date>.txt    kept ASIN:ebay_sales_30d tokens

for zik_import.py --turbo (the "turbo" slice of the Zik group). The results have no
eBay price and no VeRO flag, so kept = a real ASIN, Amazon price >= $20, rating
>= 4, and a title free of our blacklisted brands and restricted product types.
PriceYak's own VeRO filter still applies when the product is listed.

Usage:
    python ai_zik_turbo_scan.py                       # today's category
    python ai_zik_turbo_scan.py --category "Pet Supplies"
"""

import os
import re
import sys
import json
import time
import argparse
import datetime

import ai_zik_autopilot_scan as az

URL = "https://app.zikanalytics.com/zik-pro?tab=turbo-scanner"
OUT_DIR = az.OUT_DIR
SCAN_TIMEOUT_S = 600
MIN_RATING = 4.0
# Amazon categories worth sourcing from. Electronics, phones, health and beauty are
# left out: they are where most of our eBay policy flags and brand complaints came from.
CATEGORIES = ["Home & Kitchen", "Tools & Home Improvement", "Sports & Outdoors", "Automotive",
              "Office Products", "Pet Supplies", "Toys & Games", "Arts, Crafts & Sewing",
              "Industrial & Scientific", "Baby", "Appliances", "Musical Instruments"]

OPEN_CATEGORIES_JS = r"""() => { const lab = [...document.querySelectorAll('p')].find(e => e.innerText.trim() === 'Categories');
  lab.parentElement.parentElement.querySelector('button').click(); }"""

SET_CATEGORY_JS = r"""(want) => { let found = false;
  for (const e of document.querySelectorAll('input[type=checkbox]')) {
    if (!/^\d+$/.test(e.id)) continue;
    const name = ((e.closest('label') || e.parentElement).innerText || '').trim();
    if (name === want) found = true;
    if (e.checked !== (name === want)) e.click();
  }
  return found; }"""

SCANS_JS = r"""() => [...document.querySelectorAll('table tbody tr')].map(r => ({
  href: (r.querySelector('a[href*="turbo-scanner/"]') || {}).href || '',
  text: r.innerText.trim().replace(/\s+/g, ' ')})).filter(s => s.href)"""

ROWS_JS = r"""async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const all = {};
  const grab = () => {
    for (const r of document.querySelectorAll('tbody tr')) {
      const td = [...r.querySelectorAll('td')].map(t => t.innerText.trim().replace(/\s+/g, ' '));
      const a = ([...r.querySelectorAll('a')].map(x => x.href).find(h => /amazon\.com/.test(h)) || '').match(/dp\/([A-Z0-9]{10})/);
      const asin = a ? a[1] : td[3];
      if (!asin) continue;
      all[asin] = {asin: asin, amazon_title: td[2], cost: td[4], sales: td[5], rating: td[6], bsr: td[7],
                   reviews: td[8], category: td[9]};
    }
  };
  for (let i = 0; i < 30; i++) {
    grab();
    const nx = document.querySelector('ul[aria-label=Pagination] li.next');
    if (!nx || nx.classList.contains('disabled')) break;
    const first = document.querySelector('tbody tr')?.innerText;
    nx.querySelector('a').click();
    for (let k = 0; k < 50; k++) { await sleep(300); if (document.querySelector('tbody tr')?.innerText !== first) break; }
    await sleep(400);
  }
  return Object.values(all);
}"""


def todays_category(day=None, categories=CATEGORIES):
    day = day or datetime.date.today()
    return categories[day.toordinal() % len(categories)]


def keep(row):
    """None if the row is worth listing, else the reason it is dropped."""
    if not re.match(r"^B0[A-Z0-9]{8}$", row.get("asin") or ""):
        return "not an ASIN"
    if az._num(row.get("cost")) < az.MIN_COST:
        return "cost under $%d" % az.MIN_COST
    if az._num(row.get("sales")) < 1:
        return "no eBay sales"
    if 0 < az._num(row.get("rating")) < MIN_RATING:
        return "rating under %g" % MIN_RATING
    if row.get("brand_flag"):
        return "blacklisted brand"
    if az._restricted(row.get("amazon_title")):
        return "restricted product"
    return None


def select(rows):
    kept, why = {}, {}
    try:
        import brand_flags
        brand_flags.flag_rows(rows)
    except Exception as e:
        print("brand flags skipped (%s)" % str(e).splitlines()[0][:80])
    for r in rows:
        reason = keep(r)
        if reason:
            why[reason] = why.get(reason, 0) + 1
        else:
            kept[r["asin"]] = int(az._num(r.get("sales")))
    return dict(sorted(kept.items(), key=lambda x: -x[1])), why


def save(scan_id, category, rows, kept, why, out_dir=OUT_DIR, day=None):
    day = day or datetime.date.today().strftime("%Y%m%d")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, "turbo_%s_%s" % (scan_id, day))
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    with open(base + ".txt", "w", encoding="utf-8") as f:
        f.write("# Zik Turbo scan %s, category \"%s\", %s. %d found, %d kept. Dropped: %s\n" % (
            scan_id, category, day, len(rows), len(kept),
            ", ".join("%d %s" % (n, k) for k, n in sorted(why.items())) or "none"))
        f.write("# Format: ASIN:ebay_sales_30d\n")
        items = ["%s:%d" % kv for kv in kept.items()]
        for i in range(0, len(items), 60):
            f.write(" ".join(items[i:i + 60]) + "\n")
    return base + ".txt"


def start_scan(page, category, args):
    # The form remembers the last category, so the button's text varies: open the list
    # from its "Categories" label, then make the ticked boxes match exactly this one.
    page.evaluate(OPEN_CATEGORIES_JS)
    page.wait_for_timeout(1500)
    if not page.evaluate(SET_CATEGORY_JS, category):
        raise RuntimeError("Turbo Scanner has no category '%s'" % category)
    page.wait_for_timeout(500)
    page.get_by_text("Save", exact=True).first.click()
    page.wait_for_timeout(1000)
    for fid, v in (("recentSalemin", args.min_sales), ("pricemin", args.min_cost), ("pricemax", args.max_cost),
                   ("numberOfProductsmax", args.products)):
        az._fill(page, fid, v)
    prime = page.locator("#onlyPrime")
    if not prime.is_checked():
        prime.click(force=True)
    page.get_by_text("Start New Scan", exact=True).last.click()


def wait_new_scan(page, before, timeout_s=SCAN_TIMEOUT_S):
    """The results link of the scan that was not in the list before, once it is Completed."""
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        page.wait_for_timeout(8000)
        for s in page.evaluate(SCANS_JS):
            if s["href"] not in before and "Completed" in s["text"]:
                return s["href"]
        if time.time() - t0 > 120:
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
    raise TimeoutError("Zik Turbo scan did not complete in %d s" % timeout_s)


def main():
    ap = argparse.ArgumentParser(description="Run a Zik Turbo Scanner category scan")
    ap.add_argument("--category", help="Amazon category (default: today's from the rotation)")
    ap.add_argument("--min-sales", type=int, default=2, help="eBay sales in 30 days")
    ap.add_argument("--min-cost", type=int, default=20, help="Amazon price floor")
    ap.add_argument("--max-cost", type=int, default=130, help="Amazon price ceiling")
    ap.add_argument("--products", type=int, default=200)
    args = ap.parse_args()
    category = args.category or todays_category()

    from playwright.sync_api import sync_playwright
    from playwright_browser import launch_ebay_browser
    with sync_playwright() as p:
        ctx = launch_ebay_browser(p, accept_downloads=False)
        page = ctx.new_page()
        page.set_viewport_size({"width": 1400, "height": 900})
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(6000)
            if "/login" in page.url:
                if not az.google_sign_in(page):
                    print("ZIK NOT SIGNED IN in the automation browser")
                    return 2
                page.goto(URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(6000)
            before = {s["href"] for s in page.evaluate(SCANS_JS)}
            start_scan(page, category, args)
            href = wait_new_scan(page, before)
            scan_id = re.search(r"turbo-scanner/(\d+)", href).group(1)
            page.goto(href, wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector("tbody tr a[href*='amazon.com']", timeout=45000)
                page.wait_for_timeout(1500)
                rows = page.evaluate(ROWS_JS)
            except Exception:
                rows = []
        finally:
            page.close()

    kept, why = select(rows)
    path = save(scan_id, category, rows, kept, why)
    print("turbo scan %s '%s': read %d, kept %d -> %s" % (scan_id, category, len(rows), len(kept), path))
    for k, n in sorted(why.items(), key=lambda x: -x[1]):
        print("   dropped %4d  %s" % (n, k))
    return 0


if __name__ == "__main__":
    sys.exit(main())

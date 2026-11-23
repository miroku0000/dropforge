"""
Zik Bulk Scanner: pull competitors' selling items, matched to Amazon, into a file.

Takes eBay sellers (by default the best leads from ai_zik_competitors.py -- sellers
who made sales on products we have also sold), queues each in Zik's Bulk Scanner,
scans up to 5 at a time against Amazon.com (items with a sale in the last 30 days,
eBay price >= --min-price), then reads the Zik product folder the matches land in
and writes

    data/zik/bulk_<date>.json   every row in the folder
    data/zik/bulk_<date>.txt    kept ASIN:competitor_sales tokens for zik_import.py

Kept = same tests as the Autopilot results (titles really match, Amazon cost >=
$20, eBay price 1.5x-4x the cost). The folder has no VeRO flag column, so brand
safety rests on our own blacklist / pre-filter at import.

Runs in the automation browser (signed in to Zik by hand). Read-only on eBay.

Usage:
    python ai_zik_bulk_scan.py                       # top 15 leads from the latest competitors file
    python ai_zik_bulk_scan.py --sellers a,b,c
    python ai_zik_bulk_scan.py --read-only           # just re-read the folder
"""

import os
import re
import sys
import glob
import json
import time
import argparse
import datetime

import ai_zik_autopilot_scan as az

OUT_DIR = az.OUT_DIR
BULK_URL = "https://app.zikanalytics.com/zik-pro?tab=bulk-scanner"
COMPETITOR_URL = "https://app.zikanalytics.com/competitor-research/ebay?search="
FOLDERS_URL = "https://app.zikanalytics.com/my-products"
FOLDER = "thingstolist"
BATCH = 5                      # Zik: "Select up to maximum of 5 sellers per scan"

FOLDER_ROWS_JS = """async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const all = {};
  const grab = () => {
    for (const r of document.querySelectorAll('tbody tr')) {
      const td = [...r.querySelectorAll('td')].map(t => t.innerText.trim().replace(/\\s+/g, ' '));
      const item = ([...r.querySelectorAll('a')].map(a => a.href).find(h => /ebay\\.com\\/itm/.test(h)) || '').match(/itm\\/(\\d+)/);
      if (!td[3]) continue;
      all[td[3] + '|' + (item ? item[1] : '')] = {asin: td[3], ebay: item ? item[1] : '', ebay_title: td[4],
        amazon_title: td[5], cost: td[6], ebay_price: td[7], profit: td[8], sales: td[9], flags: 0};
    }
  };
  for (let i = 0; i < 200; i++) {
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


def default_sellers(limit=15, min_sales=2):
    """Sellers with real sales on products we have also sold, best first."""
    files = sorted(glob.glob(os.path.join(OUT_DIR, "competitors_*.json")))
    if not files:
        return []
    with open(files[-1], encoding="utf-8") as f:
        ranked = json.load(f).get("ranked") or []
    good = [s for s in ranked if s.get("sales_on_ours", 0) >= min_sales]
    good.sort(key=lambda s: -s["sales_on_ours"])
    return [s["seller"] for s in good if "..." not in s["seller"]][:limit]


def batches(sellers, size=BATCH):
    return [sellers[i:i + size] for i in range(0, len(sellers), size)]


def _tables(page):
    return [[" ".join(x.split()) for x in t.locator("tbody tr").all_inner_texts()]
            for t in page.locator("table").all()]


def queue_seller(page, seller):
    page.goto(COMPETITOR_URL + seller, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_function("() => /Scan all Items|View Scanned Items/.test(document.body.innerText)", timeout=45000)
    except Exception:
        return False
    page.wait_for_timeout(1500)
    btn = page.get_by_text("Scan all Items")
    if btn.count():
        btn.first.click()
        page.wait_for_timeout(2500)
    return True


def scan_batch(page, sellers, min_price, min_sales, timeout_s=900):
    page.goto(BULK_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(8000)
    picked = []
    for s in sellers:
        row = page.locator("table").first.locator("tbody tr", has_text=s)
        if row.count():
            row.first.locator("input[type=checkbox], label, td").first.click()
            page.wait_for_timeout(400)
            picked.append(s)
    if not picked:
        return []
    page.get_by_text("Add to Multi Scanner", exact=True).first.click()
    page.wait_for_timeout(2500)
    for fid, v in (("minPricemin", min_price), ("minSalesmin", min_sales)):
        box = page.locator("#" + fid)
        box.click(click_count=3)
        box.fill(str(v))
    # Date Range is a custom dropdown with no id: open it by its label's card.
    page.get_by_text("Date Range", exact=True).locator("xpath=../..").click(position={"x": 135, "y": 80})
    page.wait_for_timeout(1000)
    page.get_by_text("30 Days", exact=True).last.click()
    page.wait_for_timeout(600)
    page.get_by_text("Create Scan", exact=True).click()
    page.wait_for_timeout(6000)
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        page.goto(BULK_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(7000)
        t = _tables(page)
        status = t[-1] if t else []
        if status and not any("Pending" in r or "Progress" in r or "Scanning" in r for r in status):
            for r in status:
                print("   " + r[:110])
            break
        time.sleep(20)
    return picked


def read_folder(page, folder=FOLDER):
    page.goto(FOLDERS_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(7000)
    page.get_by_text(folder, exact=True).first.click()
    page.wait_for_url(re.compile(r"my-products/\d+"), timeout=60000)
    page.wait_for_selector("tbody tr", timeout=60000)
    page.wait_for_timeout(2500)
    return page.evaluate(FOLDER_ROWS_JS)


def main():
    ap = argparse.ArgumentParser(description="Bulk-scan competitor stores in Zik")
    ap.add_argument("--sellers", help="comma-separated eBay seller names")
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--min-price", type=int, default=35)
    ap.add_argument("--min-sales", type=int, default=1)
    ap.add_argument("--read-only", action="store_true", help="skip scanning; just read the folder")
    ap.add_argument("--trending", type=int, default=0, metavar="N",
                    help="also scan Zik's top N trending dropshippers (ai_zik_trending.py)")
    args = ap.parse_args()
    sellers = [s.strip() for s in args.sellers.split(",")] if args.sellers else default_sellers(args.limit)
    if args.trending:
        import ai_zik_trending
        sellers = list(dict.fromkeys(ai_zik_trending.latest_sellers(args.trending) + sellers))
    if not sellers and not args.read_only:
        print("no sellers: run ai_zik_competitors.py first or pass --sellers")
        return 1

    from playwright.sync_api import sync_playwright
    from playwright_browser import launch_ebay_browser
    with sync_playwright() as p:
        ctx = launch_ebay_browser(p, accept_downloads=False)
        page = ctx.new_page()
        page.set_viewport_size({"width": 1400, "height": 800})
        try:
            page.goto(BULK_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            if "/login" in page.url and not az.google_sign_in(page):
                print("ZIK NOT SIGNED IN in the automation browser")
                return 2
            if not args.read_only:
                for group in batches(sellers):
                    queued = [s for s in group if queue_seller(page, s)]
                    print("scanning: %s" % ", ".join(queued))
                    done = scan_batch(page, queued, args.min_price, args.min_sales)
                    missing = set(queued) - set(done)
                    if missing:
                        print("   not in the seller list: %s" % ", ".join(sorted(missing)))
            rows = read_folder(page)
        finally:
            page.close()

    kept, why = az.select(rows)
    day = datetime.date.today().strftime("%Y%m%d")
    os.makedirs(OUT_DIR, exist_ok=True)
    base = os.path.join(OUT_DIR, "bulk_%s" % day)
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    with open(base + ".txt", "w", encoding="utf-8") as f:
        f.write("# Zik Bulk Scanner folder '%s', %s. %d rows, %d kept. Dropped: %s\n" % (
            FOLDER, day, len(rows), len(kept),
            ", ".join("%d %s" % (n, k) for k, n in sorted(why.items())) or "none"))
        f.write("# Format: ASIN:competitor_sales_30d\n")
        items = ["%s:%d" % kv for kv in kept.items()]
        for i in range(0, len(items), 60):
            f.write(" ".join(items[i:i + 60]) + "\n")
    print("folder rows %d, kept %d -> %s.txt" % (len(rows), len(kept), base))
    for k, n in sorted(why.items(), key=lambda x: -x[1]):
        print("   dropped %4d  %s" % (n, k))
    return 0


if __name__ == "__main__":
    sys.exit(main())

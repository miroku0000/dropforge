"""
Scan the dropshippers we follow (zik_follow.py) and save their Amazon-matched items.

Each run, in the automation browser (signed in to Zik):

  1. queues up to --queue new sellers in Zik's Bulk Scanner (their Competitor
     Research page -> "Scan all Items"), and
  2. reads up to --read sellers queued on an earlier day: the seller's "matched"
     page lists the items Zik paired with an Amazon product (ASIN, both titles,
     Amazon price, eBay price, sales).

Every seller read is scored (rows matched / rows that pass our filters) so stores
that are not really Amazon dropshippers get dropped. Kept rows from today's reads
go to

    data/zik/bulk_<date>.json   every row read today, with its seller
    data/zik/bulk_<date>.txt    kept ASIN:sales tokens (zik_import.py --bulk)

Kept = the Autopilot tests (titles match, Amazon cost >= $20, eBay price 1.5x-4x
cost, not a blacklisted brand or restricted product type). Rows where Zik has no
Amazon price are dropped, since the price test cannot run. Read-only on eBay.

Usage:
    python ai_zik_follow_scan.py [--queue 6] [--read 8]
    python ai_zik_follow_scan.py --sellers a,b      # read these now
    python ai_zik_follow_scan.py --status
"""

import os
import sys
import json
import argparse
import datetime

import zik_follow
import ai_zik_autopilot_scan as az

OUT_DIR = az.OUT_DIR
BULK_URL = "https://app.zikanalytics.com/zik-pro?tab=bulk-scanner"
COMPETITOR_URL = "https://app.zikanalytics.com/competitor-research/ebay?search="
MAX_PAGES = 12            # 100 rows a page

MATCHED_JS = r"""async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const all = {};
  const grab = () => {
    for (const r of document.querySelectorAll('tbody tr')) {
      const td = [...r.querySelectorAll('td')].map(t => t.innerText.trim().replace(/\s+/g, ' '));
      const links = [...r.querySelectorAll('a')].map(a => a.href);
      const item = (links.find(h => /ebay\.com\/itm/.test(h)) || '').match(/itm\/(\d+)/);
      const a = (links.find(h => /amazon\.com/.test(h)) || '').match(/dp\/([A-Z0-9]{10})/);
      const asin = a ? a[1] : td[3];
      if (!asin) continue;
      all[asin + '|' + (item ? item[1] : '')] = {asin: asin, ebay: item ? item[1] : '', ebay_title: td[4],
        amazon_title: td[5], cost: td[6], ebay_price: td[7], profit: td[8], sales: td[9], flags: 0};
    }
  };
  for (let i = 0; i < MAX_PAGES; i++) {
    grab();
    const nx = document.querySelector('ul[aria-label=Pagination] li.next');
    if (!nx || nx.classList.contains('disabled')) break;
    const first = document.querySelector('tbody tr')?.innerText;
    nx.querySelector('a').click();
    for (let k = 0; k < 50; k++) { await sleep(300); if (document.querySelector('tbody tr')?.innerText !== first) break; }
    await sleep(400);
  }
  return Object.values(all);
}""".replace("MAX_PAGES", str(MAX_PAGES))

LINKS_JS = r"""(seller) => [...document.querySelectorAll('table tbody tr')]
  .filter(r => [...r.querySelectorAll('td')].some(t => t.innerText.trim() === seller))
  .map(r => (r.querySelector('a[href*="bulk-scanner/"]') || {}).href || '').filter(Boolean)"""


def queue_seller(page, seller):
    """Open the seller's Competitor Research page and press "Scan all Items". True if queued."""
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


def matched_url(page, seller):
    """The seller's matched-items page, found through the Bulk Scanner seller list."""
    page.goto(BULK_URL, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector("#tableSearch", timeout=45000)
    except Exception:
        return None
    page.wait_for_timeout(2500)
    box = page.locator("#tableSearch").first
    box.click(click_count=3)
    box.fill(seller)
    page.wait_for_timeout(3500)
    links = page.evaluate(LINKS_JS, seller)
    return links[0] if links else None


def read_seller(page, seller):
    """Rows Zik matched to Amazon for this seller, or None if the seller is not in the list."""
    url = matched_url(page, seller)
    if not url:
        return None
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector("tbody tr a[href*='amazon.com']", timeout=40000)
    except Exception:
        return []
    page.wait_for_timeout(1500)
    rows = page.evaluate(MATCHED_JS)
    for r in rows:
        r["seller"] = seller
    return rows


def write_files(rows, kept, why, out_dir=OUT_DIR, day=None):
    day = day or datetime.date.today().strftime("%Y%m%d")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, "bulk_%s" % day)
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    with open(base + ".txt", "w", encoding="utf-8") as f:
        f.write("# Zik followed sellers, %s. %d rows, %d kept. Dropped: %s\n" % (
            day, len(rows), len(kept), ", ".join("%d %s" % (n, k) for k, n in sorted(why.items())) or "none"))
        f.write("# Format: ASIN:competitor_sales_30d\n")
        items = ["%s:%d" % kv for kv in kept.items()]
        for i in range(0, len(items), 60):
            f.write(" ".join(items[i:i + 60]) + "\n")
    return base + ".txt"


def main():
    ap = argparse.ArgumentParser(description="Scan followed dropshippers in Zik")
    ap.add_argument("--queue", type=int, default=6, help="new sellers to queue this run")
    ap.add_argument("--read", type=int, default=8, help="queued sellers to read this run")
    ap.add_argument("--sellers", help="comma-separated sellers to read now (added to the list if new)")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    state = zik_follow.load()
    if args.status:
        print("followed sellers:", zik_follow.summary(state))
        for s, d in sorted(state.items(), key=lambda x: -(x[1].get("kept") or 0)):
            if d.get("read_on"):
                print("  %-26s %-8s matched %4d  kept %3d  (%s, read %s)" % (
                    s[:26], d.get("status"), d.get("matched") or 0, d.get("kept") or 0, d.get("source"), d.get("read_on")))
        return 0

    if args.sellers:
        names = [s.strip() for s in args.sellers.split(",") if s.strip()]
        zik_follow.add(state, [s for s in names if s not in state], "manual")
        to_read, to_queue = [s for s in names if s in state], []
    else:
        to_read = zik_follow.next_to_read(state, args.read)
        to_queue = zik_follow.next_to_queue(state, args.queue)
    if not to_read and not to_queue:
        print("nothing to queue or read; followed sellers:", zik_follow.summary(state))
        return 0

    from playwright.sync_api import sync_playwright
    from playwright_browser import launch_ebay_browser
    all_rows = []
    with sync_playwright() as p:
        ctx = launch_ebay_browser(p, accept_downloads=False)
        page = ctx.new_page()
        page.set_viewport_size({"width": 1400, "height": 900})
        try:
            page.goto(BULK_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            if "/login" in page.url and not az.google_sign_in(page):
                print("ZIK NOT SIGNED IN in the automation browser")
                return 2
            for s in to_read:
                try:
                    rows = read_seller(page, s)
                except Exception as e:
                    print("  %-26s read failed: %s" % (s[:26], str(e).splitlines()[0][:90]))
                    continue
                if rows is None:                 # not in Zik's seller list: queue it (again)
                    ok = queue_seller(page, s)
                    if ok:
                        zik_follow.mark_queued(state, s)
                    print("  %-26s not in the scanner list -> %s" % (s[:26], "queued" if ok else "could not queue"))
                    continue
                kept, _ = az.select(rows)
                status = zik_follow.record_read(state, s, len(rows), len(kept))
                all_rows += rows
                print("  %-26s matched %4d  kept %3d  -> %s" % (s[:26], len(rows), len(kept), status))
                zik_follow.save(state)
            for s in to_queue:
                try:
                    ok = queue_seller(page, s)
                except Exception:
                    ok = False
                if ok:
                    zik_follow.mark_queued(state, s)
                print("  %-26s %s" % (s[:26], "queued" if ok else "could not queue"))
            zik_follow.save(state)
        finally:
            page.close()

    if not all_rows:
        print("no rows read today; followed sellers:", zik_follow.summary(state))
        return 0
    kept, why = az.select(all_rows)
    path = write_files(all_rows, kept, why)
    print("read %d rows from %d sellers, kept %d -> %s" % (len(all_rows), len(to_read), len(kept), path))
    for k, n in sorted(why.items(), key=lambda x: -x[1]):
        print("   dropped %4d  %s" % (n, k))
    print("followed sellers:", zik_follow.summary(state))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""
Run a Zik Analytics Autopilot scan in the automation browser and save the products.

Zik has no API and Randy signs in with Google, so this drives the same Chrome profile
the eBay scripts use (.playwright_profile), where he signed in to Zik once by hand.
It starts a scan (Amazon US products that sold on eBay), waits for it, reads every
result row off the page, keeps the ones worth listing, and writes

    data/zik/autopilot_<scan id>_<date>.json   every row Zik returned
    data/zik/autopilot_<scan id>_<date>.txt    kept ASIN:competitor_sales tokens

The .txt is what zik_import.py submits to PriceYak (--import N does that here).

Kept = no Zik VERO / risky-word flag, eBay and Amazon titles really match (Zik's
"exact match" is loose -- it paired a LEGO set with an LED kit for it), Amazon cost
>= MIN_COST, and the competitor's eBay price between MIN_RATIO and MAX_RATIO times
the cost (our own prices land near 1.75x cost; far below that we cannot compete,
far above it the match is usually wrong).

Usage:
    python ai_zik_autopilot_scan.py                      # new scan, save results
    python ai_zik_autopilot_scan.py --import 100         # ...and submit the best 100
    python ai_zik_autopilot_scan.py --reuse NAME         # re-read a finished scan (no quota)
"""

import os
import re
import sys
import json
import time
import argparse
import datetime
import subprocess

AUTOPILOT_URL = "https://app.zikanalytics.com/zik-pro?tab=autopilot"
OUT_DIR = os.path.join("d:\\", "zikprocessor", "data", "zik")
MIN_COST = 20.0
MIN_RATIO, MAX_RATIO = 1.5, 4.0
MIN_TITLE_OVERLAP = 60
SCAN_TIMEOUT_S = 900

# Runs in the page: walk every results page and return one object per row.
ROWS_JS = """async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const all = {};
  const grab = () => {
    for (const r of document.querySelectorAll('tbody tr')) {
      const links = [...r.querySelectorAll('a')].map(a => a.href);
      const e = (links.find(h => /ebay\\.com\\/itm/.test(h)) || '').match(/itm\\/(\\d+)/);
      const a = (links.find(h => /amazon\\.com/.test(h)) || '').match(/dp\\/([A-Z0-9]{10})/);
      const cells = [...r.querySelectorAll('td')];
      const td = cells.map(t => t.innerText.trim().replace(/\\s+/g, ' '));
      if (!a) continue;
      all[(e ? e[1] : '') + '|' + a[1]] = {
        ebay: e ? e[1] : '', asin: a[1], ebay_title: td[3], amazon_title: td[4],
        ebay_price: td[5], cost: td[6], sell_through: td[7], success: td[8], sales: td[9],
        competition: td[10], profit: td[11], profit_pct: td[12],
        flags: cells.slice(3, 5).reduce((n, t) => n + t.querySelectorAll('svg').length, 0)};
    }
  };
  for (let i = 0; i < 60; i++) {
    grab();
    const nx = document.querySelector('ul[aria-label=Pagination] li.next');
    if (!nx || nx.classList.contains('disabled')) break;
    const first = document.querySelector('tbody tr a[href*="ebay.com/itm"]')?.href;
    nx.querySelector('a').click();
    for (let k = 0; k < 50; k++) {
      await sleep(300);
      if (document.querySelector('tbody tr a[href*="ebay.com/itm"]')?.href !== first) break;
    }
    await sleep(400);
  }
  return Object.values(all);
}"""


def _num(s):
    try:
        return float(re.sub(r"[^0-9.]", "", str(s or "")) or 0)
    except ValueError:
        return 0.0


def _tokens(s):
    return {w for w in re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split() if len(w) > 2}


def title_overlap(a, b):
    """Share (0-100) of the shorter title's words found in the other."""
    A, B = _tokens(a), _tokens(b)
    if not A or not B:
        return 0
    return round(100.0 * len(A & B) / min(len(A), len(B)))


def _restricted(title):
    """Anything the pre-submit title gate refuses (title_gate.py): pesticides in the
    widest reading, radios, RF devices, banned product types."""
    try:
        import title_gate
    except Exception:
        return False
    return bool(title) and title_gate.blocked(title)


def keep(row):
    """None if the row is worth listing, else the reason it is dropped."""
    cost, price = _num(row.get("cost")), _num(row.get("ebay_price"))
    if not re.match(r"^B0[A-Z0-9]{8}$", row.get("asin") or ""):
        return "not an ASIN"
    if row.get("flags"):
        return "zik flag"
    if row.get("brand_flag"):
        return "blacklisted brand"
    if _restricted(row.get("amazon_title")) or _restricted(row.get("ebay_title")):
        return "restricted product"
    if title_overlap(row.get("ebay_title"), row.get("amazon_title")) < MIN_TITLE_OVERLAP:
        return "title mismatch"
    if cost < MIN_COST:
        return "cost under $%d" % MIN_COST
    if not (MIN_RATIO <= price / cost <= MAX_RATIO):
        return "price ratio"
    return None


def select(rows):
    """({asin: sales} best first, {reason: count})."""
    kept, why = {}, {}
    try:
        import brand_flags
        brand_flags.flag_rows(rows)          # our own brand blacklist, on top of Zik's flags
    except Exception as e:
        print("brand flags skipped (%s)" % str(e).splitlines()[0][:80])
    for r in rows:
        reason = keep(r)
        if reason:
            why[reason] = why.get(reason, 0) + 1
        else:
            kept[r["asin"]] = max(kept.get(r["asin"], 0), int(_num(r.get("sales"))))
    return dict(sorted(kept.items(), key=lambda x: -x[1])), why


def save(scan_id, name, rows, kept, why, out_dir=OUT_DIR, day=None, tag=""):
    day = day or datetime.date.today().strftime("%Y%m%d")
    os.makedirs(out_dir, exist_ok=True)
    tag = re.sub(r"[^a-z0-9]", "", (tag or "").lower())
    # The tag names the scan's slice ("hot" = 10+ sales); zik_import.py reports by it.
    base = os.path.join(out_dir, "autopilot_%s_%s%s" % (scan_id, day, "_" + tag if tag else ""))
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    with open(base + ".txt", "w", encoding="utf-8") as f:
        f.write("# Zik Autopilot scan %s \"%s\", %s. %d found, %d kept. Dropped: %s\n" % (
            scan_id, name, day, len(rows), len(kept),
            ", ".join("%d %s" % (n, k) for k, n in sorted(why.items())) or "none"))
        f.write("# Format: ASIN:competitor_sales_30d\n")
        items = ["%s:%d" % kv for kv in kept.items()]
        for i in range(0, len(items), 60):
            f.write(" ".join(items[i:i + 60]) + "\n")
    return base + ".txt"


def _fill(page, field_id, value):
    box = page.locator("#" + field_id)
    box.click(click_count=3)
    box.fill(str(value))


def start_scan(page, name, args):
    page.get_by_text("Start New Scan", exact=True).first.click()
    page.wait_for_timeout(1500)
    page.get_by_placeholder("Enter scan name").fill(name)
    _fill(page, "salesmin", args.min_sales)
    _fill(page, "pricemin", args.min_price)
    _fill(page, "pricemax", args.max_price)
    _fill(page, "numberOfProductsmax", args.products)
    # Profit % max must be sent as a real number. Left as the form remembers it (0), or
    # after the form's reset button (blank), the scan completes with 0 products -- five
    # empty scans on 2026-11-22 before this was found.
    _fill(page, "profitmax", 1000)
    prime = page.locator("#onlyPrime")
    if prime.is_checked() != (not args.any_shipping):
        prime.click(force=True)
    page.get_by_text("Create Scan", exact=True).click()
    page.wait_for_timeout(4000)


def wait_done(page, name, timeout_s=SCAN_TIMEOUT_S):
    """Reload the scan list until the named scan shows Completed. Returns products found."""
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        page.goto(AUTOPILOT_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(6000)
        for text in page.locator("tbody tr").all_inner_texts():
            text = " ".join(text.split())
            if text.startswith(name + " ") and "Completed" in text:
                m = re.search(r"\bUS (\d[\d,]*)", text)
                return int(m.group(1).replace(",", "")) if m else 0
        time.sleep(15)
    raise TimeoutError("Zik scan '%s' did not complete in %d s" % (name, timeout_s))


def read_scan(page, name):
    page.get_by_text(name, exact=True).first.click()
    page.wait_for_url(re.compile(r"autopilotscan/\d+"), timeout=60000)
    scan_id = re.search(r"autopilotscan/(\d+)", page.url).group(1)
    try:
        page.wait_for_selector("tbody tr a[href*='amazon.com']", timeout=45000)
    except Exception:
        return scan_id, []                      # "No Data Available"
    page.wait_for_timeout(1500)
    return scan_id, page.evaluate(ROWS_JS)


def google_sign_in(page, timeout_s=40):
    """Zik's session expires overnight, but the profile stays signed in to Google.

    On Zik's login page, click "Sign in with Google" and pick the account Google
    already has (no password is typed -- if Google wants one, this gives up and the
    caller reports "not signed in"). True once Zik has left the login page.
    """
    if "/login" not in page.url:
        return True
    try:
        with page.context.expect_page(timeout=10000) as pop:
            page.get_by_text("Sign in with Google", exact=True).click()
        g = pop.value
        g.wait_for_load_state("domcontentloaded")
        g.wait_for_timeout(2500)
        account = g.locator("[data-identifier]")
        if not g.is_closed() and account.count():
            account.first.click()
    except Exception as e:
        print("   Google sign-in: %s" % str(e).splitlines()[0][:100])
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if "/login" not in page.url:
            page.wait_for_timeout(3000)
            return True
        time.sleep(1.5)
    return False


LOGIN_URL = "https://app.zikanalytics.com/login"


def ensure_signed_in(page, timeout_s=40):
    """True once the Autopilot page is usable, signing in through Google if not.

    Why this exists rather than the old `if "/login" in page.url` guard: an
    expired Zik session does NOT always land on /login. Asking for
    /zik-pro?tab=autopilot bounced to **/dashboard**, so the guard never fired,
    google_sign_in() was never called, and the run reported "Zik signed out"
    every morning without ever trying to fix it -- 8 consecutive days of
    skipped scans (2026-11-26 .. 2026-12-03).

    The usable-page test is the control we actually need ("Start New Scan"),
    not the URL. Caught by test.
    """
    if page.get_by_text("Start New Scan", exact=True).count():
        return True
    try:
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)
        google_sign_in(page, timeout_s=timeout_s)
        page.goto(AUTOPILOT_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(7000)
    except Exception as e:
        print("   Zik sign-in retry: %s" % str(e).splitlines()[0][:100])
    return page.get_by_text("Start New Scan", exact=True).count() > 0


def main():
    ap = argparse.ArgumentParser(description="Run a Zik Autopilot scan and save the products")
    ap.add_argument("--reuse", help="read an existing finished scan by name instead of starting one")
    ap.add_argument("--min-sales", type=int, default=3)
    ap.add_argument("--min-price", type=int, default=35, help="eBay price floor")
    ap.add_argument("--max-price", type=int, default=150, help="eBay price ceiling")
    ap.add_argument("--products", type=int, default=1000)
    ap.add_argument("--any-shipping", action="store_true", help="do not restrict to Prime")
    ap.add_argument("--tag", default="", help="slice name saved in the file name, e.g. hot")
    ap.add_argument("--import", dest="do_import", type=int, default=0, metavar="N",
                    help="submit the best N kept products to PriceYak (zik_import.py)")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright
    from playwright_browser import launch_ebay_browser
    name = args.reuse or "auto-" + datetime.datetime.now().strftime("%Y%m%d-%H%M")
    with sync_playwright() as p:
        ctx = launch_ebay_browser(p, accept_downloads=False)
        page = ctx.new_page()
        try:
            page.goto(AUTOPILOT_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(6000)
            if not ensure_signed_in(page):
                # Keep the landing URL in the message: it was the only clue that
                # an expired session bounces to /dashboard, not /login.
                print("ZIK UNUSABLE after Google sign-in attempt: %s" % page.url)
                print("Open the automation browser and sign in to app.zikanalytics.com with Google.")
                try:
                    from notify import send
                    send("Zik sign-in failed",
                         "Google sign-in was attempted and the Autopilot page is still unusable "
                         "(landed on %s), so today's Zik scan was skipped. This is NOT a plain "
                         "sign-out -- check whether the page changed." % page.url,
                         priority="default", tags="warning")
                except Exception:
                    pass
                return 2
            if not args.reuse:
                start_scan(page, name, args)
            found = wait_done(page, name)
            scan_id, rows = read_scan(page, name)
        finally:
            page.close()

    kept, why = select(rows)
    path = save(scan_id, name, rows, kept, why, tag=args.tag)
    print("scan %s '%s': Zik found %d, read %d, kept %d -> %s" % (scan_id, name, found, len(rows), len(kept), path))
    for k, n in sorted(why.items(), key=lambda x: -x[1]):
        print("   dropped %4d  %s" % (n, k))
    if len(rows) < found * 0.9:
        print("WARNING: read fewer rows than Zik reported -- the results page may have changed")
    if args.do_import and kept:
        return subprocess.call([sys.executable, "zik_import.py", path, "--max", str(args.do_import)])
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""
Find the eBay dropshippers who sell the same products we have sold (via Zik).

For every product we sold in the last --days, search Zik Product Research for its
exact title with "Dropshippers Only" on. Each result row is another seller listing
that item, with their 30-day sales and price. Sellers who show up for several of our
sold products, and who are actually making sales, run stores like ours -- their
other best sellers are the sourcing leads (next step: their Competitor Research
pages / Bulk Scanner, then zik_import.py).

Read-only: it searches and reads pages in the automation browser (signed in to Zik
by hand). Writes data/zik/competitors_<date>.json and prints a ranking.

Usage:
    python ai_zik_competitors.py [--days 90] [--limit 50]
"""

import os
import re
import sys
import json
import time
import argparse
import datetime
import urllib.parse

OUT_DIR = os.path.join("d:\\", "zikprocessor", "data", "zik")
SEARCH_URL = "https://app.zikanalytics.com/product-research/ebay?search="

ROWS_JS = """() => [...document.querySelectorAll('tbody tr')].map(r => {
  const td = [...r.querySelectorAll('td')].map(t => t.innerText.trim().replace(/\\s+/g, ' '));
  const item = ([...r.querySelectorAll('a')].map(a => a.href).find(h => /ebay\\.com\\/itm/.test(h)) || '').match(/itm\\/(\\d+)/);
  const sel = [...r.querySelectorAll('a')].map(a => a.getAttribute('href') || '').find(h => h.includes('competitor-research'));
  return {seller: sel ? decodeURIComponent(sel.split('search=')[1] || '').trim() : td[1], feedback: td[2],
          seller_sales_30d: td[3], title: td[4], sales_30d: td[5], total_sold: td[6], price: td[7],
          item: item ? item[1] : ''};
}).filter(r => r.seller)"""


def _num(s):
    try:
        return float(re.sub(r"[^0-9.]", "", str(s or "")) or 0)
    except ValueError:
        return 0.0


def query_for(title, max_words=12):
    """Zik matches loosely on long strings; the first dozen words identify the product."""
    words = re.sub(r"[|,()\[\]]", " ", title or "").split()
    return " ".join(words[:max_words])


def sold_products(days):
    """{asin: {title, price, n}} for our orders in the last `days`."""
    import ai_priceyak_order_monitor as m
    now, out = time.time(), {}
    for o in m.fetch_recent_orders(m.py_login(), 600):
        if o.get("cancelled") or now - (o.get("created_time") or 0) > days * 86400:
            continue
        for it in o.get("items") or []:
            asin = str(it.get("product_id") or "").upper()
            title = ((it.get("listing") or {}).get("title") or "").strip()
            if not asin or not title:
                continue
            d = out.setdefault(asin, {"title": title, "price": (it.get("price") or 0) / 100.0, "n": 0})
            d["n"] += 1
    return out


def rank(results, ours=()):
    """Sellers by how many of our sold products they also list, then by their sales there."""
    ours = {o.lower() for o in ours if o}
    sellers = {}
    for asin, res in results.items():
        for r in res["rows"]:
            name = r["seller"]
            if name.lower() in ours:
                continue
            s = sellers.setdefault(name, {"seller": name, "feedback": r["feedback"],
                                          "store_sales_30d": int(_num(r["seller_sales_30d"])),
                                          "products": {}, "sales_on_ours": 0})
            if asin not in s["products"]:
                s["products"][asin] = {"price": _num(r["price"]), "sales_30d": int(_num(r["sales_30d"]))}
                s["sales_on_ours"] += int(_num(r["sales_30d"]))
            s["store_sales_30d"] = max(s["store_sales_30d"], int(_num(r["seller_sales_30d"])))
    return sorted(sellers.values(),
                  key=lambda s: (-len(s["products"]), -s["sales_on_ours"], -s["store_sales_30d"]))


def own_sellers(results, active_item_ids=None):
    """Our own store shows up in every search. Spot it by its item ids being our listings."""
    if active_item_ids is None:
        try:
            import ai_ebay_cap_reclaim as cr
            active_item_ids = {str(i.get("itemid")) for i in cr.get_active_listings(cr.py_login())}
        except Exception:
            active_item_ids = set()
    hits = {}
    for res in results.values():
        for r in res["rows"]:
            if r.get("item") in active_item_ids:
                hits[r["seller"]] = hits.get(r["seller"], 0) + 1
    return [s for s, n in hits.items() if n >= 2]


def search(page, text):
    page.goto(SEARCH_URL + urllib.parse.quote(text), wait_until="domcontentloaded", timeout=60000)
    loaded = """() => document.querySelector("tbody tr a[href*='competitor-research']")
                      || /No Data Available/.test(document.body.innerText)"""
    try:
        page.wait_for_function(loaded, timeout=40000)
        page.wait_for_timeout(1000)
        # The filter is a checkbox inside the "Dropshippers Only" label; it resets per search.
        # "Exclude VeRO" (same row of filters) drops listings of brands in eBay's VeRO
        # programme, so sellers are not ranked on products we could not list anyway.
        state = """(name) => { const l = [...document.querySelectorAll('label, div')]
            .find(e => e.innerText && e.innerText.trim() === name && e.querySelector('input[type=checkbox]'));
            return l ? l.querySelector('input[type=checkbox]').checked : null; }"""
        if page.evaluate(state, "Dropshippers Only") is None:
            return None
        for name in ("Dropshippers Only", "Exclude VeRO"):
            if page.evaluate(state, name) is False:
                page.get_by_text(name, exact=True).first.click()
                page.wait_for_timeout(3500)
                page.wait_for_function(loaded, timeout=40000)
    except Exception as e:
        print("    search failed: %s" % str(e).splitlines()[0][:100])
        return None
    return page.evaluate(ROWS_JS)


def main():
    ap = argparse.ArgumentParser(description="Find dropshippers selling what we have sold")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--limit", type=int, default=50, help="most products to search")
    args = ap.parse_args()

    products = sold_products(args.days)
    todo = sorted(products.items(), key=lambda x: -x[1]["n"])[:args.limit]
    print("%d products sold in %d days; searching %d" % (len(products), args.days, len(todo)))

    from playwright.sync_api import sync_playwright
    from playwright_browser import launch_ebay_browser
    results = {}
    with sync_playwright() as p:
        ctx = launch_ebay_browser(p, accept_downloads=False)
        page = ctx.new_page()
        try:
            page.goto(SEARCH_URL + "test", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            import ai_zik_autopilot_scan as az
            if "/login" in page.url and not az.google_sign_in(page):
                print("ZIK NOT SIGNED IN in the automation browser: %s" % page.url)
                return 2
            for asin, d in todo:
                rows = search(page, query_for(d["title"]))
                if rows is None:
                    print("  %s: no result page (%s)" % (asin, page.url[:60]))
                    if "/login" in page.url:
                        print("ZIK SIGNED OUT mid-run")
                        break
                    continue
                results[asin] = {"title": d["title"], "our_price": d["price"], "our_sales": d["n"], "rows": rows}
                selling = sum(1 for r in rows if _num(r["sales_30d"]) > 0)
                print("  %s: %2d dropshippers, %d with a sale | %s" % (asin, len(rows), selling, d["title"][:50]))
        finally:
            page.close()

    ranked = rank(results, own_sellers(results))
    # Sellers making sales on products we have sold go on the followed list, where
    # ai_zik_follow_scan.py scans their stores for Amazon-matched items.
    try:
        import zik_follow
        state = zik_follow.load()
        new = zik_follow.add(state, {s["seller"]: min(10, s["sales_on_ours"]) for s in ranked
                                     if s.get("sales_on_ours", 0) >= 2}, "competitor")
        zik_follow.save(state)
        print("followed sellers: %d new, now %s" % (new, zik_follow.summary(state)))
    except Exception as e:
        print("followed-seller list not updated (%s)" % str(e).splitlines()[0][:80])
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "competitors_%s.json" % datetime.date.today().strftime("%Y%m%d"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"results": results, "ranked": ranked}, f, indent=1)
    print("\nsaved %s | %d sellers across %d products" % (path, len(ranked), len(results)))
    print("%-24s %9s %12s %10s %14s" % ("seller", "feedback", "store 30d", "our items", "sales on ours"))
    for s in ranked[:30]:
        print("%-24s %9s %12d %10d %14d" % (s["seller"][:24], s["feedback"], s["store_sales_30d"],
                                           len(s["products"]), s["sales_on_ours"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

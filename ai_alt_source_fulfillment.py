"""
Alternate-source fulfilment for orders Amazon refuses to fill  (airotate Step 0-ALT).

THE PROBLEM
    PriceYak fails an order with failure_reason "item_not_supported". Amazon
    will never buy that ASIN, so Step 0-UNSUP blacklists it and ends the
    listing -- correct, but it leaves a PAID eBay order with nowhere to go.
    Today that ends in a seller cancellation: on the Sep 2026 case
    (B0BYYQNFZ9, eBay order 18-15117-86411, $283.26) the order sat 9 days and
    was then cancelled OUT_OF_STOCK_OR_CANNOT_FULFIL -- a refunded sale, a
    -$0.40 net, and a defect on the seller record.

WHAT THIS DOES
    Detects those orders, finds the same item at another retailer, works out
    whether buying it there is actually profitable and fast enough, and writes
    a complete order ticket. It NEVER buys anything: --dry-run is the default
    and the live path is not implemented for any source (see
    alt_fulfill.ORDER_CAPABILITY for what each source would still need).

DETECTION LATENCY
    Two hooks, because airotate runs once a day and a day is too slow:
      * ai_priceyak_order_monitor.py now reports an "unsupported" bucket, and
        run_order_nudge.bat runs HOURLY -- so the alert fires within an hour.
      * this script runs at Step 0-ALT (before Step 0-UNSUP ends the listing)
        and can also be run ad hoc / hourly via run_alt_source.bat.

RESCUABILITY
    Only orders that can still be saved are worked: not cancelled, not already
    fulfilled externally, not refunded, inside --max-age-days, and the eBay
    order still shows as unshipped and paid. --include-historic lifts that so
    you can back-test the economics on cases that were already lost.

Usage:
    python ai_alt_source_fulfillment.py                      # dry run, recent orders
    python ai_alt_source_fulfillment.py --scan 800 --no-push
    python ai_alt_source_fulfillment.py --include-historic --py-order 4oRxCiihdZHCvtiiM13MhA
    python ai_alt_source_fulfillment.py --min-profit 5 --max-spend 200
"""

import os
import sys
import json
import time
import argparse
import logging
from datetime import datetime, timezone

import requests

import config
import alt_source
import alt_fulfill
from ebay_limits import _load_token as load_ebay_token   # not ebay_utils: its import takes minutes

try:
    from notify import send as notify_send
except Exception:                                          # notify is optional
    def notify_send(title, message, priority="default", tags=None):
        return False

for _s in (sys.stdout, sys.stderr):                        # cp1252 console guard
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

PY_ACCOUNT_ID = config.PY_ACCOUNT_ID
PY_API_KEY = config.PY_API_KEY
TARGET_REASON = "item_not_supported"
TICKET_DIR = os.path.join("..", "data", "alt_orders")
EBAY_ORDER_URL = "https://api.ebay.com/sell/fulfillment/v1/order/{}"


# ------------------------------------------------------------------ PriceYak
def py_login():
    r = requests.post("https://www.priceyak.com/v0/account/{}/api_login".format(PY_ACCOUNT_ID),
                      json={"api_key": PY_API_KEY}, timeout=30)
    r.raise_for_status()
    return r.json()["token"]


def fetch_recent_orders(token, scan):
    h = {"Authorization": "Bearer " + token, "Accept": "*/*"}
    orders, off = [], 0
    while off < scan:
        d = requests.get("https://www.priceyak.com/v0/account/{}/orders".format(PY_ACCOUNT_ID),
                         headers=h, params={"count": 100, "offset": off}, timeout=60
                         ).json().get("data", [])
        if not d:
            break
        orders.extend(d)
        off += len(d)
    return orders[:scan]


def fetch_ebay_order(ebay_token, ebay_order_id):
    """eBay order by its LEGACY order id (destination_blob.orderId, e.g.
    18-15117-86411). Note destination_order_id is the transaction id and the
    Fulfillment API rejects it with 32100 Invalid Order Id."""
    r = requests.get(EBAY_ORDER_URL.format(ebay_order_id), timeout=40, headers={
        "Authorization": "Bearer " + ebay_token,
        "X-EBAY-C-MARKETPLACE-ID": "EBAY_US", "Accept": "application/json"})
    if r.status_code != 200:
        return None, "eBay order lookup HTTP {}: {}".format(r.status_code, r.text[:120])
    return r.json(), ""


# ----------------------------------------------------------------- selection
def unsupported_orders(orders):
    """Every item_not_supported failure, newest first."""
    hits = [o for o in orders if o.get("failure_reason") == TARGET_REASON]
    hits.sort(key=lambda o: -(o.get("created_time") or 0))
    return hits


def rescuable(py_order, ebay_order, max_age_days, now=None):
    """(ok, why_not). A rescue only makes sense while the sale is still live."""
    now = now or time.time()
    age_d = (now - (py_order.get("created_time") or now)) / 86400.0
    if age_d > max_age_days:
        return False, "{:.0f}d old (> {:.0f}d)".format(age_d, max_age_days)
    if py_order.get("cancelled"):
        return False, "PriceYak order cancelled"
    if py_order.get("state") == "fulfilled_externally":
        return False, "already fulfilled externally"
    if ebay_order is None:
        return False, "eBay order not retrievable"
    pay = (ebay_order.get("orderPaymentStatus") or "").upper()
    if "REFUND" in pay:
        return False, "eBay order {}".format(pay.lower())
    if (ebay_order.get("cancelStatus") or {}).get("cancelState", "") not in ("NONE_REQUESTED", ""):
        return False, "eBay cancellation {}".format((ebay_order.get("cancelStatus") or {}).get("cancelState"))
    if (ebay_order.get("orderFulfillmentStatus") or "").upper() == "FULFILLED":
        return False, "eBay order already fulfilled"
    return True, ""


def build_case(py_order, ebay_order, ad_rate):
    """Everything the sourcing + economics steps need, in one dict."""
    items = py_order.get("items") or []
    it = items[0] if items else {}
    lst = it.get("listing") or {}
    lis = ebay_order.get("lineItems") or []
    li = lis[0] if lis else {}

    econ = alt_fulfill.ebay_economics(ebay_order, li, ad_rate=ad_rate)
    promised = alt_fulfill.promised_delivery(ebay_order, li)
    ship = alt_fulfill.ship_to(ebay_order)

    # The eBay line-item title is the REAL product ("Lortsybab 2-in-1 Baby
    # Stroller..."); the PriceYak listing title is often an AI rewrite that has
    # drifted off the product entirely ("Fountain Pen, 9 mm, Grade 79"), so it
    # must never be used as the search query.
    return {
        "py_order_id": py_order.get("id"),
        # The PriceYak LISTING id (not the eBay item id) -- the substitute-order
        # mechanism PUTs to /listings/{this}. Verified present on the order at
        # items[0].listing.id, e.g. "CUfn62aycjnjgLJ82LLrzE".
        "py_listing_id": lst.get("id"),
        "current_product_id": ((lst.get("product") or {}).get("product_id")
                               or lst.get("seller_sku") or ""),
        "ebay_order_id": ebay_order.get("orderId") or ebay_order.get("legacyOrderId"),
        "line_item_id": li.get("lineItemId"),
        "ebay_item_id": li.get("legacyItemId"),
        "asin": (it.get("product_id") or lst.get("seller_sku") or "").strip(),
        "brand": (lst.get("brand") or "").strip(),
        "title": li.get("title") or lst.get("title") or "",
        "py_listing_title": lst.get("title") or "",
        "category_id": lst.get("category"),
        "quantity": econ["quantity"],
        "amazon_last_cost": round((it.get("source_price") or 0) / 100.0, 2),
        "buyer": py_order.get("buyer_username", ""),
        "created": datetime.fromtimestamp(py_order.get("created_time") or 0).isoformat(),
        "econ": econ,
        "promised": promised.isoformat() if promised else None,
        "_promised_dt": promised,
        "ship": ship,
    }


# -------------------------------------------------------------------- output
def write_ticket(case, decision, ship, outdir):
    os.makedirs(outdir, exist_ok=True)
    ticket = alt_fulfill.build_order_ticket(case, decision, ship)
    # How this would ACTUALLY be bought: swap the listing's source product, then
    # let PriceYak place the order. Endpoint captured from PriceYak's own
    # frontend bundle -- see the provenance note in alt_fulfill.py.
    ticket["substitute_order"] = alt_fulfill.substitute_order_plan(
        PY_ACCOUNT_ID, case.get("py_listing_id"), case["py_order_id"],
        decision["offer"], case.get("current_product_id", ""))
    path = os.path.join(outdir, "{}_{}.json".format(case["py_order_id"], decision["offer"]["source"]))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ticket, f, indent=2)
    return path


def print_substitute_plan(case, decision):
    """Show the two API calls that WOULD buy this through PriceYak itself.

    Endpoint captured from PriceYak's own frontend bundle (see alt_fulfill).
    Nothing is sent: --live is refused for every source, so this is a printout.
    """
    plan = alt_fulfill.substitute_order_plan(
        PY_ACCOUNT_ID, case.get("py_listing_id"), case["py_order_id"],
        decision["offer"], case.get("current_product_id", ""))
    print("     -- substitute-order plan ({}{}) --".format(
        "ELIGIBLE" if plan["eligible"] else "NOT ELIGIBLE",
        ", NEEDS TESTING" if plan.get("needs_testing") else ""))
    print("        swap product {} -> {} (PriceYak market: {})".format(
        plan["from_product_id"] or "?", plan["to_product_id"] or "?",
        plan["priceyak_market"] or "?"))
    for c in plan["calls"]:
        print("        [{}] {} {}".format(c["step"], c["method"], c["url"]))
        print("            body {}".format(json.dumps(c["body"])))
    for b in plan["blockers"]:
        print("        BLOCKED: {}".format(b))
    for w in plan.get("warnings", []):
        print("        WARNING: {}".format(w))
    print("        {}".format(plan["note"]))


def print_case(case, decisions, notes, ship, realized_rate=None):
    e = case["econ"]
    print("=" * 78)
    print("CASE  py={}  ebay={}  buyer={}  created {}".format(
        case["py_order_id"], case["ebay_order_id"], case["buyer"], case["created"][:16]))
    print("  blocked ASIN : {}   (Amazon last cost ${:.2f})".format(case["asin"], case["amazon_last_cost"]))
    print("  product      : {}".format(case["title"][:72]))
    if case["py_listing_title"] and case["py_listing_title"][:30] not in case["title"]:
        print("  (PriceYak listing title differs: {!r} -- not used as the search query)"
              .format(case["py_listing_title"][:48]))
    print("  eBay side    : gross ${:.2f} - fee ${:.2f} [{}] - ad ${:.2f} = NET ${:.2f}".format(
        e["gross"], e["marketplace_fee"], e["fee_source"], e["ad_fee"], e["net_proceeds"]))
    # The cap gates the decision (conservative). The realised rate is shown
    # because the difference can be the whole margin on a promoted sale.
    if realized_rate is not None and e["promoted"]:
        alt_ad = round(realized_rate * e["item_total"], 2)
        print("                 (ad rate {:.1%} is the campaign CAP and gates the decision; "
              "at the realised {:.2%} the ad fee is ${:.2f} and NET is ${:.2f})".format(
                  e["ad_rate"], realized_rate, alt_ad,
                  round(e["gross"] - e["marketplace_fee"] - alt_ad, 2)))
    print("  promised by  : {}".format(case["promised"] or "(none on the order)"))
    print("  ship to      : {}, {} {} {}".format(
        ship.get("city", "?"), ship.get("state", "?"), ship.get("postal", ""), ship.get("country", "")))
    print("  -- source lookups --")
    for src, note in sorted(notes.items()):
        print("     {:<10} {}".format(src, note))
    if not decisions:
        print("  -- NO alternate offers matched this product. Nothing to order. --")
        return
    print("  -- candidate offers (best first) --")
    for d in decisions[:6]:
        o = d["offer"]
        tag = "VIABLE" if d["viable"] else "no"
        print("     [{:<6}] {:<10} ${:>7.2f} +${:>5.2f} ship | landed ${:>7.2f} | "
              "profit ${:>7.2f} ({:>6.1%}) | match {:.2f} | {}".format(
                  tag, o["source"], o["price"], o["shipping"], d["cost"]["landed"],
                  d["profit"], d["margin"], o["match"], d["delivery"]))
        print("            {}".format(o["title"][:64] or "(no title from this source)"))
        print("            {}".format(o["url"][:96]))
        print("            delivery: {}".format(d["delivery_note"]))
        if d["blockers"]:
            print("            blocked by: {}".format("; ".join(d["blockers"])))
        cap = d["capability"]
        if cap:
            print("            ordering : {} | missing: {}".format(cap.get("path", "?"), cap.get("missing", "?")))


# ---------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Find and cost an alternate source for item_not_supported orders")
    ap.add_argument("--scan", type=int, default=300, help="Recent PriceYak orders to scan (default 300)")
    ap.add_argument("--max-age-days", type=float, default=7, help="Only rescue orders newer than this (default 7)")
    ap.add_argument("--max-cases", type=int, default=5, help="Cap cases worked per run (each costs Crawlbase credits)")
    ap.add_argument("--py-order", help="Work exactly this PriceYak order id")
    ap.add_argument("--include-historic", action="store_true",
                    help="Also work cancelled/refunded cases (back-test the economics; never orderable)")
    ap.add_argument("--sources", default=",".join(alt_source.DEFAULT_SOURCES),
                    help="Comma-separated subset of: " + ",".join(alt_source.DEFAULT_SOURCES))
    ap.add_argument("--min-profit", type=float, default=3.0, help="Profit floor in $ (default 3)")
    ap.add_argument("--min-margin", type=float, default=0.0, help="Margin floor as a fraction (default 0)")
    ap.add_argument("--max-spend", type=float, default=250.0, help="Never propose spending more than this (default 250)")
    ap.add_argument("--ad-rate", type=float, default=alt_fulfill.DEFAULT_AD_RATE,
                    help="Promoted Listings rate for promoted sales (default %(default)s = the campaign cap)")
    ap.add_argument("--min-match", type=float, default=0.35, help="Title-match floor, 0..1 (default 0.35)")
    ap.add_argument("--allow-variants", action="store_true",
                    help="Allow substitute ASINs that belong to a colour/size variation "
                         "family. OFF by default: the title cannot prove which variant it "
                         "is, so substituting one risks shipping the wrong colour/size.")
    ap.add_argument("--no-brand-filter", action="store_true", help="Do not require the brand in candidate titles")
    ap.add_argument("--outdir", default=TICKET_DIR)
    ap.add_argument("--dry-run", action="store_true", default=True, help="(default, and the only supported mode)")
    ap.add_argument("--live", action="store_true",
                    help="Refused: no source has a checkout driver. Present so the flag fails loudly, not silently.")
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()

    if args.live:
        sys.exit("--live is not implemented for ANY source. See alt_fulfill.ORDER_CAPABILITY "
                 "for what each one still needs. Nothing was ordered.")

    py_token = py_login()
    ebay_token = load_ebay_token()
    realized, rate_note = alt_fulfill.realized_ad_rate()
    log.info("Ad rate: %.1f%% cap (gates decisions); %s", args.ad_rate * 100, rate_note)
    cb_token = alt_source.crawlbase_token()
    if not cb_token:
        log.warning("No crawlbase_creds.txt token -- amazon_retail / newegg / homedepot will be skipped.")

    orders = fetch_recent_orders(py_token, args.scan)
    log.info("Scanned %d recent PriceYak order(s).", len(orders))
    hits = unsupported_orders(orders)
    if args.py_order:
        hits = [o for o in hits if o.get("id") == args.py_order]
    log.info("%d order(s) with failure_reason=%s.", len(hits), TARGET_REASON)
    if not hits:
        print("No {} orders in the last {} PriceYak orders. Nothing to do.".format(TARGET_REASON, len(orders)))
        return

    sources = tuple(s.strip() for s in args.sources.split(",") if s.strip())
    worked, skipped, tickets, viable_cases = 0, [], [], []

    for po in hits:
        if worked >= args.max_cases:
            break
        legacy = (po.get("destination_blob") or {}).get("orderId")
        if not legacy:
            skipped.append((po.get("id"), "no eBay order id on the PriceYak order"))
            continue
        eo, err = fetch_ebay_order(ebay_token, legacy)
        if err:
            skipped.append((po.get("id"), err))
            continue
        ok, why = rescuable(po, eo, args.max_age_days)
        if not ok and not args.include_historic:
            skipped.append((po.get("id"), why))
            continue

        case = build_case(po, eo, args.ad_rate)
        if not ok:
            log.info("HISTORIC case %s (%s) -- economics only, never orderable.", case["py_order_id"], why)
        worked += 1

        offers, notes = alt_source.search_all(
            query=case["title"], asin=case["asin"], brand=case["brand"],
            ebay_token=ebay_token, cb_token=cb_token, sources=sources,
            exclude_sellers=(eo.get("sellerId") or "",),
            min_match=args.min_match, require_brand=not args.no_brand_filter,
            # What PriceYak last paid for this item -- the sanity anchor the
            # alternate-ASIN search uses to reject wildly-mispriced "matches".
            ref_price=case.get("amazon_last_cost") or None,
            allow_variants=args.allow_variants,
        )
        decisions = alt_fulfill.evaluate(
            offers, case["econ"], case["ship"].get("state"),
            min_profit=args.min_profit, min_margin=args.min_margin,
            promised=case["_promised_dt"], max_spend=args.max_spend,
        )
        print_case(case, decisions, notes, case["ship"], realized)

        best = next((d for d in decisions if d["viable"]), None)
        if best and ok:
            path = write_ticket(case, best, case["ship"], args.outdir)
            tickets.append(path)
            viable_cases.append((case, best))
            print("  -> DRY RUN: wrote order intent {}".format(path))
            print("     WOULD order from {} at ${:.2f} landed for ${:.2f} profit. NOTHING WAS BOUGHT."
                  .format(best["offer"]["source"], best["cost"]["landed"], best["profit"]))
            print_substitute_plan(case, best)
        elif best:
            print("  -> historic case: would have been profitable via {} (${:.2f}), but the sale is gone."
                  .format(best["offer"]["source"], best["profit"]))
        else:
            # On a historic case the promised date is in the past, so EVERY offer
            # is "late" by construction. Say so rather than letting a stale date
            # masquerade as a real verdict.
            near = [d for d in decisions
                    if d["blockers"] == ["would miss the promised delivery date"]]
            if not ok and near:
                b = near[0]
                print("  -> no viable source AS OF TODAY, but note: {} at ${:.2f} landed would have "
                      "returned ${:.2f} ({:.1%}). Its only blocker is the promised date, which is "
                      "{} days in the PAST -- on the day the order failed this would have passed."
                      .format(b["offer"]["source"], b["cost"]["landed"], b["profit"], b["margin"],
                              (datetime.now(timezone.utc) - case["_promised_dt"]).days
                              if case["_promised_dt"] else "?"))
            else:
                print("  -> no viable alternate source for this order.")

    print("=" * 78)
    print("SUMMARY: {} case(s) worked, {} ticket(s) written, {} skipped.".format(
        worked, len(tickets), len(skipped)))
    for oid, why in skipped[:15]:
        print("  skipped {}: {}".format(oid, why))
    print("SOURCES WITH NO SCRAPER (reported, never guessed):")
    for src, why in alt_source.UNAVAILABLE_SOURCES.items():
        print("  {:<10} {}".format(src, why))
    print("=" * 78)

    if args.no_push or not viable_cases:
        return
    lines = ["{} item_not_supported order(s) have a profitable alternate source (DRY RUN -- nothing bought):"
             .format(len(viable_cases))]
    for case, d in viable_cases[:8]:
        lines.append("  {} {} -> {} ${:.2f} landed, ${:.2f} profit"
                     .format(case["ebay_order_id"], case["title"][:30],
                             d["offer"]["source"], d["cost"]["landed"], d["profit"]))
    notify_send("Alt-source: {} rescuable order(s)".format(len(viable_cases)),
                "\n".join(lines), priority="high", tags="package")


if __name__ == "__main__":
    main()

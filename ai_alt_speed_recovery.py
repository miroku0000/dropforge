"""
Delivery-speed recovery for "max_delivery_days_exceeded" orders  (airotate Step 0-ALT-S).

THE PROBLEM
    PriceYak fails an order with failure_reason "max_delivery_days_exceeded":
    the source's quoted delivery ETA blew past retry_settings.sscf.
    handling_days_max for that order. The item is buyable -- it was just slow.
    On the 2026-09-01 case (B0HBBY3RW1, eBay order 27-15081-55348, $137.10)
    PriceYak retried 4 times, never landed it, and the order was cancelled
    OUT_OF_STOCK_OR_CANNOT_FULFIL on 09-07: a refunded sale and a defect.

WHY THIS IS NOT THE item_not_supported SCRIPT
    Measured over the last 1200 PriceYak orders (11 occurrences), 8 of 11
    SELF-HEALED -- PriceYak's own advanced_retry eventually placed them. Only 2
    were lost. So the correct first move is to re-quote and wait, not to go
    shopping: buying an alternate immediately would purchase stock we did not
    need roughly three times in four. The ASIN is NOT blacklisted and the
    listing is NOT ended on this path (Step 0-UNSUP targets item_not_supported
    only, and must keep doing so).

THE LADDER  (alt_speed.py implements each rung)
    1. RE-QUOTE the original Amazon source. Back inside the window? -> re-trigger
       the PriceYak order (--retrigger) and stop.
    2. WAIT if PriceYak is still young / has retries left.
    3. SOURCE FOR SPEED, ranked by DELIVERY DATE first and cost second, with
       expedited shipping costed in. On-time is a hard gate.
    3b. AUTO SHIP LATE. Nothing lands on time, but a candidate is <= 3 days late
       and still clears >= $15 after all shipping -> take it. A seller
       cancellation is a guaranteed defect AND a lost sale; a short, profitable
       overrun usually costs only a courtesy message. Tunable with
       --late-max-days / --late-min-profit, disable with --no-auto-ship-late.
       MESSAGE THE BUYER before ordering.
    4. ESCALATE. Otherwise -> write an escalation ticket (cancel/refund vs
       ship-late-and-message-buyer, with the numbers for each) for Randy.

SUBSTITUTE ORDERS ARE DRY RUN. --live is refused outright: no alternate source
has a checkout driver, so every substitute plan is printed, never sent.

ONE ACTION IS LIVE, and only one: --retrigger (ON by default since Randy
approved it 2026-09-23) re-places the ORIGINAL PriceYak order at the ORIGINAL
source and price. It can never order a substitute. It fires only when the
re-quote shows the ETA back INSIDE that order's own window, the order is still
rescuable, and it is under --max-age-days; --max-retrigger caps it per run and
every decision is logged. Turn it off with --no-retrigger.

Usage:
    python ai_alt_speed_recovery.py                              # dry run, recent orders
    python ai_alt_speed_recovery.py --py-order LwFpZvsJQi5FRrm1mkH8Wz --include-historic
    python ai_alt_speed_recovery.py --no-retrigger          # report only, nothing live
    python ai_alt_speed_recovery.py --late-max-days 2 --late-min-profit 25
    python ai_alt_speed_recovery.py --expedite-tier 2-day:2:9.99 --min-profit 5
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
import alt_speed
from ai_alt_source_fulfillment import (
    py_login, fetch_recent_orders, fetch_ebay_order, build_case, rescuable,
)
from ebay_limits import _load_token as load_ebay_token

try:
    from notify import send as notify_send
except Exception:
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
TICKET_DIR = os.path.join("..", "data", "alt_orders")
RETRY_URL = "https://www.priceyak.com/v0/account/{}/orders/{}/retry"


def speed_orders(orders):
    """Every max_delivery_days_exceeded failure, newest first."""
    hits = [o for o in orders if o.get("failure_reason") == alt_speed.SPEED_REASON]
    hits.sort(key=lambda o: -(o.get("created_time") or 0))
    return hits


def retrigger(py_token, py_order_id, live=False):
    """Re-place the ORIGINAL order at the ORIGINAL source.

    Same endpoint and body ai_priceyak_order_monitor.retry_order uses, verified
    live 2026-09-23: the endpoint requires a JSON body, {"force": true} places
    immediately, and PriceYak stamps an idempotency key per attempt so a
    duplicate call cannot produce two Amazon orders.
    """
    url = RETRY_URL.format(PY_ACCOUNT_ID, py_order_id)
    if not live:
        return 0, '[DRY] POST {} {{"force": true}}'.format(url)
    r = requests.post(url, headers={"Authorization": "Bearer " + py_token,
                                    "Content-Type": "application/json", "Accept": "*/*"},
                      json={"force": True}, timeout=30)
    return r.status_code, r.text[:200]


def write_speed_ticket(case, decision, ship, outdir, requote_note):
    os.makedirs(outdir, exist_ok=True)
    ticket = alt_fulfill.build_order_ticket(case, decision, ship)
    ticket["path"] = "max_delivery_days_exceeded"
    ticket["allowed_window_days"] = case.get("allowed_window")
    ticket["requote"] = requote_note
    ticket["shipping_tier"] = decision["tier"]
    # How this would actually be bought: swap the listing's source product and
    # let PriceYak place the order (endpoint captured from PriceYak's frontend,
    # see alt_fulfill). For a speed rescue the substitute is usually a DIFFERENT,
    # faster product id on the same market.
    ticket["substitute_order"] = alt_fulfill.substitute_order_plan(
        PY_ACCOUNT_ID, case.get("py_listing_id"), case["py_order_id"],
        decision["offer"], case.get("current_product_id", ""))
    ticket["delivery"] = {
        "promised_to_buyer": case.get("promised"),
        "eta": decision["eta"],
        "eta_basis": decision["eta_basis"],
        "days_early": decision["days_early"],
    }
    path = os.path.join(outdir, "{}_{}_SPEED.json".format(
        case["py_order_id"], decision["offer"]["source"]))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ticket, f, indent=2)
    return path


def emit_speed_ticket(case, decision, args, requote_note, label):
    """Write the ticket and print the substitute-order plan for a chosen offer.

    Shared by the on-time branch and the auto-ship-late branch so both go through
    the SAME order flow -- and so both stay dry-run: nothing here buys anything,
    the substitute plan is printed, never sent.
    """
    path = write_speed_ticket(case, decision, case["ship"], args.outdir, requote_note)
    late = decision["days_early"]
    when = ("{:.1f}d before the promise".format(late) if (late or 0) >= 0
            else "{:.1f}d LATE".format(abs(late)))
    print("  -> DRY RUN [{}]: wrote speed ticket {}".format(label, path))
    print("     WOULD order from {} on {} shipping, landed ${:.2f}, profit ${:.2f}, "
          "arriving {} ({}). NOTHING WAS BOUGHT."
          .format(decision["offer"]["source"], decision["tier"]["label"],
                  decision["cost"]["landed"], decision["profit"],
                  decision["eta"][:10] or "unknown", when))
    plan = alt_fulfill.substitute_order_plan(
        PY_ACCOUNT_ID, case.get("py_listing_id"), case["py_order_id"],
        decision["offer"], case.get("current_product_id", ""))
    print("     -- substitute-order plan ({}{}) --".format(
        "ELIGIBLE" if plan["eligible"] else "NOT ELIGIBLE",
        ", NEEDS TESTING" if plan.get("needs_testing") else ""))
    for c in plan["calls"]:
        print("        [{}] {} {}".format(c["step"], c["method"], c["url"]))
        print("            body {}".format(json.dumps(c["body"])))
    for b in plan["blockers"]:
        print("        BLOCKED: {}".format(b))
    for w in plan.get("warnings", []):
        print("        WARNING: {}".format(w))
    return path


def print_case(case, decisions, notes, requote_note, wait_note):
    e = case["econ"]
    print("=" * 78)
    print("SPEED CASE  py={}  ebay={}  buyer={}  created {}".format(
        case["py_order_id"], case["ebay_order_id"], case["buyer"], case["created"][:16]))
    print("  ASIN         : {}   (PriceYak last cost ${:.2f})".format(case["asin"], case["amazon_last_cost"]))
    print("  product      : {}".format(case["title"][:72]))
    print("  eBay side    : gross ${:.2f} - fee ${:.2f} [{}] - ad ${:.2f} = NET ${:.2f}".format(
        e["gross"], e["marketplace_fee"], e["fee_source"], e["ad_fee"], e["net_proceeds"]))
    print("  promised by  : {}".format(case["promised"] or "(none on the order)"))
    print("  PY window    : {} day(s)  [retry_settings.sscf.handling_days_max]".format(
        case.get("allowed_window") if case.get("allowed_window") is not None else "not set"))
    print("  STEP 1 requote: {}".format(requote_note))
    print("  STEP 2 wait   : {}".format(wait_note))
    print("  -- source lookups --")
    for src, note in sorted(notes.items()):
        print("     {:<14} {}".format(src, note))
    if not decisions:
        print("  -- NO offers at all. Escalation is the only path. --")
        return
    print("  -- candidates, DELIVERY FIRST then cost --")
    for d in decisions[:8]:
        o, t = d["offer"], d["tier"]
        print("     [{:<6}] {:<13} {:<9} ${:>7.2f} +${:>5.2f} ship | landed ${:>7.2f} | "
              "profit ${:>7.2f} ({:>6.1%}) | ETA {}".format(
                  "VIABLE" if d["viable"] else "no", o["source"], t["label"],
                  o["price"], t["cost"], d["cost"]["landed"], d["profit"], d["margin"],
                  d["eta"][:10] or "unknown"))
        print("            shipping basis: {}".format(t["basis"]))
        print("            eta basis     : {}".format(d["eta_basis"] or "(none)"))
        if d["blockers"]:
            print("            blocked by    : {}".format("; ".join(d["blockers"])))


def main():
    ap = argparse.ArgumentParser(description="Delivery-speed recovery for max_delivery_days_exceeded orders")
    ap.add_argument("--scan", type=int, default=300, help="Recent PriceYak orders to scan (default 300)")
    ap.add_argument("--max-age-days", type=float, default=7, help="Only rescue orders newer than this (default 7)")
    ap.add_argument("--max-cases", type=int, default=5, help="Cap cases worked per run (Crawlbase credits)")
    ap.add_argument("--py-order", help="Work exactly this PriceYak order id")
    ap.add_argument("--include-historic", action="store_true",
                    help="Also work cancelled/refunded cases (back-test only; never orderable)")
    ap.add_argument("--sources", default=",".join(alt_source.DEFAULT_SOURCES))
    ap.add_argument("--min-profit", type=float, default=3.0, help="Profit floor in $ (default 3)")
    ap.add_argument("--max-spend", type=float, default=250.0, help="Never propose spending more than this")
    ap.add_argument("--ad-rate", type=float, default=alt_fulfill.DEFAULT_AD_RATE)
    ap.add_argument("--min-match", type=float, default=0.35)
    ap.add_argument("--allow-variants", action="store_true",
                    help="Allow substitute ASINs that belong to a colour/size variation "
                         "family. OFF by default: the title cannot prove which variant it "
                         "is, so substituting one risks shipping the wrong colour/size.")
    ap.add_argument("--no-brand-filter", action="store_true")
    ap.add_argument("--min-age-hours", type=float, default=alt_speed.DEFAULT_MIN_AGE_HOURS,
                    help="Let PriceYak self-heal this long before sourcing alternates (default %(default)s)")
    ap.add_argument("--min-retries", type=int, default=alt_speed.DEFAULT_MIN_RETRIES,
                    help="...or until it has used this many retries (default %(default)s)")
    ap.add_argument("--expedite-tier", action="append", default=[], metavar="LABEL:DAYS:COST",
                    help="Replace the ASSUMED expedited tiers, e.g. 2-day:2:9.99 (repeatable)")
    # LIVE BY DEFAULT (Randy approved 2026-09-23). This re-places the ORIGINAL
    # order at the ORIGINAL source and price -- the same thing PriceYak's own
    # advanced_retry does, and what resolves 8 of every 11 of these. It can never
    # buy a substitute; that path stays dry-run. Guards that still apply:
    # --max-age-days, rescuable() (not cancelled/refunded/already fulfilled),
    # the re-quote must show the ETA back INSIDE the order's own window, and
    # --max-retrigger caps actions per run.
    ap.add_argument("--retrigger", dest="retrigger", action="store_true", default=True,
                    help="Re-place the ORIGINAL PriceYak order when the re-quote is back "
                         "inside the window (default: ON)")
    ap.add_argument("--no-retrigger", dest="retrigger", action="store_false",
                    help="Report only; do not re-place anything")
    ap.add_argument("--max-retrigger", type=int, default=10,
                    help="Cap re-triggers per run (default 10)")
    ap.add_argument("--auto-ship-late", dest="auto_ship_late", action="store_true", default=True,
                    help="When nothing lands on time, ship a small profitable overrun rather "
                         "than cancelling (default: ON)")
    ap.add_argument("--no-auto-ship-late", dest="auto_ship_late", action="store_false",
                    help="Always escalate instead of auto-shipping late")
    ap.add_argument("--late-max-days", type=float, default=alt_speed.AUTO_SHIP_LATE_MAX_DAYS,
                    help="Max days late an auto-ship may be (default %(default)s)")
    ap.add_argument("--late-min-profit", type=float, default=alt_speed.AUTO_SHIP_LATE_MIN_PROFIT,
                    help="Min profit after shipping for an auto-ship (default %(default)s)")
    ap.add_argument("--outdir", default=TICKET_DIR)
    ap.add_argument("--live", action="store_true",
                    help="Refused: no alternate source has a checkout driver.")
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()

    if args.live:
        sys.exit("--live is not implemented for ANY alternate source. See "
                 "alt_fulfill.ORDER_CAPABILITY. Nothing was ordered.")

    tiers = alt_speed.DEFAULT_EXPEDITE_TIERS
    if args.expedite_tier:
        tiers = tuple([alt_speed.DEFAULT_EXPEDITE_TIERS[0]] +
                      [alt_speed.parse_tier_arg(t) for t in args.expedite_tier])

    py_token = py_login()
    ebay_token = load_ebay_token()
    cb_token = alt_source.crawlbase_token()
    if not cb_token:
        log.warning("No crawlbase token -- the re-quote step cannot run.")

    orders = fetch_recent_orders(py_token, args.scan)
    log.info("Scanned %d recent PriceYak order(s).", len(orders))
    hits = speed_orders(orders)
    if args.py_order:
        hits = [o for o in hits if o.get("id") == args.py_order]
    log.info("%d order(s) with failure_reason=%s.", len(hits), alt_speed.SPEED_REASON)
    if not hits:
        print("No {} orders in the last {} PriceYak orders. Nothing to do."
              .format(alt_speed.SPEED_REASON, len(orders)))
        return

    sources = tuple(s.strip() for s in args.sources.split(",") if s.strip())
    worked, skipped = 0, []
    retriggered, tickets, escalations, ship_late = [], [], [], []
    now_dt = datetime.now(timezone.utc)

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
        case["allowed_window"] = alt_speed.allowed_window_days(po)
        if not ok:
            log.info("HISTORIC case %s (%s) -- economics only, never orderable.", case["py_order_id"], why)
        worked += 1

        # ---- STEP 1: re-quote the ORIGINAL source ----------------------------
        requote_offer, requote_note = alt_speed.requote_original(case["asin"], cb_token, now=now_dt)
        back_inside = False
        if requote_offer is not None:
            verdict, used, window = alt_speed.window_verdict(
                requote_offer.max_delivery, po, ordered_at=None, now=now_dt)
            requote_note += " | window {}: ETA is {:.1f}d out vs a {}d limit".format(
                verdict, used, window) if (used is not None and window is not None) else \
                " | window {} (ETA or limit not stated)".format(verdict)
            back_inside = (verdict == "inside")

        # ---- STEP 2: has PriceYak had a fair go? -----------------------------
        go, wait_note = alt_speed.should_source_alternates(
            po, now=time.time(), min_age_hours=args.min_age_hours, min_retries=args.min_retries)

        if back_inside and ok:
            capped = len(retriggered) >= args.max_retrigger
            if capped:
                code, body = 0, "[SKIPPED] --max-retrigger {} reached".format(args.max_retrigger)
            else:
                code, body = retrigger(py_token, case["py_order_id"], live=args.retrigger)
            # Log every re-trigger decision, acted on or not -- this is the one
            # live action in the pipeline, so it must be auditable after the fact.
            log.info("RETRIGGER %s py=%s ebay=%s asin=%s | %s | HTTP %s | %s",
                     "LIVE" if (args.retrigger and not capped) else
                     ("CAPPED" if capped else "DRY"),
                     case["py_order_id"], case["ebay_order_id"], case["asin"],
                     requote_note, code, body[:160])
            print_case(case, [], {"(skipped)": "re-quote is back inside the window"},
                       requote_note, wait_note)
            print("  -> STEP 1 WINS: original source is back inside the window. "
                  "{} the PriceYak order.".format(
                      "SKIPPED (cap)" if capped else
                      ("RE-TRIGGERED" if args.retrigger else "WOULD re-trigger")))
            print("     {}".format(body))
            retriggered.append((case, body))
            continue
        if back_inside and not ok:
            print_case(case, [], {"(skipped)": "re-quote inside window, but the sale is gone"},
                       requote_note, wait_note)
            print("  -> historic: the original source is inside the window TODAY, so a "
                  "re-trigger would have saved this order. The sale is already gone.")
            continue
        if not go and ok:
            print_case(case, [], {"(skipped)": "waiting for PriceYak to self-heal"},
                       requote_note, wait_note)
            print("  -> STEP 2: WAITING. {}".format(wait_note))
            continue

        # ---- STEP 3: source for SPEED ---------------------------------------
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
        decisions = alt_speed.evaluate_for_speed(
            offers, case["econ"], case["ship"].get("state"), case["_promised_dt"],
            tiers=tiers, min_profit=args.min_profit, max_spend=args.max_spend, now=now_dt)
        print_case(case, decisions, notes, requote_note, wait_note)

        best = next((d for d in decisions if d["viable"]), None)
        if best and ok:
            path = emit_speed_ticket(case, best, args, requote_note, "ON TIME")
            tickets.append(path)
        elif best:
            print("  -> historic: {} on {} shipping would have made ${:.2f} on time. Sale already gone."
                  .format(best["offer"]["source"], best["tier"]["label"], best["profit"]))
        else:
            # ---- STEP 3b: auto ship-late, or STEP 4 escalate -----------------
            # We only get here when the re-quote was outside the window AND every
            # (offer x shipping tier) combination, expedited included, missed the
            # promised date. That is exactly the "exhausted" precondition.
            late_pick, why = (None, "auto-ship-late disabled (--no-auto-ship-late)")
            if args.auto_ship_late:
                late_pick, why = alt_speed.auto_ship_late(
                    decisions, args.late_max_days, args.late_min_profit, exhausted=True)
            log.info("AUTO-SHIP-LATE %s py=%s ebay=%s | %s",
                     "ACCEPTED" if late_pick else "DECLINED",
                     case["py_order_id"], case["ebay_order_id"], why)

            if late_pick and ok:
                print("  -> STEP 3b AUTO SHIP LATE: {}".format(why))
                print("     MESSAGE THE BUYER about the delay before ordering.")
                path = emit_speed_ticket(case, late_pick, args, requote_note, "SHIP LATE")
                tickets.append(path)
                ship_late.append((case, late_pick, why))
            elif late_pick:
                print("  -> historic: would have auto-shipped late ({}). Sale already gone.".format(why))
            else:
                summary = ("no source can deliver by {} at >= ${:.2f} profit; {}"
                           .format((case["promised"] or "the promised date")[:10],
                                   args.min_profit, why))
                path, ticket = alt_speed.escalation_ticket(
                    case, decisions, notes, requote_note, args.outdir, summary)
                escalations.append((case, ticket, path))
                print("  -> STEP 4 ESCALATION: {}".format(summary))
                print("     wrote {}".format(path))
            print("     option A cancel+refund : net $0.00, seller-cancellation defect")
            ob = ticket["option_b_ship_late"]
            if "profit_if_kept" in ob:
                print("     option B ship late    : profit ${:.2f} via {}, {} day(s) late"
                      .format(ob["profit_if_kept"], ob["source"], ob.get("days_late")))
            else:
                print("     option B ship late    : {}".format(ob["action"]))

    print("=" * 78)
    print("SUMMARY: {} case(s) worked | {} re-trigger(s) | {} speed ticket(s) "
          "({} auto ship-late) | {} escalation(s) | {} skipped"
          .format(worked, len(retriggered), len(tickets), len(ship_late),
                  len(escalations), len(skipped)))
    for oid, why in skipped[:15]:
        print("  skipped {}: {}".format(oid, why))
    print("SOURCES WITH NO SCRAPER (reported, never guessed):")
    for src, why in alt_source.UNAVAILABLE_SOURCES.items():
        print("  {:<10} {}".format(src, why))
    print("=" * 78)

    if args.no_push or not (retriggered or tickets or escalations or ship_late):
        return
    lines = []
    if retriggered:
        lines.append("{} order(s) back inside the delivery window -- {} re-triggered at the ORIGINAL source."
                     .format(len(retriggered), "" if args.retrigger else "WOULD be"))
    if tickets:
        lines.append("{} order(s) have a faster alternate source (DRY RUN -- nothing bought).".format(len(tickets)))
    if ship_late:
        lines.append("{} order(s) AUTO SHIP LATE (<= {:.0f}d late, >= ${:.0f} profit) -- "
                     "MESSAGE THE BUYER:".format(len(ship_late), args.late_max_days, args.late_min_profit))
        for case, d, why in ship_late[:6]:
            lines.append("  {} {} ({})".format(case["ebay_order_id"], case["title"][:26], why))
    if escalations:
        lines.append("{} order(s) CANNOT be delivered on time -- you must choose cancel/refund vs ship-late:"
                     .format(len(escalations)))
        for case, t, _ in escalations[:6]:
            lines.append("  {} {} (promised {})".format(
                case["ebay_order_id"], case["title"][:28], (case["promised"] or "?")[:10]))
    notify_send("Alt-speed: {} delivery-window case(s)".format(worked),
                "\n".join(lines), priority="high" if escalations else "default", tags="hourglass")


if __name__ == "__main__":
    main()

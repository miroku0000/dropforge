"""
Profitability guard for PriceYak margins.

Runs daily (airotate Step 13b, just before send_offers). Measures the REALIZED
net profit of recent sales -- using amount_paid, which already reflects any
accepted 5%-off offer -- and if sales are actually losing money, automatically
raises the slow-mover margin floor (pricer.sales_ranges) for the configured
sources, then notifies. This is the safety net for the margin settings managed
by priceyak_margins.py: if the floor is too low and discounted sales go
underwater, this ratchets it back up.

Per sale:  net = amount_paid - amazon_cost - actual_ebay_fees
  * amazon_cost      : cost_of(order)              (from pnl_month)
  * actual_ebay_fees : destination_fees (cents)    (real fees PriceYak recorded)
Refunded orders and $0-revenue reshipments are skipped (not price problems).

Net is measured AFTER the promoted-listings ad fee too (effective rate from the
latest automagical ads report; ~99% of listings are promoted), since PriceYak's
destination_fees is the final value fee only.

Trigger (money is being lost, or margins are too thin):
  * >= MIN_LOSS_SALES individual sales with net (after ads) < 0 in the window, OR
  * total net (after ads) over the window < 0, OR
  * >= MIN_SALES_FOR_PCT sales and net after ads < MIN_NET_PCT of revenue
On trigger, raise sales_ranges[0].margin_percent by STEP_POINTS for each source
in SOURCES, capped at MAX_MARGIN_PCT, at most once per COOLDOWN_DAYS.

Usage:
    python priceyak_margin_guard.py                 # report only (dry-run)
    python priceyak_margin_guard.py --apply         # raise floor if losing money
    python priceyak_margin_guard.py --days 21 --apply
"""

import os
import io
import csv
import sys
import glob
import json
import argparse
import logging
from datetime import datetime, timedelta

from pnl_month import py_login, fetch_orders_until, cost_of, is_cancelled
from pricing_floor import (floor_margin_pct, recovered_cost, is_sale_reversed,
                           describe as describe_floor)
from priceyak_margins import get_account, put_pricer, backup_pricer, BACKUP_DIR
import notify

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("margin_guard.log"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

STATE_FILE = "margin_guard_state.json"

# --- tunables -------------------------------------------------------------
WINDOW_DAYS = 14          # look-back for realized sales
SOURCES = ["amazon", "walmart"]   # pricer sources whose floor we ratchet
MIN_LOSS_SALES = 2        # this many money-losing sales triggers a raise (still
                          # subject to the MIN_SALES_FOR_PCT / MIN_REV_FOR_PCT
                          # sample gate below -- see the trigger block in main)
STEP_POINTS = 3.0         # raise the floor by this many percentage points
MAX_MARGIN_PCT = 30.0     # never push the floor above this
COOLDOWN_DAYS = 3         # don't raise more than once per this many days
MIN_NET_PCT = 8.0         # also raise when realized net AFTER ads falls under this % of revenue ...
# ... provided the window is statistically meaningful. On 2026-11-04 this path fired on a
# 4-sale / $409.80 window and moved tier-0 pricing across ~3,500 listings; one loss sale of
# -$5.98 (lost on $8.38 of ad spend, not on margin) was enough to tip a 4-sale mean under 8%.
# A store-wide price move needs a sample that can carry it: BOTH gates must pass.
MIN_SALES_FOR_PCT = 15    # ... at least this many sales in the window ...
MIN_REV_FOR_PCT = 2000.0  # ... AND at least this much revenue in the window
DEFAULT_AD_RATE = 0.07    # fallback promoted-listings ad rate when no fresh ads report is available
AD_REPORT_MAX_AGE_D = 3
DOWNLOADS = os.path.expanduser("~/Downloads")
# --------------------------------------------------------------------------
# ~99% of listings are promoted, so nearly every sale also pays the promoted-
# listings ad fee (~7% in Sep 2026). PriceYak's destination_fees is the final
# value fee only, so without this the guard overstates net by the ad rate and
# can call a net-negative window "healthy".


def _money(s):
    try:
        return float(str(s or "0").replace("$", "").replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def effective_ad_rate():
    """Ad fees / promoted sales from the latest automagical ads report, as a fraction."""
    files = []
    for p in ("automagical_*ads_report*.csv", "*automagical*Listing*ads*report*.csv"):
        files += glob.glob(os.path.join(DOWNLOADS, p))
    if not files:
        return DEFAULT_AD_RATE, "no ads report"
    path = max(files, key=os.path.getmtime)
    age_d = (datetime.now().timestamp() - os.path.getmtime(path)) / 86400.0
    if age_d > AD_REPORT_MAX_AGE_D:
        return DEFAULT_AD_RATE, f"ads report {age_d:.0f}d old"
    lines = open(path, encoding="utf-8-sig", errors="ignore").read().split("\n")
    hidx = next((i for i, ln in enumerate(lines) if "Ad fees" in ln), 0)
    fees = sales = 0.0
    for r in csv.DictReader(io.StringIO("\n".join(lines[hidx:]))):
        fees += _money(r.get("Ad fees"))
        sales += _money(r.get("Total Promoted Listings Sales"))
    if sales <= 0 or fees <= 0:
        return DEFAULT_AD_RATE, "ads report has no sales"
    return fees / sales, os.path.basename(path)


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def realized_sales(token, days, ad_rate=0.0):
    """Realized net profit per sale over the last `days`. `net` is after the
    final value fee; `net_ads` additionally subtracts ad_rate * revenue."""
    start_ts = int((datetime.now() - timedelta(days=days)).timestamp())
    orders = fetch_orders_until(token, start_ts)
    rows = []
    for o in orders:
        if (o.get("created_time") or 0) < start_ts or is_cancelled(o):
            continue
        revenue = (o.get("amount_paid") or 0) / 100.0
        cost, src, _note = cost_of(o)
        if src == "refunded" or revenue <= 0:   # reversed sale / reshipment
            continue
        if src == "none":                        # unknown cost -> can't judge
            continue
        fees = o.get("destination_fees")
        fees = fees / 100.0 if fees else revenue * 0.13
        # Subtract supplier cost we already got back. Without this a refunded
        # order books its full cost as a loss and ratchets the margin floor on
        # money we were repaid (97mbamsu: -$18.36 booked, real loss $3.42).
        rec = recovered_cost(o)
        net = revenue - (cost - rec) + 0.0 - fees
        ad = revenue * ad_rate
        rows.append({"id": o.get("id"), "revenue": revenue, "cost": cost,
                     "recovered": rec, "fees": fees, "ad": ad, "net": net,
                     "net_ads": net - ad, "ts": o.get("created_time"),
                     # A reversed sale is not a pricing signal -- see pricing_floor.
                     "reversed": is_sale_reversed(o, revenue, cost)})
    return rows


def raise_floors(token, points):
    """Raise sales_ranges[0].margin_percent by `points` for each SOURCE, capped."""
    pricer = get_account(token)["pricer"]
    backup_pricer(pricer)
    changed = []
    for name in SOURCES:
        cfg = pricer.get(name)
        if not isinstance(cfg, dict):
            continue
        sr = cfg.get("sales_ranges") or [{}]
        old = float(sr[0].get("margin_percent", 0)) * 100
        # The never-lose floor is the single authority on the lower bound: a
        # ratchet may go above it, never below. See pricing_floor.py.
        floor_pts = floor_margin_pct() * 100
        new = min(max(old + points, floor_pts), MAX_MARGIN_PCT)
        if new > old:
            sr[0]["margin_percent"] = round(new / 100.0, 4)
            cfg["sales_ranges"] = sr
            cfg["enable_sales_ranges"] = True
            changed.append((name, old, new))
    if changed:
        put_pricer(token, pricer)
    return changed


def main():
    ap = argparse.ArgumentParser(description="PriceYak profitability guard")
    ap.add_argument("--days", type=int, default=WINDOW_DAYS)
    ap.add_argument("--apply", action="store_true", help="Raise the floor if losing money (default: report only)")
    ap.add_argument("--notify-ok", action="store_true", help="Also push a notification when everything is healthy")
    args = ap.parse_args()

    ad_rate, ad_src = effective_ad_rate()
    try:
        token = py_login()
        rows = realized_sales(token, args.days, ad_rate)
    except Exception as e:
        log.error(f"Guard could not read PriceYak: {e}")
        notify.send("Margin guard FAILED", f"Could not read PriceYak sales: {e}", priority="high", tags="warning")
        sys.exit(1)

    # Split pricing losses from reversed sales FIRST, then measure. A reversed sale
    # (buyer refunded, e.g. the B000ARPVO8 "10 Pack" that ships 1) cannot be fixed
    # by any price, so it must not drive the margin ratchet -- it is reported, not
    # acted on, and it is excluded from every aggregate below so the headline and
    # the alert cannot disagree.
    reversals = [r for r in rows if r.get("reversed")]
    priced = [r for r in rows if not r.get("reversed")]
    losses = [r for r in priced if r["net_ads"] < 0]
    n = len(priced)
    total_rev = sum(r["revenue"] for r in priced)
    total_net = sum(r["net"] for r in priced)            # after final value fee
    total_net_ads = sum(r["net_ads"] for r in priced)    # ... and after ad fee
    margin_pct = (total_net / total_rev * 100) if total_rev else 0.0
    margin_ads_pct = (total_net_ads / total_rev * 100) if total_rev else 0.0

    log.info(f"window {args.days}d: {n} sales, net ${total_net:.2f} on ${total_rev:.2f} ({margin_pct:.1f}%); "
             f"after {100*ad_rate:.1f}% ads ({ad_src}): ${total_net_ads:.2f} ({margin_ads_pct:.1f}%), "
             f"{len(losses)} loss sales")
    if reversals:
        log.info("  %d reversed sale(s) EXCLUDED from the pricing signal "
                 "(buyer refunded; no price prevents these):", len(reversals))
        for r in reversals:
            log.info("    REVERSAL %s: rev $%.2f cost $%.2f recovered $%.2f -> net $%.2f",
                     r["id"], r["revenue"], r["cost"], r.get("recovered", 0.0), r["net_ads"])
    for r in losses:
        log.info(f"  LOSS {r['id']}: rev ${r['revenue']:.2f} - cost ${r['cost']:.2f} "
                 f"- fees ${r['fees']:.2f} - ads ${r['ad']:.2f} = ${r['net_ads']:.2f}")

    # Every route to a store-wide raise now passes the same sample gate.
    #
    # The 2026-11-05 fix gated only the net-% route. On 2026-11-07 a standalone
    # guard run logged "raise suppressed ... sample too thin" for that route and
    # then raised anyway on the SAME 2-sale window, because the loss-count and
    # negative-net routes sat ungated on the next line: amazon 20.7 -> 23.7,
    # walmart 0.24 -> 0.27. Two money-losing sales out of two total sales is not
    # evidence about 4,000 listings, whichever predicate notices it.
    sample_ok = n >= MIN_SALES_FOR_PCT and total_rev >= MIN_REV_FOR_PCT

    under_net = margin_ads_pct < MIN_NET_PCT
    loss_count = len(losses) >= MIN_LOSS_SALES
    net_negative = total_net_ads < 0
    thin = under_net and sample_ok

    triggers = [name for name, fired in (
        ("net-%% under %.0f%%" % MIN_NET_PCT, under_net),
        ("%d+ loss sales" % MIN_LOSS_SALES, loss_count),
        ("negative net after ads", net_negative),
    ) if fired]

    if triggers and not sample_ok:
        log.info(
            "raise suppressed [%s]: only %d sale(s) / $%.2f revenue in the %dd window "
            "(need >=%d sales AND >=$%.0f) -- sample too thin to move store-wide pricing",
            ", ".join(triggers), n, total_rev, args.days,
            MIN_SALES_FOR_PCT, MIN_REV_FOR_PCT,
        )

    losing_money = bool(triggers) and sample_ok
    summary = (f"{n} sales / {args.days}d: net ${total_net_ads:.2f} after ads ({margin_ads_pct:.1f}%; "
               f"{margin_pct:.1f}% before), {len(losses)} at a loss"
               + (f"; UNDER {MIN_NET_PCT:.0f}% floor" if thin else ""))

    if not losing_money:
        log.info("Healthy -- no action.")
        if args.notify_ok:
            notify.send(f"Profitability {args.days}d: +{margin_ads_pct:.0f}% after ads", summary, tags="white_check_mark")
        return

    # We're losing money. Decide whether to raise (cooldown-gated).
    state = load_state()
    last = state.get("last_raise")
    in_cooldown = False
    if last:
        try:
            in_cooldown = datetime.now() - datetime.fromisoformat(last) < timedelta(days=COOLDOWN_DAYS)
        except Exception:
            in_cooldown = False

    if not args.apply:
        notify.send("Margin guard: LOSSES (report-only)",
                    summary + "\nRun with --apply to raise the floor.", priority="high", tags="warning")
        log.info("Losing money but --apply not set; no change.")
        return

    if in_cooldown:
        notify.send("Margin guard: still losing money",
                    summary + f"\nAlready raised within {COOLDOWN_DAYS}d; not raising again yet.",
                    priority="high", tags="warning")
        log.info("In cooldown; not raising again.")
        return

    changed = raise_floors(token, STEP_POINTS)
    if changed:
        detail = "; ".join(f"{name} {old:.0f}%->{new:.0f}%" for name, old, new in changed)
        state["last_raise"] = datetime.now().isoformat()
        state["last_summary"] = summary
        save_state(state)
        log.info(f"Raised floors: {detail}")
        notify.send("Margin guard RAISED prices",
                    summary + f"\nRaised slow-mover floor: {detail}", priority="high", tags="chart_with_upwards_trend")
    else:
        notify.send("Margin guard: at cap",
                    summary + f"\nFloor already at {MAX_MARGIN_PCT:.0f}% cap; not raising. Review pricing.",
                    priority="high", tags="warning")
        log.info("Floors already at cap; no change.")


if __name__ == "__main__":
    main()

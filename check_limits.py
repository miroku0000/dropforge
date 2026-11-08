"""
Listing controller: check where we are vs. our store target and eBay's monthly
limit, then tune the listing knobs (listing_config.bat) for the next airotate run
-- and delete back under if we overshot. Push a digest via notify.py.

Run order:
  * airotate (morning) calls  `python check_limits.py --snapshot`  at the start
    to record the active-listing count, so we can measure net growth.
  * a scheduled task ~6h later runs  `python check_limits.py`  to assess and tune.

Knobs (listing_config.bat), consumed by airotate:
  MAX_URLS      scrape subset per run (main throttle on new listings)
  RELIST_MAX    proven sellers relisted per run
  MAX_LISTINGS  target store size (your cap; never exceed)
  DELETE_MAX    low performers culled per run

Constraint: never exceed MAX_LISTINGS; if over, delete down to it. Also throttle
if eBay's monthly headroom (items / $) runs low.
"""

import os
import re
import sys
import json
import subprocess
import argparse
import logging
from datetime import datetime

import requests
from refresh_transactions import PY_ACCOUNT_ID, PY_API_KEY
from notify import send

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
                    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"), logging.StreamHandler()])
log = logging.getLogger(__name__)

CONFIG = "listing_config.bat"
STATE = "listing_state.json"
KNOBS = ("PLAN_LIMIT", "MAX_LISTINGS", "MAX_URLS", "RELIST_MAX", "DELETE_MAX", "MIN_PRICE",
         "MAX_PRICE", "PAUSE_SCRAPE", "PAUSE_UNTIL_REPRICE")
# Knobs this controller never tunes but MUST carry through a rewrite. A knob
# missing from KNOBS used to be silently dropped by write_config(), which left
# airotate passing an empty --max-price and crashed the scrape step (Sep 2026).
KNOB_DEFAULTS = {"MAX_PRICE": 150, "PAUSE_SCRAPE": 0, "PAUSE_UNTIL_REPRICE": 0}
KNOB_COMMENTS = {
    "MAX_PRICE": ["REM Upper price bound for new scraping. Store is bound by eBay's ~$484,882 total-",
                  "REM listed-value limit, so cheaper items = more listings under the same cap.",
                  "REM $150 keeps new inventory in the cap-efficient band (~$97 avg fills the 5000 plan)."],
    "PAUSE_SCRAPE": ["REM 1 = airotate skips relist + scrape (set automatically while eBay $ headroom is",
                     "REM inside the reserve; PriceYak cannot raise any price without headroom)."],
    "PAUSE_UNTIL_REPRICE": [
        "REM MANUAL HOLD. 1 = keep PAUSE_SCRAPE pinned at 1 regardless of headroom, so the",
        "REM pricing-floor reprice can finish before new inventory competes for the cap.",
        "REM Set 2026-10-21 (Randy): floor margin 20.7% (commit a4dab5c) needs the catalogue",
        "REM to reprice +16.1%; at 3,303 listings that is $416,465 -> $483,678 projected against",
        "REM $483,882 usable, a $204 cushion. ~143 new listings/run would re-breach it and",
        "REM strand part of the catalogue below floor (still losing ~$1.50-3.00 a sale).",
        "REM Honoured BEFORE the headroom auto-resume branch -- a plain PAUSE_SCRAPE=1 does NOT",
        "REM hold, because headroom ($63.8k) is far above RESUME_AMOUNT and would flip it back.",
        "REM Clear to 0 when the reprice completes (see reprice_hold_state.json)."],
}
PLAN_BUFFER = 20   # keep the target this far under the PriceYak plan ceiling
URLS_MIN, URLS_MAX = 300, 3000
EBAY_QTY_FLOOR, EBAY_AMT_FLOOR = 800, 5000   # throttle below these monthly remainders
RESERVE_AMOUNT = 6000   # keep >= this much eBay $ headroom untouched so PriceYak can still
                        # revise prices UPWARD (an upward revise needs room under the selling
                        # limit); our own listing/growth automation must never consume it.
                        # $1,000 proved too thin: 2026-09-21 headroom hit $7.93 and every
                        # upward revise (cost pass-through, optimizer raises) was blocked.
RESUME_AMOUNT = 2 * RESERVE_AMOUNT   # un-pause listing only once real room exists again
# $-cap sizing of the scrape. The store is bound by eBay's total-listed-value
# limit, not by the listing count, so MAX_URLS must never exceed what the
# usable $ headroom can actually absorb. Observed yields (airotate logs, Sep 2026):
# ~15 ASINs extracted per scrape URL, ~30% of PriceYak listing attempts succeed.
ASINS_PER_URL = 15
LIST_SUCCESS_RATE = 0.30


def parse_config():
    cfg = {}
    with open(CONFIG) as f:
        for line in f:
            m = re.match(r"\s*set\s+(\w+)=(.+?)\s*$", line, re.I)
            if m:
                try:
                    cfg[m.group(1).upper()] = int(m.group(2))
                except ValueError:
                    cfg[m.group(1).upper()] = m.group(2)
    for k, v in KNOB_DEFAULTS.items():
        cfg.setdefault(k, v)
    return cfg


def write_config(cfg):
    lines = ["@echo off",
             "REM Tunable listing knobs -- auto-adjusted by check_limits.py based on headroom.",
             "REM Edit MAX_LISTINGS to set your target store size; the rest self-tune."]
    for k in KNOBS:
        lines += KNOB_COMMENTS.get(k, [])
        lines.append(f"set {k}={cfg.get(k, KNOB_DEFAULTS.get(k, ''))}")
    missing = [k for k in KNOBS if k not in cfg and k not in KNOB_DEFAULTS]
    if missing:
        raise RuntimeError(f"refusing to write {CONFIG}: no value for {missing}")
    with open(CONFIG, "w") as f:
        f.write("\n".join(lines) + "\n")


def get_ebay_headroom(timeout=90):
    """eBay monthly headroom (items, $) via ebay_limits.py in a SUBPROCESS so a
    slow/hanging OAuth refresh can't block this controller. Returns (None, None)
    on failure -- eBay isn't the binding constraint (the PriceYak plan is)."""
    try:
        out = subprocess.run([sys.executable, "ebay_limits.py"],
                             capture_output=True, text=True, timeout=timeout)
        m = re.search(r"([\d]+) items, \$([\d,.]+)", out.stdout)
        if m:
            return int(m.group(1)), float(m.group(2).replace(",", ""))
        log.warning("eBay headroom unavailable (no parse): " + (out.stdout or out.stderr)[:80])
    except Exception as e:
        log.warning(f"eBay headroom unavailable ({str(e)[:50]})")
    return None, None


def active_count():
    tok = requests.post(f"https://www.priceyak.com/v0/account/{PY_ACCOUNT_ID}/api_login",
                        json={"api_key": PY_API_KEY}, timeout=30).json()["token"]
    r = requests.get(f"https://www.priceyak.com/v0/account/{PY_ACCOUNT_ID}/listings"
                     "?count=1&include_inactive=false&accurate_count=true",
                     headers={"Authorization": "Bearer " + tok, "Accept": "*/*"}, timeout=60).json()
    return r.get("total_count", 0)


def mean_listing_price():
    """Real mean price of the ACTIVE book, in dollars, or None if unavailable.

    The $-cap budget used to assume (MIN_PRICE + MAX_PRICE) / 2 -- the midpoint of
    the scrape band. That is what we intend NEW listings to cost, not what the book
    actually holds: on 2026-11-08 the band midpoint said $100 while the measured
    mean was $133.84, so the budget overstated capacity by ~34% and the controller
    kept spending headroom faster than it predicted. Measure it instead.
    """
    try:
        tok = requests.post(f"https://www.priceyak.com/v0/account/{PY_ACCOUNT_ID}/api_login",
                            json={"api_key": PY_API_KEY}, timeout=30).json()["token"]
        hdr = {"Authorization": "Bearer " + tok, "Accept": "*/*"}
        total = n = 0
        off = 0
        while off < 20000:
            r = requests.get(f"https://www.priceyak.com/v0/account/{PY_ACCOUNT_ID}/listings",
                             headers=hdr, params={"count": 200, "offset": off}, timeout=90)
            if r.status_code != 200 or not r.text.strip().startswith("{"):
                return None
            rows = r.json().get("data", [])
            if not rows:
                break
            for x in rows:
                if x.get("active") and x.get("price"):
                    total += x["price"]
                    n += 1
            off += 200
        return (total / 100.0 / n) if n else None
    except Exception:
        return None


def load_state():
    return json.load(open(STATE)) if os.path.exists(STATE) else {}


def save_state(s):
    json.dump(s, open(STATE, "w"), indent=2)


def _clamp(v, lo, hi):
    return max(lo, min(hi, int(v)))


def main():
    ap = argparse.ArgumentParser(description="Listing limit controller")
    ap.add_argument("--snapshot", action="store_true", help="Record current active count (call at airotate start)")
    ap.add_argument("--dry-run", action="store_true", help="Compute + report, but don't write config or delete")
    args = ap.parse_args()

    active = active_count()
    state = load_state()
    now = datetime.now().isoformat(timespec="minutes")

    if args.snapshot:
        state["airotate"] = {"count": active, "time": now}
        save_state(state)
        log.info(f"snapshot: {active} active listings at {now}")
        return

    cfg = parse_config()
    qty_rem, amt_rem = get_ebay_headroom()
    target = cfg["MAX_LISTINGS"]
    gap = target - active
    am = state.get("airotate", {})
    net = (active - am["count"]) if am.get("count") is not None else None

    new = dict(cfg)
    actions = []

    # Dollar headroom we're allowed to consume with NEW listings: always hold
    # RESERVE_AMOUNT back so PriceYak can still revise prices upward.
    usable_amt = (amt_rem - RESERVE_AMOUNT) if amt_rem is not None else None

    if active > target:                                    # overshot -> delete back under
        over = active - target
        actions.append(f"OVER target by {over} -> deleting down to {target}")
        if not args.dry_run:
            subprocess.run([sys.executable, "ai_ebay_enforce_max_listings.py", str(target)])
        new["MAX_URLS"] = _clamp(cfg["MAX_URLS"] * 0.7, URLS_MIN, URLS_MAX)
    elif amt_rem is not None and amt_rem <= RESERVE_AMOUNT:  # into the reserve -> stop listing
        new["MAX_URLS"] = URLS_MIN
        new["PAUSE_SCRAPE"] = 1
        actions.append(f"eBay $ headroom ${amt_rem:,.0f} <= ${RESERVE_AMOUNT} reserve -> "
                       "PAUSE_SCRAPE=1: airotate skips relist + scrape until headroom recovers "
                       f"(> ${RESUME_AMOUNT:,})")
    elif qty_rem is not None and (qty_rem < EBAY_QTY_FLOOR or usable_amt < EBAY_AMT_FLOOR):
        new["MAX_URLS"] = _clamp(cfg["MAX_URLS"] * 0.5, URLS_MIN, URLS_MAX)
        actions.append("eBay monthly headroom low -> throttling scrape")
    else:                                                  # under target -> scale to the gap
        if gap > 600:
            new["MAX_URLS"] = _clamp(cfg["MAX_URLS"] * 1.4, URLS_MIN, URLS_MAX)
            actions.append(f"gap {gap} large -> more scraping")
        elif gap < 150:
            new["MAX_URLS"] = _clamp(cfg["MAX_URLS"] * 0.7, URLS_MIN, URLS_MAX)
            actions.append(f"gap {gap} small -> easing scraping")
        # pinned at target with eBay room -> grow target, but never past the
        # PriceYak plan ceiling (PLAN_LIMIT - buffer).
        ceiling = cfg.get("PLAN_LIMIT", target) - PLAN_BUFFER
        if (active >= target * 0.98 and (qty_rem is None or qty_rem > 2000)
                and (usable_amt is None or usable_amt > EBAY_AMT_FLOOR) and target < ceiling):
            new["MAX_LISTINGS"] = min(target + 300, ceiling)
            actions.append(f"store pinned; raising target to {new['MAX_LISTINGS']} (plan ceiling {ceiling})")

    # MANUAL HOLD -- checked BEFORE the headroom auto-resume below. Without this a
    # plain PAUSE_SCRAPE=1 is undone on the next run: headroom sits far above
    # RESUME_AMOUNT, so the resume branch fires and listing restarts mid-reprice.
    hold = int(cfg.get("PAUSE_UNTIL_REPRICE", 0) or 0) == 1
    if hold:
        new["PAUSE_SCRAPE"] = 1
        new["MAX_URLS"] = URLS_MIN
        actions.append("PAUSE_UNTIL_REPRICE=1 manual hold -> PAUSE_SCRAPE pinned at 1 "
                       f"(headroom ${amt_rem:,.0f} would otherwise auto-resume); "
                       "clear the hold when the pricing-floor reprice completes")
    elif amt_rem is not None and int(cfg.get("PAUSE_SCRAPE", 0) or 0) == 1 and amt_rem > RESUME_AMOUNT:
        new["PAUSE_SCRAPE"] = 0
        actions.append(f"eBay $ headroom ${amt_rem:,.0f} > ${RESUME_AMOUNT:,} -> PAUSE_SCRAPE=0: listing resumes")

    # $-cap bound: however large the count gap, only list what the usable $
    # headroom can hold. avg new-listing price ~ midpoint of the scrape band.
    dollar_line = ""
    if usable_amt is not None:
        measured = mean_listing_price()
        if measured:
            avg_price, avg_src = measured, "measured"
        else:
            avg_price = (float(cfg.get("MIN_PRICE", 50)) + float(cfg.get("MAX_PRICE", 150))) / 2.0
            avg_src = "band midpoint (measure failed)"
        listings_budget = max(0.0, usable_amt) / avg_price
        urls_budget = listings_budget / (ASINS_PER_URL * LIST_SUCCESS_RATE)
        dollar_line = (f"$-bound: ${max(0.0, usable_amt):,.0f} usable / ${avg_price:.0f} avg "
                       f"({avg_src}) = ~{listings_budget:.0f} listings = ~{urls_budget:.0f} URLs")
        bound = _clamp(urls_budget, URLS_MIN, URLS_MAX)
        if new["MAX_URLS"] > bound:
            actions.append(f"$-cap bound -> MAX_URLS capped at {bound} (was heading to {new['MAX_URLS']})")
            new["MAX_URLS"] = bound

    if not actions:
        actions.append("steady -- no change")

    state["check"] = {"count": active, "time": now, "net_since_airotate": net}
    if not args.dry_run:
        write_config(new)
        save_state(state)

    netstr = f"{net:+d}" if net is not None else "n/a"
    ebay_line = (f"eBay monthly headroom: {qty_rem} items, ${amt_rem:,.0f} "
                 f"(${RESERVE_AMOUNT} reserved -> ${usable_amt:,.0f} usable for new listings)"
                 if qty_rem is not None else "eBay monthly headroom: unavailable")
    lines = [
        f"active {active} / target {target} (gap {gap}); net since airotate {netstr}",
        ebay_line,
    ] + ([dollar_line] if dollar_line else []) + [
        "actions: " + "; ".join(actions),
        f"next-run knobs: MAX_URLS {cfg['MAX_URLS']}->{new['MAX_URLS']}, "
        f"target {cfg['MAX_LISTINGS']}->{new['MAX_LISTINGS']}",
    ]
    body = "\n".join(lines)
    print("=" * 60 + "\n" + body + "\n" + "=" * 60)
    prio = "high" if active > target else "default"
    title = "listing check"
    if amt_rem is not None and amt_rem <= RESERVE_AMOUNT:
        # Not a volume problem, a pricing one: PriceYak cannot raise ANY price
        # (cost pass-through, optimizer raises) until headroom exists again.
        prio, title = "urgent", f"eBay $ headroom ${amt_rem:,.0f}: PriceYak cannot raise prices"
    if not args.dry_run:
        send(title, body, priority=prio, tags="bar_chart" if prio != "urgent" else "rotating_light")


if __name__ == "__main__":
    main()

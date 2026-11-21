"""
One store-wide change at a time.

test_plan.json names the change being tested, the day it can be read, and the
levers that must not move until then. airotate asks before each automatic tuner:

    python test_hold.py ad_cap
    if errorlevel 1 ( ...run it report-only... ) else ( ...run it normally... )

Exit 1 = the lever is frozen. It stays frozen after read_on until the plan is advanced,
so the next change never starts by itself. Exit 0 = free (also when the plan is missing or
unreadable -- a broken plan file must not silently freeze the store's tuners).

Levers: ad_cap (ai_ebay_adrate_controller), pricing_rules (ai_priceyak_pricing_rules),
        margin_guard (priceyak_margin_guard -- still alerts on losses when frozen),
        sourcing_weights (weighted URL draw in scrape_amazon_incremental).

    python test_hold.py            # show the plan
"""

import os
import sys
import json
import datetime

PLAN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_plan.json")


def current():
    """(plan entry, days in, days left) for the running test, or (None, 0, 0)."""
    try:
        cur = json.load(open(PLAN, encoding="utf-8"))["current"]
        start = datetime.date.fromisoformat(cur["started"])
        end = datetime.date.fromisoformat(cur["read_on"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, 0, 0
    today = datetime.date.today()
    if today >= end:
        return cur, (today - start).days, 0
    return cur, (today - start).days, (end - today).days


def frozen(lever):
    cur, _, left = current()
    # Stays frozen past read_on until the plan is advanced: otherwise the next change
    # in the queue would switch itself on, unannounced, the day this one ends.
    return bool(cur) and lever in (cur.get("frozen") or [])


def status_line():
    """One line for the daily digest; never raises."""
    try:
        cur, day, left = current()
        if not cur:
            return "Test: (no test plan)"
        if left <= 0:
            return "Test: %s -- READY TO READ (started %s) -- record the result and start the next test in test_plan.json; still frozen: %s" % (
                cur["change"], cur["started"][5:], ", ".join(cur.get("frozen") or []) or "nothing")
        return "Test: %s -- day %d, read on %s; frozen: %s" % (
            cur["change"], day, cur["read_on"][5:], ", ".join(cur.get("frozen") or []) or "nothing")
    except Exception as e:
        return "Test: (unavailable: %s)" % str(e)[:50]


if __name__ == "__main__":
    if len(sys.argv) > 1:
        held = frozen(sys.argv[1])
        if held:
            cur, _, _ = current()
            print("[TEST HOLD] %s is frozen while '%s' is being measured (read on %s)" % (
                sys.argv[1], cur["change"], cur["read_on"]))
        sys.exit(1 if held else 0)
    print(status_line())
    try:
        plan = json.load(open(PLAN, encoding="utf-8"))
        for i, q in enumerate(plan.get("queue") or [], 1):
            print("  next %d: %s" % (i, q["change"]))
        for r in plan.get("running_alongside") or []:
            print("  alongside: %s" % r)
    except (OSError, ValueError):
        pass

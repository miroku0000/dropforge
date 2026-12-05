# -*- coding: utf-8 -*-
"""Keep listing volume inside the zero-insertion-fee allowance.

Why this exists: the store has three limits, and check_limits.py only knew two.
It tunes MAX_URLS against the quantity limit and the dollar limit, with a floor
of URLS_MIN=300 -- so even at its most conservative it could not reduce
insertion consumption. Meanwhile the Store subscription's monthly zero-insertion
-fee allowance was running 56% over (503/day against a sustainable 323 on
2026-12-03), heading for roughly 5,583 billable insertions at $0.10 each.

This measures rather than assumes. Each run snapshots eBay's own counter to
data/insertion_history.jsonl; the burn rate comes from the difference between
snapshots, not from a model of the pipeline. That matters because the pipeline's
own numbers do not explain the counter: PriceYak reports ~344 successful
listings a day while the counter moves ~503, and listings in eBay's "select
categories" may draw a separate 50,000/month pool rather than this one. A
measured burn is right whichever of those is true.

Usage:
    python insertion_guard.py                # measure + report
    python insertion_guard.py --apply        # also throttle listing_config.bat
"""

import os
import re
import sys
import json
import argparse
import logging
import datetime

import ebay_limits_hub as HUB

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
HISTORY = os.path.join(DATA, "insertion_history.jsonl")
CONFIG = "listing_config.bat"

# Below this the store stops breathing; we would rather report a breach than
# throttle sourcing to nothing.
URLS_FLOOR, URLS_CEIL = 60, 3000
RELIST_FLOOR, RELIST_CEIL = 20, 300
# Leave a little of the allowance unspent: the counter is read once a day and
# the day is not over when we read it.
SAFETY = 0.95

log = logging.getLogger("insertion_guard")


def snapshot(hub=None, today=None, path=HISTORY):
    """Append today's counter reading and return it."""
    hub = hub or HUB.read()
    today = today or datetime.date.today()
    row = {"date": today.isoformat(), "used": hub["used"], "left": hub["left"],
           "total": hub["total"],
           "period_start": hub["start"].isoformat() if hub.get("start") else None,
           "period_end": hub["end"].isoformat() if hub.get("end") else None}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as e:
        log.warning("could not append %s: %s", path, e)
    return row


def load_history(path=HISTORY):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        pass
    except OSError:
        pass
    return rows


def measured_burn(history, period_start=None):
    """Insertions/day from consecutive snapshots in the SAME period.

    Returns None when there is not yet a second reading -- the caller must fall
    back to the period average rather than invent a number. A counter that went
    DOWN means the period rolled over, so that pair is skipped.
    """
    rows = [r for r in history
            if not period_start or r.get("period_start") == period_start]
    if len(rows) < 2:
        return None
    a, b = rows[-2], rows[-1]
    try:
        d0 = datetime.date.fromisoformat(a["date"])
        d1 = datetime.date.fromisoformat(b["date"])
    except (KeyError, ValueError):
        return None
    days = (d1 - d0).days
    delta = b["used"] - a["used"]
    if days <= 0 or delta < 0:
        return None
    return delta / days


def budget(hub, today=None, safety=SAFETY):
    """Insertions/day we may still spend to finish the period inside the allowance."""
    today = today or datetime.date.today()
    end = hub.get("end")
    if not end:
        return None
    days_left = max((end - today).days, 1)
    return (hub["left"] * safety) / days_left


def plan(hub, history=None, today=None, cfg=None):
    """What to set, and why. Pure -- no file writes, so it is testable."""
    today = today or datetime.date.today()
    cfg = cfg or parse_config()
    b = budget(hub, today)
    burn = measured_burn(history or [],
                         hub["start"].isoformat() if hub.get("start") else None)
    source = "measured"
    if burn is None:
        # No second reading yet: the period-to-date average is the best we have.
        burn = hub.get("burn_per_day")
        source = "period average"
    out = {"budget_per_day": b, "burn_per_day": burn, "burn_source": source,
           "left": hub["left"], "used": hub["used"]}
    # `not burn` also fired on a MEASURED 0.0/day -- a real, informative
    # reading (the counter genuinely did not move) -- and reported "insufficient
    # data", so the guard neither relaxed nor throttled and a manual MAX_URLS
    # stayed frozen. Only a missing value is missing data.
    if b is None or burn is None:
        out["action"] = "insufficient data"
        return out
    if burn <= 0:
        # Nothing is being consumed: the allowance cannot be breached, so there
        # is nothing to throttle. Leave volume to check_limits.
        out["action"] = "ok"
        out["MAX_URLS"] = cfg.get("MAX_URLS")
        out["RELIST_MAX"] = cfg.get("RELIST_MAX")
        out["ratio"] = None
        return out
    ratio = b / burn
    out["ratio"] = ratio
    # Only ever throttle on this signal; raising volume is check_limits' job,
    # since it is the one that knows about the dollar and quantity limits.
    if ratio >= 1.0:
        out["action"] = "ok"
        out["MAX_URLS"] = cfg.get("MAX_URLS")
        out["RELIST_MAX"] = cfg.get("RELIST_MAX")
        return out
    out["action"] = "throttle"
    out["MAX_URLS"] = int(max(URLS_FLOOR, min(URLS_CEIL, round(cfg.get("MAX_URLS", 300) * ratio))))
    out["RELIST_MAX"] = int(max(RELIST_FLOOR, min(RELIST_CEIL, round(cfg.get("RELIST_MAX", 100) * ratio))))
    out["at_floor"] = out["MAX_URLS"] <= URLS_FLOOR
    return out


def parse_config(path=CONFIG):
    cfg = {}
    try:
        with open(path) as f:
            for line in f:
                m = re.match(r"\s*set\s+(\w+)=(.+?)\s*$", line, re.I)
                if m:
                    try:
                        cfg[m.group(1).upper()] = int(m.group(2))
                    except ValueError:
                        cfg[m.group(1).upper()] = m.group(2)
    except OSError:
        pass
    return cfg


def apply_config(changes, path=CONFIG):
    """Rewrite only the knobs we own, line by line, leaving the rest untouched.

    Deliberately not check_limits.write_config(): that rebuilds the whole file
    from its KNOBS tuple, and a knob missing from the tuple has been silently
    dropped before.
    """
    with open(path) as f:
        lines = f.read().splitlines()
    done = set()
    for i, line in enumerate(lines):
        m = re.match(r"(\s*set\s+)(\w+)(=)(.*)$", line, re.I)
        if m and m.group(2).upper() in changes:
            k = m.group(2).upper()
            lines[i] = "%s%s=%s" % (m.group(1), m.group(2), changes[k])
            done.add(k)
    missing = set(changes) - done
    if missing:
        raise RuntimeError("knob(s) not present in %s: %s" % (path, sorted(missing)))
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return sorted(done)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Throttle listing volume to the insertion allowance")
    ap.add_argument("--apply", action="store_true", help="write listing_config.bat")
    ap.add_argument("--no-snapshot", action="store_true", help="do not append to history")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    # One page fetch, both parses. The first cut of this called HUB.read() and
    # then re-fetched the same page for the insertion block -- two full loads of
    # /sh/ovw per run for data that arrives in one.
    body = fetch_overview()
    ins = HUB.parse_insertions(body)
    if not args.no_snapshot:
        snapshot(ins)
    p = plan(ins, load_history())
    print("allowance : %d used / %d left of %d  (%s .. %s)"
          % (ins["used"], ins["left"], ins["total"], ins.get("start"), ins.get("end")))
    print("burn      : %.1f/day (%s)" % (p["burn_per_day"] or 0, p["burn_source"]))
    print("budget    : %.1f/day to finish inside the allowance" % (p["budget_per_day"] or 0))
    print("action    : %s" % p["action"])
    if p["action"] == "throttle":
        print("            MAX_URLS -> %s   RELIST_MAX -> %s  (x%.2f)"
              % (p["MAX_URLS"], p["RELIST_MAX"], p["ratio"]))
        if p.get("at_floor"):
            print("            AT FLOOR: throttling alone cannot close the gap.")
        if args.apply:
            changed = apply_config({"MAX_URLS": p["MAX_URLS"], "RELIST_MAX": p["RELIST_MAX"]})
            print("            wrote %s: %s" % (CONFIG, ", ".join(changed)))
        else:
            print("            (report only; pass --apply to write)")
    return 0


def fetch_overview():
    """Seller Hub Overview page text -- one fetch, reused for every parse."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp("http://127.0.0.1:19222")
        pg = b.contexts[0].new_page()
        try:
            pg.goto(HUB.OVW_URL, wait_until="domcontentloaded", timeout=90000)
            pg.wait_for_timeout(9000)
            return pg.inner_text("body")
        finally:
            pg.close()


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""
Title sweep: end + blacklist every LIVE listing the pre-submit title gate would
have refused.

The gate (title_gate.py) stops new products before they are submitted. This is its
safety net for listings that exist anyway: created before a rule was written,
submitted through a path that had no title, or re-titled afterwards. It reads
titles from PriceYak only -- no eBay calls, no quota -- so it covers the whole
store on every run and is cheap enough to run several times a day.

Classes acted on: pest, pest-wide, radio, banned (see title_gate.py). RF devices
are left to ai_ebay_fcc_guard.py, which can FIX a listing that has an FCC ID
instead of ending it.

Safety: a rule change that suddenly matches a large part of the store is treated
as a bug, not a finding. If more than --max listings match, nothing is ended and
the run pages instead.

Usage:
    python ai_ebay_title_sweep.py            # dry-run: report only
    python ai_ebay_title_sweep.py --apply    # end + blacklist
"""
import os
import sys
import csv
import json
import argparse
import datetime
import logging

import ai_ebay_pest_sweep as ps
import title_gate

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("title_sweep")

DATA_DIR = os.path.join("d:\\", "zikprocessor", "data")
LOG_FILE = os.path.join(DATA_DIR, "title_sweep_log.jsonl")
PEST_CLASSES = ("pest", "pest-wide")


def find(listings):
    """[{itemid, asin, cls, reason, price, orders, title}] for listings the gate refuses."""
    rows = []
    for L in listings:
        title = L.get("title") or ""
        reason = title_gate.why(title, rf=False)
        if not reason:
            continue
        rows.append({"itemid": str(L.get("itemid") or ""),
                     "asin": ((L.get("product") or {}).get("product_id") or "").upper(),
                     "cls": reason.split(":")[0], "reason": reason,
                     "price": (L.get("price") or 0) / 100.0,
                     "orders": L.get("order_count") or 0, "title": title})
    return [r for r in rows if r["itemid"]]


def main():
    ap = argparse.ArgumentParser(description="End + blacklist live listings the title gate refuses")
    ap.add_argument("--apply", action="store_true", help="End + blacklist (default: dry-run)")
    ap.add_argument("--max", type=int, default=120,
                    help="Refuse to act if more listings than this match (a rule bug, not a finding)")
    args = ap.parse_args()

    token = ps.py_login()
    listings = ps.active_listings(token)
    rows = find(listings)
    by = {}
    for r in rows:
        by[r["cls"]] = by.get(r["cls"], 0) + 1
    print("TITLE SWEEP  %d active | %d refused by the title gate %s" % (len(listings), len(rows), by or ""))
    for r in rows[:40]:
        print("  %-30s %s  %s" % (r["reason"][:30], r["itemid"], r["title"][:70]))
    if not rows:
        return 0

    os.makedirs(DATA_DIR, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    report = os.path.join(DATA_DIR, "title_sweep_%s.csv" % ts)
    with open(report, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["item_id", "asin", "class", "reason", "price", "orders", "title"])
        for r in rows:
            w.writerow([r["itemid"], r["asin"], r["cls"], r["reason"], "%.2f" % r["price"], r["orders"], r["title"]])
    print("report -> %s" % report)

    if len(rows) > args.max:
        msg = ("%d live listings match the title gate (limit %d). Nothing was ended -- check "
               "title_gate.py / pest_filter.py for a rule that is too broad. Report: %s"
               % (len(rows), args.max, report))
        log.error(msg)
        ps.notify_send("Title sweep refused to act", msg, priority="high")
        return 1
    if not args.apply:
        print("dry-run: nothing ended. Re-run with --apply.")
        return 0

    ids = [r["itemid"] for r in rows]
    asins = sorted({r["asin"] for r in rows if r["asin"]})
    code, text = ps.bulk_delist(token, ids)
    log.info("bulk_delist %d listing(s) -> HTTP %s %s", len(ids), code, text)
    bcode, btext = ps.blacklist_add(token, product_ids=asins)
    log.info("blacklist %d ASIN(s) -> HTTP %s %s", len(asins), bcode, btext)
    pest = sorted({r["asin"] for r in rows if r["asin"] and r["cls"] in PEST_CLASSES})
    added = ps.append_pest_asins(pest)
    log.info("pest_asins.txt += %d", len(added))
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(dict(r, ts=ts, delist_http=code, blacklist_http=bcode)) + "\n")
    freed = sum(r["price"] for r in rows)
    ps.notify_send("Title sweep: ended %d listing(s)" % len(ids),
                   "%s\nASINs blacklisted: %d. Listed value freed: $%.0f.\n%s" % (
                       ", ".join("%d %s" % (n, c) for c, n in sorted(by.items())), len(asins), freed,
                       "\n".join("%s  %s" % (r["reason"][:28], r["title"][:50]) for r in rows[:8])))
    return 0 if str(code).startswith("2") and str(bcode).startswith("2") else 1


if __name__ == "__main__":
    sys.exit(main())

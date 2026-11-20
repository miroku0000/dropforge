# -*- coding: utf-8 -*-
"""
Defect guard (airotate Step 0-DEF). READ-ONLY against eBay; it only alerts.

WHY
---
Seller level is decided by the transaction defect rate. Measured 2026-11-20
(projected December evaluation): 4 defects / 241 transactions = 1.66%.

    * Top Rated needs <= 0.5%  AND fewer than 4 defective transactions.
    * Below Standard starts above 2% with 5+ defective transactions.

With ~241 transactions a year, ONE more defect is 5/241 = 2.07% -> Below
Standard (search demotion, higher final-value fees). The four on the books:

    2026-04-22  seller cancel OUT_OF_STOCK_OR_CANNOT_FULFILL
    2026-09-07  seller cancel OUT_OF_STOCK_OR_CANNOT_FULFILL
    2026-09-15  seller cancel OUT_OF_STOCK_OR_CANNOT_FULFILL
    1 case eBay closed without seller resolution

Only two things create a defect, and both are avoidable:

  1. A buyer's item-not-received inquiry / return / case that eBay ends up
     deciding because we did not resolve it in time. Returns are already
     watched (Step 0-RET-*). Inquiries, escalated cases and buyer cancel
     requests were watched by nobody -- this script watches them and pages
     while there is still time to refund or answer.
  2. Cancelling an order ourselves as out of stock. Nothing in the pipeline
     does this; it is a manual click. Before clicking it: try the alt-source
     rescue (ai_alt_source_fulfillment.py), or message the buyer -- a
     cancellation the BUYER requests is not a defect. The 15 ADDRESS_ISSUES
     cancellations in the same window cost nothing, but that reason is only
     for real address problems.

USAGE
    python ai_ebay_defect_guard.py            # check + alert
    python ai_ebay_defect_guard.py --quiet    # check, print, never push
    python ai_ebay_defect_guard.py --ledger   # also list the past year's cancellations
"""
import sys
import json
import os
import argparse
from datetime import datetime, timedelta, timezone

import requests

from ebay_limits import _load_token

POST_ORDER = "https://api.ebay.com/post-order/v2/"
STANDARDS = ("https://api.ebay.com/sell/analytics/v1/seller_standards_profile/"
             "PROGRAM_US/PROJECTED")
STATE_FILE = os.path.join("..", "data", "defect_guard_state.json")

URGENT_HOURS = 48          # respond-by closer than this -> high-priority page
TOP_RATED_MAX_RATE = 0.5   # percent
BELOW_STD_RATE = 2.0       # percent
BELOW_STD_MIN_DEFECTS = 5  # eBay ignores the rate below this many defective txns
DEFECT_CANCEL_REASONS = ("OUT_OF_STOCK_OR_CANNOT_FULFILL",)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse(s):
    try:
        return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _pages(tok, path, key):
    """All rows of a post-order search. Returns (rows, ok)."""
    hdr = {"Authorization": "TOKEN " + tok, "Content-Type": "application/json",
           "X-EBAY-C-MARKETPLACE-ID": "EBAY_US", "Accept": "application/json"}
    rows, page = [], 1
    while True:
        try:
            r = requests.get("%s%s&limit=100&offset=%d" % (POST_ORDER, path, page),
                             headers=hdr, timeout=60)
        except Exception as e:
            print("  %s: request failed (%s)" % (path.split("?")[0], e))
            return rows, False
        if r.status_code != 200:
            print("  %s: HTTP %d %s" % (path.split("?")[0], r.status_code, r.text[:160]))
            return rows, False
        j = r.json()
        got = j.get(key) or []
        rows += got
        total_pages = (j.get("paginationOutput") or {}).get("totalPages", 1)
        if not got or page >= total_pages:
            return rows, True
        page += 1


def _is_open(status):
    return "CLOSED" not in (status or "").upper()


def open_items(tok, now):
    """Buyer disputes that are still open. Returns (items, all_ok)."""
    since = _iso(now - timedelta(days=120))
    until = _iso(now + timedelta(hours=1))
    items, all_ok = [], True

    rows, ok = _pages(tok, "inquiry/search?role=SELLER&inquiry_creation_date_range_from=%s"
                           "&inquiry_creation_date_range_to=%s" % (since, until), "members")
    all_ok &= ok
    for x in rows:
        if _is_open(x.get("inquiryStatusEnum")):
            items.append({"kind": "item-not-received inquiry", "id": x.get("inquiryId"),
                          "status": x.get("inquiryStatusEnum"), "buyer": x.get("buyer"),
                          "item": x.get("itemId"),
                          "amount": (x.get("claimAmount") or {}).get("value"),
                          "respond_by": (x.get("respondByDate") or {}).get("value")})

    rows, ok = _pages(tok, "casemanagement/search?case_creation_date_range_from=%s"
                           "&case_creation_date_range_to=%s" % (since, until), "members")
    all_ok &= ok
    for x in rows:
        if _is_open(x.get("caseStatusEnum")):
            items.append({"kind": "ESCALATED CASE", "id": x.get("caseId"),
                          "status": x.get("caseStatusEnum"), "buyer": x.get("buyer"),
                          "item": x.get("itemId"),
                          "amount": (x.get("claimAmount") or {}).get("value"),
                          "respond_by": (x.get("respondByDate") or {}).get("value")})

    rows, ok = _pages(tok, "cancellation/search?role=SELLER&creation_date_range_from=%s"
                           "&creation_date_range_to=%s" % (since, until), "cancellations")
    all_ok &= ok
    for x in rows:
        if x.get("requestorType") == "BUYER" and _is_open(x.get("cancelState")):
            items.append({"kind": "buyer cancel request", "id": x.get("cancelId"),
                          "status": x.get("cancelStatus"), "buyer": None,
                          "item": x.get("legacyOrderId"), "amount": None,
                          "respond_by": (x.get("sellerResponseDueDate") or {}).get("value")})
    return items, all_ok


def standards(tok):
    """Projected defect metrics: dict(defects, txns, rate, level) or None."""
    try:
        r = requests.get(STANDARDS, headers={"Authorization": "Bearer " + tok}, timeout=40)
        if r.status_code != 200:
            print("  seller standards: HTTP %d" % r.status_code)
            return None
        d = r.json()
    except Exception as e:
        print("  seller standards: %s" % e)
        return None
    out = {"level": d.get("standardsLevel"), "defects": None, "txns": None, "rate": None}
    for m in d.get("metrics") or []:
        v = m.get("value")
        if m.get("metricKey") == "DEFECTIVE_TRANSACTION_RATE" and isinstance(v, dict):
            out["defects"], out["txns"] = v.get("numerator"), v.get("denominator")
            out["rate"] = float(v.get("value") or 0)
        elif m.get("metricKey") == "DEFECTIVE_TRANSACTION_COUNT":
            out["defects"] = int(v)
        elif m.get("metricKey") == "MIN_TXN_COUNT" and out["txns"] is None:
            out["txns"] = int(v)
    if out["rate"] is None and out["defects"] is not None and out["txns"]:
        out["rate"] = 100.0 * out["defects"] / out["txns"]
    return out


def ledger(tok, now):
    rows, _ = _pages(tok, "cancellation/search?role=SELLER&creation_date_range_from=%s"
                          "&creation_date_range_to=%s"
                     % (_iso(now - timedelta(days=365)), _iso(now + timedelta(hours=1))),
                     "cancellations")
    print("\nCancellations, past 12 months (%d):" % len(rows))
    for x in rows:
        reason = x.get("cancelReason")
        flag = "  <-- DEFECT" if (x.get("requestorType") == "SELLER"
                                  and reason in DEFECT_CANCEL_REASONS) else ""
        print("  %s  %-16s %-6s %s%s" % ((x.get("cancelRequestDate") or {}).get("value", "")[:10],
                                         x.get("legacyOrderId"), x.get("requestorType"),
                                         reason, flag))


def _load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(st):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f)


def main():
    ap = argparse.ArgumentParser(description="Alert on open disputes before they become defects")
    ap.add_argument("--quiet", action="store_true", help="print only, never push")
    ap.add_argument("--ledger", action="store_true", help="list the past year's cancellations")
    a = ap.parse_args()

    now = datetime.now(timezone.utc)
    tok = _load_token()
    items, ok = open_items(tok, now)
    std = standards(tok)
    state = _load_state()

    lines, urgent = [], False
    for it in sorted(items, key=lambda i: i.get("respond_by") or "9"):
        due = _parse(it.get("respond_by") or "")
        hrs = (due - now).total_seconds() / 3600.0 if due else None
        if hrs is not None and hrs < URGENT_HOURS:
            urgent = True
        when = ("respond by %s (%s)" % (it["respond_by"][:10],
                                        "OVERDUE" if hrs < 0 else "%.0fh left" % hrs)
                if hrs is not None else "no deadline published")
        lines.append("%s %s [%s] item/order %s%s%s -- %s" % (
            it["kind"], it["id"], it["status"], it["item"],
            " buyer %s" % it["buyer"] if it.get("buyer") else "",
            " $%.2f" % it["amount"] if isinstance(it.get("amount"), (int, float)) else "",
            when))

    print("Defect guard %s" % now.strftime("%Y-%m-%d %H:%M UTC"))
    if std and std["defects"] is not None:
        to_below = max(BELOW_STD_MIN_DEFECTS - std["defects"], 0)
        print("  projected: %s defects / %s transactions = %.2f%%  (level %s)"
              % (std["defects"], std["txns"], std["rate"] or 0, std["level"]))
        print("  Top Rated needs <= %.1f%% and < 4 defects; Below Standard at > %.0f%% with >= %d."
              % (TOP_RATED_MAX_RATE, BELOW_STD_RATE, BELOW_STD_MIN_DEFECTS))
        if std["txns"]:
            worst = 100.0 * (std["defects"] + max(to_below, 1)) / std["txns"]
            print("  %d more defect(s) -> %d/%s = %.2f%%%s"
                  % (max(to_below, 1), std["defects"] + max(to_below, 1), std["txns"], worst,
                     "  => BELOW STANDARD" if worst > BELOW_STD_RATE else ""))
    print("  open disputes: %d%s" % (len(items), "" if ok else "  (one or more searches FAILED)"))
    for ln in lines:
        print("   - " + ln)
    if a.ledger:
        ledger(tok, now)

    if a.quiet:
        return 0

    from notify import send
    if lines:
        head = ("%d open dispute(s) -- resolve before eBay decides (each loss is a defect"
                % len(lines))
        if std and std["defects"] is not None:
            head += "; at %d now, Below Standard at %d" % (std["defects"], BELOW_STD_MIN_DEFECTS)
        send("eBay dispute needs action" + (" (URGENT)" if urgent else ""),
             head + ")\n" + "\n".join(lines),
             priority="urgent" if urgent else "high", tags="warning")
    prev = state.get("defects")
    if std and std["defects"] is not None:
        if prev is not None and std["defects"] > prev:
            send("eBay defect count rose: %d -> %d" % (prev, std["defects"]),
                 "Projected %d/%s = %.2f%%. Below Standard at %d defects above %.0f%%. "
                 "Run: python ai_ebay_defect_guard.py --ledger"
                 % (std["defects"], std["txns"], std["rate"] or 0,
                    BELOW_STD_MIN_DEFECTS, BELOW_STD_RATE),
                 priority="urgent", tags="rotating_light")
        state["defects"] = std["defects"]
        state["txns"] = std["txns"]
        state["checked"] = now.isoformat()
        _save_state(state)
    if not ok:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

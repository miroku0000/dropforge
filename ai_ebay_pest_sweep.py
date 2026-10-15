# -*- coding: utf-8 -*-
"""
STAGE 3 OF THE PESTICIDE GUARD -- the daily safety net.

Scans recently-created eBay listings for pesticide / pool-chemical products that
got past Stage 1 (search-term gate) and Stage 2 (ASIN ledger), ends them, and
blacklists the ASIN so they can never come back.

WHY A POST-LIST SWEEP IS NECESSARY
----------------------------------
Our pipeline submits explicit ASINs to PriceYak and never sees the Amazon product
data itself -- the scrape queue carries ASIN + source URL only, and PriceYak
exposes no Amazon category (/products/{asin} 404s). So the first moment we can
inspect what we actually listed is AFTER it is live on eBay. That window is what
this script closes, and it is why it must run daily rather than weekly: the four
Sep-2026 violations sat live for 17 days before eBay flagged them.

WHAT IT CHECKS
--------------
Two signals per listing, from one GetItem call:
  1. Title      -- pest_filter.is_pest_title (4/4 of the real violations, 0 false
                   positives across 2,927 active listings).
  2. `Type` item specific -- pest_filter.is_pest_type. The strongest signal found:
                   all four violations declared themselves there even when the
                   title was innocuous ('Pool Blend', 'Ant Killing Gel',
                   'Pest Control Spray', 'Pool Shock'). 0/34 false positives.

eBay's own category is deliberately NOT used: the violations were themselves
wildly miscategorised (ant gel in Light Bulbs, pool shock in Wholesale Lots), so
our category tells us nothing about what the product is.

USAGE
    python ai_ebay_pest_sweep.py                 # dry-run, last 3 days
    python ai_ebay_pest_sweep.py --days 7        # dry-run, wider window
    python ai_ebay_pest_sweep.py --apply         # end + blacklist what it finds
    python ai_ebay_pest_sweep.py --all --apply   # sweep every active listing

airotate Step 0-PEST runs `--days 3 --apply`.
"""
import argparse
import datetime
import logging
import os
import re
import sys
import time

import requests

import config
from pest_filter import is_pest_title, is_pest_type, why

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"),
              logging.StreamHandler()],
)
log = logging.getLogger(__name__)

DATA_DIR = os.path.join("..", "data")
PEST_ASIN_FILE = os.path.join(DATA_DIR, "pest_asins.txt")
EBAY_XML = "https://api.ebay.com/ws/api.dll"
PY_BASE = "https://www.priceyak.com/v0/account/{}".format(config.PY_ACCOUNT_ID)

try:
    from notify import send as notify_send
except Exception:                                        # pragma: no cover
    def notify_send(title, message, priority="default", tags=None):
        log.info("[NOTIFY-FALLBACK] %s :: %s", title, message)


# ----------------------------------------------------------------- PriceYak
def py_login():
    r = requests.post(PY_BASE + "/api_login", json={"api_key": config.PY_API_KEY}, timeout=30)
    r.raise_for_status()
    return r.json()["token"]


def py_headers(token):
    return {"Content-Type": "application/json", "Accept": "*/*",
            "Origin": "https://www.priceyak.com", "Authorization": "Bearer " + token}


def active_listings(token):
    """All active PriceYak listings (itemid, title, brand, product.product_id, price)."""
    out, off = [], 0
    while off <= 20000:
        d = requests.get(PY_BASE + "/listings", headers={"Authorization": "Bearer " + token},
                         params={"count": 200, "offset": off}, timeout=120).json().get("data", [])
        if not d:
            break
        out += d
        off += 200
    return out


def bulk_delist(token, item_ids):
    r = requests.post(PY_BASE + "/listings/bulk_delist", headers=py_headers(token),
                      json={"itemids": list(item_ids), "shred": False}, timeout=120)
    return r.status_code, r.text[:200]


def blacklist_add(token, product_ids=(), brands=()):
    """GET-merge-POST the blacklist document. The body must be posted at TOP LEVEL;
    wrapping it in {"data": ...} returns 400 'must specify all kinds of blacklists'."""
    h = py_headers(token)
    cur = requests.get(PY_BASE + "/requests/blacklist", headers=h, timeout=60).json()
    doc = cur.get("data", cur)

    def norm(x):
        return (x or "").strip().lower()

    for key, values in (("product_id", product_ids), ("brand", brands)):
        have = list(doc.get(key) or [])
        seen = {norm(x) for x in have}
        doc[key] = have + [v for v in values if v and norm(v) not in seen]
    r = requests.post(PY_BASE + "/requests/blacklist", headers=h, json=doc, timeout=90)
    return r.status_code, r.text[:200]


# ----------------------------------------------------------------- eBay
def _load_token():
    """Read the eBay auth token. Imported from ebay_limits rather than ebay_utils:
    importing ebay_utils takes MINUTES (persist_cache walks every cache file)."""
    from ebay_limits import _load_token as lt
    return lt()


def get_item(item_id, token):
    """Return (title, type_value, listing_status) or (None, None, error_string)."""
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            '<RequesterCredentials><eBayAuthToken>{}</eBayAuthToken></RequesterCredentials>'
            '<ItemID>{}</ItemID><IncludeItemSpecifics>true</IncludeItemSpecifics>'
            '<DetailLevel>ReturnAll</DetailLevel></GetItemRequest>').format(token, item_id)
    h = {"X-EBAY-API-COMPATIBILITY-LEVEL": "967", "X-EBAY-API-CALL-NAME": "GetItem",
         "X-EBAY-API-SITEID": "0", "Content-Type": "text/xml"}
    try:
        t = requests.post(EBAY_XML, data=body.encode("utf-8"), headers=h, timeout=60).text
    except Exception as e:
        return None, None, "request failed: %s" % e
    # Quota exhaustion (error 518) is not a per-listing problem -- abort the run.
    if "Call usage limit has been reached" in t or "<ErrorCode>518</ErrorCode>" in t:
        return None, None, "QUOTA"
    title = (re.search(r"<Title>(.*?)</Title>", t) or [None, ""])[1]
    status = (re.search(r"<ListingStatus>(.*?)</ListingStatus>", t) or [None, ""])[1]
    type_val = ""
    i = t.find("<ItemSpecifics>")
    if i > 0:
        blk = t[i:t.find("</ItemSpecifics>") + 16]
        for name, val in re.findall(r"<Name>(.*?)</Name>\s*<Value>(.*?)</Value>", blk):
            if name.strip().lower() == "type":
                type_val = val
                break
    return title, type_val, status


def append_pest_asins(asins):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        have = set()
        if os.path.exists(PEST_ASIN_FILE):
            have = {l.strip().upper() for l in open(PEST_ASIN_FILE, encoding="utf-8")
                    if l.strip() and not l.strip().startswith("#")}
        new = [a for a in asins if a and a.upper() not in have]
        if new:
            with open(PEST_ASIN_FILE, "a", encoding="utf-8") as f:
                f.write("# %s ai_ebay_pest_sweep.py\n" % datetime.date.today().isoformat())
                for a in new:
                    f.write(a.upper() + "\n")
        return new
    except OSError as e:
        log.warning("could not append to %s: %s", PEST_ASIN_FILE, e)
        return []


# ----------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Daily pesticide slip-through sweep")
    ap.add_argument("--days", type=int, default=3, help="Only listings created in the last N days")
    ap.add_argument("--all", action="store_true", help="Sweep every active listing")
    ap.add_argument("--apply", action="store_true", help="End + blacklist (default: dry-run)")
    ap.add_argument("--max", type=int, default=400, help="Max listings to GetItem in one run")
    args = ap.parse_args()

    ptok = py_login()
    listings = active_listings(ptok)
    cutoff = time.time() - args.days * 86400
    if args.all:
        scope = listings
    else:
        scope = [L for L in listings if (L.get("created_time") or 0) >= cutoff]
    scope = scope[:args.max]
    log.info("pest sweep: %d active listings, %d in scope (%s)", len(listings), len(scope),
             "all" if args.all else "last %dd" % args.days)
    if not scope:
        log.info("nothing in scope; done")
        return 0

    etok = _load_token()
    hits, quota, checked = [], False, 0
    for L in scope:
        iid = str(L.get("itemid") or "")
        if not iid:
            continue
        title, type_val, status = get_item(iid, etok)
        if status == "QUOTA":
            log.warning("eBay GetItem quota exhausted after %d listing(s) checked -- stopping "
                        "early; %d still unchecked", checked, len(scope) - checked)
            quota = True
            break
        checked += 1
        if title is None:
            continue
        # Fall back to the PriceYak title if eBay returned none.
        title = title or (L.get("title") or "")
        reason = None
        if is_pest_title(title):
            reason = "title: %s" % why(title)
        elif is_pest_type(type_val):
            reason = "Type=%r" % type_val
        if reason:
            hits.append({"itemid": iid, "title": title, "type": type_val,
                         "asin": (L.get("product") or {}).get("product_id"),
                         "brand": L.get("brand"), "reason": reason,
                         "price": round((L.get("price") or 0) / 100.0, 2)})

    if not hits:
        # Report listings actually CHECKED, not the scope size: a quota abort at
        # listing 0 used to log "0 found in 400 checked", which reads like an
        # all-clear when in fact nothing was examined.
        log.info("pest sweep: 0 pesticide listings found in %d of %d checked%s",
                 checked, len(scope), " (QUOTA-TRUNCATED -- not an all-clear)" if quota else "")
        return 2 if (quota and checked == 0) else 0

    log.warning("pest sweep: %d PESTICIDE LISTING(S) FOUND", len(hits))
    for h in hits:
        log.warning("  %-14s $%-8.2f %-18s %s | %s", h["itemid"], h["price"],
                    (h["brand"] or "")[:18], h["title"][:52], h["reason"])

    if not args.apply:
        log.info("dry-run: nothing ended. Re-run with --apply to end + blacklist.")
        return 0

    ids = [h["itemid"] for h in hits]
    asins = [h["asin"] for h in hits if h.get("asin")]
    code, text = bulk_delist(ptok, ids)
    log.info("bulk_delist HTTP %s -> %s", code, text)
    bcode, btext = blacklist_add(ptok, product_ids=asins)
    log.info("blacklist HTTP %s -> %s", bcode, btext)
    added = append_pest_asins(asins)
    log.info("pest_asins.txt += %d", len(added))

    freed = sum(h["price"] for h in hits)
    notify_send(
        "PESTICIDE listings ended: %d" % len(hits),
        "\n".join("%s %s (%s)" % (h["itemid"], h["title"][:48], h["reason"]) for h in hits)
        + "\n\nASINs blacklisted: %s\nCap freed: $%.2f" % (", ".join(asins), freed),
        priority="high", tags="warning",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

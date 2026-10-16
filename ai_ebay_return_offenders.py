"""
Repeat-return kill signal: find listings that buyers keep sending back, end
them, and blacklist the ASIN so PriceYak never relists it.

Why rate and not just a count: at ~10 sales/month store-wide, 2 returns on a
listing that sold 2 is fatal while 2 returns on a listing that sold 40 is
normal. A listing is only killed when BOTH thresholds trip --
`--min-returns` (default 2) and `--min-rate` (default 0.34 of units sold).

Found by hand on 2026-10-16: eBay item 227444284198 (ASIN B0FP8M4632) sold 2
and had both returned, one of which the buyer escalated. Nothing in the
pipeline noticed. This is that check.

IMPORTANT -- `return/search` defaults to only the ~5 most recent returns. The
`creation_date_range_from` filter is what unlocks real history (5 -> 61 on this
account), so the lookback is always sent explicitly.

Actions on a kill (only with --live):
  1. blacklist the ASIN   (POST .../requests/blacklist -- before the delist, so
                           nothing can relist it in the gap)
  2. end the listing      (POST .../listings/bulk_delist, same endpoint the OOS
                           remover uses, so PriceYak's own records stay in sync)

State lives in data/return_offenders.json: the return -> itemId map is cached
(each return's detail is fetched once, ever) and killed items are recorded so
they are never re-processed.

Usage:
    python ai_ebay_return_offenders.py                 # dry-run report (default)
    python ai_ebay_return_offenders.py --live          # actually end + blacklist
    python ai_ebay_return_offenders.py --lookback-days 180 --min-rate 0.5
"""

import os
import re
import sys
import json
import argparse
import requests
from datetime import datetime, timedelta

import config
from ebay_limits import _load_token
from priceyakblacklistadd import login as py_login, get_blacklist, post_blacklist

try:
    from notify import send as notify_send
except Exception:  # notify is optional
    def notify_send(title, message, priority="default", tags=None):
        return False

PY_ACCOUNT_ID = config.PY_ACCOUNT_ID
PY_API_KEY = config.PY_API_KEY

DATA_DIR = os.path.join("d:\\", "zikprocessor", "data")
STATE_FILE = os.path.join(DATA_DIR, "return_offenders.json")

POST_ORDER_BASE = "https://api.ebay.com/post-order/v2"
PY_BASE = f"https://www.priceyak.com/v0/account/{PY_ACCOUNT_ID}"

DEFAULT_LOOKBACK_DAYS = 365
DEFAULT_MIN_RETURNS = 2
DEFAULT_MIN_RATE = 0.34


# ----------------------------------------------------------------------------
# State
# ----------------------------------------------------------------------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return {"return_items": {}, "killed": {}}
    try:
        s = json.load(open(STATE_FILE, "r", encoding="utf-8"))
    except Exception:
        return {"return_items": {}, "killed": {}}
    s.setdefault("return_items", {})
    s.setdefault("killed", {})
    return s


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    json.dump(state, open(STATE_FILE, "w", encoding="utf-8"), indent=1)


# ----------------------------------------------------------------------------
# eBay
# ----------------------------------------------------------------------------
def ebay_headers(tok):
    return {"Authorization": "TOKEN " + tok,
            "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
            "Accept": "application/json"}


def search_returns(h, lookback_days):
    """Every return created in the window, oldest page first.

    Without creation_date_range_from eBay hands back only a handful of the most
    recent returns -- enough to look like the store barely has returns.
    """
    since = (datetime.utcnow() - timedelta(days=lookback_days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    out, offset, limit = [], 0, 100
    while True:
        r = requests.get(
            f"{POST_ORDER_BASE}/return/search"
            f"?limit={limit}&offset={offset}&creation_date_range_from={since}",
            headers=h, timeout=60)
        r.raise_for_status()
        d = r.json()
        members = d.get("members") or []
        out.extend(members)
        total = int((d.get("paginationOutput") or {}).get("totalEntries") or 0)
        offset += limit
        if not members or offset >= total:
            break
    return out


def return_item(h, return_id):
    """(itemId, title) for a return. The search response has no itemDetail."""
    try:
        r = requests.get(f"{POST_ORDER_BASE}/return/{return_id}", headers=h, timeout=60)
        if not r.ok:
            return None, None
        it = ((r.json().get("detail") or {}).get("itemDetail") or {})
        return it.get("itemId"), it.get("itemTitle")
    except Exception:
        return None, None


def ebay_item_facts(tok, item_id):
    """(listing_status, quantity_sold, title) from the Trading API, or Nones."""
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            f'<ItemID>{item_id}</ItemID><DetailLevel>ReturnAll</DetailLevel>'
            '</GetItemRequest>')
    h = {"X-EBAY-API-SITEID": "0", "X-EBAY-API-COMPATIBILITY-LEVEL": "1193",
         "X-EBAY-API-CALL-NAME": "GetItem", "X-EBAY-API-IAF-TOKEN": tok,
         "Content-Type": "text/xml"}
    try:
        t = requests.post("https://api.ebay.com/ws/api.dll", headers=h,
                          data=body.encode(), timeout=60).text
    except Exception:
        return None, None, None

    def tag(name):
        m = re.search(rf"<{name}>(.*?)</{name}>", t, re.S)
        return m.group(1) if m else None

    sold = tag("QuantitySold")
    try:
        sold = int(sold) if sold is not None else None
    except ValueError:
        sold = None
    return tag("ListingStatus"), sold, tag("Title")


# ----------------------------------------------------------------------------
# PriceYak
# ----------------------------------------------------------------------------
def py_headers(token):
    return {"Authorization": "Bearer " + token}


def py_listing_for_item(token, item_id):
    """{asin, listing_id, active, order_count} for an eBay item id, or {}.

    The `itemid` query param on /listings is ignored; /search is the way in,
    and it still resolves listings eBay has already removed.

    `order_count` is the units-sold fallback. eBay's GetItem answers ErrorCode
    17 "Item cannot be accessed" once a listing is deleted -- exactly the state
    a long-dead offender is in -- and without a sales figure the rate cannot be
    computed, so those listings were skipped entirely. PriceYak keeps
    order_count forever, and it matched eBay's QuantitySold exactly on every
    listing where both were available.
    """
    try:
        s = requests.get(f"{PY_BASE}/search?query={item_id}", headers=py_headers(token), timeout=60)
        if not s.ok:
            return {}
        lid = s.json().get("id")
        if not lid:
            return {}
        d = requests.get(f"{PY_BASE}/listings/{lid}", headers=py_headers(token), timeout=60).json()
        return {
            "asin": d.get("seller_sku") or (d.get("product") or {}).get("product_id"),
            "listing_id": lid,
            "active": d.get("active"),
            "order_count": d.get("order_count"),
        }
    except Exception:
        return {}


def py_bulk_delist(token, item_ids):
    """End listings through PriceYak so its records stay in sync with eBay."""
    h = dict(py_headers(token))
    h.update({"Content-Type": "application/json", "Accept": "*/*",
              "Origin": "https://www.priceyak.com"})
    r = requests.post(f"{PY_BASE}/listings/bulk_delist", headers=h,
                      json={"itemids": list(item_ids), "shred": False}, timeout=120)
    return r.ok, f"HTTP {r.status_code}: {r.text[:160]}"


def blacklist_asins(token, asins):
    """Merge ASINs into the product blacklist (the POST replaces the whole doc)."""
    doc = get_blacklist(token)
    have = set(p.lower() for p in doc["product_id"])   # PriceYak lowercases these
    new = [a for a in asins if a and a.lower() not in have]
    if not new:
        return True, "already blacklisted"
    merged = dict(doc)
    merged["product_id"] = doc["product_id"] + new
    r = post_blacklist(token, merged)
    return r.ok, f"HTTP {r.status_code}: added {len(new)} -> {len(merged['product_id'])} total"


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true",
                    help="actually end + blacklist (default is a dry-run report)")
    ap.add_argument("--lookback-days", type=int, default=DEFAULT_LOOKBACK_DAYS)
    ap.add_argument("--min-returns", type=int, default=DEFAULT_MIN_RETURNS)
    ap.add_argument("--min-rate", type=float, default=DEFAULT_MIN_RATE,
                    help="returns / units sold, 0-1 (default 0.34)")
    ap.add_argument("--max-kills", type=int, default=25,
                    help="safety cap on kills per run")
    args = ap.parse_args()

    state = load_state()
    etok = _load_token()
    eh = ebay_headers(etok)
    ptok = py_login(PY_ACCOUNT_ID, PY_API_KEY)

    returns = search_returns(eh, args.lookback_days)
    print(f"Returns created in the last {args.lookback_days} days: {len(returns)}")

    # returnId -> itemId, fetched once per return and cached forever
    by_item = {}
    titles = {}
    fetched = 0
    for r in returns:
        rid = str(r.get("returnId"))
        cached = state["return_items"].get(rid)
        if cached:
            item_id, title = cached.get("item_id"), cached.get("title")
        else:
            item_id, title = return_item(eh, rid)
            fetched += 1
            state["return_items"][rid] = {"item_id": item_id, "title": title}
        if not item_id:
            continue
        by_item.setdefault(item_id, []).append(rid)
        if title:
            titles[item_id] = title
    print(f"Resolved to {len(by_item)} distinct listing(s) ({fetched} detail lookup(s) this run)")

    repeats = {i: rs for i, rs in by_item.items() if len(rs) >= args.min_returns}
    print(f"Listings with >= {args.min_returns} returns: {len(repeats)}")
    if not repeats:
        save_state(state)
        return

    kills, spared = [], []
    for item_id, rids in sorted(repeats.items(), key=lambda kv: -len(kv[1])):
        if item_id in state["killed"]:
            print(f"\n{item_id}: already handled on {state['killed'][item_id].get('at')} -- skipping")
            continue

        status, sold, title = ebay_item_facts(etok, item_id)
        py = py_listing_for_item(ptok, item_id)
        source = "ebay"
        if not sold:
            sold, source = py.get("order_count"), "priceyak"
        title = title or titles.get(item_id) or "?"
        n = len(rids)
        # No sales figure from either side means we cannot judge a rate --
        # never kill blind.
        rate = (n / sold) if sold else None
        rate_s = f"{rate:.0%}" if rate is not None else "unknown"
        print("")
        print(f"{item_id}  returns={n}  sold={sold} ({source})  rate={rate_s}  status={status}")
        print(f"   {title[:76]}")
        print(f"   returns: {', '.join(rids)}")
        print(f"   PriceYak listing={py.get('listing_id')} asin={py.get('asin')} "
              f"active={py.get('active')}")

        if rate is None:
            spared.append((item_id, "no sales figure from eBay or PriceYak"))
            print("   -> SKIP (cannot compute rate)")
            continue
        if rate < args.min_rate:
            spared.append((item_id, f"rate {rate_s} below {args.min_rate:.0%}"))
            print(f"   -> keep (rate below {args.min_rate:.0%})")
            continue

        kills.append({"item_id": item_id, "asin": py.get("asin"), "returns": n, "sold": sold,
                      "sold_source": source, "rate": rate, "title": title,
                      "status": status, "active": py.get("active"), "return_ids": rids})

    print(f"\n=== {len(kills)} listing(s) to kill, {len(spared)} spared ===")
    for k in kills:
        print(f"  KILL {k['item_id']} asin={k['asin']} {k['returns']}/{k['sold']} "
              f"returned ({k['rate']:.0%})  {k['title'][:50]}")

    if not kills:
        save_state(state)
        return
    if not args.live:
        print("\n[DRY RUN] nothing ended or blacklisted. Re-run with --live to act.")
        save_state(state)
        return

    kills = kills[: args.max_kills]

    # 1) Blacklist first: a delist must never leave a window where the lister
    #    can pick the ASIN back up.
    asins = [k["asin"] for k in kills if k["asin"]]
    if asins:
        ok, msg = blacklist_asins(ptok, asins)
        print(f"\nblacklist {len(asins)} ASIN(s) -> ok={ok} {msg}")
        if not ok:
            print("ABORTING: refusing to end listings while the blacklist write failed.")
            save_state(state)
            return

    # 2) End the listings that are still live.
    live_items = [k["item_id"] for k in kills if k.get("active") is not False
                  and k.get("status") != "Completed"]
    if live_items:
        ok, msg = py_bulk_delist(ptok, live_items)
        print(f"bulk_delist {len(live_items)} item(s) -> ok={ok} {msg}")
    else:
        ok, msg = True, "nothing live to end (already ended)"
        print(f"bulk_delist skipped -- {msg}")

    now = datetime.now().isoformat(timespec="seconds")
    for k in kills:
        state["killed"][k["item_id"]] = {
            "at": now, "asin": k["asin"], "returns": k["returns"], "sold": k["sold"],
            "rate": round(k["rate"], 3), "sold_source": k.get("sold_source"),
            "title": k["title"],
            "return_ids": k["return_ids"],
            "delisted": k["item_id"] in live_items and ok,
            "blacklisted": bool(k["asin"]),
        }
    save_state(state)

    lines = [f"{k['item_id']} ({k['asin']}) {k['returns']}/{k['sold']} returned" for k in kills]
    notify_send(
        f"Killed {len(kills)} repeat-return listing(s)",
        "Ended + blacklisted:\n" + "\n".join(lines),
        priority="default",
        tags="wastebasket",
    )
    print(f"\nDone. {len(kills)} killed. State -> {STATE_FILE}")


if __name__ == "__main__":
    main()

"""
Relist Proven Sellers
Finds ASINs that previously sold but are no longer listed, then submits them to
PriceYak for relisting.

Both inputs come straight from the PriceYak API -- no manual export, no local
cache, so this runs unattended on every airotate:

  * sales history  -> GET /v0/account/{id}/orders   (all-time, paginated).
    Each order carries items[].listing.product.product_id = the ASIN.
    Cancelled and failed orders are NOT counted as sales.
  * currently listed -> GET /v0/account/{id}/listings (active records only).

This used to read a PriceYak "export_*.csv" from ~/Downloads plus the
.cache_item_details/ pickles. Nobody was dropping that CSV, so the step logged
"No PriceYak export file found" and did nothing on EVERY run from Mar 2026 to
Sep 2026 (95 consecutive no-ops). The API path removes the manual step.

Usage:
    python ai_relist_proven_sellers.py                  # top 50 with 2+ sales
    python ai_relist_proven_sellers.py --max 100        # top 100
    python ai_relist_proven_sellers.py --min-sales 3    # only 3+ sales
    python ai_relist_proven_sellers.py --since-days 730 # only recent sellers
    python ai_relist_proven_sellers.py --dry-run        # preview only
"""

import os
import re
import sys
import logging
import argparse
import collections
import requests
from datetime import datetime

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('ebay_ads_automation.log'),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

PY_BASE = "https://www.priceyak.com/v0/account"
PAGE = 200

# PriceYak also fulfils from walmart/newegg/homedepot; those product ids are not
# ASINs and cannot be submitted with source="amazon".
ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")

import config
PRICEYAK_ACCOUNT_ID = config.PY_ACCOUNT_ID
PRICEYAK_API_KEY = config.PY_API_KEY


def _paginate(path, token, params=None):
    """Yield every record from a paginated PriceYak collection endpoint."""
    headers = {"Authorization": "Bearer " + token, "Accept": "*/*"}
    offset = 0
    while True:
        q = dict(params or {})
        q.update({"count": PAGE, "offset": offset})
        resp = requests.get(
            f"{PY_BASE}/{PRICEYAK_ACCOUNT_ID}/{path}",
            headers=headers, params=q, timeout=90,
        )
        resp.raise_for_status()
        rows = resp.json().get("data", []) or []
        if not rows:
            return
        for r in rows:
            yield r
        offset += len(rows)


def _asin_of(listing):
    """ASIN for a listing record, or None if it isn't an Amazon-sourced ASIN."""
    product = listing.get("product") or {}
    asin = product.get("product_id") or listing.get("seller_sku")
    if not asin:
        return None
    asin = str(asin).strip().upper()
    return asin if ASIN_RE.match(asin) else None


def get_active_asins(token):
    """ASINs that are currently listed, straight from PriceYak."""
    return {a for r in _paginate("listings", token)
            if r.get("active") and (a := _asin_of(r))}


def get_sold_asins(token):
    """All-time sales per ASIN -> {asin: (times_sold, last_sale_epoch)}.

    A cancelled or failed order is not a sale: those ASINs never shipped and
    several of them are cancelled precisely because the item is unsourceable,
    so counting them would relist exactly the items that cannot be fulfilled.
    """
    sold, last = collections.Counter(), {}
    for order in _paginate("orders", token):
        if order.get("cancelled") or order.get("state") == "failure":
            continue
        created = order.get("created_time") or 0
        for item in (order.get("items") or []):
            asin = _asin_of(item.get("listing") or {})
            if not asin:
                continue
            sold[asin] += 1
            title = ((item.get("listing") or {}).get("title") or "").strip()
            if title:
                _TITLES[asin] = title          # for the pre-submit title gate
            if created > last.get(asin, 0):
                last[asin] = created
    return {a: (c, last.get(a, 0)) for a, c in sold.items()}


_TITLES = {}        # asin -> last listing title seen in the order history


def priceyak_login():
    """Login to PriceYak and get auth token."""
    resp = requests.post(
        f"https://www.priceyak.com/v0/account/{PRICEYAK_ACCOUNT_ID}/api_login",
        json={"api_key": PRICEYAK_API_KEY},
    )
    resp.raise_for_status()
    return resp.json()["token"]


def submit_to_priceyak(asins, token):
    """Submit ASINs to PriceYak for listing (pre-filtered to skip predictable rejects)."""
    from listing_prefilter import clean, NoopResp
    asins = clean(asins, token=token, label="relist",
                  titles={a: _TITLES[a] for a in asins if a in _TITLES})
    if not asins:
        return NoopResp()
    resp = requests.post(
        f"https://www.priceyak.com:443/v0/account/{PRICEYAK_ACCOUNT_ID}/requests/create_batch",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
        },
        json={
            "options": {
                "condition": "new",
                "disable_repricing": 0,
                "include_weight": 0,
                "list_variants": False,
                "needs_review": False,
                "payment_profile_id": "226060214021",
                "return_profile_id": "286754074021",
                "set_destination_tags": True,
                "set_source_tag": False,
                "shipping_profile_id": "280543477021",
                "slowly": False,
            },
            "product_ids": asins,
            "source": "amazon",
        },
    )
    resp.submitted_ids = asins
    return resp


def main():
    parser = argparse.ArgumentParser(description="Relist proven sellers via PriceYak")
    parser.add_argument('--max', type=int, default=50, help='Max ASINs to relist (default: 50)')
    parser.add_argument('--min-sales', type=int, default=2, help='Minimum past sales to qualify (default: 2)')
    parser.add_argument('--since-days', type=int, default=0,
                        help='Only ASINs whose last sale is within N days (0 = no limit)')
    parser.add_argument('--dry-run', action='store_true', help='Preview only, do not submit')
    args = parser.parse_args()

    token = priceyak_login()

    active = get_active_asins(token)
    log.info(f"Currently listed ASINs: {len(active)}")

    sold = get_sold_asins(token)
    log.info(f"ASINs with sales history: {len(sold)}")

    cutoff = 0
    if args.since_days:
        cutoff = datetime.now().timestamp() - args.since_days * 86400

    qualified = {
        asin: (count, last)
        for asin, (count, last) in sold.items()
        if count >= args.min_sales and asin not in active and last >= cutoff
    }
    log.info(f"Qualified for relisting ({args.min_sales}+ sales, not listed): {len(qualified)}")

    if not qualified:
        log.info("No ASINs to relist")
        return

    # Best sellers first; break ties toward the more recent seller.
    ranked = sorted(qualified.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))
    to_relist = ranked[:args.max]
    asins = [a for a, _ in to_relist]

    print(f"\n{'='*60}")
    print(f"RELIST PROVEN SELLERS")
    print(f"{'='*60}")
    print(f"Min sales threshold: {args.min_sales}")
    print(f"Qualified ASINs: {len(qualified)}")
    print(f"Submitting: {len(asins)}")
    print()

    for i, (asin, (count, last)) in enumerate(to_relist):
        when = datetime.fromtimestamp(last).strftime('%Y-%m-%d') if last else 'unknown'
        print(f"  {i+1:3}. {asin}: {count} sold (last: {when})")

    if args.dry_run:
        print(f"\nDRY RUN -- not submitting to PriceYak")
        return

    print(f"\nSubmitting {len(asins)} ASINs to PriceYak...")
    resp = submit_to_priceyak(asins, token)
    print(f"PriceYak response: {resp.status_code}")
    if resp.status_code == 200:
        log.info("Submitted %s ASINs for relisting", len(getattr(resp, "submitted_ids", ())))
    else:
        log.error(f"PriceYak error: {resp.text}")


if __name__ == "__main__":
    main()

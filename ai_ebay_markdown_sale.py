"""
Create an eBay markdown sale (strikethrough price + sale badge) on a list of listings.

Uses the Marketing API item_price_markdown call, so no listing is revised and the
sale ends itself on the end date. blockPriceIncreaseInItemRevision is left OFF on
purpose: PriceYak must stay free to raise a base price when the Amazon cost rises;
eBay then applies the discount to whatever base price PriceYak sets.

A sale is a public price change -- run it only on Randy's say-so, and add a line to
EVENTS in traffic_clean.py so test reads can account for it.

Usage:
    python ai_ebay_markdown_sale.py --csv ..\\data\\black_friday_sale_candidates.csv \\
        --pct 7 --end 2026-12-01T07:59:59Z --name "Black Friday Sale" --image <https picture url> [--dry-run]
    python ai_ebay_markdown_sale.py --status <promotion_id>
"""

import csv
import sys
import json
import argparse
import datetime

import requests
from ebay_limits import _load_token

API = "https://api.ebay.com/sell/marketing/v1/item_price_markdown"
MAX_IDS = 500      # eBay limit per inventory criterion


def read_ids(path):
    with open(path, encoding="utf-8") as f:
        ids = [(r.get("item_id") or "").strip() for r in csv.DictReader(f)]
    return [i for i in dict.fromkeys(ids) if i.isdigit()]


def payload(name, ids, pct, start, end, image):
    return {
        "name": name[:90],
        "description": ("%d%% off" % pct)[:50],
        "marketplaceId": "EBAY_US",
        "promotionImageUrl": image,
        "promotionStatus": "SCHEDULED",
        "startDate": start,
        "endDate": end,
        "applyFreeShipping": False,
        "autoSelectFutureInventory": False,
        "blockPriceIncreaseInItemRevision": False,
        "selectedInventoryDiscounts": [{
            "ruleOrder": 1,
            "discountBenefit": {"percentageOffItem": str(pct)},
            "inventoryCriterion": {"inventoryCriterionType": "INVENTORY_BY_VALUE",
                                   "listingIds": ids},
        }],
    }


def _headers():
    return {"Authorization": "Bearer " + _load_token(), "Content-Type": "application/json",
            "Accept": "application/json"}


def main():
    ap = argparse.ArgumentParser(description="Create an eBay markdown sale")
    ap.add_argument("--csv")
    ap.add_argument("--pct", type=int, default=5)
    ap.add_argument("--end", help="UTC, e.g. 2026-12-01T07:59:59Z")
    ap.add_argument("--name", default="Sale")
    ap.add_argument("--image", help="https URL of the picture eBay shows for the sale (required)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--status", help="Show an existing promotion by id")
    args = ap.parse_args()

    if args.status:
        r = requests.get(API + "/" + args.status, headers=_headers(), timeout=60)
        d = r.json() if r.text else {}
        n = sum(len((x.get("inventoryCriterion") or {}).get("listingIds") or [])
                for x in d.get("selectedInventoryDiscounts") or [])
        print("HTTP", r.status_code, "|", d.get("name"), "|", d.get("promotionStatus"),
              "|", d.get("startDate"), "->", d.get("endDate"), "| listings", n)
        if r.status_code != 200:
            print(r.text[:600])
        return 0 if r.status_code == 200 else 1

    if not (args.csv and args.end and args.image):
        ap.error("--csv, --end and --image are required to create a sale")
    ids = read_ids(args.csv)
    if not ids or len(ids) > MAX_IDS:
        print("need 1-%d listing ids, got %d" % (MAX_IDS, len(ids)))
        return 1
    start = (datetime.datetime.utcnow() + datetime.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = payload(args.name, ids, args.pct, start, args.end, args.image)
    print("%s: %d%% off %d listings, %s -> %s" % (args.name, args.pct, len(ids), start, args.end))
    if args.dry_run:
        print("[DRY] not created")
        return 0
    r = requests.post(API, headers=_headers(), data=json.dumps(body), timeout=120)
    print("HTTP", r.status_code, "| Location:", r.headers.get("Location"))
    if r.text:
        print(r.text[:1500])
    return 0 if r.status_code in (200, 201) else 1


if __name__ == "__main__":
    sys.exit(main())

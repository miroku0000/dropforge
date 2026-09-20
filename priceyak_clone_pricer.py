"""
Copy one PriceYak source's pricing economics onto another source.

Why: PriceYak seeds every non-Amazon source with a template pricer ($6 + 10%
margin, 10% eBay fee NOT including the AO fee). Listing from such a source with
that template would underprice against the real 13-18% fee load and the margin
floor the store actually runs on. This copies the fee, margin-range, floor
(sales_ranges), look-back and quantity settings from a tuned source (amazon) to
the target (homedepot), backing up the live pricer first.

Usage:
    python priceyak_clone_pricer.py --from amazon --to homedepot          # dry-run: shows the diff
    python priceyak_clone_pricer.py --from amazon --to homedepot --yes    # apply
"""

import copy
import json
import argparse

from priceyak_margins import py_login, get_account, put_pricer, backup_pricer

COPY_KEYS = (
    "margin_ranges", "internal_ebay_fee_percent", "internal_ao_fee", "include_ao_fee",
    "internal_paypal_fee_fixed", "internal_paypal_fee_percent", "sales_ranges",
    "enable_sales_ranges", "sales_days_back", "quantity_in_stock", "margin_min",
    "first_party_extra_margin", "use_market_quantity",
)


def main():
    ap = argparse.ArgumentParser(description="Clone pricer economics between PriceYak sources")
    ap.add_argument("--from", dest="src", required=True)
    ap.add_argument("--to", dest="dst", required=True)
    ap.add_argument("--yes", action="store_true", help="Apply (default is dry-run)")
    args = ap.parse_args()

    tok = py_login()
    acct = get_account(tok)
    acct = acct.get("data", acct)
    pricer = acct["pricer"]
    if args.src not in pricer or args.dst not in pricer:
        raise SystemExit(f"unknown source; known: {sorted(k for k, v in pricer.items() if isinstance(v, dict))}")

    new = copy.deepcopy(pricer)
    changes = []
    for k in COPY_KEYS:
        if k not in pricer[args.src]:
            continue
        old, val = pricer[args.dst].get(k), pricer[args.src][k]
        if old != val:
            new[args.dst][k] = copy.deepcopy(val)
            changes.append((k, old, val))

    print(f"{args.src} -> {args.dst}: {len(changes)} field(s) differ")
    for k, old, val in changes:
        print(f"  {k:28s} {json.dumps(old)[:70]}  ->  {json.dumps(val)[:70]}")
    if not changes:
        return
    if not args.yes:
        print("\nDry-run. Re-run with --yes to apply.")
        return
    print("backup ->", backup_pricer(pricer))
    put_pricer(tok, new)
    live = get_account(tok)
    live = live.get("data", live)["pricer"][args.dst]
    ok = all(live.get(k) == new[args.dst][k] for k, _, _ in changes)
    print("applied and verified" if ok else "applied but read-back differs -- check `priceyak_margins.py show --source " + args.dst + "`")


if __name__ == "__main__":
    main()

"""
Zik Analytics -> PriceYak: list products that already sell on eBay, as a tagged cohort.

Our own scraper picks from Amazon (rating, shipping, price) with no evidence the
product sells on eBay. A Zik Autopilot scan starts from the eBay side: Amazon-sourced
items a competitor sold N times in 30 days. This takes a scan's ASINs, runs them
through the normal pre-filter (blacklist, known rejects, pest, already listed),
submits them to PriceYak, and records them in data/zik_cohort.jsonl so the cohort's
orders and views per listing can be compared with normally sourced listings.

Input file: whitespace-separated ASIN:competitor_sales_30d tokens ('#' lines are
comments), as saved in data/zik/ from the scan results page -- or a Zik export CSV
with an "ASIN" column.

Usage:
    python zik_import.py ..\\data\\zik\\autopilot_196953_20261122.txt --max 150 [--dry-run]
    python zik_import.py --backlog --max 60      # best unsubmitted rows from every saved scan
    python zik_import.py --report
"""

import os
import re
import csv
import sys
import json
import time
import argparse
import datetime

DATA_DIR = os.path.join("d:\\", "zikprocessor", "data")
COHORT_FILE = os.path.join(DATA_DIR, "zik_cohort.jsonl")
ASIN_RE = re.compile(r"^B0[A-Z0-9]{8}$")
SALES_COLUMNS = ("Sales", "Sold", "Total Sold", "30 Day Sales")


def parse(path):
    """[(asin, competitor_sales)] from a token file or a Zik CSV, best sellers first."""
    with open(path, encoding="utf-8-sig", errors="ignore") as f:
        text = f.read()
    rows = {}
    first = next((l for l in text.splitlines() if l.strip() and not l.startswith("#")), "")
    if "," in first and "asin" in first.lower():
        for r in csv.DictReader(text.splitlines()):
            r = {(k or "").strip(): v for k, v in r.items()}
            asin = (r.get("ASIN") or r.get("Asin") or "").strip().upper()
            sales = next((r[c] for c in SALES_COLUMNS if r.get(c)), "0")
            if ASIN_RE.match(asin):
                rows[asin] = max(rows.get(asin, 0), _int(sales))
    else:
        for line in text.splitlines():
            if line.startswith("#"):
                continue
            for tok in line.split():
                asin, _, sales = tok.partition(":")
                asin = asin.strip().upper()
                if ASIN_RE.match(asin):
                    rows[asin] = max(rows.get(asin, 0), _int(sales))
    return sorted(rows.items(), key=lambda x: -x[1])


def _int(x):
    try:
        return int(float(re.sub(r"[^0-9.]", "", str(x)) or 0))
    except ValueError:
        return 0


def load_cohort(path=COHORT_FILE):
    out = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                    out[d["asin"]] = d
                except (ValueError, KeyError):
                    continue
    return out


def choose(rows, already, limit):
    """The best-selling rows not submitted before, up to limit."""
    return [(a, s) for a, s in rows if a not in already][:limit]


def record(picked, source, path=COHORT_FILE, day=None):
    day = day or datetime.date.today().isoformat()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for asin, sales in picked:
            src = source.get(asin, "") if isinstance(source, dict) else source
            f.write(json.dumps({"asin": asin, "competitor_sales_30d": sales,
                                "source": src, "date": day}) + "\n")


def slice_of(source):
    """Which Zik strategy a cohort row came from: bulk (competitor stores), a tagged
    Autopilot slice such as hot (autopilot_<id>_<date>_hot.txt), or base."""
    name = os.path.basename(str(source or "")).lower()
    if name.startswith("bulk"):
        return "bulk"
    if name.startswith("turbo"):
        return "turbo"
    m = re.match(r"autopilot_\d+_\d+_([a-z0-9]+)\.txt$", name)
    return m.group(1) if m else "base"


def pool(paths):
    """({asin: best sales}, {asin: file it came from}) across several scan files."""
    sales, origin = {}, {}
    for path in sorted(paths):
        for asin, n in parse(path):
            if asin not in sales or n > sales[asin]:
                sales[asin] = n
            origin.setdefault(asin, os.path.basename(path))
    return sales, origin


OUR_MARKUP = 1.75


def competitor_ratios(zik_dir=None):
    """{asin: competitor eBay price / Amazon cost} from every saved scan's .json rows."""
    import glob
    out = {}
    for path in glob.glob(os.path.join(zik_dir or os.path.join(DATA_DIR, "zik"), "*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                rows = json.load(f)
        except (ValueError, OSError):
            continue
        for r in rows if isinstance(rows, list) else []:
            if not isinstance(r, dict):
                continue
            cost, price = _float(r.get("cost")), _float(r.get("ebay_price"))
            if cost > 0 and price > 0 and r.get("asin"):
                out[str(r["asin"]).upper()] = price / cost
    return out


def _float(x):
    try:
        return float(re.sub(r"[^0-9.]", "", str(x or "")) or 0)
    except ValueError:
        return 0.0


def brand_flagged(zik_dir=None):
    """ASINs whose saved scan row carries a brand from our blacklist (brand_flags.py).
    Checked again at import because the blacklist grows after a scan file is written."""
    import glob
    try:
        import brand_flags
        from ai_zik_autopilot_scan import _restricted
        brands = brand_flags.load()
    except Exception:
        return set()
    out = set()
    for path in glob.glob(os.path.join(zik_dir or os.path.join(DATA_DIR, "zik"), "*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                rows = json.load(f)
        except (ValueError, OSError):
            continue
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and r.get("asin") and (
                    brand_flags.brand_in(r.get("amazon_title"), brands)
                    or brand_flags.brand_in(r.get("ebay_title"), brands)
                    or _restricted(r.get("amazon_title")) or _restricted(r.get("ebay_title"))):
                out.add(str(r["asin"]).upper())
    return out


def report():
    """Zik cohort vs every other listing of the same age: orders and shopper views."""
    cohort = load_cohort()
    if not cohort:
        print("no Zik cohort yet")
        return
    import ai_ebay_cap_reclaim as cr
    items = cr.get_active_listings(cr.py_login())
    try:
        import traffic_clean
        views = traffic_clean.item_clean_views()
    except Exception:
        views = {}
    first = min(d["date"] for d in cohort.values())
    since = time.mktime(datetime.date.fromisoformat(first).timetuple())
    ratios = competitor_ratios()
    groups = {"zik": [], "zik cheaper": [], "zik dearer": []}
    for name in sorted({slice_of(d.get("source")) for d in cohort.values()}):
        groups["zik " + name] = []
    for name in ("zik sold 10+", "zik sold 5-9", "zik sold 1-4", "normal"):
        groups[name] = []
    for it in items:
        if (it.get("created_time") or 0) < since:
            continue
        asin = str(it.get("seller_sku") or "").upper()
        groups["zik" if asin in cohort else "normal"].append(it)
        if asin in cohort and asin in ratios:
            # Our price lands near 1.75x Amazon cost. Was the seller who made the sales
            # charging at least that (we match or undercut), or less (we are dearer)?
            groups["zik cheaper" if ratios[asin] >= OUR_MARKUP else "zik dearer"].append(it)
        if asin in cohort:
            groups["zik " + slice_of(cohort[asin].get("source"))].append(it)
            n = cohort[asin].get("competitor_sales_30d") or 0
            groups.setdefault("zik sold 10+" if n >= 10 else "zik sold 5-9" if n >= 5 else "zik sold 1-4", []).append(it)
    print("listings created since %s (first Zik import)" % first)
    print("%-14s %8s %8s %14s %16s" % ("group", "listings", "orders", "orders/1000", "views/listing"))
    for name, g in groups.items():
        n = len(g)
        orders = sum(i.get("order_count") or 0 for i in g)
        v = sum(views.get(str(i.get("itemid")), 0) for i in g)
        print("%-14s %8d %8d %14.1f %16.2f" % (name, n, orders, 1000.0 * orders / n if n else 0,
                                             v / n if n else 0))
    print("submitted to PriceYak so far: %d ASINs (%d now live)" % (len(cohort), len(groups["zik"])))


def main():
    ap = argparse.ArgumentParser(description="Import a Zik scan into PriceYak as a tagged cohort")
    ap.add_argument("file", nargs="?")
    ap.add_argument("--max", type=int, default=150, help="most ASINs to submit this run")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--backlog", action="store_true",
                    help="pool every saved Autopilot scan (data/zik/autopilot_*.txt) instead of one file")
    ap.add_argument("--bulk", action="store_true",
                    help="pool the followed-seller scans (data/zik/bulk_<date>.txt)")
    ap.add_argument("--turbo", action="store_true",
                    help="pool the Turbo Scanner category scans (data/zik/turbo_*.txt)")
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()

    if args.report:
        report()
        return 0
    import glob
    pattern = ("autopilot_*.txt" if args.backlog else "bulk_[0-9]*[0-9].txt" if args.bulk
               else "turbo_*.txt" if args.turbo else None)
    if not args.file and not pattern:
        ap.error("give a scan file, --backlog, --bulk, --turbo, or --report")

    if pattern:
        # Every scan of that kind saved so far, best sellers first. Zik does not seem to
        # return a product twice, so yesterday's unsubmitted rows only exist in the files.
        # Each kind has its own daily cap so one source cannot crowd out the others
        # (Turbo's sales counts are eBay-wide and dwarf Autopilot's per-listing ones).
        pooled, origin = pool(glob.glob(os.path.join(DATA_DIR, "zik", pattern)))
        rows = sorted(pooled.items(), key=lambda x: -x[1])
        args.file = pattern
    else:
        rows = parse(args.file)
        origin = os.path.basename(args.file)
    flagged = brand_flagged()
    if flagged:
        n = len(rows)
        rows = [(x, y) for x, y in rows if x not in flagged]
        print("%d dropped for a blacklisted brand or restricted product type" % (n - len(rows)))
    import batch_uploader as bu
    from listing_prefilter import filter_asins
    token = bu.login(bu.account_id, bu.api_key)
    kept, dropped = filter_asins([a for a, _ in rows], token=token)
    sales = dict(rows)
    picked = choose([(a, sales[a]) for a in kept], load_cohort(), args.max)
    print("%d in file | dropped: %s | %d eligible | submitting %d" % (
        len(rows), ", ".join("%d %s" % (len(v), k) for k, v in dropped.items() if v) or "none",
        len(kept), len(picked)))
    if args.dry_run or not picked:
        print("[DRY] nothing submitted" if args.dry_run else "nothing to submit")
        return 0
    r = bu.upload_batch_to_priceyak([a for a, _ in picked], token)
    print("PriceYak create_batch -> HTTP", r.status_code)
    if r.status_code != 200:
        print(getattr(r, "text", "")[:400])
        return 1
    submitted = set(getattr(r, "submitted_ids", ()))
    record([(a, n) for a, n in picked if a in submitted], origin)
    return 0


if __name__ == "__main__":
    sys.exit(main())

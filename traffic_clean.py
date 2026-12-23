"""
Shopper page views, with the new-listing burst taken out.

WHY (measured 2026-11-20)
    Seller Hub's traffic report overstates page views. Every new listing collects
    4-6 "views" within about a day of going live -- spread evenly over almost every
    listing, so not shoppers -- and then nearly stops: listings created 2026-11-03
    gained 0.48 views each over the following 12 days. eBay sometimes deletes the
    burst after the fact (the 2026-11-09 batch went from 3.87 views per listing on
    Nov 12 to 0.41 on Nov 13). With 250-450 new listings on a listing day, the raw
    31-day total (12,480 on Nov 20) is mostly burst; real shopper views were ~5,000.
    The raw total also moves with how much was listed and with eBay's clean-ups, so
    it cannot be used to judge a price or ad-rate change.

    Off-eBay views (search-engine and affiliate traffic) are crawler-heavy too --
    2026-11-07 shows 232 per 1,000 listings against a usual 10-30 -- so the headline
    is ON-EBAY views: promoted + organic, both from people browsing eBay.

THE CLEAN NUMBER
    The report is a trailing-31-day total per listing, and one is downloaded every
    day (airotate Step 0a). For a listing that is in two consecutive reports,
    at least BURST_DAYS old in the first and at most WINDOW_DAYS old in the second
    (so the 31-day window still covers its whole life), the difference between the
    reports is exactly what it gained in between. Negative differences are eBay
    removing views after the fact; they are counted separately, not netted off.

    Listings older than WINDOW_DAYS are left out (their window drops old days, so a
    difference is not a gain). That is ~13% of the store, and they are survivors of
    the culls, so their rate is not comparable anyway.

WHAT IT SHOWED ON DAY ONE
    Promoted views track the ad-rate cap almost one for one: 42-51 per 1,000
    listings per day at a 12-14% cap (to 2026-10-21), ~10 at 5% (10-23 to 11-16),
    15-25 at 8% (from 11-17). The cap cut and the floor-margin raise landed on the
    same day, so the October drop in orders cannot be pinned on price alone.

OUTPUT
    data/clean_views_history.csv   one row per report day (rebuilt every run)
    data/category_demand.json      on-eBay views per listing-day by eBay leaf category
                                   over the last CATEGORY_DAYS days (read by
                                   sourcing_weights.py)

    python traffic_clean.py            table + summary
    python traffic_clean.py --days 40  longer table

EVENTS marks store-wide changes so the table shows before / after. Add a line
whenever the floor margin or the ad cap is changed.
"""

import os
import re
import io
import csv
import sys
import glob
import json
import datetime
from collections import defaultdict

DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads")
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
HISTORY_CSV = os.path.join(DATA_DIR, "clean_views_history.csv")
CATEGORY_JSON = os.path.join(DATA_DIR, "category_demand.json")

BURST_DAYS = 3        # a listing's first days are dominated by non-shopper views
WINDOW_DAYS = 30      # the report covers 31 days; older listings lose days off the back
MAX_GAP = 3           # skip pairs of reports further apart than this
CATEGORY_DAYS = 45    # how far back the per-category table looks
SHRINK_LD = 500.0     # listing-days of "store average" mixed into each category's rate
CATEGORY_CAP = 3.0    # views per listing per day counted toward a category's rate

# Store-wide changes worth judging against this metric: (date, label).
EVENTS = [
    (datetime.date(2026, 10, 21), "floor margin 20.7% + ad cap 14%->8% (5% by 10-23)"),
    (datetime.date(2026, 11, 17), "ad cap 5%->8%"),
    (datetime.date(2026, 11, 20), "floor margin cut to 17%"),
    (datetime.date(2026, 11, 22), "Black Friday markdown: 7% off 212 listings until 11-30"),
    (datetime.date(2026, 11, 23), "Zik: 150 imports/day, trending niches scraped first, high-price slice"),
    (datetime.date(2026, 12, 2), "MIN_PRICE $35->$55 (slots, not dollars, are the limit: 4,924 of 5,000)"),
    (datetime.date(2026, 12, 16), "MIN_PRICE $55->$35 (reverts 12-02; dollars are now the binding limit, $15.5k headroom)"),
    (datetime.date(2026, 12, 23), "ad cap 8%->10% (floor stays 17%)"),
]

_MONTH = {m: i + 1 for i, m in enumerate(
    "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}
_FILE_RE = re.compile(r"TrafficReport-(\w{3})-(\d+)-(\d{4})")

COL_VIEWS = "Total page views"
COL_PL = "Page views via promoted listings impressions on eBay site"
COL_ORG = "Page views via organic impressions on eBay site"
COL_IMPR = "Total impressions"

# indexes into a listing's numbers
VIEWS, ONSITE, IMPR, PROMO = 0, 1, 2, 3


def _num(x):
    try:
        return float(str(x).replace(",", "").replace("%", "").strip() or 0)
    except ValueError:
        return 0.0


def report_files(since=None):
    """{report date: path}; the latest download of a day wins."""
    out = {}
    for f in sorted(glob.glob(os.path.join(DOWNLOADS, "eBay-ListingsTrafficReport-*.csv")),
                    key=os.path.getmtime):
        m = _FILE_RE.search(os.path.basename(f))
        if not m or m.group(1) not in _MONTH:
            continue
        d = datetime.date(int(m.group(3)), _MONTH[m.group(1)], int(m.group(2)))
        if since is None or d >= since:
            out[d] = f
    return out


def load_report(path):
    """{item_id: (start date, category, [views, on-eBay views, impressions, promoted views])}"""
    raw = open(path, encoding="utf-8-sig").read()
    raw = raw[raw.index("Listing title,"):]
    out = {}
    for r in csv.DictReader(io.StringIO(raw)):
        iid = (r.get("eBay item ID") or "").replace('="', "").replace('"', "").strip()
        try:
            start = datetime.date.fromisoformat((r.get("Item Start Date") or "")[:10])
        except ValueError:
            continue
        if iid:
            pl = _num(r.get(COL_PL))
            out[iid] = (start, (r.get("Category") or "").strip(),
                        [_num(r.get(COL_VIEWS)), pl + _num(r.get(COL_ORG)),
                         _num(r.get(COL_IMPR)), pl])
    return out


def _load_all(since=None):
    reports = {}
    for d, f in sorted(report_files(since).items()):
        try:
            reports[d] = load_report(f)
        except Exception as e:                      # a truncated download must not stop the rest
            print("  skipped unreadable report %s (%s)" % (os.path.basename(f), e))
    return reports


def daily(reports):
    """One row per consecutive pair of reports, plus per-category totals
    {category: [listing-days, views, on-eBay views, impressions]}."""
    days = sorted(reports)
    rows, cats = [], defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    newest = days[-1] if days else None
    for d0, d1 in zip(days, days[1:]):
        gap = (d1 - d0).days
        if gap > MAX_GAP:
            continue
        a, b = reports[d0], reports[d1]
        n, removed, tot = 0, 0.0, [0.0, 0.0, 0.0, 0.0]
        for iid, (start, cat, now) in b.items():
            if iid not in a:
                continue
            if (d0 - start).days < BURST_DAYS or (d1 - start).days > WINDOW_DAYS:
                continue
            before = a[iid][2]
            n += 1
            removed += max(before[VIEWS] - now[VIEWS], 0)
            gain = [max(now[k] - before[k], 0) for k in range(4)]
            for k in range(4):
                tot[k] += gain[k]
            if (newest - d1).days < CATEGORY_DAYS:
                c = cats[cat]
                c[0] += gap
                c[1] += gain[VIEWS]
                c[2] += min(gain[ONSITE], CATEGORY_CAP * gap)   # one hot listing is not a category
                c[3] += gain[IMPR]
        if not n:
            continue
        ld = float(n * gap)
        rows.append({
            "date": d1.isoformat(), "days": gap, "listings_measured": n,
            "listings_total": len(b),
            "onsite_views_per_1000": round(1000 * tot[ONSITE] / ld, 1),
            "promoted_views_per_1000": round(1000 * tot[PROMO] / ld, 1),
            "organic_views_per_1000": round(1000 * max(tot[ONSITE] - tot[PROMO], 0) / ld, 1),
            "offsite_views_per_1000": round(1000 * max(tot[VIEWS] - tot[ONSITE], 0) / ld, 1),
            "impr_per_listing": round(tot[IMPR] / ld, 2),
            "views_removed_by_ebay": int(removed),
            "est_store_onsite_views_per_day": int(round(len(b) * tot[ONSITE] / ld))})
    return rows, cats


def category_table(cats):
    tot_ld = sum(c[0] for c in cats.values())
    mean = sum(c[2] for c in cats.values()) / tot_ld if tot_ld else 0.0
    out = {}
    for cat, (ld, v, o, i) in cats.items():
        if not cat:
            continue
        rate = (o + SHRINK_LD * mean) / (ld + SHRINK_LD)       # pulled toward the store mean
        out[cat] = {"listing_days": int(ld), "onsite_views": int(o),
                    "impr_per_listing_day": round(i / ld, 2) if ld else 0.0,
                    "onsite_views_per_listing_day": round(o / ld, 4) if ld else 0.0,
                    "score": round(rate / mean, 3) if mean else 1.0}
    return {"built": datetime.date.today().isoformat(), "days": CATEGORY_DAYS,
            "store_onsite_views_per_listing_day": round(mean, 4), "categories": out}


def item_clean_views(reports=None):
    """{item_id: on-eBay views gained after its first BURST_DAYS days}, as of the newest
    report. For ranking listings by real shopper interest."""
    if reports is None:
        reports = _load_all(datetime.date.today() - datetime.timedelta(days=45))
    days = sorted(reports)
    if not days:
        return {}
    out = {}
    for iid, (start, _, now) in reports[days[-1]].items():
        base = None
        for d in days:
            if (d - start).days >= BURST_DAYS and iid in reports[d]:
                base = reports[d][iid][2][ONSITE]
                break
        out[iid] = max(0.0, now[ONSITE] - base) if base is not None else 0.0
    return out


def _avg(rows, key):
    w = sum(r["listings_measured"] * r["days"] for r in rows)
    return sum(r[key] * r["listings_measured"] * r["days"] for r in rows) / w if w else None


def summarize(rows):
    """7-day averages of on-eBay views per 1,000 listings per day, and before / after
    the latest entry in EVENTS."""
    if not rows:
        return {}
    last = datetime.date.fromisoformat(rows[-1]["date"])

    def window(lo, hi):                    # lo < date <= hi
        return [r for r in rows if lo < datetime.date.fromisoformat(r["date"]) <= hi]
    w7 = datetime.timedelta(days=7)
    key = "onsite_views_per_1000"
    s = {"as_of": last.isoformat(),
         "last7": _avg(window(last - w7, last), key),
         "prev7": _avg(window(last - 2 * w7, last - w7), key),
         "last7_promoted": _avg(window(last - w7, last), "promoted_views_per_1000"),
         "last7_store": _avg(window(last - w7, last), "est_store_onsite_views_per_day")}
    ev_date, ev_label = EVENTS[-1]
    after = window(ev_date, last)
    s.update({"event": ev_label, "event_date": ev_date.isoformat(),
              "after_event": _avg(after, key), "after_days": len(after),
              "before_event": _avg(window(ev_date - 2 * w7, ev_date), key)})
    return s


def summary_line():
    """One line for the daily digest; never raises."""
    try:
        rows, _ = daily(_load_all(datetime.date.today() - datetime.timedelta(days=45)))
        s = summarize(rows)
        if not s or s.get("last7") is None:
            return "Shopper views: (not enough traffic reports)"
        line = "Shopper views on eBay: %.0f /1,000 listings/day, 7d avg" % s["last7"]
        if s.get("prev7"):
            line += " (%+.0f%% vs prior 7d)" % (100 * (s["last7"] / s["prev7"] - 1))
        line += ", %.0f of them promoted | ~%.0f/day store-wide" % (
            s["last7_promoted"], s["last7_store"])
        if s.get("after_event") is not None and s.get("before_event"):
            line += " | since %s (%s): %.0f vs %.0f in the 14d before, %d day(s) so far" % (
                s["event_date"][5:], s["event"], s["after_event"], s["before_event"],
                s["after_days"])
        return line
    except Exception as e:
        return "Shopper views: (unavailable: %s)" % str(e)[:60]


def main():
    show = 21
    if "--days" in sys.argv:
        show = int(sys.argv[sys.argv.index("--days") + 1])
    reports = _load_all(datetime.date.today() - datetime.timedelta(days=120))
    rows, cats = daily(reports)
    if not rows:
        print("Not enough traffic reports to measure (need two on consecutive days).")
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(HISTORY_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    table = category_table(cats)
    json.dump(table, open(CATEGORY_JSON, "w", encoding="utf-8"), indent=1)

    events = {d.isoformat(): label for d, label in EVENTS}
    print("Shopper views -- listings %d-%d days old, new-listing burst excluded" % (
        BURST_DAYS, WINDOW_DAYS))
    print("                      -- views per 1,000 listings per day --")
    print("date        measured  on-eBay  promoted  organic  off-eBay  impr/listing/day  "
          "removed by eBay  store on-eBay views/day")
    for r in rows[-show:]:
        print("%s  %8d  %7.1f  %8.1f  %7.1f  %8.1f  %16.2f  %15d  %23d%s" % (
            r["date"], r["listings_measured"], r["onsite_views_per_1000"],
            r["promoted_views_per_1000"], r["organic_views_per_1000"],
            r["offsite_views_per_1000"], r["impr_per_listing"], r["views_removed_by_ebay"],
            r["est_store_onsite_views_per_day"],
            "   <- " + events[r["date"]] if r["date"] in events else ""))
    print()
    print(summary_line())
    c = table["categories"]
    big = sorted((k for k in c if c[k]["listing_days"] >= 300), key=lambda k: -c[k]["score"])
    print("\n%d categories (%d with 300+ listing-days) -> %s" % (
        len(c), len(big), os.path.normpath(CATEGORY_JSON)))
    for label, ks in (("most viewed", big[:8]), ("least viewed", big[-8:])):
        print("  %s:" % label)
        for k in ks:
            print("    %-40s %5.2fx  (%d on-eBay views / %d listing-days, %.1f impr/day)" % (
                k[:40], c[k]["score"], c[k]["onsite_views"], c[k]["listing_days"],
                c[k]["impr_per_listing_day"]))
    print("Wrote %s" % os.path.normpath(HISTORY_CSV))


if __name__ == "__main__":
    main()

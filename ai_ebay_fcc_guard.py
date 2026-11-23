"""
RF listings missing an FCC ID: fix from the Amazon source if it has one, else end.

WHY (2026-11-23, Randy's rule)
    eBay requires an FCC ID item specific on RF-emitting devices. The category
    specifics cache is empty, so listings are created without it and eBay removes
    them under the Electronic equipment policy -- nine hides in four days across
    four brands (Retevis x6, pxton, ATPSTOGO, talomen). The talomen karaoke mic was
    created 15:50 UTC and gone by 16:12. Blacklisting brands one at a time loses
    that race; this closes it ahead of eBay.

WHAT IT DOES
    Scope is deliberately narrow -- RF-emitting product classes only, matched on the
    eBay leaf category or the title. For each live listing in scope with NO FCC ID
    specific:
      1. fetch the Amazon source page for its ASIN (Crawlbase, 12h disk cache);
      2. if a labelled FCC ID is on that page, add it as the "FCC ID" specific,
         revise, re-read the listing to confirm it stuck, and LEAVE IT LIVE;
      3. if no FCC ID is on the page, END the listing and record the ASIN in the
         prefilter's known-reject list (data/rejected_asins.txt) so the scraper does
         not re-source it. The ASIN is NOT blacklisted -- blacklisting is reserved
         for policy hides and brand complaints, and the item becomes listable again
         if an FCC ID ever appears.

    Never touches a listing that already carries an FCC ID specific, and never ends
    anything outside RF scope. Endings are verified by polling (bulk_delist is
    async); fixes are verified by re-reading the listing. Every action is appended
    to data/fcc_guard_log.jsonl.

Usage:
    python ai_ebay_fcc_guard.py                  # live
    python ai_ebay_fcc_guard.py --dry-run        # decide, change nothing
    python ai_ebay_fcc_guard.py --max 40         # cap listings acted on per run
"""

import os
import re
import json
import html as _html
import time
import argparse
import logging

import requests

from pnl_month import py_login, PY_ACCOUNT_ID
from ebay_limits import _load_token
import specifics_recovery as SR

log = logging.getLogger("fcc_guard")
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
LOG_FILE = os.path.join(DATA, "fcc_guard_log.jsonl")
KNOWN_REJECT = os.path.join(DATA, "rejected_asins.txt")
PY = "https://www.priceyak.com/v0/account/%s" % PY_ACCOUNT_ID
SPEC_NAME = "FCC ID"

# ---------------------------------------------------------------- RF scope
# eBay leaf categories where an FCC ID is required/expected for RF emitters.
RF_CATEGORIES = {
    "119110",   # Consumer Electronics > Radio Communication > Walkie Talkies, Two-Way Radios
    "48725",    # Consumer Electronics > Radio Communication > Other
    "15052",    # Business & Industrial > Surveillance & Alarm > Two-Way Radios
}
# Title patterns for RF emitters. Kept explicit -- "wireless" alone is far too broad
# (a wireless charger is not an RF transmitter in eBay's sense).
RF_TITLE = re.compile(
    r"\b(walkie[\s-]?talkie|two[\s-]?way radio|ham radio|cb radio|frs|gmrs|uhf|vhf"
    r"|wireless microphone|karaoke microphone|lavalier|lapel mic|microphone system"
    r"|wireless transmitter|rf transmitter|rf receiver|wireless receiver"
    r"|key fob|keyless entry remote|transponder|remote control transmitter"
    r"|baby monitor|wireless doorbell|rf remote)\b", re.I)
# Never in scope even if a pattern above fires: passive, non-emitting accessories.
RF_EXCLUDE = re.compile(r"\b(antenna|case|cover|pouch|holster|clip|lanyard|windscreen"
                        r"|pop filter|stand|boom arm|cable|adapter plate|mount)\b", re.I)

# ------------------------------------------------------- FCC ID extraction
FCC_RE = re.compile(
    r"FCC\s*(?:IDENTIFIER|IDENT|ID|No\.?|Number)?\s*[:\-#]*\s*"
    r"([A-Z0-9]{3,5}[\-\s]?[A-Z0-9\-]{2,14})", re.I)
# Regulatory boilerplate ("FCC Part 15", "FCC Rules", "FCC Class B") is not an ID.
BAD_FCC = re.compile(r"^(id|number|none|n/?a|not|available|compliance|certified|approved"
                     r"|label|part\d*|rules?\d*|subpart\w*|section\d*|cfr\d*|class[ab]?)$",
                     re.I)


def find_fcc_id(page_html):
    """(value, where) read off a product page, or (None, why-not). Label required."""
    txt = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page_html, flags=re.S | re.I)
    txt = _html.unescape(re.sub(r"<[^>]+>", " ", txt))
    txt = re.sub(r"\s+", " ", txt)
    for m in FCC_RE.finditer(txt):
        val = m.group(1).strip().rstrip(".,;)").replace(" ", "").upper()
        if BAD_FCC.match(val) or len(val) < 4 or not re.search(r"\d", val):
            continue
        return val, txt[max(0, m.start() - 90):m.end() + 60].strip()
    if re.search(r"\bFCC\b", txt):
        m = re.search(r".{0,80}\bFCC\b.{0,80}", txt)
        return None, "mentions FCC, no parseable ID :: " + (m.group(0) if m else "")
    return None, "no 'FCC' string on the page"


def in_rf_scope(title, category):
    """True only for RF emitters. Category or title may qualify; excludes win."""
    t = title or ""
    if RF_EXCLUDE.search(t):
        return False, "excluded accessory"
    if str(category or "") in RF_CATEGORIES:
        return True, "RF category %s" % category
    m = RF_TITLE.search(t)
    if m:
        return True, "title match %r" % m.group(0)
    return False, "not RF"


def _log(row):
    try:
        row["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def add_known_reject(asins):
    """Do-not-relist for ended-for-cause items: the prefilter's known_reject list.
    Deliberately NOT the blacklist -- see the module docstring."""
    try:
        have = {l.strip().upper() for l in open(KNOWN_REJECT) if l.strip()}
    except OSError:
        have = set()
    new = [a.upper() for a in asins if a and a.upper() not in have]
    if new:
        with open(KNOWN_REJECT, "a") as f:
            for a in new:
                f.write(a + "\n")
    return new


def fetch_listings(pytoken):
    rows, off = [], 0
    while True:
        r = requests.get(PY + "/listings", headers={"Authorization": "Bearer " + pytoken},
                         params={"limit": 50, "offset": off}, timeout=90)
        d = r.json()
        d = d.get("data", d) if isinstance(d, dict) else d
        if not d:
            break
        rows += d
        off += 50
        if len(d) < 50:
            break
    return rows


def amazon_page(asin, cb_token):
    try:
        from scrape_amazon_incremental import scrape_amazon_with_crawlbase
    except Exception as e:
        return "", "amazon scraper import failed: %s" % e
    r = scrape_amazon_with_crawlbase("https://www.amazon.com/dp/%s" % asin, cb_token)
    if not r:
        return "", "crawlbase fetch failed"
    b = r.get("body", b"")
    h = b.decode("utf-8", "ignore") if isinstance(b, bytes) else str(b)
    if not h or re.search(r"Page Not Found", h):
        return "", "amazon page dead (%d bytes)" % len(h)
    return h, ""


def cap_of(listing):
    return (listing.get("price") or 0) / 100.0 * (listing.get("quantity_multiplier") or 1)


def main():
    ap = argparse.ArgumentParser(description="Fix or end RF listings with no FCC ID")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max", type=int, default=60, help="Listings acted on per run")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

    import alt_source
    cb = alt_source.crawlbase_token()
    pytoken = py_login()
    ebtoken = _load_token()

    rows = fetch_listings(pytoken)
    scope = []
    for L in rows:
        ok, why = in_rf_scope(L.get("title"), L.get("category"))
        if ok:
            scope.append((L, why))
    log.info("%d active listing(s); %d in RF scope", len(rows), len(scope))
    if not scope:
        print("FCC GUARD  in-scope 0 | fixed 0 | ended 0 | cap freed $0.00")
        return

    fixed, ended, skipped, failed = [], [], [], []
    for L, why in scope[:args.max]:
        item = L.get("itemid")
        asin = (L.get("product") or {}).get("product_id") or L.get("destination_product_id")
        specs, title, _desc = SR.get_listing(item, ebtoken)
        if any(k.strip().lower() == SPEC_NAME.lower() for k in specs):
            skipped.append(item)                      # already compliant: never touch
            continue
        page, err = amazon_page(asin, cb) if asin else ("", "no ASIN on the listing")
        fcc, where = (None, err) if not page else find_fcc_id(page)

        if fcc:
            if args.dry_run:
                log.info("[DRY] FIX %s %s -> %s (%s)", item, asin, fcc, why)
                fixed.append((item, asin, fcc))
                continue
            specs[SPEC_NAME] = [fcc]
            ack, msgs = SR.revise_specifics(item, specs, ebtoken)
            after, _t, _d = SR.get_listing(item, ebtoken)
            present = any(k.strip().lower() == SPEC_NAME.lower() for k in after)
            _log({"action": "fix", "item": item, "asin": asin, "fcc": fcc,
                  "where": where[:200], "ack": ack, "verified": present, "msgs": msgs[:2]})
            if present:
                fixed.append((item, asin, fcc))
                log.info("FIXED %s %s -> FCC ID %s (verified)", item, asin, fcc)
            else:
                failed.append((item, asin, "revise ack=%s" % ack))
                log.warning("FIX FAILED %s %s ack=%s %s", item, asin, ack, msgs[:1])
        else:
            if args.dry_run:
                log.info("[DRY] END %s %s ($%.2f) -- %s", item, asin, cap_of(L), where[:70])
                ended.append((item, asin, cap_of(L)))
                continue
            ended.append((item, asin, cap_of(L)))
            _log({"action": "end", "item": item, "asin": asin, "fcc": None,
                  "where": where[:200], "cap": cap_of(L), "scope": why})

    still = set()
    if ended and not args.dry_run:
        ids = [e[0] for e in ended]
        r = requests.post(PY + "/listings/bulk_delist",
                          headers={"Authorization": "Bearer " + pytoken,
                                   "Content-Type": "application/json"},
                          data=json.dumps({"itemids": ids, "shred": False}), timeout=90)
        log.info("bulk_delist %d -> HTTP %d %s", len(ids), r.status_code, r.text[:80])
        added = add_known_reject([e[1] for e in ended])
        log.info("known_reject += %d ASIN(s)", len(added))
        # bulk_delist is async (2-3 min), so poll rather than trust the response
        for att in range(1, 6):
            time.sleep(45)
            still = {L.get("itemid") for L in fetch_listings(pytoken)} & set(ids)
            log.info("verify poll %d: %d of %d still active", att, len(still), len(ids))
            if not still:
                break
        if still:
            log.warning("%d listing(s) still active after polling: %s", len(still), sorted(still))

    freed = sum(e[2] for e in ended)
    print("=" * 64)
    print("FCC GUARD  in-scope %d | fixed %d | ended %d | already-compliant %d | failed %d"
          % (len(scope), len(fixed), len(ended), len(skipped), len(failed)))
    print("  cap freed: $%.2f%s" % (freed, "  [DRY RUN]" if args.dry_run else ""))
    if still:
        print("  WARNING: %d ending(s) not yet confirmed gone" % len(still))
    for item, asin, fcc in fixed:
        print("    FIXED  %-13s %-12s FCC ID %s" % (item, asin, fcc))
    for item, asin, c in ended:
        print("    ENDED  %-13s %-12s $%.2f" % (item, asin, c))
    for item, asin, w in failed:
        print("    FAILED %-13s %-12s %s" % (item, asin, w))
    print("=" * 64)


if __name__ == "__main__":
    main()

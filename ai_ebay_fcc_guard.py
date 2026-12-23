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
#
# Category membership alone puts a listing in scope, so ONLY categories whose
# every plausible occupant carries a radio belong here. Mixed categories --
# headphones (wired and Bluetooth share a leaf), printers, thermometers, scales
# -- are deliberately NOT listed: they are carried by RF_TITLE instead, so a
# wired in-ear monitor in the same leaf as a Bluetooth headset stays out.
# Reviewed comprehensively 2026-12-01 against every live listing in the store
# after the SOUYIE GPS smart-watch hide (227641476742) showed walkie-talkies
# were the only family covered.
RF_CATEGORIES = {
    "119110",   # Consumer Electronics > Radio Communication > Walkie Talkies, Two-Way Radios
    "48725",    # Consumer Electronics > Radio Communication > Other
    "15052",    # Business & Industrial > Surveillance & Alarm > Two-Way Radios
    # --- smart watches / wearables with radios (the 227641476742 gap) ---
    "111289",   # Jewelry & Watches > Watches, Parts & Accessories > Smart Watches
    "15277",    # Watches > Wristwatches (GPS/smart sport watches live here)
    "1277",     # Kids' watches, incl. 4G/cellular phone watches
    "126396",   # Fitness technology / activity trackers
    "15274",    # Wearables / smart bracelets (3 hides landed here 2026-12-02;
                #   all three were caught by title, not by this entry)
    # --- drones and their RC transmitters ---
    "123847", "100058", "117032", "179697", "11742",
    # --- WiFi digital picture frames ---
    "150044", "103925", "115949",
    # --- GPS trackers and navigation ---
    "156955", "35", "149976",
    # --- garage door / gate RF remotes (315-390 MHz transmitters) ---
    "180964", "115699", "117027", "85899",
    # --- wireless doorbell / security cameras ---
    "88433",
}
# Categories that must NEVER qualify, whatever a title pattern says. Guards
# against unit abbreviations reading as radio bands -- "5g Fiber" on a protein
# shake matched \b5g\b during the 2026-12-01 review. Caught by test.
NEVER_RF_CATEGORIES = {
    "11776",    # Health & Beauty > Dietary Supplements / nutrition shakes
}
# Title patterns for RF emitters. Kept explicit -- "wireless" alone is far too broad
# (a wireless charger is not an RF transmitter in eBay's sense).
RF_TITLE = re.compile(
    r"\b(walkie[\s-]?talkie|two[\s-]?way radio|ham radio|cb radio|frs|gmrs|uhf|vhf"
    r"|wireless microphone|karaoke microphone|lavalier|lapel mic|microphone system"
    r"|wireless transmitter|rf transmitter|rf receiver|wireless receiver"
    r"|key ?fob|keyless entry remote|transponder|remote control transmitter"
    r"|baby monitor|wireless doorbell|doorbell camera|rf remote"
    # --- added 2026-12-01 (comprehensive RF review) ---
    r"|smart ?watch|fitness tracker|activity tracker|smart band|fitness band"
    r"|gps (?:watch|tracker|navigator|navigation|receiver|unit|speedometer)"
    r"|kids? watch|children'?s? watch|phone watch"
    r"|bluetooth|wi-?fi|cellular|lte|sim card"
    r"|drone|quadcopter|fpv|rc transmitter|radio control"
    # RC vehicles ship with a 2.4 GHz transmitter; weather stations use a
    # 433 MHz / WWVB sensor link. Both were previously reachable only via
    # category, which is not actionable evidence here. Added 2026-12-01.
    r"|rc (?:car|truck|boat|plane|helicopter|drift)|drift car"
    r"|wireless[\w\s,'\"-]{0,24}weather station"
    r"|weather station[\w\s,'\"-]{0,24}(?:wireless|wwvb)"
    r"|security camera|ip camera|trail camera|wireless camera"
    r"|digital (?:picture|photo) frame"
    r"|tws|wireless (?:earbud|headphone|headset|speaker)"
    r"|wi-?fi router|wireless router|range extender|wi-?fi extender|repeater"
    r"|access point|hotspot|mesh (?:wifi|network)"
    r"|air ?tag|bluetooth tracker|key finder"
    # "smart tag" on its own is NOT evidence of a transmitter. LEGO sells
    # "SMART Play ... SMART Tags" sets whose tags are printed/passive NFC and
    # need no FCC ID -- 3 of the 19 production blocks on 2026-12-02 were those
    # sets. Require a tracking word within 40 chars either side. Real trackers
    # still match here, and also via "air ?tag"/"bluetooth tracker" anyway.
    r"|smart ?tags?\d*(?=[^.]{0,40}\b(?:track\w*|locat\w*|find\w*|gps|bluetooth)\b)"
    r"|\b(?:track\w*|locat\w*|find\w*|gps|bluetooth)\b(?=[^.]{0,40}smart ?tags?\d*)"
    r"|garage door (?:opener|remote)|wireless keypad|smart lock"
    # Remote dog-training collars are 400-900 MHz transmitters; 36 were live with
    # no FCC ID on 2026-12-03 and no pattern above named them.
    # A plain (martingale / prong) training collar has no radio, so "training
    # collar" only counts next to "remote".
    r"|shock collar|training collar[\w\s,'\"/()-]{0,60}remote|remote[\w\s,'\"/()-]{0,40}training collar"
    r"|wireless (?:dog )?fence)"
    # Plurals. "Walkie Talkies" never matched the singular-only alternation --
    # a latent gap in the original guard that category coverage masked, found
    # 2026-12-01 when category stopped being actionable. Caught by test.
    r"(?:e?s)?\b", re.I)
# Cellular generations only count next to a networking word, never as a unit.
RF_CELLULAR = re.compile(r"\b[45]\s?g\b(?=[^.]{0,60}\b(?:lte|cellular|sim|network|watch"
                         r"|tracker|hotspot|phone|wi-?fi)\b)", re.I)
# Never in scope even if a pattern above fires: passive, non-emitting accessories,
# and wired variants that share a leaf with their wireless siblings.
RF_EXCLUDE = re.compile(r"\b(antenna|case|cover|pouch|holster|clip|lanyard|windscreen"
                        r"|pop filter|stand|boom arm|cable|adapter plate|mount"
                        # --- added 2026-12-01 ---
                        r"|wallet|card holder|sleeve|skin|bumper|strap|band only"
                        r"|screen protector|charging dock|wall charger"
                        r"|wood router|router tool|router bit|plunge router|woodworking"
                        r"|outlet extender|extension cord|outlet splitter|power strip"
                        r"|surge protector|lap counter)\b", re.I)
# "Wired" excludes ONLY audio gear, where it means "no radio". It must not
# exclude e.g. a "Wired Vehicle GPS Tracker", which is hard-wired to the car
# battery but still a cellular/GPS transmitter. Caught by test.
AUDIO_RE = re.compile(r"\b(earbud|earphone|headphone|headset|in[\s-]?ear monitor|iem"
                      r"|speaker|microphone|mic)\b", re.I)
WIRED_RE = re.compile(r"\bwired\b", re.I)
RADIO_STRONG = re.compile(r"\b(bluetooth|wi-?fi|cellular|lte|gps|sim|tws|rf|zigbee|z-wave"
                          r"|wireless)\b", re.I)
# A watch is in scope only if it carries a radio. A plain analogue/quartz or
# mechanical watch is NOT an RF device, per standing rule 2026-11-23-A.
WATCH_RE = re.compile(r"\bwatch(es)?\b", re.I)
WATCH_RADIO = re.compile(r"\b(smart ?watch|gps|bluetooth|wi-?fi|cellular|lte|sim"
                         r"|fitness|activity|heart rate|notification|call)\b", re.I)
WATCH_NO_RADIO = re.compile(r"\b(quartz|analog(?:ue)?|mechanical|automatic"
                            r"|self[\s-]?winding)\b", re.I)

# ------------------------------------------------------- FCC ID extraction
FCC_RE = re.compile(
    r"FCC\s*(?:IDENTIFIER|IDENT|ID|No\.?|Number)?\s*[:\-#]*\s*"
    r"([A-Z0-9]{3,5}[\-\s]?[A-Z0-9\-]{2,14})", re.I)
# Regulatory boilerplate ("FCC Part 15", "FCC Rules", "FCC Class B") is not an ID.
BAD_FCC = re.compile(r"^(id|number|none|n/?a|not|available|compliance|certified|approved"
                     r"|label|part\d*|rules?\d*|subpart\w*|section\d*|cfr\d*|class[ab]?)$",
                     re.I)


def find_fcc_id(page_html):
    """Only labeled visible text. Never match tokens in URLs, scripts or offers."""
    txt = re.sub(r"(?is)<(script|style|noscript|template)\b[^>]*>.*?(?:</\1\s*>|$)", " ", page_html)
    txt = _html.unescape(re.sub(r"<!--.*?-->|<[^>]+>", " ", txt, flags=re.S))
    txt = re.sub(r"(?i)(?:https?://|www\.|offerListingId)\S*", " ", txt)
    txt = re.sub(r"\s+", " ", txt)
    ids = {}
    for m in re.finditer(r"(?i)(?<![\w%+/=?&#.-])FCC\s+(?:ID(?:ENTIFIER)?|NO\.?|NUMBER)"
                         r"(?:\s*[:#-]\s*|\s+)([A-Z0-9][A-Z0-9-]{3,16})(?![\w%+/=&-])", txt):
        val = m[1].upper()
        if (not BAD_FCC.match(val) and re.search(r"\d", val)
                and re.fullmatch(r"(?:2[A-Z0-9]{4}|[A-Z][A-Z0-9]{2})[A-Z0-9-]+", val)
                and not val.endswith("-")):
            ids[val] = m.group(0)
    if len(ids) == 1:
        return next(iter(ids.items()))
    if ids:
        return None, "conflicting FCC IDs"
    return None, "mentions FCC, no parseable ID" if re.search(r"(?i)\bFCC\b", txt) else "no 'FCC' string on the page"


def in_rf_scope(title, category):
    """True only for RF emitters. Category or title may qualify; excludes win.

    Order matters: the never-RF category list and the accessory/wired excludes
    are checked BEFORE anything can qualify, and the watch carve-out is checked
    before the generic title patterns, so a quartz watch cannot be dragged in
    by a stray word.
    """
    t = title or ""
    cat = str(category or "")
    from fcc_scope import nonradio
    if nonradio(t):
        return False, "excluded: passive or non-radio"
    if cat in NEVER_RF_CATEGORIES:
        return False, "never-RF category %s" % cat
    from radio_filter import RADIO, why as radio_ban
    if RADIO.search(t) and not radio_ban(t):
        return False, "excluded: passive radio accessory"
    if RF_EXCLUDE.search(t):
        return False, "excluded: %r" % RF_EXCLUDE.search(t).group(0)
    # Wired AUDIO only: a wired in-ear monitor has no radio, but a wired-to-
    # battery GPS tracker certainly does.
    if WIRED_RE.search(t) and AUDIO_RE.search(t) and not RADIO_STRONG.search(t):
        return False, "wired audio, no radio"
    # Watches: a radio must be evidenced. Applies even in an RF category, so a
    # plain quartz watch mis-filed under Smart Watches still stays out.
    if WATCH_RE.search(t):
        m = WATCH_RADIO.search(t)
        if m:
            return True, "watch with radio: %r" % m.group(0)
        if WATCH_NO_RADIO.search(t):
            return False, "analogue/quartz watch, no radio"
        return False, "watch, no radio evidence"
    m = RF_TITLE.search(t)
    if m:
        return True, "title match %r" % m.group(0)
    m = RF_CELLULAR.search(t)
    if m:
        return True, "cellular band near a network word: %r" % m.group(0)
    # Category membership is NOT sufficient to act. This store's categories are
    # unreliable -- PriceYak mis-files routinely and Step 0-CAT2 exists to
    # repair it -- so an RF category with no radio word in the title usually
    # means a miscategorised non-radio, not an unlabelled transmitter. The
    # 2026-12-01 dry run proposed ending 31 such listings: motor oil, gear oil,
    # beach towels, sunscreen, dog toys, a door handle. Since this guard ENDS
    # listings, category-only matches go to review(), never to an action.
    # Caught by test.
    if cat in RF_CATEGORIES:
        return False, "RF category %s but no title radio signal -- review only" % cat
    return False, "not RF"


def needs_rf_review(title, category):
    """True for 'RF category, but the title shows no radio' -- report, never act.

    Separated from in_rf_scope precisely so a miscategorised listing can be
    surfaced to a human without becoming an automatic end.
    """
    t = title or ""
    cat = str(category or "")
    if cat not in RF_CATEGORIES:
        return False, "not an RF category"
    if in_rf_scope(t, cat)[0]:
        return False, "already actionable in scope"
    if cat in NEVER_RF_CATEGORIES or RF_EXCLUDE.search(t):
        return False, "excluded"
    return True, "RF category %s, no title radio signal" % cat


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
        if not title:
            failed.append((item, asin, "unverified eBay listing"))
            continue
        if any(k.strip().lower() == SPEC_NAME.lower() for k in specs):
            skipped.append(item)                      # already compliant: never touch
            continue
        page, err = amazon_page(asin, cb) if asin else ("", "no ASIN on the listing")
        from fcc_gate import evidence
        try:
            from fcc_gate import source
            if page:
                actual, details = source(asin, page)
                from fcc_scope import nonradio, STRONG
                if nonradio(actual) or (re.search(r"(?i)\b(?:infrared|IR) (?:remote|control)", details)
                                        and not STRONG.search(actual + " " + details)):
                    failed.append((item, asin, "non-RF source, review only"))
                    continue
            model = next((v[0] for k, v in specs.items() if k.lower() == "model" and v
                          and v[0].lower() not in {"does not apply", "n/a", "unknown"}), None)
            fcc, where = evidence(asin, page, model) if page else (None, err)
        except ValueError:
            fcc, where = None, "unverified source"
        if not page or where.startswith(("unverified", "conflicting")):
            failed.append((item, asin, where))
            log.warning("HOLD %s: %s", item, where)
            continue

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

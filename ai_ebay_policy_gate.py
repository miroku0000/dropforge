# -*- coding: utf-8 -*-
"""
OFF-EBAY CONTENT GATE -- standing policy enforcement on newly-created listings.

WHY THIS IS A POST-CREATE GATE AND NOT A PRE-AddItem ONE
--------------------------------------------------------
We never call AddItem. Traced 2026-10-17: we submit a bare ASIN to PriceYak
(`requests/create_batch`); PriceYak then fetches Amazon, builds the eBay
description from its own template, injects its own tracking beacon, and creates
the listing itself. Nothing in this repo writes a description -- none of the
template markers ("Source Sans Pro", "max-height: 520px") exist here, and no
airotate step calls update_item_description.

So there is no point in our pipeline where the listing text exists but the
listing does not. The earliest hook we actually control is immediately AFTER
creation, in the same airotate cycle (Step 6d, right after Step 4 lists and
Step 6 stops the uploader). That shrinks exposure from "until eBay notices" --
the URPOWER listing sat hidden for an unknown period -- to minutes.

WHAT IT DOES
------------
For every listing created in the last --hours window:
  HIGH  seller-authored off-eBay content (external sales URL, email, phone with
        a contact cue, "visit our website", "buy direct", socials)
        -> strip the offending sentences and revise the description
        -> if it still scans HIGH after stripping: QUARANTINE the ASIN and leave
           the listing for review (ending a non-hidden listing needs approval)
  INFRA PriceYak's own beacon (eb.fixelpixel.net) / Google Fonts link
        -> COUNT AND LOG ONLY, never mass-revise. This is on 95.2% of the
           catalogue (5,367/5,637 measured 2026-10-17) and is what got listing
           227571690180 hidden. Stripping it would mean ~400 revisions a day
           against a quota already failing on item specifics, and PriceYak
           re-injects it on every reprice. It needs an upstream fix at PriceYak;
           grinding it listing-by-listing would be theatre.
  LOW   Amazon warranty boilerplate ("contact us at any time")
        -> log only. 12 such listings exist and eBay has flagged none.

Quarantined ASINs are written to data/policy_quarantine_asins.txt and consumed by
listing_prefilter.load_policy_quarantine(), so a quarantined product is never
re-submitted. Everything stripped is appended to data/policy_gate_log.jsonl.

Usage:
    python ai_ebay_policy_gate.py                     # dry-run, last 36h
    python ai_ebay_policy_gate.py --hours 24 --apply  # airotate Step 6d
    python ai_ebay_policy_gate.py --all --apply       # whole catalogue
"""
import argparse
import datetime
import json
import logging
import os
import re
import sys

import requests

import config
from policy_content_filter import (classify, strip_violations, unescape_description, scan,
                                   external_refs, strip_external_refs, mask_phone_shaped,
                                   residual_is_infra_only)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"),
              logging.StreamHandler()],
)
log = logging.getLogger(__name__)

DATA_DIR = os.path.join("..", "data")
QUARANTINE_FILE = os.path.join(DATA_DIR, "policy_quarantine_asins.txt")
GATE_LOG = os.path.join(DATA_DIR, "policy_gate_log.jsonl")
TRADING = "https://api.ebay.com/ws/api.dll"

try:
    from notify import send as notify_send
except Exception:                                      # pragma: no cover
    def notify_send(title, message, priority="default", tags=None):
        log.info("[NOTIFY-FALLBACK] %s :: %s", title, message)


def py_listings():
    tok = requests.post("https://www.priceyak.com/v0/account/%s/api_login" % config.PY_ACCOUNT_ID,
                        json={"api_key": config.PY_API_KEY}, timeout=30).json()["token"]
    out, off = [], 0
    while off <= 20000:
        d = requests.get("https://www.priceyak.com/v0/account/%s/listings" % config.PY_ACCOUNT_ID,
                         headers={"Authorization": "Bearer " + tok},
                         params={"count": 200, "offset": off}, timeout=120).json().get("data", [])
        if not d:
            break
        out += d
        off += 200
    return [L for L in out if L.get("active")]


SEEN_FILE = os.path.join(DATA_DIR, "policy_gate_seen.tsv")
SEEN_KEEP_DAYS = 10


def load_seen(path=None, today=None):
    """Item ids inspected in the last SEEN_KEEP_DAYS days (older rows are dropped)."""
    path = path or SEEN_FILE
    today = today or datetime.date.today()
    keep, ids = [], set()
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split("\t")
                if len(parts) != 2:
                    continue
                try:
                    age = (today - datetime.date.fromisoformat(parts[1])).days
                except ValueError:
                    continue
                if age <= SEEN_KEEP_DAYS:
                    keep.append(line.strip())
                    ids.add(parts[0])
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(keep) + ("\n" if keep else ""))
    except OSError:
        pass
    return ids


def mark_seen(iid, path=None, today=None):
    try:
        with open(path or SEEN_FILE, "a", encoding="utf-8") as f:
            f.write("%s\t%s\n" % (iid, (today or datetime.date.today()).isoformat()))
    except OSError as e:
        log.warning("could not record inspected listing %s: %s", iid, e)


def get_item(iid, token):
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            '<RequesterCredentials><eBayAuthToken>%s</eBayAuthToken></RequesterCredentials>'
            '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel></GetItemRequest>' % (token, iid))
    h = {"X-EBAY-API-COMPATIBILITY-LEVEL": "967", "X-EBAY-API-CALL-NAME": "GetItem",
         "X-EBAY-API-SITEID": "0", "Content-Type": "text/xml"}
    t = requests.post(TRADING, data=body.encode("utf-8"), headers=h, timeout=60).text
    if "Call usage limit" in t or "<ErrorCode>518</ErrorCode>" in t:
        return None, None, "QUOTA", {}
    title = (re.search(r"<Title>(.*?)</Title>", t, re.S) or [None, ""])[1]
    desc = (re.search(r"<Description>(.*?)</Description>", t, re.S) or [None, ""])[1]
    hidden = "Offering to Buy or Sell Outside" in t or "is hidden until" in t
    # Item specifics too (2026-11-28): a toll-free number can arrive as a
    # specific ("Manufacturer Contact Information"), not only in the body copy.
    specs = {}
    for nv in re.findall(r"<NameValueList>(.*?)</NameValueList>", t, re.S):
        n = re.search(r"<Name>(.*?)</Name>", nv, re.S)
        if not n:
            continue
        specs[n.group(1)] = re.findall(r"<Value>(.*?)</Value>", nv, re.S)
    return title, desc, ("HIDDEN" if hidden else "ok"), specs


def quarantine(asin, reason):
    if not asin:
        return
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        have = set()
        if os.path.exists(QUARANTINE_FILE):
            have = {l.split("\t")[0].strip().upper()
                    for l in open(QUARANTINE_FILE, encoding="utf-8") if l.strip()
                    and not l.startswith("#")}
        if asin.upper() in have:
            return
        with open(QUARANTINE_FILE, "a", encoding="utf-8") as f:
            f.write("%s\t%s\t%s\n" % (asin.upper(), datetime.date.today().isoformat(), reason[:120]))
    except OSError as e:
        log.warning("could not write quarantine file: %s", e)


def gate_log(rec):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(GATE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser(description="Off-eBay content gate for new listings")
    ap.add_argument("--hours", type=int, default=36, help="Only listings created in the last N hours")
    ap.add_argument("--all", action="store_true", help="Scan every active listing")
    ap.add_argument("--apply", action="store_true", help="Strip + revise (default: dry-run)")
    ap.add_argument("--max", type=int, default=600, help="Max listings to GetItem in one run")
    args = ap.parse_args()

    import ebay_utils                                  # slow import; after arg parsing
    from ebay_limits import _load_token
    token = _load_token()

    listings = py_listings()
    cutoff = datetime.datetime.now().timestamp() - args.hours * 3600
    scope = listings if args.all else [L for L in listings if (L.get("created_time") or 0) >= cutoff]
    # Newest first, and never the same listing twice. Before 2026-12-03 the scope was
    # cut to --max in API order: with 400+ listings created a day the 36h window held
    # more than 600, so some new listings were never inspected, while the ones that
    # were got re-fetched on every run. Skipping inspected ids also lets this run
    # several times a day (run_policy_midday.bat) for the cost of the new listings only.
    seen = load_seen()
    n_window = len(scope)
    scope = sorted((L for L in scope if str(L.get("itemid") or "") not in seen),
                   key=lambda L: -(L.get("created_time") or 0))
    log.info("policy gate: %d in window, %d already inspected, %d to check (max %d)",
             n_window, n_window - len(scope), len(scope), args.max)
    scope = scope[:args.max]
    log.info("policy gate: %d active, %d in scope (%s), mode=%s",
             len(listings), len(scope), "all" if args.all else "last %dh" % args.hours,
             "APPLY" if args.apply else "DRY-RUN")
    if not scope:
        log.info("nothing in scope")
        return 0

    counts = {"CLEAN": 0, "LOW": 0, "INFRA": 0, "HIGH": 0}
    stripped, quarantined, hidden_found, checked = [], [], [], 0
    extref_stripped, extref_quarantined = [], []
    beacon_only = []
    phoneshape_masked = []
    quota_hit = False
    errors = 0

    for L in scope:
        iid = str(L.get("itemid") or "")
        asin = ((L.get("product") or {}).get("product_id") or "")
        if not iid:
            continue
        # One transient network blip must not abort the batch. First live run
        # (2026-10-18) died on socket.gaierror after successfully cleaning one
        # listing, so the run produced no summary and 399 listings went
        # uninspected. Per-listing failures are now logged and skipped.
        try:
            title, desc, status, specs = get_item(iid, token)
        except Exception as e:
            log.warning("  %s: GetItem failed (%s) -- skipping", iid, str(e)[:90])
            errors += 1
            continue
        if status == "QUOTA":
            log.warning("GetItem quota exhausted after %d of %d checked -- stopping early; "
                        "%d listing(s) NOT inspected", checked, len(scope), len(scope) - checked)
            quota_hit = True
            break
        if title is None:
            continue
        checked += 1
        mark_seen(iid)
        raw = unescape_description(desc)
        sev, detail = classify(title, raw, specs)
        counts[sev] = counts.get(sev, 0) + 1
        if status == "HIDDEN":
            hidden_found.append(iid)
            log.warning("  %s is ALREADY HIDDEN by eBay (asin %s)", iid, asin)

        # EXTERNAL REFERENCES (2026-11-02). Listing 227592872100 was hidden for a
        # single PriceYak-injected Google Fonts <link> while classify() called it
        # INFRA and this gate skipped it. Third-party references are now stripped
        # on their own merits, regardless of severity, and a reference that cannot
        # be removed quarantines the ASIN rather than being left live.
        refs = external_refs(raw)
        if refs:
            kinds = sorted({k for k, _, _ in refs})
            hosts = sorted({h for _, h, _ in refs if h})
            log.warning("  EXTREF %s asin=%s kinds=%s hosts=%s", iid, asin, kinds, hosts[:4])
            if args.apply:
                clean, removed, residual = strip_external_refs(raw)
                if residual and residual_is_infra_only(residual):
                    # PriceYak's own beacon <img> cannot be stripped without
                    # risking product imagery (verified 2026-11-28). Log it;
                    # quarantining would block hundreds of ASINs from relisting
                    # over infrastructure we do not control.
                    beacon_only.append((iid, asin, hosts))
                    log.info("  -> beacon/infra-only residual on %s; logged, NOT quarantined", iid)
                    gate_log({"ts": datetime.datetime.now().isoformat(), "iid": iid,
                              "asin": asin, "action": "infra_residual_logged",
                              "hosts": hosts[:5], "kinds": kinds})
                    continue
                if residual:
                    quarantine(asin, "un-strippable external reference: %s"
                               % ";".join("%s@%s" % (k, h) for k, h, _ in residual[:3]))
                    extref_quarantined.append((iid, asin, hosts))
                    log.error("  -> EXTERNAL REF UN-STRIPPABLE, ASIN %s quarantined (%s)",
                              asin, hosts[:3])
                    gate_log({"ts": datetime.datetime.now().isoformat(), "iid": iid,
                              "asin": asin, "action": "extref_quarantined",
                              "hosts": hosts[:5], "kinds": kinds})
                    continue
                try:
                    ok = ebay_utils.update_item_description(iid, clean)
                except Exception as e:
                    log.warning("  %s: extref revise failed (%s) -- skipping", iid, str(e)[:90])
                    errors += 1
                    continue
                extref_stripped.append((iid, asin, hosts))
                log.info("  -> %s; removed %d external ref(s) %s",
                         "REVISED" if ok else "REVISE FAILED", len(removed), hosts[:3])
                gate_log({"ts": datetime.datetime.now().isoformat(), "iid": iid,
                          "asin": asin, "action": "extref_stripped" if ok else "extref_revise_failed",
                          "removed": removed[:5], "hosts": hosts[:5], "kinds": kinds})
                raw = clean
                sev, detail = classify(title, raw, specs)

        # PHONE-SHAPED PART NUMBERS (2026-12-09). Runs regardless of severity,
        # for the same reason the external-ref pass does: classify() returns no
        # `high` for "MPN: BZ-1537-197-0908", so a severity-gated pass would
        # never look at it -- and eBay hid listing 227654355521 over exactly
        # that string, seven minutes after it went live. See the long note on
        # mask_phone_shaped(): masking only collapses the separators and keeps
        # every digit, so applying it to an otherwise CLEAN listing is safe.
        # It MUST stay after the strip passes above -- masking a real cued phone
        # first would collapse its separators and leave PHONE unable to match,
        # turning a strip into a cosmetic edit (test_mpn_phone_guard.py pins this).
        masked_desc, masked_runs = mask_phone_shaped(raw)
        if masked_runs:
            log.warning("  PHONESHAPE %s asin=%s runs=%s", iid, asin,
                        [o for o, _ in masked_runs][:4])
            if args.apply:
                try:
                    ok = ebay_utils.update_item_description(iid, masked_desc)
                except Exception as e:
                    log.warning("  %s: phone-shape revise failed (%s) -- skipping",
                                iid, str(e)[:90])
                    errors += 1
                else:
                    phoneshape_masked.append((iid, asin, masked_runs))
                    log.info("  -> %s; masked %d phone-shaped run(s)",
                             "REVISED" if ok else "REVISE FAILED", len(masked_runs))
                    gate_log({"ts": datetime.datetime.now().isoformat(), "iid": iid,
                              "asin": asin,
                              "action": "phoneshape_masked" if ok else "phoneshape_revise_failed",
                              "masked": [list(m) for m in masked_runs[:5]]})
                    raw = masked_desc

        if sev != "HIGH":
            continue

        log.warning("  HIGH %s asin=%s  hits=%s", iid, asin, detail["high"][:4])
        if not args.apply:
            continue

        try:
            new_desc, removed = strip_violations(raw)
            still = scan(new_desc)["high"]
        except Exception as e:
            log.warning("  %s: strip failed (%s) -- skipping", iid, str(e)[:90])
            errors += 1
            continue
        if still:
            quarantine(asin, "un-redactable off-eBay content: %s" % ";".join(still[:3]))
            quarantined.append((iid, asin, still[:3]))
            log.error("  -> UN-REDACTABLE, ASIN %s quarantined (still: %s)", asin, still[:3])
            gate_log({"ts": datetime.datetime.now().isoformat(), "iid": iid, "asin": asin,
                      "action": "quarantined", "remaining": still[:5]})
            continue
        try:
            ok = ebay_utils.update_item_description(iid, new_desc)
        except Exception as e:
            log.warning("  %s: revise failed (%s) -- skipping", iid, str(e)[:90])
            errors += 1
            continue
        stripped.append((iid, asin, removed))
        log.info("  -> %s; removed %d sentence(s)", "REVISED" if ok else "REVISE FAILED", len(removed))
        gate_log({"ts": datetime.datetime.now().isoformat(), "iid": iid, "asin": asin,
                  "action": "stripped" if ok else "revise_failed",
                  "removed": removed[:5], "hits": detail["high"][:5]})

    log.info("=" * 60)
    # Report CHECKED, not scope size, and exit non-zero when a quota abort means
    # nothing was inspected: an all-zero summary with exit 0 reads as an all-clear
    # to airotate, which is exactly backwards. (Same guard as the pest sweep --
    # this version shipped without it and the first dry-run proved why it matters.)
    log.info("policy gate: %d of %d checked%s | %s", checked, len(scope),
             "  (QUOTA-TRUNCATED -- NOT an all-clear)" if quota_hit else "", counts)
    # Two DIFFERENT counters, and the names used to be close enough to be read
    # as one: "stripped+revised" counts policy-TEXT strips (contact info, off-eBay
    # phrasing) while "external refs stripped" counts off-eBay RESOURCE strips
    # (Google Fonts links, beacons). A run that revised 529 Google Fonts links
    # still shows 0 for the first, which was misread as "the counter is broken".
    # Spell out what each one counts.
    log.info("  policy-TEXT strips revised   : %d", len(stripped))
    log.info("  quarantined ASINs            : %d", len(quarantined))
    log.info("  already hidden               : %d  %s", len(hidden_found), hidden_found[:5])
    log.info("  external-RESOURCE refs stripped (e.g. Google Fonts): %d", len(extref_stripped))
    log.info("  external-RESOURCE refs quarantined                 : %d", len(extref_quarantined))
    log.info("  TOTAL listings revised by this run                 : %d",
             len(stripped) + len(extref_stripped))
    log.info("  beacon/infra residual logged (NOT quarantined): %d", len(beacon_only))
    log.info("  phone-shaped part numbers masked             : %d", len(phoneshape_masked))
    if errors:
        log.warning("  per-listing errors skipped: %d", errors)
    if counts.get("INFRA"):
        log.info("  INFRA (PriceYak beacon) on %d of %d checked -- NOT revised by design; "
                 "needs the upstream fix at PriceYak", counts["INFRA"], checked)
    if stripped or quarantined or hidden_found:
        notify_send("eBay policy gate: %d stripped, %d quarantined, %d hidden"
                    % (len(stripped), len(quarantined), len(hidden_found)),
                    "\n".join(["STRIPPED %s (%s)" % (i, a) for i, a, _ in stripped[:10]] +
                              ["QUARANTINED %s (%s)" % (i, a) for i, a, _ in quarantined[:10]] +
                              ["HIDDEN %s" % i for i in hidden_found[:10]]),
                    priority="high", tags="warning")
    if quota_hit and checked == 0:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

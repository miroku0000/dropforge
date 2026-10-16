# -*- coding: utf-8 -*-
"""
Title optimizer runner -- drives the EXISTING title software in ebay_utils.py
over a chosen set of listings.

The optimizer itself already existed and is NOT reimplemented here:
    ebay_utils.rate_title_with_llm(title, desc)  -> 1-10 score (cached 30d)
    ebay_utils.get_llm_title(desc)               -> new title via local Ollama
    ebay_utils.process_title(desc, title, MIN)   -> rates, regenerates, and
                                                    returns the BETTER of the two
    ebay_utils.update_item_title(item_id, title) -> ReviseFixedPriceItem
What was missing was a driver that points those at a specific cohort, snapshots
the old titles so the change is reversible, and refuses to push junk. That is
all this file adds.

Model comes from OLLAMA_MODEL_PRESET (fast=gemma3:1b, balanced=gemma3:4b,
quality=dolphin-mixtral:8x7b-v2.6). All five presets are present on ruby.

Usage:
    python ai_ebay_optimize_titles.py --items 227543616316,227525086174      # dry-run
    python ai_ebay_optimize_titles.py --from-file prob20.json --apply
    python ai_ebay_optimize_titles.py --restore data/title_restore_2026....json

WHY THE VALIDATION GATE EXISTS
------------------------------
A local 4B model asked for "just the title" will sometimes return a preamble
("Here's an optimized title:"), a refusal, an empty string, HTML entities, or a
title for a different product. process_title's own keep-the-better-rating check
catches poor titles but not malformed ones, and update_item_title will happily
truncate an 85-char answer to 77 chars + "..." -- which is a worse title than
the one we started with. So every candidate is checked before it goes live.
"""
import argparse
import datetime
import html
import json
import os
import re
import sys

import requests

DATA_DIR = os.path.join("..", "data")
TRADING_URL = "https://api.ebay.com/ws/api.dll"

PREAMBLE = re.compile(r"^\s*(here|sure|okay|ok|certainly|i\s|as an|title\s*:|error\b|"
                      r"optimized|generated|note\s*:)", re.I)
STOP = set("the a an for with and or of to in on at by from is are this that it".split())


def _tok(s):
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower())
            if w not in STOP and len(w) > 2}


def validate(old, new, brand):
    """Return (ok, reason). Conservative: anything odd is rejected, not fixed."""
    if not new or not new.strip():
        return False, "empty"
    n = new.strip()
    if n == old.strip():
        return False, "unchanged"
    if PREAMBLE.match(n):
        return False, "model preamble/refusal: %r" % n[:40]
    if len(n) < 20:
        return False, "too short (%d chars)" % len(n)
    if len(n) > 80:
        return False, "too long (%d chars)" % len(n)
    if re.search(r"&#|&[a-z]+;|[<>]", n):
        return False, "html entities or tags"
    if n.endswith("...") or n.endswith(".."):
        return False, "truncated with ellipsis"
    if n.isupper():
        return False, "ALL CAPS"
    shared = _tok(old) & _tok(n)
    if len(shared) < 2:
        return False, "shares only %d significant word(s) with the original -- likely a different product" % len(shared)
    if brand:
        b = re.sub(r"[^a-z0-9]", "", brand.lower())
        if b and b not in re.sub(r"[^a-z0-9]", "", n.lower()):
            return False, "brand %r dropped" % brand
    return True, "ok"


def get_description(item_id, token):
    """GetItem -> (title, description). Needed because the optimizer rates and
    generates FROM the description, not the title."""
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            '<RequesterCredentials><eBayAuthToken>%s</eBayAuthToken></RequesterCredentials>'
            '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel></GetItemRequest>'
            % (token, item_id))
    h = {"X-EBAY-API-COMPATIBILITY-LEVEL": "967", "X-EBAY-API-CALL-NAME": "GetItem",
         "X-EBAY-API-SITEID": "0", "Content-Type": "text/xml"}
    t = requests.post(TRADING_URL, data=body.encode("utf-8"), headers=h, timeout=60).text
    if "<ErrorCode>518</ErrorCode>" in t or "Call usage limit" in t:
        return None, "QUOTA"
    title = (re.search(r"<Title>(.*?)</Title>", t, re.S) or [None, ""])[1]
    desc = (re.search(r"<Description>(.*?)</Description>", t, re.S) or [None, ""])[1]
    return html.unescape(title), desc


def main():
    ap = argparse.ArgumentParser(description="Run the existing title optimizer over a cohort")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--items", help="Comma-separated eBay item IDs")
    g.add_argument("--from-file", help="JSON list of {iid, brand, ...}")
    g.add_argument("--restore", help="Restore titles from a snapshot file")
    ap.add_argument("--apply", action="store_true", help="Actually revise (default: dry-run)")
    ap.add_argument("--min-rating", type=int, default=9,
                    help="Regenerate when the current title rates below this (default 9)")
    ap.add_argument("--preset", choices=["fast", "balanced", "quality"], default=None,
                    help="Ollama preset; sets OLLAMA_MODEL_PRESET")
    args = ap.parse_args()

    if args.preset:
        os.environ["OLLAMA_MODEL_PRESET"] = args.preset

    import ebay_utils                      # slow import (persist_cache walk); do it after arg parsing
    from ebay_limits import _load_token
    token = _load_token()

    if args.restore:
        snap = json.load(open(args.restore, encoding="utf-8"))
        print("restoring %d title(s) from %s" % (len(snap), args.restore))
        for rec in snap:
            ok = ebay_utils.update_item_title(rec["iid"], rec["old_title"])
            print("  %-14s %s" % (rec["iid"], "restored" if ok else "FAILED"))
        return 0

    if args.items:
        targets = [{"iid": i.strip(), "brand": None} for i in args.items.split(",") if i.strip()]
    else:
        targets = json.load(open(args.from_file, encoding="utf-8"))

    print("targets: %d | mode: %s | preset: %s | min-rating: %d"
          % (len(targets), "APPLY" if args.apply else "DRY-RUN",
             os.environ.get("OLLAMA_MODEL_PRESET", "balanced"), args.min_rating))

    results, snapshot = [], []
    for t in targets:
        iid = str(t["iid"])
        print("\n" + "=" * 70)
        print("ITEM %s" % iid)
        live_title, desc = get_description(iid, token)
        if desc == "QUOTA":
            print("  eBay GetItem quota exhausted -- stopping early")
            break
        if not live_title:
            results.append((iid, "skip", "could not read listing", "", ""))
            continue
        if not desc or len(desc) < 40:
            results.append((iid, "skip", "description too thin to generate from", live_title, ""))
            print("  SKIP: description too thin (%d chars)" % len(desc or ""))
            continue

        new_title = ebay_utils.process_title(desc, live_title, args.min_rating)
        if new_title == live_title:
            results.append((iid, "keep", "optimizer kept the original", live_title, ""))
            continue

        ok, reason = validate(live_title, new_title, t.get("brand"))
        if not ok:
            print("  REJECTED: %s" % reason)
            results.append((iid, "reject", reason, live_title, new_title))
            continue

        if not args.apply:
            results.append((iid, "would-apply", "dry-run", live_title, new_title))
            continue

        snapshot.append({"iid": iid, "old_title": live_title, "new_title": new_title})
        applied = ebay_utils.update_item_title(iid, new_title)
        results.append((iid, "applied" if applied else "api-failed",
                        "" if applied else "ReviseFixedPriceItem rejected it", live_title, new_title))

    if snapshot:
        os.makedirs(DATA_DIR, exist_ok=True)
        path = os.path.join(DATA_DIR, "title_restore_%s.json"
                            % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        json.dump(snapshot, open(path, "w", encoding="utf-8"), indent=1)
        print("\nROLLBACK SNAPSHOT -> %s" % path)
        print("   restore with: python ai_ebay_optimize_titles.py --restore %s" % path)

    print("\n" + "=" * 70)
    import collections
    print("SUMMARY: %s" % dict(collections.Counter(r[1] for r in results)))
    for iid, status, reason, old, new in results:
        print("\n%-14s %s %s" % (iid, status.upper(), ("-- " + reason) if reason else ""))
        if new:
            print("   OLD (%2d): %s" % (len(old), old))
            print("   NEW (%2d): %s" % (len(new), new))
    return 0


if __name__ == "__main__":
    sys.exit(main())

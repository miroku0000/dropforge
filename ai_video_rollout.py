"""
Bulk rollout of Amazon product video onto eBay listings (100/day), with a control group.

Reuses the proven pipeline in ai_amazon_video_to_ebay.py:
    extract (raw Amazon PDP) -> pick -> remux HLS->MP4 -> Media API upload -> in-place attach

PRIORITISATION (tiers, highest value first)
    1  clicks >= 10 and no sales      -- the market reaches the page and does not buy
    2  clicks >= 1  and no sales
    3  impressions >= 300, no clicks  -- surfaced but never clicked
    4  everything else, by impressions
    9  no traffic data yet (newest listings)

CONTROL GROUP -- why it exists
    The question is "does eBay preferentially surface listings that have video?".
    Comparing video listings against ASINs that HAVE NO VIDEO answers a different
    question, because products without Amazon video differ systematically (cheaper,
    generic, unbranded). That is a biased control.
    So: among listings where a video IS available, a random HOLDOUT_PCT is assigned to
    control and deliberately left without video. Treatment and control then differ only
    in whether we attached -- which is the thing being tested.
    Set --holdout-pct 0 to roll out to everything and forfeit clean measurement.

QUOTA
    ReviseFixedPriceItem (the attach call) has a DAILY quota shared with the category
    fixer, return/handling revisions and the rest of airotate. The run aborts cleanly on
    the first quota error rather than burning the queue -- rerun after ~midnight Pacific.

Usage:
    python ai_video_rollout.py --plan                 # show the batch, touch nothing
    python ai_video_rollout.py --run                  # extract+upload+attach, 100 listings
    python ai_video_rollout.py --run --limit 25
    python ai_video_rollout.py --run --holdout-pct 0
    python ai_video_rollout.py --report               # cumulative rollout status
"""

import os
import re
import html
import hashlib
import json
import random
import argparse
import logging
import datetime
from collections import Counter

from ebay_limits import _load_token as load_ebay_token
import ai_amazon_video_to_ebay as vp

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
                    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"),
                              logging.StreamHandler()])
log = logging.getLogger(__name__)

DATA_DIR = vp.DATA_DIR
BASELINE = os.path.join(DATA_DIR, "video_experiment_baseline.json")
ROLLOUT_STATE = os.path.join(DATA_DIR, "video_rollout_state.json")
QUOTA_MARKERS = ("exceeded usage limit", "call usage limit")
HOLDOUT_DEFAULT = 20


def arm_for(item_id, holdout_pct):
    """Treatment/control assignment, derived from the item id.

    It must NOT come from a run-seeded RNG: the runner re-seeds with a fixed value
    every invocation, so the same draw sequence replays and assignment ends up
    correlated with position-in-run rather than random. Short retry runs then
    repeatedly hit the same early positions -- that is how the holdout drifted to 46%
    against an intended 20% on 2026-09-24/25. Hashing the item id is stable across
    runs, independent of batch length, and uniform.
    """
    h = hashlib.sha256(("vidarm:" + str(item_id)).encode()).hexdigest()
    return "control" if (int(h[:8], 16) % 100) < holdout_pct else "treatment"


def plain(s):
    """Strip markup before sending to the Media API. Listing titles carry HTML
    entities (&#8482;, &amp;) and occasional tags; createVideo rejects them with
    errorId 190017 'Markups are not permitted in description.'"""
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"[<>&]", " ", s)          # entities can survive a double-encode
    return re.sub(r"\s+", " ", s).strip()


def tier(v):
    if v.get("impr") is None:
        return 9
    if v["clicks"] >= 10 and v["sold_31d"] == 0:
        return 1
    if v["clicks"] >= 1 and v["sold_31d"] == 0:
        return 2
    if v["impr"] >= 300 and v["clicks"] < 1:
        return 3
    return 4


def load_json(p, default):
    return json.load(open(p)) if os.path.exists(p) else default


def build_queue(state):
    base = load_json(BASELINE, {"listings": {}})["listings"]
    pilot = load_json(vp.STATE_FILE, {})
    seen = set(state) | set(pilot)
    rows = []
    for iid, v in base.items():
        if iid in seen or not v.get("asin"):
            continue
        rows.append((tier(v), -(v.get("clicks") or 0), -(v.get("impr") or 0), iid, v))
    rows.sort()
    return rows


def main():
    ap = argparse.ArgumentParser(description="Bulk Amazon-video -> eBay rollout")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument("--holdout-pct", type=int, default=HOLDOUT_DEFAULT)
    args = ap.parse_args()

    state = load_json(ROLLOUT_STATE, {})

    if args.report:
        c = Counter(v.get("outcome", "?") for v in state.values())
        print("cumulative rollout: %d listings processed" % len(state))
        for k, n in c.most_common():
            print("   %-28s %4d" % (k, n))
        return

    queue = build_queue(state)
    batch = queue[:args.limit]
    if args.plan or not args.run:
        print("queue %d | batch %d | tiers %s" %
              (len(queue), len(batch), dict(Counter(r[0] for r in batch))))
        for t, _, _, iid, v in batch[:20]:
            print("  t%d %-14s impr=%-7.0f clicks=%-6.1f $%-8.2f %s" %
                  (t, iid, v.get("impr") or 0, v.get("clicks") or 0, v["price"], (v.get("title") or "")[:44]))
        if not args.run:
            return

    cb = vp._crawlbase_token()
    tok = load_ebay_token()
    stats = Counter()
    quota_hit = False

    for t, _, _, iid, v in batch:
        asin = v["asin"]
        st = state.setdefault(iid, {"asin": asin, "tier": t, "title": v.get("title"),
                                    "baseline": {"impr": v.get("impr"), "clicks": v.get("clicks"),
                                                 "sold_31d": v.get("sold_31d"), "price": v.get("price")},
                                    "queued_at": datetime.datetime.now().isoformat()})
        try:
            vids = vp.extract_videos(vp.fetch_pdp(asin, cb))
            pick = vp.pick_video(vids, v.get("title") or "")
            st["n_videos"] = len(vids)
            if not pick:
                st["outcome"] = "skipped: no video"
                stats["skipped: no video"] += 1
                continue
            st["pick"] = pick

            # assign treatment/control only among listings that HAVE a video
            if "arm" not in st:
                st["arm"] = arm_for(iid, args.holdout_pct)
            if st["arm"] == "control":
                st["outcome"] = "control (video available, deliberately not attached)"
                stats["control"] += 1
                continue

            dest = os.path.join(vp.VIDEO_DIR, "%s_%s.mp4" % (iid, asin))
            size = st.get("size") or vp.remux(pick["url"], dest)
            if not size:
                st["outcome"] = "remux failed"
                stats["remux failed"] += 1
                continue
            st["file"], st["size"] = dest, size

            if not st.get("video_id"):
                # Re-read the token each listing: it expires after 2h and a 100-listing
                # batch outlives that, producing mid-run 401s. _load_token refreshes
                # only when within 5 min of expiry, so this is nearly free.
                tok = load_ebay_token()
                vid, err = vp.create_video(tok, plain(pick["title"]) or plain(v.get("title")) or asin,
                                           plain(v.get("title")) or asin, size)
                if err:
                    st["outcome"] = err
                    stats["upload error"] += 1
                    if any(m in err.lower() for m in QUOTA_MARKERS):
                        quota_hit = True
                        break
                    continue
                st["video_id"] = vid
                code, txt = vp.upload_video(tok, vid, dest)
                st["upload_http"] = code

            ack, msg = vp.attach_video(tok, iid, st["video_id"])
            st["attach_ack"], st["attach_msg"] = ack, msg
            if ack in ("Success", "Warning"):
                st["outcome"] = "attached"
                st["attached_at"] = datetime.datetime.now().isoformat()
                stats["attached"] += 1
            else:
                st["outcome"] = "attach failed: " + msg[:90]
                stats["attach failed"] += 1
                if any(m in msg.lower() for m in QUOTA_MARKERS):
                    quota_hit = True
                    log.error("ReviseFixedPriceItem daily quota exhausted -- stopping cleanly. "
                              "Rerun after ~midnight Pacific.")
                    break
        except Exception as e:
            st["outcome"] = "EXC %s" % str(e)[:140]
            stats["exception"] += 1
        finally:
            json.dump(state, open(ROLLOUT_STATE, "w"), indent=1)

    print("\n=== rollout run %s ===" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    print("  batch requested : %d" % len(batch))
    for k, n in stats.most_common():
        print("  %-28s %4d" % (k, n))
    if quota_hit:
        print("  !! stopped early on eBay ReviseFixedPriceItem daily quota")
    print("  queue remaining : %d" % max(0, len(queue) - len(batch)))


if __name__ == "__main__":
    main()

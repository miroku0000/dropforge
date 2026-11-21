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

QUEUE -- rebuilt from the LIVE store every run (changed 2026-11-20)
    The queue used to come from data/video_experiment_baseline.json, a snapshot of
    the 3,309 listings active on 2026-09-22. The store turns over in weeks, so by
    November 1,131 attempts hit "You are not allowed to revise ended listings", the
    snapshot ran dry on 2026-11-09 and the step did nothing for 11 days while only
    58 of 3,755 active listings carried a video. Now each run asks PriceYak for the
    active listings and joins the newest traffic report for priority.

    What is known about an ASIN is reused when it comes back under a new item id:
      * "no video on Amazon"  -> not re-fetched for NO_VIDEO_TTL_DAYS
      * an uploaded video     -> re-attached if eBay still has it (unattached
                                 videos expire after 30 days), else re-uploaded
                                 from the MP4 kept in data/videos
    so a relisted product costs no Crawlbase call and no remux.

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
import io
import csv
import glob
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
NO_VIDEO_TTL_DAYS = 60     # re-check an ASIN that had no usable video after this long
MAX_TRIES = 3              # transient failures (exceptions, quota) are retried this often
RETRY_PREFIXES = ("EXC ", "createVideo", "remux failed", "attach failed: Your application",
                  "attach failed: System error")
ASIN_RE = re.compile(r"^B0[A-Z0-9]{8}$")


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


def _num(x):
    try:
        return float(str(x).replace(",", "").replace("%", "").strip() or 0)
    except ValueError:
        return 0.0


def traffic_now():
    """{item_id: {impr, clicks, sold_31d}} from the newest traffic report, or {}."""
    files = glob.glob(os.path.join(os.path.expanduser("~"), "Downloads",
                                   "eBay-ListingsTrafficReport-*.csv"))
    if not files:
        return {}
    try:
        raw = open(max(files, key=os.path.getmtime), encoding="utf-8-sig").read()
        raw = raw[raw.index("Listing title,"):]
        out = {}
        for r in csv.DictReader(io.StringIO(raw)):
            iid = (r.get("eBay item ID") or "").replace('="', "").replace('"', "").strip()
            if iid:
                out[iid] = {"impr": _num(r.get("Total impressions")),
                            "clicks": _num(r.get("Total page views")),
                            "sold_31d": _num(r.get("Quantity sold"))}
        # "Total page views" is mostly a 4-6 view burst every new listing gets on its
        # first day (not shoppers -- see traffic_clean.py), which made the priority
        # order close to random. Rank on on-eBay views gained after day 3 instead.
        try:
            import traffic_clean
            clean = traffic_clean.item_clean_views()
            for iid, v in out.items():
                v["clicks"] = clean.get(iid, 0.0)
        except Exception as e:
            log.warning("clean views unavailable (%s) -- ranking on raw page views", e)
        return out
    except Exception as e:
        log.warning("traffic report unreadable (%s) -- queueing without priority data", e)
        return {}


def active_listings():
    """{item_id: {asin, title, price}} for every active Amazon-sourced listing."""
    from ai_ebay_remove_oos_listings import py_login, fetch_active_listings
    out = {}
    for l in fetch_active_listings(py_login()):
        iid, asin = str(l.get("itemid") or ""), str(l.get("seller_sku") or "").strip().upper()
        if iid and ASIN_RE.match(asin):
            out[iid] = {"asin": asin, "title": l.get("title"),
                        "price": (l.get("price") or 0) / 100.0}
    return out


def asin_knowledge(state):
    """What earlier runs learned per ASIN, so a relisted product is not redone."""
    know = {}
    for st in state.values():
        asin = st.get("asin")
        if not asin:
            continue
        k = know.setdefault(asin, {})
        if st.get("pick") and not k.get("pick"):
            k["pick"] = st["pick"]
        if st.get("file") and os.path.exists(st["file"]):
            k["file"] = st["file"]
        if st.get("video_id"):
            k.setdefault("video_ids", []).append(st["video_id"])
        if (st.get("outcome") or "").startswith("skipped: no video"):
            q = st.get("queued_at") or ""
            if q > k.get("no_video_at", ""):
                k["no_video_at"] = q
    return know


def _retryable(st):
    return ((st.get("outcome") or "").startswith(RETRY_PREFIXES)
            and st.get("tries", 1) < MAX_TRIES)


def build_queue(state):
    """Active listings that still need a decision, best prospects first.
    Listings whose ASIN is already known to have no video are settled here, for free
    (returned separately; the caller saves them only on a real run)."""
    listings = active_listings()
    traffic = traffic_now()
    know = asin_knowledge(state)
    pilot = load_json(vp.STATE_FILE, {})
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=NO_VIDEO_TTL_DAYS)).isoformat()
    rows, settled = [], {}
    for iid, l in listings.items():
        if iid in pilot or (iid in state and not _retryable(state[iid])):
            continue
        v = dict(l)
        v.update(traffic.get(iid) or {"impr": None, "clicks": 0, "sold_31d": 0})
        k = know.get(l["asin"]) or {}
        if iid not in state and not k.get("pick") and k.get("no_video_at", "") > cutoff:
            settled[iid] = {"asin": l["asin"], "tier": tier(v), "title": l.get("title"),
                            "baseline": {"impr": v.get("impr"), "clicks": v.get("clicks"),
                                         "sold_31d": v.get("sold_31d"), "price": v.get("price")},
                            "queued_at": k["no_video_at"], "n_videos": 0,
                            "outcome": "skipped: no video (known ASIN)"}
            continue
        rows.append((tier(v), -(v.get("clicks") or 0), -(v.get("impr") or 0), iid, v))
    rows.sort()
    with_video = sum(1 for i in listings if (state.get(i) or {}).get("outcome") == "attached")
    reusable = sum(1 for r in rows if (know.get(r[4]["asin"]) or {}).get("pick"))
    print("active listings %d | carrying a video %d | queued %d (%d with a video already "
          "known) | known no-video %d" % (len(listings), with_video, len(rows), reusable,
                                          len(settled)))
    return rows, settled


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

    queue, settled = build_queue(state)
    batch = queue[:args.limit]
    if args.run and settled:
        state.update(settled)
        json.dump(state, open(ROLLOUT_STATE, "w"), indent=1)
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
    know = asin_knowledge(state)

    for t, _, _, iid, v in batch:
        asin = v["asin"]
        st = state.setdefault(iid, {"asin": asin, "tier": t, "title": v.get("title"),
                                    "baseline": {"impr": v.get("impr"), "clicks": v.get("clicks"),
                                                 "sold_31d": v.get("sold_31d"), "price": v.get("price")},
                                    "queued_at": datetime.datetime.now().isoformat()})
        st["tries"] = st.get("tries", 0) + 1
        k = know.get(asin) or {}
        try:
            if st.get("pick") or k.get("pick"):
                pick = st.get("pick") or k["pick"]      # known from an earlier listing
                stats["reused known video"] += 1
            else:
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

            if k.get("file"):                             # MP4 kept from an earlier listing
                dest, size = k["file"], os.path.getsize(k["file"])
            else:
                dest = os.path.join(vp.VIDEO_DIR, "%s_%s.mp4" % (iid, asin))
                size = st.get("size") or vp.remux(pick["url"], dest)
            if not size:
                st["outcome"] = "remux failed"
                stats["remux failed"] += 1
                continue
            st["file"], st["size"] = dest, size

            if not st.get("video_id"):
                # An earlier upload of this ASIN's video is reusable while eBay keeps it
                # (unattached videos expire 30 days after upload).
                tok = load_ebay_token()
                for old in reversed(k.get("video_ids") or []):
                    if vp.get_video(tok, old).get("status") == "LIVE":
                        st["video_id"] = old
                        stats["reused live upload"] += 1
                        break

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
                k.setdefault("video_ids", []).append(vid)
                know[asin] = k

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
            st["outcome"] = "EXC %s" % re.sub(r"token=[^&\s]+", "token=***", str(e))[:140]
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

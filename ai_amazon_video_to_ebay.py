"""
Amazon product video -> eBay listing video (pilot).

WHY
  eBay renders a listing video in the gallery, on the listing page. It can only help
  buyers who already clicked -- 74% of this store's listings get impressions and zero
  clicks, so video is NOT a store-wide lever. It is worth testing on the small set of
  listings that pull real click volume and still never convert.

WHAT IT DOES
  1. EXTRACT  Fetch the Amazon PDP through Crawlbase (raw HTML -- the structured
     `amazon-product-details` scraper returns videosCount=0 even when the page clearly
     has video, so we parse the embedded "videos":[...] blob ourselves).
  2. PICK     Choose one video per ASIN. Skips customer/influencer "review" clips
     (wrong rights profile and wrong tone for our own listing), prefers landscape,
     prefers a title that mentions the brand, targets 10-90s.
  3. FETCH    Amazon serves HLS (.m3u8). ffmpeg remuxes to eBay-compatible MP4
     (H.264/AAC, faststart) without re-encoding where possible.
  4. UPLOAD   Media API on **apim.ebay.com** (NOT api.ebay.com -- that host returns a
     bare empty 404 for this route and looks like a scope failure):
       POST /commerce/media/v1_beta/video      -> 201 + Location: .../video/{videoId}
       POST /commerce/media/v1_beta/video/{id}/upload   (binary body)
     Scope required is sell.inventory, already granted -- no OAuth re-consent.
  5. ATTACH   ReviseFixedPriceItem <VideoDetails><VideoID>. In-place revision only;
     never ends or relists, so it does not consume listing cap.

Usage:
    python ai_amazon_video_to_ebay.py --dry-run        # extract + pick, no downloads
    python ai_amazon_video_to_ebay.py --fetch          # + download/remux to data/videos
    python ai_amazon_video_to_ebay.py --upload         # + createVideo/uploadVideo
    python ai_amazon_video_to_ebay.py --attach         # + attach to the listing
    python ai_amazon_video_to_ebay.py --only 227424362351
"""

import os
import re
import sys
import json
import time
import argparse
import logging
import shutil
import subprocess

import requests
from ebay_limits import _load_token as load_ebay_token   # never import ebay_utils (minutes)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
                    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"),
                              logging.StreamHandler()])
log = logging.getLogger(__name__)

DATA_DIR = os.path.join("d:\\", "zikprocessor", "data")
VIDEO_DIR = os.path.join(DATA_DIR, "videos")
STATE_FILE = os.path.join(DATA_DIR, "video_pilot_state.json")
CRAWLBASE_TOKEN_FILE = "crawlbase_creds.txt"
MEDIA_BASE = "https://apim.ebay.com/commerce/media/v1_beta/video"
EBAY_XML = "https://api.ebay.com/ws/api.dll"

MIN_SEC, MAX_SEC = 10, 90          # eBay allows up to 150MB; short clips convert better
REVIEW_RE = re.compile(r"\breview(s|ed)?\b", re.I)

# The pilot set: listings with >=10 clicks and zero sales in 31 days.
PILOT = [
    ("227424362351", "B0FDBYJ8VZ", "KidsEmbrace Spider-Man 2-in-1 Car Seat"),
    ("227444284198", "B0FP8M4632", "Starter Generator for Gas Engines"),
    ("227505800300", "B08MQRTXTR", "Martin Authentic Acoustic Strings"),
    ("227504147606", "B08CKTC72Q", "Vangoa 12-String Acoustic Electric Guitar"),
    ("227451990458", "B01MCXRNUK", "SWISSGEAR Sion Expandable Spinner"),
    ("227417794005", "B0FM42C95J", "Tostar 39in Electric Guitar Kit"),
    ("227430013399", "B0FYFQ9ZZR", "TIKTONER Handheld Inkjet Printer"),
    ("227504036136", "B0BJL8R4KJ", "707Motoring Window Sill Trim"),
    ("227408495565", "B0FXK4H8F4", "Auto Start Stop Eliminator"),
    ("227434348150", "B0FR8711RV", "Black Mountain Guitar Capo"),
]


# ------------------------------------------------------------------ 1. extract
def _crawlbase_token():
    with open(CRAWLBASE_TOKEN_FILE) as f:
        return f.readline().strip()


def fetch_pdp(asin, token):
    r = requests.get("https://api.crawlbase.com/",
                     params={"token": token, "url": "https://www.amazon.com/dp/" + asin},
                     timeout=180)
    r.raise_for_status()
    return r.text


def _s(obj, key):
    m = re.search(r'"%s"\s*:\s*"([^"]*)"' % key, obj)
    return m.group(1) if m else None


def _n(obj, key):
    m = re.search(r'"%s"\s*:\s*(\d+)' % key, obj)
    return int(m.group(1)) if m else 0


def _b(obj, key):
    return bool(re.search(r'"%s"\s*:\s*true' % key, obj))


def extract_videos(html):
    """Parse the embedded "videos":[...] blob. Regex per-object, not json.loads --
    Amazon emits invalid \\escapes inside titles that break strict JSON parsing."""
    m = re.search(r'"videos"\s*:\s*(\[.*?\])\s*,\s*"', html, re.S)
    if not m:
        return []
    out = []
    for o in re.findall(r'\{(?:[^{}]|\{[^{}]*\})*\}', m.group(1)):
        url = _s(o, "url")
        if not url or not _b(o, "isVideo"):
            continue
        out.append({"url": url, "title": _s(o, "title") or "", "duration": _n(o, "durationSeconds"),
                    "hero": _b(o, "isHeroVideo"), "w": _n(o, "videoWidth"), "h": _n(o, "videoHeight")})
    return out


def pick_video(vids, brand_hint=""):
    """One video per ASIN. Rights + tone: never a customer 'review' clip."""
    cands = [v for v in vids if not REVIEW_RE.search(v["title"])]
    cands = [v for v in cands if MIN_SEC <= v["duration"] <= MAX_SEC] or \
            [v for v in cands if v["duration"] <= MAX_SEC * 2] or cands
    if not cands:
        return None
    brand = (brand_hint.split() or [""])[0].lower()

    def score(v):
        return (v["hero"],                                  # hero first
                brand and brand in v["title"].lower(),      # brand-authored tone
                v["w"] >= v["h"],                           # landscape renders better
                -abs(v["duration"] - 45))                   # ~45s sweet spot
    return sorted(cands, key=score, reverse=True)[0]


# -------------------------------------------------------------------- 2. fetch
def _ffmpeg():
    """Absolute path to ffmpeg. PATH is NOT reliable here: airotate runs this from a
    .bat whose environment does not include the scoop shims, so a bare "ffmpeg" raises
    WinError 2 and every remux fails silently. Resolve explicitly."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    for c in (os.path.expandvars(r"%USERPROFILE%\scoop\shims\ffmpeg.exe"),
              os.path.expandvars(r"%USERPROFILE%\scoop\apps\ffmpeg\current\bin\ffmpeg.exe"),
              r"C:\ffmpeg\bin\ffmpeg.exe",
              r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"):
        if os.path.exists(c):
            return c
    raise RuntimeError("ffmpeg not found on PATH or in any known install location")


def remux(url, dest):
    """HLS -> MP4. Copy streams when possible; fall back to a re-encode."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    base = [_ffmpeg(), "-y", "-loglevel", "error", "-i", url]
    for args in (["-c", "copy", "-bsf:a", "aac_adtstoasc"],
                 ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "aac"]):
        p = subprocess.run(base + args + ["-movflags", "+faststart", dest],
                           capture_output=True, text=True)
        if p.returncode == 0 and os.path.exists(dest) and os.path.getsize(dest) > 10000:
            return os.path.getsize(dest)
        log.warning("ffmpeg %s failed: %s", args[1], (p.stderr or "")[:160])
    return 0


# ------------------------------------------------------------------- 3. upload
def create_video(tok, title, description, size):
    h = {"Authorization": "Bearer " + tok, "Content-Type": "application/json",
         "Accept": "application/json"}
    body = {"classification": ["ITEM"], "title": title[:80],
            "description": description[:400], "size": size}
    r = requests.post(MEDIA_BASE, headers=h, data=json.dumps(body), timeout=90)
    if r.status_code != 201:
        return None, "createVideo HTTP %s %s" % (r.status_code, r.text[:200])
    loc = r.headers.get("Location", "")
    return loc.rstrip("/").split("/")[-1], None


def upload_video(tok, video_id, path):
    h = {"Authorization": "Bearer " + tok, "Content-Type": "application/octet-stream"}
    with open(path, "rb") as f:
        r = requests.post("%s/%s/upload" % (MEDIA_BASE, video_id), headers=h, data=f, timeout=600)
    return r.status_code, r.text[:200]


def get_video(tok, video_id):
    r = requests.get("%s/%s" % (MEDIA_BASE, video_id),
                     headers={"Authorization": "Bearer " + tok, "Accept": "application/json"},
                     timeout=60)
    return r.json() if r.status_code == 200 else {"status": "HTTP %s" % r.status_code}


# ------------------------------------------------------------------- 4. attach
def attach_video(tok, item_id, video_id):
    """In-place revision: adds VideoDetails only. Never ends/relists the listing."""
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<ReviseFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            '<Item><ItemID>{iid}</ItemID>'
            '<VideoDetails><VideoID>{vid}</VideoID></VideoDetails>'
            '</Item></ReviseFixedPriceItemRequest>').format(iid=item_id, vid=video_id)
    h = {"X-EBAY-API-COMPATIBILITY-LEVEL": "967", "X-EBAY-API-CALL-NAME": "ReviseFixedPriceItem",
         "X-EBAY-API-SITEID": "0", "X-EBAY-API-IAF-TOKEN": tok, "Content-Type": "text/xml"}
    r = requests.post(EBAY_XML, data=body.encode("utf-8"), headers=h, timeout=90)
    t = r.content.decode("utf-8", "ignore")
    ack = (re.findall(r"<Ack>(.*?)</Ack>", t) or ["Unknown"])[0]
    msgs = re.findall(r"<LongMessage>(.*?)</LongMessage>", t)
    return ack, "; ".join(msgs)[:220]


# --------------------------------------------------------------------- driver
def load_state():
    return json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}


def save_state(s):
    os.makedirs(DATA_DIR, exist_ok=True)
    json.dump(s, open(STATE_FILE, "w"), indent=1)


def release_local_video(state, iid):
    """Delete the local .mp4 once eBay has the bytes, and say so in the state.

    WHY (2026-11-27): the pipeline downloaded every video and never removed one,
    so data/videos grew to 29.6 GB in under a month and filled drive D: -- which
    then truncated video_rollout_state.json itself mid-write. The upload is the
    only reader of the local file: the fetch guard keys on st["file"] (which we
    deliberately KEEP, so nothing re-downloads) and the upload guard on
    st["video_id"] (set, so the path is never opened again).

    Deletes only on a confirmed 2xx upload. Returns (freed_bytes, skip_reason).
    """
    st = state.get(iid) or {}
    path = st.get("file")
    if not path:
        return 0, "no local file recorded"
    if st.get("file_released"):
        return 0, "already released"
    if not st.get("video_id"):
        return 0, "no video_id -- upload not confirmed"
    code = st.get("upload_http")
    if not (isinstance(code, int) and 200 <= code < 300):
        return 0, "upload_http=%r is not 2xx" % (code,)
    # A relisted item can point at another entry's file: 21 such pairs existed on
    # 2026-11-27. Never delete bytes an entry that has not uploaded still needs.
    base = os.path.basename(path)
    for other, ov in state.items():
        if other == iid or not isinstance(ov, dict):
            continue
        of = ov.get("file")
        if of and os.path.basename(of) == base and not ov.get("video_id"):
            return 0, "file shared with %s, which has not uploaded" % other
    if not os.path.isfile(path):
        st["file_released"] = True
        return 0, "file already gone"
    size = os.path.getsize(path)
    os.remove(path)
    st["file_released"] = True
    st["file_released_bytes"] = size
    return size, ""


def main():
    ap = argparse.ArgumentParser(description="Amazon product video -> eBay listing video (pilot)")
    ap.add_argument("--dry-run", action="store_true", help="extract + pick only")
    ap.add_argument("--fetch", action="store_true", help="download + remux")
    ap.add_argument("--upload", action="store_true", help="createVideo + uploadVideo")
    ap.add_argument("--attach", action="store_true", help="attach videoId to the listing")
    ap.add_argument("--only", help="single item id")
    args = ap.parse_args()

    rows = [p for p in PILOT if not args.only or p[0] == args.only]
    state = load_state()
    cb = _crawlbase_token()
    tok = load_ebay_token() if (args.upload or args.attach) else None

    for iid, asin, label in rows:
        st = state.setdefault(iid, {"asin": asin, "label": label})
        try:
            if "pick" not in st:
                vids = extract_videos(fetch_pdp(asin, cb))
                st["n_videos"] = len(vids)
                p = pick_video(vids, label)
                st["pick"] = p
                log.info("%s %s: %d video(s) -> %s", iid, asin, len(vids),
                         ("%ss %r" % (p["duration"], p["title"][:40])) if p else "NONE")
            p = st.get("pick")
            if not p:
                st["result"] = "no video on Amazon PDP"
                continue

            if (args.fetch or args.upload or args.attach) and not st.get("file"):
                dest = os.path.join(VIDEO_DIR, "%s_%s.mp4" % (iid, asin))
                size = remux(p["url"], dest)
                if not size:
                    st["result"] = "remux failed"
                    continue
                st["file"], st["size"] = dest, size
                log.info("%s remuxed -> %s (%.1f MB)", iid, dest, size / 1e6)

            if (args.upload or args.attach) and st.get("file") and not st.get("video_id"):
                vid, err = create_video(tok, p["title"] or label, label, st["size"])
                if err:
                    st["result"] = err
                    log.error("%s %s", iid, err)
                    continue
                st["video_id"] = vid
                code, txt = upload_video(tok, vid, st["file"])
                st["upload_http"] = code
                log.info("%s uploadVideo %s -> HTTP %s %s", iid, vid, code, txt[:80])
                time.sleep(1)
                st["video_status"] = get_video(tok, vid).get("status")
                freed, why = release_local_video(state, iid)
                if freed:
                    log.info("%s released local video, %.1f MB freed", iid, freed / 1e6)
                elif why:
                    log.info("%s kept local video: %s", iid, why)

            if args.attach and st.get("video_id") and not st.get("attached"):
                ack, msg = attach_video(tok, iid, st["video_id"])
                st["attach_ack"], st["attach_msg"] = ack, msg
                st["attached"] = ack in ("Success", "Warning")
                log.info("%s attach -> %s %s", iid, ack, msg[:120])
        except Exception as e:
            st["result"] = "EXC %s" % str(e)[:160]
            log.error("%s failed: %s", iid, e)
        finally:
            save_state(state)

    print("\n%-14s %-12s %-6s %-9s %-11s %-9s %s" %
          ("item_id", "asin", "vids", "dur", "video_id", "upload", "attach"))
    for iid, asin, label in rows:
        st = state.get(iid, {})
        p = st.get("pick") or {}
        print("%-14s %-12s %-6s %-9s %-11s %-9s %s" % (
            iid, asin, st.get("n_videos", "-"),
            ("%ss" % p["duration"]) if p else "-",
            (st.get("video_id") or "-")[:11], st.get("upload_http", "-"),
            st.get("attach_ack") or st.get("result", "-")))


if __name__ == "__main__":
    main()

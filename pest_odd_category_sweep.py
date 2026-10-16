"""
PEST-CONTROL ODD-CATEGORY SWEEP -- DISCOVERY ONLY.

Reads the LIVE PriceYak active listing set (not the morning sweep CSV) and the
live PriceYak blacklist `keyword` array, matches keywords whole-word /
case-insensitive against listing TITLES *and* DESCRIPTIONS, and reports every
match with the eBay category it is filed under, so miscategorised pest-control
listings (e.g. a bait filed under Collectibles) surface.

Ends nothing, blacklists nothing, messages nobody. Read-only + one CSV report.
"""
import os
import re
import csv
import glob
import json
import pickle
import base64
import html
from datetime import datetime

import requests
import config

A = config.PY_ACCOUNT_ID
K = config.PY_API_KEY
PY = "https://www.priceyak.com/v0/account/" + A
OUT_DIR = os.path.join("d:\\", "zikprocessor", "data")
CACHE_DIR = ".cache_item_details"

# --- the pest-control-relevant subset of the blacklist keyword array ---------
# The blacklist `keyword` array is mixed-purpose (brands, medical, knives...);
# these are the terms that indicate a pest-control / pesticide product.
PEST_KEYWORDS = set([
    "ant killer", "bait", "bait station", "bait stations", "baits", "bug killer",
    "cockroach", "cutter", "exterminator", "exterminators", "fertilizer",
    "fertilome", "fly trap", "fly traps", "fumigant", "fungici", "fungicide",
    "fungicides", "glue board", "grass killer", "herbicide", "herbicides",
    "insecticide", "insecticides", "killer", "mesotrione", "mighty mint",
    "milky spore powder", "mold", "mouse poison", "pesticide", "pesticides",
    "rat poison", "roach killer", "rodent", "rodenticide", "rodenticides",
    "root killer", "termite", "trap", "traps", "weed", "weed killer",
    "algae stain remover", "vital-oxide", "permanganate",
])

# eBay leaves that are a defensible home for a pest-control product.
PEST_OK_CATS = set([
    "181038",  # Insect Repellent Sprays
    "181040",  # Insect Zappers
    "181044",  # Rodenticides, Baits & Bait Stations
    "181045",  # Animal Traps & Cages
    "50365",   # Other Weed & Pest Control
    "20518",   # Weed & Pest Control (parent)
    "181042",  # Insect & Pest Control misc
    "159913",  # Other Yard, Garden & Outdoor
    "159684",  # Sprayers
    "119683",  # Fertilizers
])

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def login():
    r = requests.post(PY + "/api_login", json={"api_key": K}, timeout=30)
    r.raise_for_status()
    return r.json()["token"]


def fetch_active(token):
    """Page through EVERY active PriceYak listing (no arbitrary offset cap)."""
    h = {"Authorization": "Bearer " + token, "Accept": "*/*"}
    rows, off, total = [], 0, None
    while True:
        url = (PY + "/listings?count=200&offset=" + str(off) +
               "&include_inactive=false&accurate_count=true")
        r = requests.get(url, headers=h, timeout=180)
        r.raise_for_status()
        b = r.json()
        d = b.get("data", [])
        total = b.get("total_count", total)
        rows += d
        off += len(d)
        if not d or (total and off >= total):
            break
    return rows, total


def get_blacklist(token):
    r = requests.get(PY + "/requests/blacklist",
                     headers={"Authorization": "Bearer " + token}, timeout=60)
    r.raise_for_status()
    return r.json()


def plain(text):
    if not text:
        return ""
    t = html.unescape(TAG_RE.sub(" ", str(text)))
    return WS_RE.sub(" ", t).strip()


def load_cache():
    """itemid -> cached GetItem fields (description, eBay category, hits)."""
    out = {}
    for p in glob.glob(os.path.join(CACHE_DIR, "*.cache")):
        iid = os.path.splitext(os.path.basename(p))[0]
        try:
            with open(p, "rb") as f:
                d = pickle.load(f)
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        out[iid] = {
            "desc": plain(d.get("Description")),
            "cat": str(d.get("CategoryID") or "").strip(),
            "hits": d.get("HitCount"),
            "title": d.get("Title") or "",
            "specifics": d.get("SpecificsDict") or {},
        }
    return out


def ebay_app_token():
    creds = {}
    with open("credentials.txt", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if "=" in line:
                k, v = line.split("=", 1)
                creds[k.strip().lower()] = v.strip()
    raw = str(creds.get("appid")) + ":" + str(creds.get("certid"))
    auth = base64.b64encode(raw.encode()).decode()
    r = requests.post(
        "https://api.ebay.com/identity/v1/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": "Basic " + auth},
        data={"grant_type": "client_credentials",
              "scope": "https://api.ebay.com/oauth/api_scope"}, timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


BROWSE_FILE = "_pest_missing_desc.json"
CAT_CACHE_FILE = os.path.join(OUT_DIR, "pest_sweep_catnames.json")


def category_names(cat_ids):
    """cat id -> eBay category (leaf) name, via Taxonomy get_category_subtree."""
    cache = {}
    if os.path.exists(CAT_CACHE_FILE):
        try:
            with open(CAT_CACHE_FILE) as f:
                cache = json.load(f)
        except Exception:
            cache = {}
    todo = [c for c in cat_ids if c and c not in cache]
    if todo:
        try:
            tok = ebay_app_token()
        except Exception as e:
            print("  ! taxonomy token failed: " + str(e))
            return cache
        h = {"Authorization": "Bearer " + tok,
             "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
        for c in todo:
            try:
                r = requests.get(
                    "https://api.ebay.com/commerce/taxonomy/v1/category_tree/0"
                    "/get_category_subtree", headers=h,
                    params={"category_id": str(c)}, timeout=30)
                if r.status_code != 200:
                    cache[c] = "?(http " + str(r.status_code) + ")"
                    continue
                node = r.json().get("categorySubtreeNode", {})
                cache[c] = (node.get("category") or {}).get("categoryName") or "?"
            except Exception as e:
                cache[c] = "?(" + type(e).__name__ + ")"
        with open(CAT_CACHE_FILE, "w") as f:
            json.dump(cache, f, indent=0)
    return cache


def main():
    token = login()
    bl = get_blacklist(token)
    kws = sorted(set(k.strip().lower() for k in bl.get("keyword", []) if k.strip()))
    rx = [(k, re.compile(r"\b" + re.escape(k) + r"\b")) for k in kws]
    print("Blacklist keywords: {}  (pest-relevant subset: {})".format(
        len(kws), len([k for k in kws if k in PEST_KEYWORDS])))

    listings, total = fetch_active(token)
    print("Live PriceYak active listings fetched: {} (API total_count {})".format(
        len(listings), total))

    cache = load_cache()
    print("GetItem cache entries: {}".format(len(cache)))
    # Listings too new to be in the GetItem cache: descriptions pulled live from
    # the Browse API (get_item_by_legacy_id) so description coverage is 100%.
    if os.path.exists(BROWSE_FILE):
        with open(BROWSE_FILE) as f:
            extra = json.load(f)
        n = 0
        for iid, v in extra.items():
            if "desc" not in v:
                continue
            cache[iid] = {"desc": plain(v.get("desc")), "cat": v.get("cat", ""),
                          "hits": None, "title": v.get("title", ""),
                          "specifics": {}}
            n += 1
        print("Browse-API descriptions merged: {}".format(n))

    hits = []
    with_desc = 0
    for it in listings:
        iid = str(it.get("itemid") or "")
        title = it.get("title") or ""
        c = cache.get(iid, {})
        desc = c.get("desc", "")
        if desc:
            with_desc += 1
        tl = title.lower()
        dl = desc.lower()
        m_title, m_desc = [], []
        for k, r in rx:
            if r.search(tl):
                m_title.append(k)
            elif r.search(dl):
                m_desc.append(k)
        if not (m_title or m_desc):
            continue
        allk = m_title + m_desc
        pest = [k for k in allk if k in PEST_KEYWORDS]
        hits.append({
            "itemid": iid,
            "title": title,
            "price": (it.get("price") or 0) / 100.0,
            "cat_py": str(it.get("category") or ""),
            "cat_ebay": c.get("cat", ""),
            "asin": ((it.get("product") or {}).get("product_id")
                     or it.get("seller_sku") or ""),
            "brand": it.get("brand") or "",
            "orders": it.get("order_count"),
            "watchers": it.get("watch_count"),
            "views_py": it.get("view_count"),
            "clicks_fixel": it.get("fixel_view_count"),
            "hits_ebay": c.get("hits"),
            "kw_title": ",".join(m_title),
            "kw_desc": ",".join(m_desc),
            "pest_kw": ",".join(pest),
            "is_pest_kw": bool(pest),
            "qty": it.get("quantity"),
            "has_desc": bool(desc),
            "title_pest": bool([k for k in m_title if k in PEST_KEYWORDS]),
        })

    print("Listings with a cached description: {}".format(with_desc))
    print("Keyword matches (all {} keywords): {}".format(len(kws), len(hits)))
    pest_hits = [h for h in hits if h["is_pest_kw"]]
    print("Matches on a PEST-CONTROL keyword: {}".format(len(pest_hits)))

    cats = set(h["cat_ebay"] or h["cat_py"] for h in hits)
    names = category_names(sorted(c for c in cats if c))
    for h in hits:
        cid = h["cat_ebay"] or h["cat_py"]
        h["cat_id"] = cid
        h["cat_name"] = names.get(cid, "?")
        h["cat_ok"] = "yes" if cid in PEST_OK_CATS else "NO"

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = os.path.join(OUT_DIR, "pest_odd_category_sweep_" + ts + ".csv")
    cols = ["itemid", "title", "price", "cat_id", "cat_name", "asin", "brand",
            "orders", "watchers", "clicks_fixel", "hits_ebay", "qty", "cat_ok",
            "kw_title", "kw_desc", "pest_kw", "is_pest_kw", "title_pest",
            "has_desc"]
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for h in sorted(hits, key=lambda x: (not x["is_pest_kw"], x["cat_name"])):
            w.writerow(h)
    print("\nReport: " + out)

    flagged = [h for h in pest_hits if h["cat_ok"] == "NO"]
    print("Pest matches filed OUTSIDE a pest-appropriate category: {}".format(
        len(flagged)))
    print("  ...of which the TITLE names a pest keyword: {}".format(
        len([h for h in flagged if h["title_pest"]])))

    print("\n=== FLAGGED: pest keyword + non-pest-control category ===")
    for h in sorted(flagged, key=lambda x: (not x["title_pest"], x["cat_name"])):
        print("{} | {} | ${:.2f} | {} ({}) | {} | sold={} watch={} clicks={} | titlekw[{}] desckw[{}]".format(
            h["itemid"], h["title"][:74], h["price"], h["cat_name"], h["cat_id"],
            h["asin"], h["orders"], h["watchers"], h["clicks_fixel"],
            h["kw_title"], h["kw_desc"][:60]))


if __name__ == "__main__":
    main()

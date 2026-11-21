"""
Lean the daily Amazon scrape toward eBay categories that shoppers actually look at.

WHY (2026-11-20)
    scrape_amazon_incremental.py picked MAX_URLS search URLs from amazon_urls.txt
    (~23,000) uniformly at random. Shopper views per listing differ by category --
    over 45 days Wristwatches and Books drew ~1.5x the store average per listing-day,
    Flags, Teaching Supplies and Makeup Mirrors about half -- so a uniform draw keeps
    refilling the store with listings nobody opens.

HOW
    1. traffic_clean.py writes data/category_demand.json: on-eBay shopper views per
       listing-day for every eBay leaf category the store has had listings in.
    2. Each search keyword is mapped once to the eBay leaf category eBay itself
       suggests for it (Taxonomy get_category_suggestions; cached for good in
       data/keyword_category.json). 5,000 calls/day quota, so `--refresh N` maps N
       unmapped keywords per run and the list fills in over about a week.
    3. A keyword's weight is its category's view rate relative to the store average.
       Thin categories borrow from their parents: the estimate starts at the store
       average and is pulled toward each level of the category path in turn
       (top-level -> ... -> leaf), each level counting for as much as it has data
       (SHRINK_LD listing-days of prior). Weights are clamped to [MIN_W, MAX_W].
    4. The scraper draws its URLs with those weights (without replacement).

    Unmapped keywords, curated pages (Best Sellers / Movers & Shakers) and categories
    with no history get weight 1.0, so new territory is still explored at the old rate.
    Nothing is ever excluded -- the worst category is still drawn at 0.4x.

    It is views, not sales: with ~8 orders a month there is no sales signal per
    category. Judge it by the store-wide number traffic_clean.py prints.

Usage:
    python sourcing_weights.py --refresh 3000     # map up to 3000 unmapped keywords
    python sourcing_weights.py --report           # coverage + what the weights favour
"""

import os
import sys
import json
import time
import random
import datetime
from collections import defaultdict
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "..", "data")
URL_FILE = os.path.join(HERE, "amazon_urls.txt")
DEMAND_JSON = os.path.join(DATA_DIR, "category_demand.json")
KEYWORD_JSON = os.path.join(DATA_DIR, "keyword_category.json")
PATHS_JSON = os.path.join(DATA_DIR, "ebay_category_paths_0.json")

TAXONOMY = "https://api.ebay.com/commerce/taxonomy/v1/category_tree/0"
SHRINK_LD = 500.0          # listing-days of prior at each level of the category path
MIN_W, MAX_W = 0.4, 2.5
PATHS_MAX_AGE_DAYS = 60
DEMAND_MAX_AGE_DAYS = 10   # stale demand data -> fall back to a uniform draw


def keyword_of(url):
    """The search keyword of an Amazon search URL, lower-cased; '' for other pages."""
    try:
        k = parse_qs(urlparse(url).query).get("k", [""])[0]
    except ValueError:
        return ""
    return " ".join(k.lower().split())


def _load(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(path, obj):
    tmp = path + ".tmp"
    json.dump(obj, open(tmp, "w", encoding="utf-8"))
    os.replace(tmp, path)


def _token():
    from ebay_limits import _load_token          # never import ebay_utils (minutes)
    return _load_token()


def category_paths(refresh=False):
    """{category id: [[id, name], ...] from top level down to the category itself}."""
    cached = _load(PATHS_JSON, None)
    if cached and not refresh:
        try:
            age = (datetime.date.today() - datetime.date.fromisoformat(cached["fetched"])).days
        except (KeyError, ValueError):
            age = 9999
        if age <= PATHS_MAX_AGE_DAYS:
            return cached["paths"]
    import requests
    try:
        r = requests.get(TAXONOMY, timeout=180, headers={
            "Authorization": "Bearer " + _token(), "Accept-Encoding": "gzip"})
        r.raise_for_status()
        tree = r.json()
    except Exception as e:
        if cached:
            print("  category tree refresh failed (%s) -- using the cached copy" % str(e)[:60])
            return cached["paths"]
        raise
    paths = {}

    def walk(node, above):
        c = node["category"]
        here = above + [[c["categoryId"], c["categoryName"]]]
        paths[c["categoryId"]] = here[1:]                      # drop the root
        for ch in node.get("childCategoryTreeNodes") or []:
            walk(ch, here)
    walk(tree["rootCategoryNode"], [])
    _save(PATHS_JSON, {"version": tree.get("categoryTreeVersion"),
                       "fetched": datetime.date.today().isoformat(), "paths": paths})
    return paths


def demand_by_node(paths):
    """({category id: [listing-days, on-eBay views]} summed up the tree, store mean).
    The traffic report names a leaf but gives no id, so a leaf name shared by several
    categories ("Men", "Other") cannot be placed and is left out."""
    d = _load(DEMAND_JSON, None)
    if not d:
        return {}, 0.0
    try:
        if (datetime.date.today() - datetime.date.fromisoformat(d["built"])).days > DEMAND_MAX_AGE_DAYS:
            return {}, 0.0
    except (KeyError, ValueError):
        return {}, 0.0
    by_name = defaultdict(list)
    for cid, p in paths.items():
        if p:
            by_name[p[-1][1]].append(cid)
    node = defaultdict(lambda: [0.0, 0.0])
    for name, v in d["categories"].items():
        ids = by_name.get(name) or []
        if len(ids) != 1:
            continue
        for cid, _ in paths[ids[0]]:
            node[cid][0] += v["listing_days"]
            node[cid][1] += v["onsite_views"]
    return dict(node), float(d.get("store_onsite_views_per_listing_day") or 0.0)


def category_weight(cid, paths, node, mean):
    """View rate of a category relative to the store average, borrowing from parents."""
    if not mean or cid not in paths:
        return 1.0
    est = mean
    for nid, _ in paths[cid]:
        ld, views = node.get(nid, (0.0, 0.0))
        if ld:
            est = (views + SHRINK_LD * est) / (ld + SHRINK_LD)
    return min(MAX_W, max(MIN_W, est / mean))


def url_weights(urls):
    """[weight per url]; 1.0 wherever nothing is known. Never raises."""
    try:
        paths = category_paths()
        node, mean = demand_by_node(paths)
        if not node:
            return [1.0] * len(urls)
        kw = _load(KEYWORD_JSON, {})
        cache = {}
        out = []
        for u in urls:
            cid = kw.get(keyword_of(u)) or ""
            if cid not in cache:
                cache[cid] = category_weight(cid, paths, node, mean) if cid else 1.0
            out.append(cache[cid])
        return out
    except Exception as e:
        print("  sourcing weights unavailable (%s) -- uniform draw" % str(e)[:80])
        return [1.0] * len(urls)


def weighted_sample(urls, n, weights=None, rng=random):
    """n urls drawn without replacement, each with probability proportional to its
    weight (Efraimidis-Spirakis), in random order."""
    if weights is None:
        weights = url_weights(urls)
    keyed = sorted(((rng.random() ** (1.0 / max(w, 1e-6)), u) for u, w in zip(urls, weights)),
                   reverse=True)
    picked = [u for _, u in keyed[:n]]
    rng.shuffle(picked)
    return picked


def refresh(max_calls):
    """Map up to max_calls not-yet-mapped keywords to an eBay category."""
    import requests
    from concurrent.futures import ThreadPoolExecutor
    kw = _load(KEYWORD_JSON, {})
    urls = [l.strip() for l in open(URL_FILE, encoding="utf-8", errors="replace") if l.strip()]
    todo = []
    seen = set()
    for u in urls:
        k = keyword_of(u)
        if k and k not in kw and k not in seen:
            seen.add(k)
            todo.append(k)
    random.shuffle(todo)
    batch = todo[:max_calls]
    print("keywords: %d mapped, %d unmapped; mapping %d this run" % (len(kw), len(todo), len(batch)))
    if not batch:
        return
    hdr = {"Authorization": "Bearer " + _token()}
    state = {"stop": False}

    def one(k):
        if state["stop"]:
            return k, None
        for attempt in range(2):
            try:
                r = requests.get(TAXONOMY + "/get_category_suggestions", params={"q": k[:200]},
                                 headers=hdr, timeout=30)
            except requests.RequestException:
                time.sleep(2)
                continue
            if r.status_code == 200:
                s = r.json().get("categorySuggestions") or []
                return k, (s[0]["category"]["categoryId"] if s else "")
            if r.status_code == 204:
                return k, ""                       # eBay has no suggestion for it
            if r.status_code in (401, 429):
                state["stop"] = True               # token or quota: stop cleanly
                print("  stopping: HTTP %d from the Taxonomy API" % r.status_code)
                return k, None
            if r.status_code == 400:
                return k, ""                       # unusable query; don't ask again
            time.sleep(2)
        return k, None

    done = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for k, cid in pool.map(one, batch):
            if cid is None:
                continue
            kw[k] = cid
            done += 1
            if done % 500 == 0:
                _save(KEYWORD_JSON, kw)
                print("  %d mapped..." % done)
    _save(KEYWORD_JSON, kw)
    print("mapped %d (%d with a category); %d still unmapped" % (
        done, sum(1 for k in batch if kw.get(k)), len(todo) - done))


def report():
    urls = [l.strip() for l in open(URL_FILE, encoding="utf-8", errors="replace") if l.strip()]
    paths = category_paths()
    node, mean = demand_by_node(paths)
    kw = _load(KEYWORD_JSON, {})
    w = url_weights(urls)
    searches = [u for u in urls if keyword_of(u)]
    mapped = [u for u in searches if kw.get(keyword_of(u))]
    informed = sum(1 for x in w if abs(x - 1.0) > 0.02)
    print("%d URLs | %d searches | %d mapped to a category | %d with a weight other than 1.0" % (
        len(urls), len(searches), len(mapped), informed))
    if not node:
        print("no usable category demand (run traffic_clean.py) -- the draw is uniform")
        return
    print("store average: %.3f on-eBay views per listing-day" % mean)
    tops = defaultdict(lambda: [0, 0.0])
    for u, x in zip(urls, w):
        cid = kw.get(keyword_of(u)) or ""
        name = paths[cid][0][1] if cid in paths and paths[cid] else "(unmapped / curated)"
        tops[name][0] += 1
        tops[name][1] += x
    tot_n, tot_w = float(len(urls)), sum(w)
    print("\nshare of the daily draw by top-level eBay category   uniform -> weighted   avg weight")
    for name, (n, sw) in sorted(tops.items(), key=lambda kv: -kv[1][0])[:30]:
        print("  %-38s %5.1f%% -> %5.1f%%   %.2f" % (name[:38], 100 * n / tot_n, 100 * sw / tot_w, sw / n))
    exp = sum(x * x for x in w) / sum(w)
    print("\nexpected view rate of a drawn URL's category: %.2fx the uniform draw" % (
        exp / (sum(w) / len(w))))


def main():
    if "--refresh" in sys.argv:
        i = sys.argv.index("--refresh")
        n = int(sys.argv[i + 1]) if i + 1 < len(sys.argv) and sys.argv[i + 1].isdigit() else 3000
        category_paths()
        refresh(n)
    if "--report" in sys.argv or "--refresh" not in sys.argv:
        report()


if __name__ == "__main__":
    main()

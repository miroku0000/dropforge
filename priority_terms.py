"""
Search terms the Amazon scrape always runs, ahead of its random draw.

The scrape picks MAX_URLS searches at random from ~23,000 in amazon_urls.txt, so a
term added today is scraped about once in 78 days. Terms with evidence behind them
today (Zik's trending eBay niches, written by ai_zik_trending.py) go in
data/zik/priority_terms.txt, one keyword per line, and put_first() moves their
search URLs to the front of the day's draw. The file is rewritten each day, so a
niche stops being forced as soon as Zik stops listing it.
"""

import os

from amazon_search_urls import keyword_of

PRIORITY_FILE = os.path.join("d:\\", "zikprocessor", "data", "zik", "priority_terms.txt")
MAX_SHARE = 0.34          # never let priority terms take more than a third of the draw


def load(path=PRIORITY_FILE):
    if not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8") as f:
        return {l.strip().lower() for l in f if l.strip() and not l.startswith("#")}


def save(terms, path=PRIORITY_FILE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Rewritten daily by ai_zik_trending.py. The scrape runs these searches first.\n")
        for t in terms:
            f.write(t.strip().lower() + "\n")


def add(terms, path=PRIORITY_FILE):
    """Append terms to today's list (ai_zik_explorer.py, after the trending step rewrote it)."""
    have = load(path)
    new = list(dict.fromkeys(t.strip().lower() for t in terms if t.strip() and t.strip().lower() not in have))
    if not new:
        return 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for t in new:
            f.write(t + "\n")
    return len(new)


def put_first(drawn, all_urls, terms, max_urls=0):
    """(urls, n_forced): priority URLs first, then the draw, cut back to the draw's size."""
    if not terms:
        return drawn, 0
    cap = len(drawn) if not max_urls else max_urls
    limit = max(1, int(cap * MAX_SHARE))
    first, seen = [], set()
    for u in all_urls:
        k = keyword_of(u)
        if k in terms and k not in seen:
            seen.add(k)
            first.append(u)
            if len(first) >= limit:
                break
    chosen = set(first)
    rest = [u for u in drawn if u not in chosen]
    return (first + rest)[:max(cap, len(first))], len(first)

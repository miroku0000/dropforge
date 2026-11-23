"""
The eBay dropshippers we follow through Zik, and how useful each one has been.

Sellers come from three places -- Zik's "Trending Dropshippers" list
(ai_zik_trending.py), sellers of hot dropshipped products in Product Explorer
(ai_zik_explorer.py), and sellers making sales on products we have sold
(ai_zik_competitors.py). ai_zik_follow_scan.py queues a few each morning in Zik's
Bulk Scanner and, once Zik has matched their items to Amazon, reads the matches.

Most "dropshippers" turn out not to source from Amazon, so every read is scored:

    matched  rows Zik matched to an Amazon product
    kept     rows that pass our own filters (ai_zik_autopilot_scan.keep)

A seller whose scan yields fewer than MIN_KEPT usable products is dropped and never
scanned again; the rest are "good" and re-read every REREAD_DAYS.

State: data/zik/followed_sellers.json
    {seller: {source, added, hits, status, queued_on, read_on, matched, kept}}
status: new -> queued -> good | dropped
"""

import os
import json
import datetime

FILE = os.path.join("d:\\", "zikprocessor", "data", "zik", "followed_sellers.json")
OWN = {"rafl-10"}
MIN_KEPT = 2
GIVE_UP_DAYS = 4          # queued this long with nothing matched -> dropped
REREAD_DAYS = 14


def _today(day=None):
    return day or datetime.date.today().isoformat()


def _age(a, b):
    try:
        return (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days
    except (TypeError, ValueError):
        return 0


def load(path=FILE):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(state, path=FILE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def add(state, sellers, source, day=None, own=OWN):
    """Follow new sellers; a seller seen again gets a hit (queued sooner). Returns how many are new."""
    new = 0
    weights = sellers if isinstance(sellers, dict) else {s: 1 for s in sellers}
    for s, w in weights.items():
        s = (s or "").strip()
        if not s or "..." in s or s.lower() in own:
            continue
        if s in state:
            state[s]["hits"] = state[s].get("hits", 1) + w
        else:
            state[s] = {"source": source, "added": _today(day), "hits": w, "status": "new"}
            new += 1
    return new


def next_to_queue(state, n):
    """New sellers, most-seen first."""
    new = [(s, d) for s, d in state.items() if d.get("status") == "new"]
    new.sort(key=lambda x: (-x[1].get("hits", 1), x[1].get("added", ""), x[0]))
    return [s for s, _ in new[:n]]


def next_to_read(state, n, day=None):
    """Sellers queued before today (oldest first), then good sellers due a re-read."""
    day = _today(day)
    queued = sorted((d.get("queued_on", ""), s) for s, d in state.items()
                    if d.get("status") == "queued" and d.get("queued_on", "") < day)
    due = sorted((d.get("read_on", ""), s) for s, d in state.items()
                 if d.get("status") == "good" and _age(d.get("read_on"), day) >= REREAD_DAYS)
    return [s for _, s in queued + due][:n]


def mark_queued(state, seller, day=None):
    state[seller]["status"] = "queued"
    state[seller]["queued_on"] = _today(day)


def record_read(state, seller, matched, kept, day=None):
    """Score one read. Returns the seller's new status."""
    day = _today(day)
    d = state[seller]
    d["matched"], d["kept"], d["read_on"] = matched, kept, day
    if matched == 0 and d.get("status") == "queued":
        # Zik has not matched anything yet: wait a few days, then give up.
        if _age(d.get("queued_on"), day) >= GIVE_UP_DAYS:
            d["status"] = "dropped"
    else:
        d["status"] = "good" if kept >= MIN_KEPT else "dropped"
    return d["status"]


def summary(state):
    out = {}
    for d in state.values():
        out[d.get("status", "new")] = out.get(d.get("status", "new"), 0) + 1
    return out

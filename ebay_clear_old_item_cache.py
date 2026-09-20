"""
Cache pruning (airotate Step 3).

Why this matters more than it looks: ebay_utils decorates functions with
persist_cache's @cache, and that library lists + file-locks EVERY entry in each
cache dir at IMPORT time. With 265k files in .cache_llm_data (Sep 2026) every
script that imported ebay_utils stalled for minutes before doing anything.
Keeping the dirs small keeps the whole pipeline fast.

Ages mirror the decorator expiries in ebay_utils.py (mtime = last-set time).
Deletions are capped per run so a first pass over a huge dir cannot block the
pipeline; it just chips away daily.

Usage:
    python ebay_clear_old_item_cache.py
"""

import os
import time

SRC = os.path.dirname(os.path.abspath(__file__))

# (dir, max age days, max deletions per run)
RULES = [
    (".cache_item_details", 1, 200),        # original behaviour
    (".cache_llm_data", 90, 25000),         # generate_specifics_with_ollama & friends
    (".cache_llm_data_desc", 30, 5000),
    (".cache_oai_data_desc", 30, 5000),
    (".cache_hitcount", 1, 5000),
]
STALE_LOCK_DAYS = 1   # orphan *.lock files left by a killed process


def prune(dirname, max_age_days, max_deletions):
    path = os.path.join(SRC, dirname)
    if not os.path.isdir(path):
        return
    now = time.time()
    threshold = now - max_age_days * 86400
    lock_threshold = now - STALE_LOCK_DAYS * 86400
    expired, locks, total = [], [], 0
    with os.scandir(path) as it:
        for e in it:
            if not e.is_file():
                continue
            total += 1
            try:
                mtime = e.stat().st_mtime
            except OSError:
                continue
            if e.name.endswith(".lock"):
                if mtime < lock_threshold:
                    locks.append(e.path)
            elif mtime < threshold:
                expired.append((mtime, e.path))
    expired.sort()
    victims = [p for _, p in expired[:max_deletions]] + locks
    removed = 0
    for p in victims:
        try:
            os.remove(p)
            removed += 1
        except OSError:
            pass
    print(f"{dirname}: {total} files, {len(expired)} older than {max_age_days}d, "
          f"{len(locks)} stale locks -> removed {removed} (cap {max_deletions}/run)")


if __name__ == "__main__":
    for d, days, cap in RULES:
        prune(d, days, cap)

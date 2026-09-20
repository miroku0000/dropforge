"""
Monthly rotation for the shared application log.

Nearly every pipeline script appends to ebay_ads_automation.log via a plain
logging.FileHandler, so it grew without bound (116k+ lines by Sep 2026). This
renames it to ebay_ads_automation.<YYYY-MM>.log (month of its FIRST line) once
that month has passed, so a fresh file starts each month.

Must run BEFORE any script has the log open (Windows refuses to rename an open
file) -- run_airotate.bat calls it first thing. Safe to run any time: if the log
is still the current month's, or is open elsewhere, it does nothing.

Usage:
    python rotate_logs.py
"""

import os
import re
import sys
from datetime import datetime

LOGS = ["ebay_ads_automation.log", "daily_pnl.log"]


def first_month(path):
    """'YYYY-MM' of the first timestamped line, or None."""
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for _ in range(50):
            line = f.readline()
            if not line:
                break
            m = re.match(r"(\d{4}-\d{2})-\d{2} ", line)
            if m:
                return m.group(1)
    return None


def rotate(path):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return
    month = first_month(path)
    now_month = datetime.now().strftime("%Y-%m")
    if not month or month >= now_month:
        return
    base, ext = os.path.splitext(path)
    target = f"{base}.{month}{ext}"
    n = 1
    while os.path.exists(target):
        n += 1
        target = f"{base}.{month}.{n}{ext}"
    try:
        os.rename(path, target)
        print(f"rotated {path} -> {target}")
    except OSError as e:
        print(f"could not rotate {path} ({e}); is it open in another process?")


if __name__ == "__main__":
    for p in LOGS:
        rotate(p)
    sys.exit(0)

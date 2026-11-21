"""
Monthly rotation for the shared application log.

Nearly every pipeline script appends to ebay_ads_automation.log via a plain
logging.FileHandler, so it grew without bound (116k+ lines by Sep 2026). This
renames it to ebay_ads_automation.<YYYY-MM>.log (month of its FIRST line) once
that month has passed, so a fresh file starts each month.

Must run BEFORE any script has the log open (Windows refuses to rename an open
file) -- run_airotate.bat calls it first thing. Safe to run any time: if the log
is still the current month's, or is open elsewhere, it does nothing.

ALSO (2026-11-20): deletes old per-run files. logs\ had grown to 513 MB / 1,300
files (an hourly order-nudge log, a daily 10 MB airotate log), the optimiser had
left 1,174 error_description_*.html debug dumps and ~400 test_ebay_utils_*.log run
logs in the source folder. Anything matching OLD_FILE_PATTERNS that has not been
written for KEEP_DAYS is removed (Randy, 2026-11-20: "we can remove old logs").
Only those patterns are touched -- never code, data or the current month's logs.

Usage:
    python rotate_logs.py
"""

import os
import re
import sys
import glob
import time
from datetime import datetime

LOGS = ["ebay_ads_automation.log", "daily_pnl.log"]

HERE = os.path.dirname(os.path.abspath(__file__))
KEEP_DAYS = 30
# Globs relative to the source folder. Run logs, run summaries and debug dumps only.
OLD_FILE_PATTERNS = [
    os.path.join("logs", "*.log"),
    os.path.join("logs", "run_summary_*.json"),
    os.path.join("logs", "archive", "*.zip"),
    "error_description_*.html",
    "*.log",
]


def remove_old(keep_days=KEEP_DAYS, now=None, here=HERE):
    """Delete log files not written for keep_days. Returns (files, bytes freed)."""
    now = time.time() if now is None else now
    cutoff = now - keep_days * 86400
    removed = freed = 0
    for pattern in OLD_FILE_PATTERNS:
        for path in glob.glob(os.path.join(here, pattern)):
            try:
                st = os.stat(path)
                if not os.path.isfile(path) or st.st_mtime >= cutoff:
                    continue
                os.remove(path)
                removed += 1
                freed += st.st_size
            except OSError:
                continue                                   # open elsewhere: next run
    if removed:
        print(f"removed {removed} log file(s) older than {keep_days} days, {freed / 1e6:.0f} MB")
    return removed, freed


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
    try:
        remove_old()
    except Exception as e:                # housekeeping must never stop the morning run
        print(f"log clean-up skipped ({e})")
    sys.exit(0)

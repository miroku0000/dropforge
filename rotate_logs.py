"""
Monthly rotation for the shared application log.

Nearly every pipeline script appends to ebay_ads_automation.log via a plain
logging.FileHandler, so it grew without bound (116k+ lines by Sep 2026). This
renames it to ebay_ads_automation.<YYYY-MM>.log (month of its FIRST line) once
that month has passed, so a fresh file starts each month.

Must run BEFORE any script has the log open (Windows refuses to rename an open
file) -- run_airotate.bat calls it first thing. Safe to run any time: if the log
is still the current month's, or is open elsewhere, it does nothing.

ALSO (2026-11-20): packs old per-run files into monthly zips. logs\ had grown to
513 MB / 1,300 files (an hourly order-nudge log, a daily 10 MB airotate log) and the
optimiser had left 1,174 error_description_*.html debug dumps in the source folder.
Files older than KEEP_DAYS go into logsrchive\<name>_<YYYY-MM>.zip and the
original is removed only after the zip has been re-read and holds that file at its
full size. Nothing is deleted outright; unzip to get a log back.

Usage:
    python rotate_logs.py
"""

import os
import re
import sys
import glob
import time
import zipfile
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
ARCHIVE_DIR = os.path.join(LOG_DIR, "archive")
KEEP_DAYS = 30
# (glob relative to the source folder, zip name stem)
ARCHIVE_SETS = [
    (os.path.join("logs", "*.log"), "logs"),
    (os.path.join("logs", "run_summary_*.json"), "run_summaries"),
    ("error_description_*.html", "error_descriptions"),
]


def archive_old(keep_days=KEEP_DAYS, now=None, here=HERE, archive_dir=None):
    """Move files older than keep_days into monthly zips. Returns (files, bytes freed)."""
    now = time.time() if now is None else now
    archive_dir = archive_dir or os.path.join(here, "logs", "archive")
    cutoff = now - keep_days * 86400
    moved = freed = 0
    for pattern, stem in ARCHIVE_SETS:
        by_month = {}
        for path in glob.glob(os.path.join(here, pattern)):
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime < cutoff and os.path.isfile(path):
                month = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m")
                by_month.setdefault(month, []).append((path, st.st_size))
        for month, files in sorted(by_month.items()):
            os.makedirs(archive_dir, exist_ok=True)
            target = os.path.join(archive_dir, "%s_%s.zip" % (stem, month))
            try:
                with zipfile.ZipFile(target, "a", zipfile.ZIP_DEFLATED) as z:
                    have = set(z.namelist())
                    for path, _ in files:
                        if os.path.basename(path) not in have:
                            z.write(path, os.path.basename(path))
                with zipfile.ZipFile(target) as z:            # re-read before deleting anything
                    sizes = {i.filename: i.file_size for i in z.infolist()}
            except (OSError, zipfile.BadZipFile) as e:
                print(f"could not archive {stem} {month} ({e}); originals kept")
                continue
            for path, size in files:
                if sizes.get(os.path.basename(path)) == size:
                    try:
                        os.remove(path)
                        moved += 1
                        freed += size
                    except OSError:
                        pass                                   # open elsewhere: next run
    if moved:
        print(f"archived {moved} file(s) older than {keep_days} days, "
              f"{freed / 1e6:.0f} MB -> {os.path.normpath(archive_dir)}")
    return moved, freed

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
    try:
        archive_old()
    except Exception as e:                # housekeeping must never stop the morning run
        print(f"log archiving skipped ({e})")
    sys.exit(0)

"""
Wait for the background batch uploader to drain the scrape queue before
airotate kills it.

The race this closes: scrapeandlist_batch.bat starts batch_uploader.py with
`start /B` and returns as soon as the SCRAPER exits, leaving the uploader still
draining. airotate's Step 6 then runs kill_batch_uploader.py, which is a hard
proc.kill() with no grace period -- and the uploader only polls the queue every
30 seconds (batch_uploader.check_interval). Anything queued inside that last
poll window is killed before it is ever read.

It is not theoretical: on 2026-10-16, hours after the 07:06 run,
data/scrape_queue.jsonl still held 41 rows, every one `status: queued` and
stamped 07:06:05. Nothing was left running to upload them, and the next scrape
truncates the file -- so a whole cycle's scrape output was discarded silently.
The 20-second sleep that used to sit between the two steps was commented out.

Draining is detectable because get_batch_for_upload() REMOVES items from the
queue file as it picks them up: an empty queue means everything has at least
been handed to the uploader. The grace period then covers the in-flight POST.

Exit codes: 0 drained (or nothing to do), 1 timed out with items still queued
(caller should still kill, but the log and the alert will say what was lost).

Usage:
    python wait_for_uploader.py [--timeout 600] [--grace 20] [--quiet]
"""

import os
import sys
import time
import argparse

try:
    from notify import send as notify_send
except Exception:  # notify is optional
    def notify_send(title, message, priority="default", tags=None):
        return False

QUEUE_FILE = os.path.join("..", "data", "scrape_queue.jsonl")

# batch_uploader polls every 30s, so the grace period has to outlast one poll
# plus the create_batch POST for it to mean anything.
DEFAULT_TIMEOUT = 600
DEFAULT_GRACE = 45


def queued_count():
    """Items still waiting to be picked up, or 0 if the queue file is absent."""
    if not os.path.exists(QUEUE_FILE):
        return 0
    try:
        with open(QUEUE_FILE, "r", encoding="utf-8", errors="replace") as f:
            return sum(1 for line in f if line.strip())
    except Exception:
        return 0


def uploader_running():
    """True if a batch_uploader.py process is alive. Fails OPEN (True) when
    psutil is unavailable, so a missing dependency never short-circuits the
    wait into killing a live uploader."""
    try:
        import psutil
    except Exception:
        return True
    try:
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                cmd = proc.info.get("cmdline") or []
                if any("batch_uploader.py" in str(a) for a in cmd):
                    return True
            except Exception:
                continue
    except Exception:
        return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                    help="seconds to wait for the queue to drain (default 600)")
    ap.add_argument("--grace", type=int, default=DEFAULT_GRACE,
                    help="seconds to wait after the queue empties, for the "
                         "in-flight create_batch POST (default 45)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    start = time.time()
    n = queued_count()
    if n == 0:
        print("uploader drain: queue already empty, nothing to wait for")
        return 0

    print(f"uploader drain: {n} item(s) queued, waiting up to {args.timeout}s...")
    last_n, stalled_since = n, time.time()

    while time.time() - start < args.timeout:
        time.sleep(5)
        n = queued_count()

        if n == 0:
            print(f"uploader drain: queue empty after {time.time() - start:.0f}s; "
                  f"{args.grace}s grace for the in-flight upload")
            time.sleep(args.grace)
            return 0

        # If the uploader died (crash, or an earlier kill) nothing will ever
        # drain the queue -- waiting out the full timeout just stalls airotate.
        if not uploader_running():
            print(f"uploader drain: batch_uploader.py is NOT running but {n} item(s) "
                  f"are still queued -- they will be lost when the next scrape "
                  f"truncates the queue")
            notify_send(
                "Scrape queue stranded: uploader not running",
                f"{n} scraped ASIN(s) are sitting in {QUEUE_FILE} with no uploader "
                f"process to pick them up. The next scrape truncates that file, so "
                f"they will be discarded.",
                priority="high", tags="warning")
            return 1

        if n != last_n:
            last_n, stalled_since = n, time.time()
            if not args.quiet:
                print(f"  {n} remaining...")

    print(f"uploader drain: TIMEOUT after {args.timeout}s with {n} item(s) still queued")
    notify_send(
        "Scrape queue did not drain",
        f"{n} scraped ASIN(s) were still queued after {args.timeout}s. They are "
        f"about to be killed and will be discarded by the next scrape.",
        priority="high", tags="warning")
    return 1


if __name__ == "__main__":
    sys.exit(main())

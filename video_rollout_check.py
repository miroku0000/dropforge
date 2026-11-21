"""
Read a video-rollout run log and alert only when something is wrong.

    python video_rollout_check.py <run log> <exit code>

The rollout now runs as its own scheduled task (run_video_rollout.bat), outside
airotate and its digest, so it needs its own "did it work" check: the previous
queue ran dry on 2026-11-09 and nobody noticed for 11 days because the step still
exited 0. Alerts when the run crashed, when it attached nothing although listings
were queued, or when it stopped early on the eBay revise quota. Silent otherwise.
"""

import re
import sys


def read_summary(text):
    """{'batch': n, 'attached': n, 'queue_remaining': n, 'quota_stop': bool,
    'has_summary': bool} from a rollout log."""
    def num(pattern):
        m = re.search(pattern, text)
        return int(m.group(1)) if m else None
    tail = text[text.rfind("=== rollout run"):] if "=== rollout run" in text else ""
    return {"has_summary": bool(tail),
            "batch": num(r"batch requested\s*:\s*(\d+)"),
            "attached": (num(r"(?m)^\s+attached\s+(\d+)\s*$") or 0) if tail else None,
            "queue_remaining": num(r"queue remaining\s*:\s*(\d+)"),
            "quota_stop": "stopped early on eBay ReviseFixedPriceItem daily quota" in text}


def verdict(summary, exit_code):
    """(title, message, priority) when an alert is due, else None."""
    if exit_code != 0 or not summary["has_summary"]:
        return ("Video rollout FAILED",
                "The daily video rollout exited with code %s and %s. See logs\\video_rollout_*.log." % (
                    exit_code, "printed a summary" if summary["has_summary"] else "never reached its summary"),
                "high")
    if summary["quota_stop"]:
        return ("Video rollout: stopped on eBay revise quota",
                "Attached %s of %s before the ReviseFixedPriceItem daily quota ran out; %s still queued. "
                "It resumes tomorrow. If this repeats, lower --limit in run_video_rollout.bat." % (
                    summary["attached"], summary["batch"], summary["queue_remaining"]),
                "default")
    if (summary["batch"] or 0) >= 20 and not summary["attached"]:
        return ("Video rollout attached NOTHING",
                "%s listings were processed and none got a video (%s still queued). "
                "Something upstream is broken -- Crawlbase, the Media API or the token." % (
                    summary["batch"], summary["queue_remaining"]),
                "high")
    return None


def main():
    path = sys.argv[1]
    code = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        text = ""
    s = read_summary(text)
    v = verdict(s, code)
    print("video rollout: exit %s, batch %s, attached %s, queue remaining %s%s" % (
        code, s["batch"], s["attached"], s["queue_remaining"], " -- ALERT: " + v[0] if v else ""))
    if v:
        from notify import send
        send(v[0], v[1], priority=v[2], tags="warning")


if __name__ == "__main__":
    main()

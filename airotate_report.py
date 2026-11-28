"""
Summarize an airotate run and push a digest notification.

Reads the captured console log of an airotate run (produced by run_airotate.bat,
which tees airotate's output to logs\airotate_<ts>.log). Airotate already prints
a consistent structure we can parse:
    [STEP <id>] <description>      -> a step starts
    [WARNING] <msg>                -> that step reported a problem (errorlevel)
plus python tracebacks and per-script summary lines.

A traceback alone is NOT a failure (changed 2026-11-20). Scripts log the traceback
of errors they catch -- eBay rejecting one listing's revision, say -- and carry on;
counting those made the digest say "FAILED" on 11 of 14 runs for a step that had
finished its work. A step FAILED only when a traceback is followed by airotate's
own "[WARNING] ... had issues" line, which it prints when the script exits
non-zero. Caught errors are reported as a count ("handled errors") instead.

Likewise only airotate's own [WARNING] lines (the ones echoed by the .bat files)
make a step a warning. Scripts print "[WARNING] ... attempt 1 failed, retrying"
for every retry; those are tallied with the handled errors, not raised as issues.

It builds a per-step OK / WARN / FAIL digest with key metrics (terms added,
listings ended, offers, etc.), writes logs\run_summary_<ts>.json, and pushes the
digest via notify.send so a silent failure can't hide.

Usage:
    python airotate_report.py logs\airotate_20260612_154500.log
"""

import os
import re
import sys
import json
import glob
from datetime import datetime

from notify import send

# Key metrics: (label, compiled regex with one int group, aggregation)
METRICS = [
    ("search terms added", re.compile(r"Added (\d+) new search term"), "sum"),
    ("OOS listings ended", re.compile(r"bulk_delist accepted (\d+)"), "sum"),
    ("listings ended (sweep)", re.compile(r"Ended (\d+) listing\(s\)"), "sum"),
    ("IRC flagged", re.compile(r"Scraped (\d+) flagged listing"), "last"),
    ("ASINs relisted", re.compile(r"Submitting (\d+) ASINs to PriceYak"), "last"),
    ("ASINs scraped", re.compile(r"Total ASINs extracted: (\d+)"), "last"),
    # Step 0-FCC. Both halves matter in the daily report: a fix keeps a listing
    # alive, an ending is inventory we chose to lose rather than let eBay remove.
    ("RF listings FCC-fixed", re.compile(r"FCC GUARD .*?\|\s*fixed (\d+)"), "last"),
    ("RF listings ended (no FCC)", re.compile(r"FCC GUARD .*?\|\s*ended (\d+)"), "last"),
]

# An [ERROR] QUOTA line (airotate.bat, 2026-11-28) means an eBay step inspected
# NOTHING. It must reach the digest as an urgent issue, never be summarised away
# -- the failure mode it replaces was Step 8/10 exiting 0 on ErrorCode 518.
QUOTA_RE = re.compile(r"\[ERROR\]\s*QUOTA:\s*(.*)", re.IGNORECASE)
STEP_RE = re.compile(r"\[STEP ([^\]]+)\]\s*(.*)")
WARN_RE = re.compile(r"\[WARNING\]\s*(.*)", re.IGNORECASE)
ERR_RE = re.compile(r"^(Traceback \(most recent call last\)|[A-Za-z_][\w.]*(Error|Exception): )")
TIME_RE = re.compile(r"(Started|Finished) at:\s*(.*)")
TRACEBACK_HDR = "Traceback (most recent call last):"

# Steps whose failure means the store stops doing its job. A crash here gets an
# explicit, plain-English title + urgent priority instead of a bare "N FAILED".
CRITICAL_STEPS = {
    "0":  "eBay OAuth refresh -- every later API step will fail",
    "4":  "scrape + list NEW ITEMS -- no new listings were created this run",
    "14": "send offers -- revenue-critical, no offers went out",
}


def _bat_warnings():
    """Leading text of every `echo [WARNING] ...` in the .bat files next to this
    script -- what airotate itself prints when a step exits non-zero."""
    out = set()
    here = os.path.dirname(os.path.abspath(__file__))
    for bat in glob.glob(os.path.join(here, "*.bat")):
        try:
            text = open(bat, encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        for m in re.finditer(r"^\s*echo \[WARNING\]\s*(.+)$", text, re.IGNORECASE | re.MULTILINE):
            head = m.group(1).split("%")[0].strip()      # stop at a %VAR% / %%
            if len(head) >= 12:
                out.add(head.lower())
    return tuple(out)


def _read_text(path):
    """Read the run log regardless of encoding. PowerShell Tee-Object writes
    UTF-16 by default, so a naive utf-8 read yields NUL-interleaved garbage that
    matches nothing (and would falsely report 'pipeline didn't start')."""
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="ignore")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw.decode("utf-8-sig", errors="ignore")
    if raw.count(b"\x00") > len(raw) // 4:          # UTF-16 without BOM
        return raw.decode("utf-16", errors="ignore")
    return raw.decode("utf-8", errors="ignore")


def parse(path):
    steps, cur, metrics, times = [], None, {}, {}
    own = _bat_warnings()
    for line in _read_text(path).splitlines():
        ms = STEP_RE.search(line)
        if ms:
            cur = {"id": ms.group(1).strip(), "desc": ms.group(2).strip(),
                   "warnings": [], "errors": [], "n_errors": 0, "crashed": False}
            steps.append(cur)
            continue

        mq = QUOTA_RE.search(line)
        if mq:
            st = cur or _orphan(steps)
            st["warnings"].append("QUOTA: " + mq.group(1).strip()[:120])
            st["quota"] = True
            continue

        mw = WARN_RE.search(line)
        if mw and not mw.group(1).lower().startswith(("min ratings", "no push")):
            st = cur or _orphan(steps)
            if own and not mw.group(1).strip().lower().startswith(own):
                st["n_errors"] += 1         # a script's own retry / per-item warning
                continue
            st["warnings"].append(mw.group(1).strip())
            if st["errors"]:
                st["crashed"] = True        # non-zero exit after an exception
            continue

        if ERR_RE.search(line.strip()) and cur is not None:
            txt = line.strip()[:120]
            errs = cur["errors"]
            if txt != TRACEBACK_HDR:
                cur["n_errors"] += 1
            # Keep the exception line ("ValueError: ...") rather than the bare
            # "Traceback" header -- the header tells the phone nothing.
            if errs and errs[-1] == TRACEBACK_HDR and txt != TRACEBACK_HDR:
                errs[-1] = txt
            elif len(errs) < 3:
                errs.append(txt)

        mt = TIME_RE.search(line)
        if mt:
            times[mt.group(1).lower()] = mt.group(2).strip()

        for label, rx, agg in METRICS:
            m = rx.search(line)
            if m:
                val = int(m.group(1))
                metrics[label] = metrics.get(label, 0) + val if agg == "sum" else val
    return steps, metrics, times


def _orphan(steps):
    if not steps or steps[-1]["id"] != "(preamble)":
        steps.append({"id": "(preamble)", "desc": "", "warnings": [], "errors": [],
                      "n_errors": 0, "crashed": False})
    return steps[-1]


def build_digest(steps, metrics, times):
    issues = [s for s in steps if s["warnings"] or s["crashed"]]
    failed = [s for s in issues if s["crashed"]]
    handled = [s for s in steps if s["n_errors"] and not s["crashed"]]
    n_ok = len(steps) - len(issues)

    quota = [s for s in steps if s.get("quota")]
    if not steps:
        title = "airotate: NO OUTPUT"
        body = "No steps were parsed from the run log -- the pipeline may not have started."
        return title, body, "urgent", {"steps": 0, "ok": 0, "issues": 0, "failed": 0}

    if quota:
        title = ("airotate: eBay QUOTA EXHAUSTED -- step(s) %s inspected nothing"
                 % ", ".join(s["id"] for s in quota[:4]))
        prio = "urgent"
        ql = ["!!! eBay call quota hit. These steps did NO work -- NOT an all-clear:"]
        ql += ["    [%s] %s" % (s["id"], (s["warnings"] or [""])[0][:90]) for s in quota]
        ql.append("")
        ql.append("%d steps -- %d ok, %d with issues" % (len(steps), n_ok, len(issues)))
        if times.get("started"):
            ql.append("%s  ->  %s" % (times["started"], times.get("finished", "(unfinished)")))
        if metrics:
            ql.append("")
            ql.append(" | ".join("%s: %s" % (k, v) for k, v in metrics.items()))
        qs = {"steps": len(steps), "ok": n_ok, "issues": len(issues),
              "failed": len(failed), "quota_steps": [s["id"] for s in quota]}
        return title, chr(10).join(ql), prio, qs

    critical = [s for s in failed if s["id"] in CRITICAL_STEPS]
    if critical:
        c = critical[0]
        title = f"airotate CRITICAL: step {c['id']} crashed ({CRITICAL_STEPS[c['id']].split(' -- ')[0]})"
        prio = "urgent"
    elif failed:
        title = f"airotate: {len(failed)} FAILED, {len(issues) - len(failed)} warn"
        prio = "high"
    elif issues:
        title = f"airotate: {len(issues)} warning(s)"
        prio = "default"
    else:
        title = "airotate: all clear"
        prio = "low"

    lines = []
    for c in critical:
        lines.append(f"!!! STEP {c['id']} CRASHED: {CRITICAL_STEPS[c['id']]}")
        lines.append(f"    {c['errors'][-1][:110]}")
    lines.append(f"{len(steps)} steps -- {n_ok} ok, {len(issues)} with issues")
    if times.get("started") and times.get("finished"):
        lines.append(f"{times['started']}  ->  {times['finished']}")
    for s in issues:
        flag = "X" if s["crashed"] else "!"
        detail = (s["errors"][-1] if s["crashed"] else s["warnings"][0])[:90]
        lines.append(f"{flag} [{s['id']}] {detail}")
    if handled:
        lines.append("handled errors / retries (step finished): " + ", ".join(
            f"[{s['id']}] x{s['n_errors']}" for s in handled))
    if metrics:
        lines.append("")
        lines.append(" | ".join(f"{k}: {v}" for k, v in metrics.items()))

    summary = {"steps": len(steps), "ok": n_ok, "issues": len(issues), "failed": len(failed),
               "handled_errors": {s["id"]: s["n_errors"] for s in handled}}
    return title, "\n".join(lines), prio, summary


def _listings_line():
    """Net listing change this run + eBay monthly headroom (best-effort)."""
    try:
        import check_limits
        active = check_limits.active_count()
        morning = (check_limits.load_state().get("airotate") or {}).get("count")
        net = f" ({active - morning:+d} this run)" if morning is not None else ""
        q, a = check_limits.get_ebay_headroom()        # subprocess: won't hang the report
        head = f" | eBay headroom {q} items, ${a:,.0f}" if q is not None else ""
        return f"Listings: {active} active{net}{head}"
    except Exception as e:
        return f"Listings: (unavailable: {str(e)[:50]})"


def _views_line():
    """On-eBay shopper views per 1,000 listings, new-listing burst excluded (best-effort)."""
    try:
        import traffic_clean
        return traffic_clean.summary_line()
    except Exception as e:
        return f"Shopper views: (unavailable: {str(e)[:50]})"


def main():
    if len(sys.argv) > 1:
        path = sys.argv[1]
    else:
        logs = glob.glob(os.path.join("logs", "airotate_*.log"))
        path = max(logs, key=os.path.getmtime) if logs else None
    if not path or not os.path.exists(path):
        print("Usage: python airotate_report.py <run-log>  (no log found)")
        send("airotate: NO LOG", "airotate_report could not find a run log to summarize.", priority="high")
        return

    steps, metrics, times = parse(path)
    title, body, prio, summary = build_digest(steps, metrics, times)
    body += "\n" + _listings_line()
    body += "\n" + _views_line()
    try:
        import test_hold
        body += "\n" + test_hold.status_line()
    except Exception:
        pass

    print("=" * 60)
    print(title)
    print(body)
    print("=" * 60)

    os.makedirs("logs", exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = os.path.join("logs", f"run_summary_{ts}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"log": path, "title": title, **summary, "metrics": metrics,
                   "issues": [{"id": s["id"], "warnings": s["warnings"],
                               "errors": s["errors"] if s["crashed"] else []}
                              for s in steps if s["warnings"] or s["crashed"]]},
                  f, indent=2)
    print(f"Wrote {out}")

    tags = "rotating_light" if prio in ("high", "urgent") else ("warning" if "warning" in title else "white_check_mark")
    send(title, body, priority=prio, tags=tags)


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""Single-instance guard + missed-run catch-up + overrun alerting for airotate.

Why this exists (evidence, 2026-12-20)
--------------------------------------
The 06:00 scheduled task was set to MultipleInstances=IgnoreNew. Three runs in
six days ran past 24h (Dec 15 28.4h, Dec 17 27.9h, Dec 19 25.5h), and four
06:00 starts produced no run log at all (Dec 11, 12, 18, 20) -- the day's
sourcing simply never happened, with LastTaskResult still 0x0 and the
TaskScheduler/Operational event log disabled, so nothing anywhere said so.

IgnoreNew is also not actually reliable mutual exclusion: on Dec 16 the Dec 15
chain was still logging at 10:21:50 while the Dec 16 chain started at 06:00:15
-- two concurrent chains. The task instance had ended while its child python
tree lived on, so Task Scheduler saw no running instance.

So the scheduler alone can guarantee neither "no overlap" nor "no dropped day".
This guard does both, and is loud either way:

  acquire -> takes data/locks/airotate.lock, or refuses.
             Refusal records a missed run (data/airotate_missed.json), writes
             the application log and pushes an alert. Never silent.
             A lock whose pid is dead is treated as stale, cleared, and the
             evidence for that decision is logged.
  release -> records the run's duration in data/airotate_runs.jsonl, alerts if
             it exceeded OVERRUN_HOURS, drops the lock, and prints CATCHUP if a
             missed run is pending so the wrapper can start one more chain.

Both subcommands are side-effect-light and safe to run by hand.
"""
import os, sys, json, time, datetime, logging

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.abspath(os.path.join(HERE, "..", "data"))
LOCK_DIR = os.path.join(DATA, "locks")
LOCK = os.path.join(LOCK_DIR, "airotate.lock")
MISSED = os.path.join(DATA, "airotate_missed.json")
RUNS = os.path.join(DATA, "airotate_runs.jsonl")

OVERRUN_HOURS = float(os.environ.get("AIROTATE_OVERRUN_HOURS", "20"))
# A missed run older than this is water under the bridge: catching up a
# two-day-old sourcing pass would just burn cap on stale scrape data.
CATCHUP_MAX_AGE_H = float(os.environ.get("AIROTATE_CATCHUP_MAX_AGE_HOURS", "20"))

log = logging.getLogger("airotate_guard")


def _notify(title, message, priority="default"):
    """Push an alert; never let a notification problem break the guard."""
    try:
        from notify import send
        send(title, message, priority=priority)
    except Exception as e:                                    # pragma: no cover
        print("   [guard] notify failed (%s: %s)" % (type(e).__name__, e))


def _say(msg):
    print("[guard] " + msg, flush=True)
    try:
        log.info("airotate_guard: %s", msg)
    except Exception:
        pass


def pid_alive(pid):
    """True if the pid is a live process. Windows-safe, no psutil dependency."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import subprocess
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "PID eq %d" % pid, "/NH", "/FO", "CSV"],
                capture_output=True, text=True, timeout=30).stdout
        except Exception:
            return True          # can't tell -> assume alive, never overlap
        return ('"%d"' % pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_lock():
    try:
        with open(LOCK, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def acquire():
    """Take the run lock. Returns 0 if the chain may proceed, 1 if it must not."""
    os.makedirs(LOCK_DIR, exist_ok=True)
    held = read_lock()
    if held:
        pid = held.get("pid")
        if pid_alive(pid):
            age = (time.time() - float(held.get("started_epoch") or 0)) / 3600.0
            _say("REFUSED: a chain is already running (pid %s, started %s, %.1fh ago)."
                 % (pid, held.get("started"), age))
            record_missed("another chain was still running (pid %s, %.1fh in)" % (pid, age))
            _notify("airotate run refused",
                    "A 06:00 start was refused because the previous chain is still "
                    "running (pid %s, %.1fh in). The missed run is recorded and will "
                    "be caught up when that chain finishes." % (pid, age),
                    priority="high")
            return 1
        _say("stale lock cleared: pid %s from %s is not a live process (tasklist "
             "shows no such pid); treating the lock as abandoned."
             % (pid, held.get("started")))
        _notify("airotate stale lock cleared",
                "Lock for pid %s (started %s) had no live process; it was cleared "
                "and this run proceeds." % (pid, held.get("started")))
        try:
            os.remove(LOCK)
        except OSError:
            pass
    rec = {"pid": os.getppid() or os.getpid(),
           "guard_pid": os.getpid(),
           "started": datetime.datetime.now().isoformat(timespec="seconds"),
           "started_epoch": time.time()}
    tmp = LOCK + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f)
    os.replace(tmp, LOCK)
    _say("lock acquired (pid %s at %s)" % (rec["pid"], rec["started"]))
    return 0


def record_missed(why):
    rec = {"when": datetime.datetime.now().isoformat(timespec="seconds"),
           "when_epoch": time.time(), "why": why}
    with open(MISSED, "w", encoding="utf-8") as f:
        json.dump(rec, f)
    _say("missed run recorded -> %s" % MISSED)


def release():
    """Drop the lock, log duration, alert on overrun, print CATCHUP if one is due."""
    held = read_lock()
    dur = None
    if held:
        try:
            dur = (time.time() - float(held["started_epoch"])) / 3600.0
        except Exception:
            dur = None
        try:
            os.remove(LOCK)
            _say("lock released")
        except OSError as e:
            _say("could not remove lock: %s" % e)
    else:
        _say("no lock file to release (already gone)")

    if dur is not None:
        with open(RUNS, "a", encoding="utf-8") as f:
            f.write(json.dumps({"started": held.get("started"),
                                "finished": datetime.datetime.now().isoformat(timespec="seconds"),
                                "hours": round(dur, 2)}) + "\n")
        _say("run duration %.2fh (recorded in %s)" % (dur, os.path.basename(RUNS)))
        if dur > OVERRUN_HOURS:
            _say("OVERRUN: %.2fh exceeds the %.0fh threshold" % (dur, OVERRUN_HOURS))
            _notify("airotate overran",
                    "The chain took %.1f hours (threshold %.0fh). A run this long "
                    "pushes into the next 06:00 start." % (dur, OVERRUN_HOURS),
                    priority="high")

    # catch-up decision
    try:
        with open(MISSED, encoding="utf-8") as f:
            m = json.load(f)
    except Exception:
        return 0
    age = (time.time() - float(m.get("when_epoch") or 0)) / 3600.0
    if age > CATCHUP_MAX_AGE_H:
        _say("missed run from %s is %.1fh old (> %.0fh): too stale to catch up, dropping it"
             % (m.get("when"), age, CATCHUP_MAX_AGE_H))
        try:
            os.remove(MISSED)
        except OSError:
            pass
        return 0
    _say("missed run from %s (%.1fh ago) is due a catch-up" % (m.get("when"), age))
    try:
        os.remove(MISSED)
    except OSError:
        pass
    print("CATCHUP")
    return 0


def status():
    held = read_lock()
    print("lock file      :", LOCK)
    print("lock held      :", bool(held))
    if held:
        print("  pid          :", held.get("pid"), "alive:", pid_alive(held.get("pid")))
        print("  started      :", held.get("started"))
        try:
            print("  running for  : %.2fh" % ((time.time()-float(held["started_epoch"]))/3600.0))
        except Exception:
            pass
    try:
        with open(MISSED, encoding="utf-8") as f:
            print("missed pending :", json.load(f))
    except Exception:
        print("missed pending : none")
    print("overrun thresh : %.0fh | catch-up max age: %.0fh" % (OVERRUN_HOURS, CATCHUP_MAX_AGE_H))
    try:
        lines = open(RUNS, encoding="utf-8").read().strip().splitlines()[-5:]
        print("last runs      :")
        for l in lines:
            print("   ", l)
    except Exception:
        print("last runs      : (no history yet)")
    return 0


if __name__ == "__main__":
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()
    sys.exit({"acquire": acquire, "release": release, "status": status}.get(cmd, status)())

# -*- coding: utf-8 -*-
"""Probe every LLM backend before the AI steps run, and be LOUD if none works.

WHY: on 2026-12-06 Step 8 made 814 calls that all failed with
`credit_balance_exhausted`, logged each one, and exited 0. Listings went live
unrated and unimproved and nobody knew until a manual log grep the next day.

Exit code 1 means NO backend answered -- airotate turns that into an [ERROR]
line, and this script also pushes a notification, so the condition reaches the
day's check-in instead of scrolling past.

    python llm_preflight.py          # probe, print, alert if all down
    python llm_preflight.py --quiet  # exit code only
"""
import json
import logging
import sys

import llm_backend


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    quiet = "--quiet" in argv
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    h = llm_backend.health()
    ok = [n for n, v in h.items() if v.get("ok")]
    down = [n for n, v in h.items() if not v.get("ok")]

    if not quiet:
        for name, v in h.items():
            if v.get("ok"):
                print("  LLM backend %-12s OK   (%.1fs)" % (name, v.get("seconds", 0)))
            else:
                print("  LLM backend %-12s DOWN (%s)" % (name, str(v.get("error"))[:110]))

    if not ok:
        msg = ("ALL LLM backends are down: %s. AI listing improvement, category "
               "checks and pricing-rule tuning will do nothing this run."
               % json.dumps(h, default=str)[:400])
        print("  " + msg)
        try:
            import notify
            notify.send("Store AI backends ALL DOWN", msg)
        except Exception as e:
            print("  (could not push alert: %s)" % str(e)[:100])
        return 1

    # Degraded, not dead: the subscription path is the preferred one, so losing
    # it is worth saying out loud even though Ollama will carry the run.
    if llm_backend.PREFERRED == "claude" and "claude" not in ok:
        msg = ("Subscription LLM path (claude) is DOWN -- falling back to %s. "
               "Step 8 still runs on the available backends." % ", ".join(ok))
        print("  " + msg)
        try:
            import notify
            notify.send("Store AI: subscription path down", msg)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

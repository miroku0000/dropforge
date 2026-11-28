# -*- coding: utf-8 -*-
"""eBay call-quota exhaustion, made loud.

WHY (2026-11-28)
----------------
Step 8 (the OpenAI optimizer) processed the whole catalogue every run -- 5,689
listings on 2026-11-27, one GetItem each -- and spent the entire daily GetItem
allowance. The next morning three steps died of it, and ALL THREE died quietly:

  * get_all_active_listings() caught the ErrorCode 518 ConnectionError, printed
    it, and returned [].
  * get_missing_item_specifics_report() then said "No active listings found to
    generate report" and returned [].
  * test_ebay_utils.py printed "No report generated (likely no active listings
    or credential issues)" and EXITED 0.

So quota exhaustion was indistinguishable from an empty store, and airotate's
`if errorlevel 1` never fired. Step 10 failed the same way. The policy gate (the
defence against the off-eBay hides we took two of that week) was starved by the
optimizer and reported "0 of 600 checked".

This module gives that failure a name and a non-zero exit code so it can never
again read as "nothing to do".
"""
import re

QUOTA_EXIT_CODE = 2          # distinct from 1 (ordinary failure)

# Numeric markers need a digit boundary: a plain "code: 518" substring also
# matches "Code: 5180", which is a different error entirely. Caught by test.
_NUM_MARKERS = re.compile(
    r"<errorcode>\s*518\s*</errorcode>"
    r"|code\s*[:=]?\s*518(?!\d)"
    r"|errorcode\s*[:=]?\s*.?518(?!\d)",
    re.I)
_TEXT_MARKERS = (
    "call usage limit",
    "exceeded usage limit",
    "exceeded the number of calls",
)


class QuotaExhausted(RuntimeError):
    """eBay refused the call because the daily limit for it is spent.

    Raised rather than returned so no caller can mistake it for an empty result.
    """

    def __init__(self, call_name="", detail=""):
        self.call_name = call_name or "(unknown call)"
        self.detail = detail or ""
        super().__init__(
            "eBay API QUOTA EXHAUSTED on %s (ErrorCode 518). "
            "This is NOT an empty result -- nothing was inspected. %s"
            % (self.call_name, self.detail[:300])
        )


def is_quota_error(thing):
    """True when `thing` (text, exception, or dict) is an eBay 518 refusal."""
    if thing is None:
        return False
    if isinstance(thing, dict):
        try:
            errs = thing.get("Errors") or []
            if isinstance(errs, dict):
                errs = [errs]
            for e in errs:
                if str((e or {}).get("ErrorCode", "")).strip() == "518":
                    return True
        except Exception:
            pass
        thing = str(thing)
    s = str(thing).lower()
    if any(m in s for m in _TEXT_MARKERS):
        return True
    return bool(_NUM_MARKERS.search(s))


def raise_if_quota(thing, call_name=""):
    """Raise QuotaExhausted when `thing` carries a 518; otherwise do nothing."""
    if is_quota_error(thing):
        raise QuotaExhausted(call_name, str(thing))


def report_and_exit(exc, log=None):
    """Print the loudest reasonable message and return the exit code to use.

    Callers do `sys.exit(quota_guard.report_and_exit(e))` so the shell sees a
    non-zero status and airotate's errorlevel check fires.
    """
    msg = ("!!! eBay API QUOTA EXHAUSTED (ErrorCode 518) -- %s\n"
           "!!! NOTHING WAS INSPECTED OR CHANGED. This is NOT an all-clear and\n"
           "!!! NOT an empty catalogue. Re-run after the quota resets."
           % getattr(exc, "call_name", "unknown call"))
    print("=" * 72)
    print(msg)
    print("=" * 72)
    if log is not None:
        try:
            log.error(msg.replace("\n", " "))
        except Exception:
            pass
    return QUOTA_EXIT_CODE

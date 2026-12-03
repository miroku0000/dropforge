# -*- coding: utf-8 -*-
"""Monthly selling limits read from Seller Hub Overview (/sh/ovw).

Why this exists: the pipeline's cap discipline runs on *remaining* headroom,
which today comes from GetMyeBaySelling -- a Trading API call on the June 30
2027 decommission list. The modern REST replacement, sell/account/v1/privilege,
returns only the CEILING, not what is left, so it cannot stand in.

Seller Hub's Overview page carries both sides, and more than the API gives:

    Monthly limits
    7,714more items
    4,978listed and sold / 12,692 limit on quantity of items
    $83,198.63 more
    $401,683.37listed and sold / $484,882.00 limit

That "listed and sold" figure is the *used* number the API never exposes --
the one data/cap reconciliation has had to guess at.

This is a scrape, so treat it as a second opinion while Trading still works:
cross_check() logs a disagreement rather than picking a winner. It becomes the
primary source only when Trading goes away.

Usage:
    python ebay_limits_hub.py              # read and print
    python ebay_limits_hub.py --cross-check   # compare against GetMyeBaySelling
"""

import re
import sys
import logging

OVW_URL = "https://www.ebay.com/sh/ovw"
log = logging.getLogger("limits_hub")

# "7,714more items" / "4,978listed and sold / 12,692 limit on quantity of items"
QTY_REMAIN = re.compile(r"([\d,]+)\s*more items", re.I)
QTY_USED = re.compile(r"([\d,]+)\s*listed and sold\s*/\s*([\d,]+)\s*limit on quantity", re.I)
# "$83,198.63 more" / "$401,683.37listed and sold / $484,882.00 limit"
AMT_REMAIN = re.compile(r"\$([\d,]+\.\d{2})\s*more", re.I)
AMT_USED = re.compile(r"\$([\d,]+\.\d{2})\s*listed and sold\s*/\s*\$([\d,]+\.\d{2})\s*limit", re.I)


def _num(s):
    return float(str(s).replace(",", ""))


def parse(body_text):
    """Parse the 'Monthly limits' block out of the Overview page's text.

    Returns a dict, or raises ValueError if the block is not recognisable --
    a silent None here would read as "no limits", which is the failure mode
    that has bitten this pipeline repeatedly. Caught by test.
    """
    t = body_text or ""
    if "Monthly limits" not in t:
        raise ValueError("no 'Monthly limits' block on the page")
    qr, qu, ar, au = (QTY_REMAIN.search(t), QTY_USED.search(t),
                      AMT_REMAIN.search(t), AMT_USED.search(t))
    missing = [n for n, m in (("qty remaining", qr), ("qty used/limit", qu),
                              ("amount remaining", ar), ("amount used/limit", au)) if not m]
    if missing:
        raise ValueError("limits block found but could not parse: %s" % ", ".join(missing))
    out = {
        "qty_remaining": int(_num(qr.group(1))),
        "qty_used": int(_num(qu.group(1))),
        "qty_limit": int(_num(qu.group(2))),
        "amount_remaining": _num(ar.group(1)),
        "amount_used": _num(au.group(1)),
        "amount_limit": _num(au.group(2)),
    }
    # Internal consistency: used + remaining should land on the limit. eBay
    # rounds, so allow a small slack rather than demanding equality.
    if abs(out["amount_used"] + out["amount_remaining"] - out["amount_limit"]) > 1.0:
        raise ValueError("amounts do not reconcile: %.2f + %.2f != %.2f"
                         % (out["amount_used"], out["amount_remaining"], out["amount_limit"]))
    if abs(out["qty_used"] + out["qty_remaining"] - out["qty_limit"]) > 1:
        raise ValueError("quantities do not reconcile: %d + %d != %d"
                         % (out["qty_used"], out["qty_remaining"], out["qty_limit"]))
    return out


def read(page=None):
    """Read the limits via the pipeline's Chrome profile. Needs a live session."""
    if page is not None:
        page.goto(OVW_URL, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_timeout(9000)
        return parse(page.inner_text("body"))
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp("http://127.0.0.1:19222")
        pg = b.contexts[0].new_page()
        try:
            pg.goto(OVW_URL, wait_until="domcontentloaded", timeout=90000)
            pg.wait_for_timeout(9000)
            return parse(pg.inner_text("body"))
        finally:
            pg.close()


def cross_check(hub=None, tolerance_pct=5.0):
    """Compare the scrape against GetMyeBaySelling. Reports; picks no winner.

    The two are read seconds apart on a store that changes all day, so a small
    gap is normal -- only a wide one means something broke.
    """
    hub = hub or read()
    import ebay_limits
    api_qty, api_amt = ebay_limits.get_limits()
    d_amt = hub["amount_remaining"] - api_amt
    d_qty = hub["qty_remaining"] - api_qty
    pct = abs(d_amt) / api_amt * 100 if api_amt else 0.0
    agree = pct <= tolerance_pct
    return {"hub": hub, "api_qty_remaining": api_qty, "api_amount_remaining": api_amt,
            "delta_amount": d_amt, "delta_qty": d_qty, "delta_pct": pct, "agree": agree}


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if "--cross-check" in sys.argv:
        r = cross_check()
        h = r["hub"]
        print("Seller Hub : qty %d remaining (%d used / %d) | $%.2f remaining ($%.2f used / $%.2f)"
              % (h["qty_remaining"], h["qty_used"], h["qty_limit"],
                 h["amount_remaining"], h["amount_used"], h["amount_limit"]))
        print("Trading API: qty %d remaining | $%.2f remaining"
              % (r["api_qty_remaining"], r["api_amount_remaining"]))
        print("delta      : qty %+d | $%+.2f (%.2f%%) -> %s"
              % (r["delta_qty"], r["delta_amount"], r["delta_pct"],
                 "AGREE" if r["agree"] else "DISAGREE -- investigate"))
        return 0 if r["agree"] else 1
    h = read()
    print("qty    : %d remaining  (%d listed+sold / %d limit)"
          % (h["qty_remaining"], h["qty_used"], h["qty_limit"]))
    print("amount : $%.2f remaining  ($%.2f listed+sold / $%.2f limit)"
          % (h["amount_remaining"], h["amount_used"], h["amount_limit"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

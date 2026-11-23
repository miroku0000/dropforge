"""
Draft (NEVER send) a "please cancel" message for an order the supplier cannot fill.

Why: the store sits one defect from Below Standard, and three of its four defects
were seller cancellations for out-of-stock. A cancellation the BUYER requests is not
a defect. So when an order keeps failing as unavailable, the easy path must be a
ready-to-send message asking the buyer to cancel -- not the seller-cancel button.

Most product_unavailable failures heal on a retry within hours (the hourly order
nudge does that), so a draft is only written once an order has been failing for
DRAFT_AFTER_HOURS. One text file per eBay order in data/cancel_request_drafts/;
written once, never overwritten, never sent. Randy sends it from eBay himself.

Called by ai_priceyak_order_monitor.py; no network access here.
"""

import os
import re

DRAFT_DIR = os.path.join("d:\\", "zikprocessor", "data", "cancel_request_drafts")
DRAFT_AFTER_HOURS = 48
# Source-out-of-stock failures only. item_not_supported has its own alternate-source
# path; funding and speed failures are our problem to fix, not the buyer's.
UNAVAILABLE_REASONS = {"product_unavailable"}


def due(rec, after_hours=DRAFT_AFTER_HOURS):
    """Is this failed order old enough, and out of stock, to ask the buyer to cancel?"""
    return (rec.get("reason") in UNAVAILABLE_REASONS
            and (rec.get("age_h") or 0) >= after_hours
            and bool(rec.get("ebay_order")))


def message(title):
    item = ('your order of "%s"' % title.strip()) if (title or "").strip() else "your order"
    return (
        "Hello,\n\n"
        "Thank you for %s. I'm sorry to say our supplier has run out of this item "
        "since you ordered, and I can't get it to you by the delivery date you were "
        "promised.\n\n"
        "You have two choices:\n"
        "1. A full refund now. Go to your eBay Purchase History, find this order, choose "
        "\"More actions\" and then \"Cancel this order\". I will approve it straight "
        "away and eBay refunds you in full.\n"
        "2. Wait for it. Reply to this message and I will ship it as soon as it is "
        "back in stock, though I can't promise a date.\n\n"
        "I apologise for the trouble.\n" % item
    )


def path_for(ebay_order, out_dir=DRAFT_DIR):
    return os.path.join(out_dir, "%s.txt" % re.sub(r"[^0-9A-Za-z-]", "_", str(ebay_order)))


def write(rec, out_dir=DRAFT_DIR):
    """Write the draft for one order. Returns the path if newly written, else None."""
    p = path_for(rec["ebay_order"], out_dir)
    if os.path.exists(p):
        return None
    os.makedirs(out_dir, exist_ok=True)
    head = ("DRAFT - NOT SENT. Send from eBay: Orders > this order > Contact buyer.\n"
            "Do NOT cancel this order yourself as out of stock: that is a defect.\n"
            "eBay order %s | buyer %s | PriceYak order %s | failing %.0f h (%s)\n"
            "%s\n" % (rec["ebay_order"], rec.get("buyer", ""), rec.get("id", ""),
                      rec.get("age_h") or 0, rec.get("reason"), "-" * 64))
    with open(p, "w", encoding="utf-8") as f:
        f.write(head + message(rec.get("title") or ""))
    return p

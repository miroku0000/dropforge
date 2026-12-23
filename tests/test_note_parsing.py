# -*- coding: utf-8 -*-
"""Order-comment parsing: refund / cancel detection and cost extraction.

These guard a SILENT money bug. `pnl_month._is_refunded` used a bare
`"refund" in note` test, so any freeform note that merely mentioned a refund
forced that order's COGS to $0.00 -- understating the month's cost with no
error and no warning. `ai_priceyak_order_monitor._is_cancelled` had the same
shape with "cancel", which would drop a live order out of stuck-order alerting.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pnl_month as P
import ai_priceyak_order_monitor as M

# Real comments observed on the account (sample of 800 orders, 2026-12-05).
PEACHYBBIES = ("Fdr 12/2 | REFUNDED 12/4/2026: full refund $125.69 to buyer, "
               "seller-cancelled via eBay, reason item lost in transit")
CRAFTZONE = ("manual Amazon order -- cost = $29.99 -- Amazon order 114-8628997-9658626 -- "
             "item $29.99 + tax $0.00 + shipping $0.00, gift flagged, ETA 12/11/2026. "
             "SUBSTITUTION 12/5/2026: orig CRAFTZONE B0G8JK35XK unavailable everywhere "
             "(no buybox/no offers; not at Walmart/Home Depot/Target/eBay); substituted "
             "WORKPRO 263pc B071QY4XWN per Randy. Duplicate Amazon order 114-6435036-3685851 "
             "was voided, not charged. AO locked; tracking to be uploaded to eBay "
             "16-15506-66392 manually.")
MANUAL_AMAZON = ("manual Amazon order -- cost = $71.64 -- Amazon order 114-2065228-9702646 -- "
                 "item $66.49 + tax $5.15, shipping free")


def _order(note, **kw):
    o = {"frontend_details": {"orderNotes": note}}
    o.update(kw)
    return o


# ---------------------------------------------------------------- refunds
def test_peachybbies_still_reads_as_refunded():
    """(1) The real refund comment must still zero COGS."""
    assert P.note_says_refunded(PEACHYBBIES) is True
    assert P._is_refunded(_order(PEACHYBBIES)) is True
    assert P.cost_of(_order(PEACHYBBIES))[1] == "refunded"


def test_bare_refunded_convention():
    assert P.note_says_refunded("refunded") is True


def test_legacy_refund_request_conventions_preserved():
    """These sit at the status position and were refund-positive before."""
    assert P.note_says_refunded("emailed refund 6/14/2026") is True
    assert P.note_says_refunded("asked about refund 12.2.2025") is True


def test_prose_mention_does_not_zero_cogs():
    """(2) A passing mention deep in a long note is NOT a refund."""
    note = ("manual Amazon order -- cost = $44.00 -- shipped fine. Buyer asked a "
            "question and we explained our refund policy at length, but no refund "
            "was issued and the sale stands.")
    assert P.note_says_refunded(note) is False
    cost, src, _ = P.cost_of(_order(note))
    assert src == "note"
    assert cost == 44.00


def test_craftzone_note_not_refunded_and_cost_parses():
    """(3) The reworded substitution note: cost $29.99, not refunded."""
    assert P.note_says_refunded(CRAFTZONE) is False
    assert P._is_refunded(_order(CRAFTZONE)) is False
    cost, src, _ = P.cost_of(_order(CRAFTZONE))
    assert src == "note"
    assert cost == 29.99


def test_return_status_with_refund_still_wins():
    o = _order(CRAFTZONE, destination_blob={"returnStatus": "ReturnRequestClosedWithRefund"})
    assert P._is_refunded(o) is True


def test_manual_amazon_cost_unchanged():
    assert P.cost_of(_order(MANUAL_AMAZON + " - order locked"))[:2] == (71.64, "note")


BUYER_CANCEL = "buyer cancellation approved on eBay 12/16/2026 - DO NOT FULFILL - order locked"


def test_approved_cancellation_before_and_after_priceyak_sync():
    from pnl_build import month_cogs

    assert P.parse_note_cost(BUYER_CANCEL) is None
    for state, flag in (("submitted", False), ("failure", True)):
        order = _order(BUYER_CANCEL, state=state, cancelled=flag, disable_ao=True,
                       created_time=1797475685, amount_paid=14408, destination_fees=1982)
        assert P.cost_of(order) == (0.0, "cancelled", BUYER_CANCEL)
        assert month_cogs([order], 2026, 12) == {"orders": 0, "cogs": 0.0, "unknown": []}


def test_buyer_cancellation_variants_and_nonfinal_holds():
    for note in ("Buyer cancelled on eBay", "BUYER CANCELED - do not fulfill",
                 "buyer cancellation approved", "Buyer cancelation approved: order locked"):
        assert P.cost_of(_order(note))[:2] == (0.0, "cancelled")
    for note in ("buyer cancellation requested", "DO NOT FULFILL - order locked",
                 "buyer cancelled request", "buyer cancellation not approved"):
        assert P.cost_of(_order(note))[:2] == (0.0, "none")


def test_fulfilled_costs_survive_lock_or_conflicting_note():
    zinc = {"price_components": {"converted_payment_total": 4567}}
    for note in ("delivered", BUYER_CANCEL):
        assert P.cost_of(_order(note, state="success", zinc_response_blob=zinc))[:2] == (45.67, "zinc")
    assert P.cost_of(_order(BUYER_CANCEL + " - cost = $71.64"))[:2] == (71.64, "note")


# ---------------------------------------------------------------- cancels
def test_cancel_status_conventions():
    for n in ("cancelled", "Cancelled", "canceled", "buyer cancelled",
              "Cancelled out of stock", "cancelled because canada",
              "requested cancellation", "cancelled, bad address"):
        assert M.note_says_cancelled(n) is True, n


def test_prose_cancel_mention_is_not_a_cancellation():
    """(2) The Craftzone note references a cancelled DUPLICATE order."""
    legacy = CRAFTZONE.replace("was voided, not charged", "was cancelled, not charged")
    assert M.note_says_cancelled(legacy) is False
    assert M._is_cancelled(_order(legacy)) is False


def test_craftzone_current_wording_not_cancelled():
    assert M.note_says_cancelled(CRAFTZONE) is False
    assert M._is_cancelled(_order(CRAFTZONE)) is False


def test_cancelled_flag_still_wins():
    assert M._is_cancelled(_order("", cancelled=True)) is True


def test_empty_note_is_not_cancelled_or_refunded():
    assert M.note_says_cancelled("") is False
    assert P.note_says_refunded("") is False
    assert P.note_says_refunded(None) is False


# ---------------------------------------------------------------- locks
def test_lock_detection():
    assert M._is_locked(_order("locked, ordered externally")) is True
    assert M._is_locked(_order(CRAFTZONE)) is True          # "AO locked"
    assert M._is_locked(_order("unlocked by support")) is False
    assert M._is_locked(_order("left in the locker room")) is False

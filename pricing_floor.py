# -*- coding: utf-8 -*-
"""
SINGLE SOURCE OF TRUTH for the never-lose-money price floor.

THE BUG THIS FIXES
------------------
PriceYak prices as

    price = (cost + margin_fixed) / (1 - internal_ebay_fee_percent - margin_percent)

`internal_ebay_fee_percent` is 0.13, which is the real eBay final-value fee. But
Promoted Listings ad fees are NOT in that denominator and are not anywhere else in
the pricer either. Measured 2026-10-21: ad fees run ~11.7% of revenue
(automagical effective rate; the margin guard reads the same number from the ads
report). So the true deduction on every sale is

    fee 13.0% + ads 11.7% = 24.7%

which means a sale breaks even only when  cost/price <= 1 - 0.247 = 0.7530.

Every slow-mover margin the two pricing systems have been arguing over sits
INSIDE the loss zone (verified arithmetic, 2026-10-21):

    margin  8.0%  (ai_priceyak_pricing_rules MIN_MARGIN_PCT) -> net -4.7% of cost
    margin  9.0%  (Randy's 2026-10-18 revert)                -> net -3.5% of cost
    margin 10.0%  (Step 0-AIPRICE, 2026-10-20 18:18)         -> net -2.2% of cost

That is why the 9%/10% flip-flop never helped: both values lose money. The
margin_ranges tiers (25-26%) were always safe (+21.5%/+23.4%); only the
sales_ranges slow-mover tier was broken.

THE FLOOR
---------
    break-even margin = AD_RATE                      (ads are a share of price)
    floor margin      = AD_RATE + TARGET_MARGIN_PCT  (target is ON TOP of break-even)

With AD_RATE 11.7% and TARGET 9.0% the floor margin is 20.7%, giving

    denominator = 1 - 0.13 - 0.207 = 0.663
    price       = cost / 0.663 = 1.5083 x cost
    net         = price*(1 - 0.13 - 0.117) - cost = +13.6% of cost = +9.0% of price

Worked examples (cost -> price, net after fees AND ads):
    $15.00 -> $22.62   fees $2.94  ads $2.65  net $2.04  (9.0% of price)
    $50.00 -> $75.41   fees $9.80  ads $8.82  net $6.79  (9.0% of price)
   $100.00 -> $150.83  fees $19.61 ads $17.65 net $13.57 (9.0% of price)

WHY THE FEE FIELD IS LEFT AT 0.13
---------------------------------
Rolling ads into internal_ebay_fee_percent (0.247) would produce the same floor
for slow movers but would ALSO inflate the already-profitable margin_ranges tiers
by ~23%. Keeping the fee field honest (it is the real eBay fee) and putting the
ad load into the slow-mover margin fixes only the broken path. It also keeps the
field meaning what its name says, so nobody "corrects" it back later -- which is
exactly what happened on 2026-09-27 when it was found at a fictitious 0.18.

NEITHER AUTOMATED SYSTEM MAY GO BELOW THIS FLOOR
------------------------------------------------
`ai_priceyak_pricing_rules.py` (Step 0-AIPRICE) and `priceyak_margin_guard.py`
(Step 13b) both import floor_margin_pct() and clamp to it. The guard may ratchet
ABOVE the floor on real losses; the model may propose anything but is clamped.
Neither may write a sales_ranges margin below the floor.
"""
import os

# Real eBay final-value fee. Matches pricer.<source>.internal_ebay_fee_percent.
EBAY_FEE_PCT = 0.13

# Promoted Listings effective rate = ad fees / promoted sales from the latest
# automagical ads report. Was 0.117 (measured 2026-10-21, before the ad cap was
# cut). The campaign is now capped at 8% (adRateCapPercent 8.0, commit c5bbde3)
# and the measured 14-day rate on 2026-11-17 was 7.6%, so 0.08 is the worst case.
# Both callers (ai_priceyak_pricing_rules, priceyak_margin_guard) call
# floor_margin_pct() with no argument, so THIS is the number the floor uses:
# 0.08 + 0.09 target = 17% floor margin. (The docstring's worked examples above
# are the 11.7% arithmetic that motivated the floor; run this file for current.)
DEFAULT_AD_RATE = 0.08

# Profit we want ON TOP of break-even, as a share of sale price.
TARGET_MARGIN_PCT = 0.09

# Hard stop: never let any automated system set a slow-mover margin below this,
# even if the measured ad rate momentarily reads low (a stale/empty ads report
# must not be able to unlock a money-losing floor).
ABSOLUTE_MIN_MARGIN_PCT = 0.15


def deduction_rate(ad_rate=None):
    """Total share of sale price lost to eBay fees + promoted-listings ads."""
    ad = DEFAULT_AD_RATE if ad_rate is None else float(ad_rate)
    return EBAY_FEE_PCT + ad


def breakeven_margin_pct(ad_rate=None):
    """Pricer margin_percent at which a sale exactly breaks even (= the ad rate)."""
    return DEFAULT_AD_RATE if ad_rate is None else float(ad_rate)


def floor_margin_pct(ad_rate=None):
    """The never-lose floor for pricer sales_ranges margin_percent."""
    v = breakeven_margin_pct(ad_rate) + TARGET_MARGIN_PCT
    return max(v, ABSOLUTE_MIN_MARGIN_PCT)


def breakeven_price(cost, shipping=0.0, ad_rate=None):
    """Lowest price at which cost+shipping is fully covered after fees and ads."""
    den = 1.0 - deduction_rate(ad_rate)
    if den <= 0:
        raise ValueError("deduction rate >= 100%%: %r" % deduction_rate(ad_rate))
    return (float(cost) + float(shipping)) / den


def floor_price(cost, shipping=0.0, ad_rate=None):
    """breakeven_price plus TARGET_MARGIN_PCT of price."""
    den = 1.0 - deduction_rate(ad_rate) - TARGET_MARGIN_PCT
    if den <= 0:
        raise ValueError("floor denominator <= 0")
    return (float(cost) + float(shipping)) / den


def net_at(price, cost, shipping=0.0, ad_rate=None):
    """Realised net for a sale: price - cost - shipping - eBay fees - ad fees."""
    price = float(price)
    return price * (1.0 - deduction_rate(ad_rate)) - float(cost) - float(shipping)


def clamp_margin(margin_pct, ad_rate=None, label=""):
    """Raise any proposed margin up to the floor. Returns (value, was_clamped)."""
    floor = floor_margin_pct(ad_rate)
    try:
        m = float(margin_pct)
    except (TypeError, ValueError):
        return floor, True
    if m < floor:
        return floor, True
    return m, False


def recovered_cost(order):
    """Cost recovered from the supplier on a refunded order, in DOLLARS.

    The margin guard booked phantom losses because it never subtracted this: the
    four Lucas Oil (B000ARPVO8) orders each showed ~-$18 when the Amazon cost had
    been (or will be) refunded. 97mbamsu is confirmed refunded $14.94, so its real
    loss is the $3.42 eBay fee, not $18.36.

    Looks for, in order:
      * an explicit refund_amount on the order (cents)
      * summary_state.return.code in {immediate_refund_issued, ...} -> full cost
      * 'order.refunded' / 'ReturnRequestClosedWithRefund' markers in the record
      * Amazon's refund email in zinc_response_blob.status_updates
    """
    import json as _json
    import re as _re

    amt = order.get("refund_amount")
    if isinstance(amt, (int, float)) and amt > 0:
        return float(amt) / 100.0

    blob = _json.dumps(order)
    m = _re.search(r"processed your refund of \$([0-9]+(?:\.[0-9]{1,2})?)", blob)
    if m:
        return float(m.group(1))

    ret = ((order.get("summary_state") or {}).get("return") or {})
    markers = ("immediate_refund_issued", "order.refunded", "ReturnRequestClosedWithRefund")
    if ret.get("code") in markers or any(k in blob for k in markers):
        pc = ((order.get("zinc_response_blob") or {}).get("price_components") or {})
        cost = pc.get("converted_payment_total")
        if isinstance(cost, (int, float)) and cost > 0:
            return float(cost) / 100.0
    return 0.0


def is_sale_reversed(order, revenue=None, cost=None):
    """True when the sale was undone (buyer refunded) rather than mispriced.

    pnl_month._is_refunded only fires on an explicit refund marker, and the guard
    separately skips revenue<=0. That leaves a gap the Lucas Oil orders fell
    straight through: twiste-3909 kept $0.31 of revenue and ran.raru.eo56ku kept
    $1.00 after the buyer was refunded, so both passed the revenue>0 test and were
    booked as ~-$18 PRICING failures on a ~$25 sale. They are not pricing failures
    -- no price would have prevented them (ASIN B000ARPVO8 ships 1 cartridge for a
    listing that promised 10). Ratcheting margin in response is the wrong lever.

    Detects a reversal by the revenue/cost relationship: if what we kept is less
    than half what the goods cost, the sale did not stand.
    """
    if revenue is None:
        revenue = (order.get("amount_paid") or 0) / 100.0
    if cost is None:
        pc = ((order.get("zinc_response_blob") or {}).get("price_components") or {})
        cost = (pc.get("converted_payment_total") or 0) / 100.0
    if cost <= 0:
        return False
    return float(revenue) < 0.5 * float(cost)


def describe(ad_rate=None):
    ad = DEFAULT_AD_RATE if ad_rate is None else float(ad_rate)
    return ("floor policy: eBay fee %.1f%% + ads %.1f%% = %.1f%% deductions; "
            "break-even margin %.1f%%; target %.1f%%; FLOOR margin %.1f%% "
            "(denominator %.3f, price = %.4f x cost, net %.1f%% of price)"
            % (EBAY_FEE_PCT * 100, ad * 100, deduction_rate(ad) * 100,
               breakeven_margin_pct(ad) * 100, TARGET_MARGIN_PCT * 100,
               floor_margin_pct(ad) * 100,
               1 - deduction_rate(ad) - TARGET_MARGIN_PCT,
               1.0 / (1 - deduction_rate(ad) - TARGET_MARGIN_PCT),
               TARGET_MARGIN_PCT * 100))


if __name__ == "__main__":
    print(describe())
    for c in (15.0, 50.0, 100.0, 162.36):
        p = floor_price(c)
        print("  cost $%7.2f -> floor price $%7.2f | net $%6.2f" % (c, p, net_at(p, c)))

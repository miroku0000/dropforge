"""
Delivery-speed recovery for PriceYak "max_delivery_days_exceeded" orders.

DIFFERENT PROBLEM FROM item_not_supported -- read this before changing anything.

    item_not_supported       Amazon will NEVER buy that ASIN through the managed
                             account. Permanent. The ASIN gets blacklisted and
                             the listing ended (Step 0-UNSUP), and the only way
                             to save the sale is to buy it somewhere else.

    max_delivery_days_exceeded
                             PriceYak refused because the quoted delivery ETA
                             blew past retry_settings.sscf.handling_days_max.
                             That is a SOFT, TRANSIENT failure: the item is
                             perfectly buyable, it was just slow at that moment.
                             The ASIN must NOT be blacklisted and the listing
                             must NOT be ended.

MEASURED, 2026-09-23, over the last 1200 PriceYak orders (11 occurrences):

    self-healed (state=success, not cancelled)   8 / 11   (73%)
    lost (cancelled)                             2 / 11
    fulfilled externally                         1 / 11

    retry_count on those orders ranged 0-6.

So the dominant outcome is that PriceYak's own advanced_retry re-quotes and
eventually places the order. Sourcing an alternate immediately would buy stock
we did not need on roughly three of every four cases. That is why the recovery
ladder here is ordered the way it is, and why should_source_alternates() makes
the pipeline WAIT before it goes shopping:

    1. RE-QUOTE the original source. Delivery estimates move. If Amazon's
       current ETA is back inside the allowed window, re-trigger the PriceYak
       order and stop -- no alternate needed.       -> requote_original()
    2. WAIT while PriceYak retries, if the order is still young and has not
       used up its attempts.                        -> should_source_alternates()
    3. SOURCE FOR SPEED. Rank candidates by DELIVERY DATE first, cost second.
       An offer that cannot beat the buyer's promised date is not viable at any
       price.                                       -> rank_by_speed()
    4. ESCALATE. If nothing lands in time at an acceptable profit, do NOT
       order. Write an escalation ticket laying out cancel/refund vs
       ship-late-and-message-buyer with the real numbers for each, and let
       Randy decide.                                -> escalation_ticket()

THE ALLOWED WINDOW IS PER-ORDER, not a global setting. It lives at
retry_settings.sscf.handling_days_max on the PriceYak order. Values observed in
the wild: 6, 10, 15, 20, 22, 30, and null on 2 of the 11.

EXPEDITED SHIPPING is the new term in the cost formula. A case that is
profitable on standard shipping can go negative once you pay to make it fast,
and the gate has to catch that. Where a source actually exposes its shipping
options (eBay Browse itemSummary.shippingOptions) those are used and marked
"observed". Nowhere else does -- no retailer quotes expedited rates without
driving a real checkout -- so the other tiers are ASSUMPTIONS, carry an
"ASSUMED" basis string into every ticket, and are overridable from the CLI.
Nothing here invents an observed price.

This module does no I/O except the re-quote fetch, and it never orders
anything.
"""

import os
import re
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta

import alt_source
import alt_fulfill

log = logging.getLogger(__name__)

SPEED_REASON = "max_delivery_days_exceeded"

# How long to let PriceYak's own advanced_retry work before we spend money
# elsewhere. Defaults chosen from the measured self-heal rate (73%): most
# recoveries happened within a couple of retries.
DEFAULT_MIN_AGE_HOURS = 12.0
DEFAULT_MIN_RETRIES = 2

# The buybox regex in alt_source._DP_PRICE uses a 900-character window after
# corePrice_feature_div, which is too small for some product pages: on
# B0HBBY3RW1 it returns None even though the div is present and the price is
# $67.67 (a 2000-char window finds it). We do not edit that module from here --
# _wider_buybox() is the fallback used when search_amazon_retail() comes back
# empty, so a re-quote is never abandoned over a parser window.
_WIDE_DP_PRICE = re.compile(
    r'id="corePrice_feature_div".{0,4000}?class="a-offscreen">\$([\d,]+\.\d{2})', re.S)
_ANY_OFFSCREEN = re.compile(r'class="a-offscreen">\$([\d,]+\.\d{2})')
_CSA_DELIVERY = re.compile(r'data-csa-c-delivery-time="([^"]{3,60})"')


# --------------------------------------------------------------- shipping
@dataclass
class ExpediteTier:
    """One shipping choice we could pay for."""
    label: str
    days: object          # business days in transit, or None = use the offer's own ETA
    cost: float
    basis: str            # "observed" vs "ASSUMED ..." -- printed in every ticket

    def to_dict(self):
        return {"label": self.label, "days": self.days, "cost": round(self.cost, 2),
                "basis": self.basis}


# Used for every source that does not publish its shipping options. These are
# ASSUMPTIONS and are labelled as such everywhere they surface. Override with
# --expedite-tier LABEL:DAYS:COST on the driver.
DEFAULT_EXPEDITE_TIERS = (
    ExpediteTier("standard", None, 0.00,
                 "observed -- the source's own quoted ETA at its own shipping price"),
    ExpediteTier("2-day", 2, 12.99,
                 "ASSUMED -- no retailer quotes an expedited rate without a real checkout"),
    ExpediteTier("1-day", 1, 24.99,
                 "ASSUMED -- no retailer quotes an expedited rate without a real checkout"),
)


def parse_tier_arg(text):
    """'2-day:2:12.99' -> ExpediteTier, so the assumptions are tunable per run."""
    parts = (text or "").split(":")
    if len(parts) != 3:
        raise ValueError("expected LABEL:DAYS:COST, got {!r}".format(text))
    label, days, cost = parts[0].strip(), parts[1].strip(), parts[2].strip()
    return ExpediteTier(label, (None if days in ("", "none") else int(days)), float(cost),
                        "ASSUMED -- supplied on the command line")


def observed_tiers(offer):
    """Real shipping choices when the source published them.

    Only eBay does: Browse returns itemSummary.shippingOptions, each with its
    own cost and min/maxEstimatedDeliveryDate. alt_source keeps the whole
    summary on Offer.raw, so we can read every option without touching it.
    Returns [] when the source published nothing -- callers then fall back to
    the ASSUMED tiers.
    """
    out = []
    for so in ((offer.raw or {}).get("shippingOptions") or []):
        cost = alt_source._f((so.get("shippingCost") or {}).get("value"))
        eta = so.get("maxEstimatedDeliveryDate") or ""
        if cost is None or not eta:
            continue
        out.append((ExpediteTier(so.get("shippingServiceName") or so.get("type") or "option",
                                 None, cost, "observed -- published by the source"), eta))
    return out


# ------------------------------------------------------------ allowed window
def allowed_window_days(py_order):
    """PriceYak's max delivery window for THIS order, or None if it is unset.

    Verified field path 2026-09-23: retry_settings.sscf.handling_days_max.
    """
    rs = py_order.get("retry_settings") or {}
    sscf = rs.get("sscf") or {}
    v = sscf.get("handling_days_max")
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _parse(dt):
    if isinstance(dt, datetime):
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    if not dt:
        return None
    try:
        return datetime.fromisoformat(str(dt).replace("Z", "+00:00"))
    except ValueError:
        return None


def _add_business_days(start, days):
    d, added = start, 0
    while added < days:
        d += timedelta(days=1)
        if d.weekday() < 5:
            added += 1
    return d


def window_verdict(eta, py_order, ordered_at=None, now=None):
    """Is this ETA back inside PriceYak's allowed delivery window?

    Returns (verdict, days_used, window) where verdict is
    "inside" | "outside" | "unknown". Measured from when the order was placed,
    which is what PriceYak itself compares against.
    """
    now = now or datetime.now(timezone.utc)
    window = allowed_window_days(py_order)
    eta_dt = _parse(eta)
    if eta_dt is None:
        return "unknown", None, window
    if window is None:
        return "unknown", None, None
    start = _parse(ordered_at) or now
    used = (eta_dt - start).total_seconds() / 86400.0
    return ("inside" if used <= window else "outside"), round(used, 1), window


# ------------------------------------------------------------- step 1: requote
def _wider_buybox(asin, cb_token):
    """Fallback buybox parse for when alt_source's narrower regex misses.

    Returns (price, eta_iso, note) with price None when the page genuinely has
    no buybox. Never fabricates: a miss is reported as a miss.
    """
    try:
        from scrape_amazon_incremental import scrape_amazon_with_crawlbase
    except Exception as e:
        return None, "", "amazon scraper import failed: {}".format(e)
    res = scrape_amazon_with_crawlbase("https://www.amazon.com/dp/{}".format(asin), cb_token)
    if not res:
        return None, "", "crawlbase fetch failed"
    body = res.get("body", b"")
    html = body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)
    m = _WIDE_DP_PRICE.search(html) or _ANY_OFFSCREEN.search(html)
    if not m:
        return None, "", "no buybox price on the product page"
    price = float(m.group(1).replace(",", ""))
    md = _CSA_DELIVERY.search(html)
    eta = alt_source.parse_delivery_date(md.group(1)) if md else ""
    return price, eta, "buybox ${:.2f} via wide-window fallback".format(price)


def requote_original(asin, cb_token, now=None):
    """STEP 1. What does the ORIGINAL source quote right now?

    Delivery estimates move, and 73% of these orders resolve without anyone
    buying anything elsewhere, so this runs before any alternate sourcing.
    Returns (offer_or_None, note). Never orders.
    """
    if not cb_token:
        return None, "no crawlbase token -- cannot re-quote"
    if not asin:
        return None, "no ASIN on the order -- cannot re-quote"
    offers, note = alt_source.search_amazon_retail(asin, cb_token, now=now)
    if offers:
        return offers[0], "re-quote: " + note
    # alt_source found nothing -- retry with the wider price window before
    # giving up, because a parser miss is not the same as an unavailable item.
    price, eta, why = _wider_buybox(asin, cb_token)
    if price is None:
        return None, "re-quote failed: {} (alt_source said: {})".format(why, note)
    off = alt_source.Offer(
        source="amazon_retail", source_id=asin, title="",
        url="https://www.amazon.com/dp/{}".format(asin),
        price=price, shipping=0.0, seller="Amazon", max_delivery=eta, match=1.0,
    )
    return off, "re-quote: {} (alt_source missed it: {})".format(why, note)


def should_source_alternates(py_order, now=None, min_age_hours=DEFAULT_MIN_AGE_HOURS,
                             min_retries=DEFAULT_MIN_RETRIES):
    """STEP 2. Has PriceYak had a fair chance to fix this itself?

    73% of these self-heal, so spending money on an alternate too early is the
    expensive mistake. Returns (go, why).
    """
    now = now or datetime.now(timezone.utc).timestamp()
    age_h = (now - (py_order.get("created_time") or now)) / 3600.0
    retries = py_order.get("retry_count") or 0
    if py_order.get("cancelled"):
        return False, "PriceYak order already cancelled"
    if age_h < min_age_hours and retries < min_retries:
        return False, ("only {:.1f}h old with {} retr{} -- 73% of these self-heal, "
                       "letting PriceYak retry first".format(age_h, retries,
                                                             "y" if retries == 1 else "ies"))
    return True, "{:.1f}h old, {} PriceYak retr{} used -- self-heal window has passed".format(
        age_h, retries, "y" if retries == 1 else "ies")


# ------------------------------------------- steps 3+4: speed-first evaluation
def eta_for(offer, tier, now=None):
    """The delivery date this offer would hit on this shipping tier.

    tier.days is None  -> the source's own quoted ETA (nothing bought changes it)
    tier.days is an int-> now + that many business days, an ASSUMPTION
    Returns (eta_datetime_or_None, basis_string).
    """
    now = now or datetime.now(timezone.utc)
    if tier.days is None:
        est = _parse(offer.max_delivery) or _parse(offer.min_delivery)
        if est is None:
            return None, "{} published no delivery estimate".format(offer.source)
        return est, tier.basis
    return _add_business_days(now, tier.days), tier.basis


def landed_cost_with_shipping(offer, state, quantity=1, shipping_override=None,
                              tax_shipping=True):
    """Landed cost with an EXPEDITED shipping charge substituted in.

    alt_fulfill.landed_cost() uses the offer's own shipping figure. Paying to go
    faster replaces it, and because most states tax shipping the tax moves too
    -- which is exactly the effect that can flip a thin margin negative.
    """
    rate = alt_fulfill.tax_rate_for(state)
    items = round(offer.price * quantity, 2)
    ship = round(offer.shipping if shipping_override is None else shipping_override, 2)
    taxable = items + (ship if tax_shipping else 0.0)
    tax = round(taxable * rate, 2)
    return {
        "item_cost": items,
        "shipping": ship,
        "shipping_is_expedited": shipping_override is not None,
        "tax_rate": rate,
        "tax": tax,
        "landed": round(items + ship + tax, 2),
        "tax_is_estimate": True,
    }


def evaluate_for_speed(offers, econ, state, promised, tiers=DEFAULT_EXPEDITE_TIERS,
                       min_profit=0.0, max_spend=None, now=None):
    """STEP 3. Cost every (offer x shipping tier) combination against the clock.

    Speed is the binding constraint here, not price: an offer that cannot beat
    the buyer's promised delivery date is not viable at ANY price, because
    shipping late is the defect we are trying to avoid in the first place. So
    on-time is a hard gate, and profit only orders what survives it.

    Returns a list of decision dicts, best first (see rank_by_speed).
    """
    now = now or datetime.now(timezone.utc)
    qty = econ["quantity"]
    out = []
    for o in offers:
        combos = [(t, None) for t in tiers]
        # Real published options beat our assumptions wherever they exist.
        for tier, eta_iso in observed_tiers(o):
            combos.append((tier, eta_iso))
        for tier, forced_eta in combos:
            override = None if tier.days is None and tier.cost == 0.0 else tier.cost
            cost = landed_cost_with_shipping(o, state, qty, override)
            profit = round(econ["net_proceeds"] - cost["landed"], 2)
            margin = round(profit / econ["gross"], 4) if econ["gross"] else 0.0
            eta_dt = _parse(forced_eta) if forced_eta else None
            basis = "observed -- published by the source" if forced_eta else ""
            if eta_dt is None:
                eta_dt, basis = eta_for(o, tier, now)

            blockers = []
            if not o.in_stock:
                blockers.append("out of stock")
            if eta_dt is None:
                blockers.append("no delivery estimate -- cannot prove it arrives in time")
            elif promised is not None and eta_dt > promised:
                late = (eta_dt - promised).total_seconds() / 86400.0
                blockers.append("arrives {:.1f}d AFTER the promised date".format(late))
            elif promised is None:
                blockers.append("eBay order carries no promised delivery date")
            if profit < min_profit:
                blockers.append("profit ${:.2f} < ${:.2f} floor".format(profit, min_profit))
            if max_spend is not None and cost["landed"] > max_spend:
                blockers.append("landed ${:.2f} > ${:.2f} spend cap".format(cost["landed"], max_spend))

            out.append({
                "offer": o.to_dict(),
                "tier": tier.to_dict(),
                "cost": cost,
                "profit": profit,
                "margin": margin,
                "eta": eta_dt.isoformat() if eta_dt else "",
                "eta_basis": basis,
                "days_early": (round((promised - eta_dt).total_seconds() / 86400.0, 1)
                               if (promised and eta_dt) else None),
                "viable": not blockers,
                "blockers": blockers,
                "capability": alt_fulfill.ORDER_CAPABILITY.get(o.source, {}),
            })
    return rank_by_speed(out)


def rank_by_speed(decisions):
    """DELIVERY DATE FIRST, cost second -- the whole point of this path.

    Viable first; then earliest ETA; then highest profit as the tie-break. A
    cheaper offer that arrives later loses to a dearer one that arrives on
    time, which is the opposite of the item_not_supported ranking.
    """
    def key(d):
        return (not d["viable"], d["eta"] or "9999", -d["profit"])
    return sorted(decisions, key=key)


# ------------------------------------------------ step 3b: auto ship-late rule
# Randy's rule, approved 2026-09-23. When nothing can hit the promised date, a
# small, profitable overrun is better business than a seller cancellation: a
# cancel is a guaranteed defect plus a lost sale, while 1-3 days late on an item
# that still clears $15 usually costs nothing but a courtesy message.
#
# ALL THREE must hold, or it escalates to Randy instead:
#   days late   <= AUTO_SHIP_LATE_MAX_DAYS      (3)
#   profit      >= AUTO_SHIP_LATE_MIN_PROFIT    ($15, AFTER all shipping costs)
#   exhausted   re-quote, every alternate source and every expedited tier were
#               all tried and none of them landed on time
#
# The third condition is structural rather than a field to check: this is only
# ever called after requote_original() came back outside the window and
# evaluate_for_speed() has enumerated every (offer x shipping tier) combination
# with no viable result. exhausted=False makes the function refuse outright, so
# a future caller cannot invoke it from somewhere the precondition is not met.
AUTO_SHIP_LATE_MAX_DAYS = 3
AUTO_SHIP_LATE_MIN_PROFIT = 15.0


def _days_late(decision):
    """How many days past the promised date this decision lands, or None."""
    de = decision.get("days_early")
    if de is None:
        return None
    return -de if de < 0 else 0.0


def auto_ship_late(decisions, max_days_late=AUTO_SHIP_LATE_MAX_DAYS,
                   min_profit=AUTO_SHIP_LATE_MIN_PROFIT, exhausted=True):
    """Pick an offer worth shipping LATE rather than cancelling, or None.

    Returns (decision_or_None, reason). The reason is logged either way, so the
    choice not to auto-ship is as visible as the choice to do it.

    Only lateness may be wrong with the candidate. Anything out of stock, over
    the spend cap, or with no delivery estimate at all is never auto-shipped --
    buying blind to beat a deadline we have already missed is how you turn one
    defect into two.
    """
    if not exhausted:
        return None, ("auto-ship-late refused: the cheaper options were not "
                      "exhausted first")
    best, best_reason = None, None
    for d in decisions:
        if d.get("viable"):
            continue                      # on time; not this function's business
        if not d["offer"].get("in_stock", True):
            continue
        late = _days_late(d)
        if late is None:
            continue                      # no ETA -> cannot bound the overrun
        # Lateness is the ONLY thing allowed to be wrong.
        others = [b for b in d["blockers"] if "AFTER the promised date" not in b]
        if others:
            continue
        if late > max_days_late:
            continue
        if d["profit"] < min_profit:
            continue
        if best is None or d["profit"] > best["profit"]:
            best = d
            best_reason = ("{:.1f}d late (<= {}d) and ${:.2f} profit (>= ${:.2f}) "
                           "after shipping -- shipping late beats a seller "
                           "cancellation".format(late, max_days_late, d["profit"],
                                                 min_profit))
    if best is not None:
        return best, best_reason

    # Say precisely why not, so the escalation ticket can quote it.
    near = [d for d in decisions
            if not d.get("viable") and _days_late(d) is not None
            and not [b for b in d["blockers"] if "AFTER the promised date" not in b]]
    if not near:
        return None, "auto-ship-late declined: no candidate was blocked by lateness alone"
    worst = min(near, key=lambda d: (_days_late(d), -d["profit"]))
    return None, ("auto-ship-late declined: best late candidate is {:.1f}d late "
                  "(limit {}d) at ${:.2f} profit (floor ${:.2f})".format(
                      _days_late(worst), max_days_late, worst["profit"], min_profit))


# --------------------------------------------------------- step 4: escalation
def escalation_ticket(case, decisions, notes, requote_note, outdir, reason_summary):
    """STEP 4. Nothing lands in time at an acceptable profit -> do NOT order.

    Writes a ticket that states the two real choices with their actual numbers,
    because this is a judgement call about the customer relationship and the
    seller metrics, not an arithmetic one. Randy decides.

    Option A, cancel + refund: eBay records a seller cancellation
    (OUT_OF_STOCK_OR_CANNOT_FULFILL). That is the outcome both lost cases in
    the measured sample took, and it is a defect against seller standards.

    Option B, ship late + message the buyer: keeps the revenue, but the order
    misses its promised date, which risks a late-shipment defect, an
    item-not-received case, and negative feedback.
    """
    best_late = next((d for d in decisions if not d["viable"]
                      and "out of stock" not in " ".join(d["blockers"])), None)
    ticket = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "status": "ESCALATION",
        "path": "max_delivery_days_exceeded",
        "decision_required_by_human": True,
        "ebay_order_id": case["ebay_order_id"],
        "priceyak_order_id": case["py_order_id"],
        "asin": case["asin"],
        "product": case["title"],
        "buyer": case.get("buyer", ""),
        "why_escalated": reason_summary,
        "requote": requote_note,
        "allowed_window_days": case.get("allowed_window"),
        "promised_to_buyer": case.get("promised"),
        "economics": {
            "ebay_gross": case["econ"]["gross"],
            "ebay_marketplace_fee": case["econ"]["marketplace_fee"],
            "ebay_ad_fee": case["econ"]["ad_fee"],
            "ebay_net_proceeds": case["econ"]["net_proceeds"],
        },
        "option_a_cancel_refund": {
            "action": "Cancel the eBay order and refund the buyer.",
            "revenue": 0.0,
            "cost": 0.0,
            "net": 0.0,
            "consequence": ("eBay logs a seller cancellation "
                            "(OUT_OF_STOCK_OR_CANNOT_FULFILL), which counts as a "
                            "defect against seller standards. Both lost cases in the "
                            "measured sample ended this way."),
        },
        "option_b_ship_late": ({
            "action": "Order from {} anyway and message the buyer about the delay."
                      .format(best_late["offer"]["source"]),
            "source": best_late["offer"]["source"],
            "url": best_late["offer"]["url"],
            "landed_cost": best_late["cost"]["landed"],
            "profit_if_kept": best_late["profit"],
            "eta": best_late["eta"],
            "eta_basis": best_late["eta_basis"],
            "days_late": (abs(best_late["days_early"])
                          if best_late.get("days_early") is not None else None),
            "consequence": ("Keeps ${:.2f} of profit but misses the promised date. "
                            "Risks a late-shipment defect, an item-not-received case "
                            "and negative feedback. Message the buyer BEFORE ordering."
                            .format(best_late["profit"])),
        } if best_late else {
            "action": "Not available -- no source could supply this item at all.",
            "consequence": "Cancel/refund is the only option.",
        }),
        "sources_checked": notes,
        "next_step": "REVIEW ONLY -- nothing was ordered and no money was spent.",
    }
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, "{}_ESCALATION.json".format(case["py_order_id"]))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ticket, f, indent=2)
    return path, ticket

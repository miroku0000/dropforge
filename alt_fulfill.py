"""
Economics, order intent and tracking sync for alternate-source fulfilment.

alt_source.py answers "where else can I buy this?". This module answers the
three questions that follow:

  1. IS IT WORTH IT?   landed cost (item + shipping + estimated destination
     sales tax) vs what eBay will actually pay us (sale price minus the real
     marketplace fee on the order, minus the Promoted Listings ad fee when the
     sale came through an ad campaign).

  2. WILL IT ARRIVE IN TIME?  the offer's delivery estimate vs the buyer's
     promised maxEstimatedDeliveryDate on the eBay order.

  3. HOW WOULD I ACTUALLY BUY IT?  ORDER_CAPABILITY records, per source, what
     ordering path exists today and what is missing. Nothing in this module
     places an order: build_order_ticket() emits a fully-specified INTENT
     (what, where, how much, ship to whom) and that is the end of the line
     until Randy signs off.

Tracking sync (the part that replaces the manual SOP once an alt order ships):
  * push_tracking_to_ebay()   POST /sell/fulfillment/v1/order/{id}/shipping_fulfillment
  * mark_priceyak_external()  PUT /v0/account/{id}/orders/{id} -- cost note + lock
Both refuse to do anything unless explicitly called with live=True.

SALES TAX is an ESTIMATE. STATE_TAX holds combined state + average local rates;
real tax depends on the exact ZIP and the item's taxability. Estimates run
slightly high on purpose so a "profitable" verdict stays profitable.
"""

import os
import re
import json
import logging
from datetime import datetime, timezone, timedelta

import requests

log = logging.getLogger(__name__)

# eBay marketplace fee fallback, only used when the order payload does not
# carry totalMarketplaceFee. Fitted on this account rather than taken from
# eBay's rate card: over the 399 most recent PriceYak orders carrying a
# destination_blob, (fvfFee - 0.40) / (txnPrice + shippingCost) has a median of
# 0.1315 (p10 0.0979, p90 0.1357) -- measured 2026-09-23.
FALLBACK_FVF_RATE = 0.1315
FALLBACK_PER_ORDER_FEE = 0.40

# Promoted Listings ad rate. The `automagical` campaign is COST_PER_SALE with a
# DYNAMIC rate capped at adRateCapPercent (12.0% as of 2026-09-23, per
# GET /sell/marketing/v1/ad_campaign/12402748019). Using the CAP rather than
# the realised effective rate keeps the profit estimate conservative -- but the
# gap is large enough to flip a verdict (on a $283 order the cap costs $12.75
# more than the realised 7.51% did over the latest 14 days), so the report also
# prints profit at the realised rate via realized_ad_rate() below.
#
# Ad fees are invoiced SEPARATELY and are not inside totalMarketplaceFee --
# confirmed on order 18-15117-86411, whose paymentSummary shows
# 244.73 = 283.26 - 38.53 with no ad deduction. Subtracting the ad fee on top of
# the marketplace fee is therefore correct, not double-counting.
DEFAULT_AD_RATE = 0.12


DOWNLOADS = os.path.expanduser("~/Downloads")
AD_REPORT_GLOBS = ["automagical_*ads_report*.csv", "*automagical*Listing*ads*report*.csv"]


def _money(s):
    s = (s or "").replace("$", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return 0.0


def realized_ad_rate(downloads=DOWNLOADS):
    """(rate, note) -- the ad rate actually realised over the latest ads report,
    or (None, why) when it cannot be computed.

    The campaign is DYNAMIC, so eBay bids somewhere below the cap; over the
    14 days to 2026-09-23 that was 7.51% ($188.33 of fees on $2,508.40 of
    promoted sales, 13.3x ROAS). Only 11 promoted units went into that, so treat
    it as indicative, not precise -- which is why it is reported alongside the
    cap-based number rather than replacing it.

    The report parsing is DUPLICATED from ai_ebay_adrate_controller rather than
    imported, deliberately: that module does `import ebay_utils` at module level,
    whose persist_cache decorators walk every cache file on import. Measured
    2026-09-23, importing it cost 161 SECONDS -- unacceptable inside a Step 0-ALT
    that otherwise runs in seconds. Same reason ebay_limits.py keeps its own
    token reader.
    """
    import csv
    import glob
    import io as _io
    files = []
    for p in AD_REPORT_GLOBS:
        files += glob.glob(os.path.join(downloads, p))
    if not files:
        return None, "no automagical ads report in {}".format(downloads)
    path = max(files, key=os.path.getmtime)
    try:
        lines = open(path, encoding="utf-8-sig").read().split("\n")
        hidx = next((i for i, ln in enumerate(lines) if "Ad fees" in ln), 0)
        rd = csv.DictReader(_io.StringIO("\n".join(lines[hidx:])))
        fees = sales = sold = 0.0
        for r in rd:
            fees += _money(r.get("Ad fees"))
            sales += _money(r.get("Total Promoted Listings Sales"))
            sold += _money((r.get("Total Promoted Listings Sold quantity") or "0").replace(",", ""))
    except Exception as e:
        return None, "could not read {}: {}".format(os.path.basename(path), e)
    if sales <= 0:
        return None, "{} has no promoted sales".format(os.path.basename(path))
    return fees / sales, "{:.2f}% realised (${:.2f} fees / ${:.2f} promoted sales, {:.0f} unit(s))".format(
        fees / sales * 100, fees, sales, sold)

# Combined state + average local sales tax, as a decimal. ESTIMATE.
STATE_TAX = {
    "AL": 0.0924, "AK": 0.0182, "AZ": 0.0838, "AR": 0.0947, "CA": 0.0885,
    "CO": 0.0777, "CT": 0.0635, "DC": 0.0600, "DE": 0.0000, "FL": 0.0700,
    "GA": 0.0738, "HI": 0.0444, "ID": 0.0602, "IL": 0.0888, "IN": 0.0700,
    "IA": 0.0694, "KS": 0.0870, "KY": 0.0600, "LA": 0.0956, "ME": 0.0550,
    "MD": 0.0600, "MA": 0.0625, "MI": 0.0600, "MN": 0.0810, "MS": 0.0706,
    "MO": 0.0839, "MT": 0.0000, "NE": 0.0697, "NV": 0.0824, "NH": 0.0000,
    "NJ": 0.0663, "NM": 0.0762, "NY": 0.0854, "NC": 0.0700, "ND": 0.0704,
    "OH": 0.0724, "OK": 0.0899, "OR": 0.0000, "PA": 0.0634, "RI": 0.0700,
    "SC": 0.0750, "SD": 0.0644, "TN": 0.0955, "TX": 0.0820, "UT": 0.0724,
    "VT": 0.0636, "VA": 0.0577, "WA": 0.0938, "WV": 0.0657, "WI": 0.0570,
    "WY": 0.0544,
}
DEFAULT_TAX = 0.0700          # used when the state is unknown / non-US

# What it would actually take to place an order at each source. Kept in code
# (not a doc) so the dry-run report can print it next to every recommendation.
ORDER_CAPABILITY = {
    "amazon_alt": {
        "account": "the PriceYak managed Amazon account (already funded, already used)",
        "api": "PriceYak: PUT the listing's product to the substitute ASIN, then POST the "
               "order retry. Both endpoints verified; see substitute_order_plan().",
        "path": "fully automatable -- this is the ONE source that needs no checkout driver, "
                "because PriceYak does the buying",
        "missing": "nothing mechanical. The open risk is IDENTITY: the substitute must be "
                   "the same product, which alt_source.is_same_product() enforces strictly.",
        "effort": "done -- dry-run today, flip to live when Randy approves",
        "guest_checkout": False,
    },
    "ebay": {
        "account": "the store's own eBay account (credentials.txt ebay_user/ebay_pass)",
        "api": "NONE -- the Buy Order API is limited-release and not granted to this keyset",
        "path": "browser checkout via playwright_browser.launch_ebay_browser + auto_login",
        "missing": "a checkout driver; the warm .playwright_profile is already signed in, "
                   "and a saved payment method must be confirmed on the account",
        "effort": "medium -- ~1 day: add-to-cart deep link, change ship-to address, "
                  "review page assertions, stop before Confirm",
        "guest_checkout": False,
    },
    "homedepot": {
        "account": "NONE -- no Home Depot account exists for the store",
        "api": "NONE public",
        "path": "guest checkout on homedepot.com",
        "missing": "an account (or guest flow), a payment method, and a bot-defence "
                   "answer -- homedepot.com is behind Akamai and the existing HD "
                   "scraper only works because Crawlbase fronts it",
        "effort": "high -- Crawlbase cannot drive a checkout; needs a real browser "
                  "session that survives Akamai",
        "guest_checkout": True,
    },
    "newegg": {
        "account": "NONE -- no Newegg account exists for the store",
        "api": "NONE public (the Newegg Marketplace API is for SELLING, not buying)",
        "path": "account checkout on newegg.com",
        "missing": "an account, a payment method, and a checkout driver",
        "effort": "medium-high -- ~2 days incl. account setup",
        "guest_checkout": False,
    },
    "amazon_retail": {
        "account": "UNKNOWN -- a personal/retail amazon.com account, NOT the PriceYak "
                   "managed account (that is the one that refused the item)",
        "api": "NONE. PriceYak's retry endpoint only re-attempts the same ASIN on the "
               "same managed account, which is exactly what failed.",
        "path": "amazon.com checkout, shipping to the buyer's address as a gift order",
        "missing": "which Amazon account to buy on, and a checkout driver. Amazon is "
                   "the most aggressive of the four about automation, so realistically "
                   "this stays a human click for now -- but the sourcing, costing and "
                   "tracking sync around it are already automatic.",
        "effort": "low as a HUMAN step (the ticket has everything needed); high to "
                  "automate the checkout itself",
        "guest_checkout": False,
        "note": "Highest-value source: Randy has already resolved these by hand this "
                "way (PriceYak order UHDWuTWdcmiEQchhffLgHn, note 'Ordered manually "
                "52.43 on amazon'). Separately worth asking PriceYak support whether "
                "their order API can create an order against a SUBSTITUTE product_id "
                "-- that was NOT probed here because a POST would place a real order.",
    },
}

CARRIER_PATTERNS = [
    # (carrier code eBay expects, regex for the tracking number)
    ("UPS",   re.compile(r"\b(1Z[0-9A-Z]{16})\b")),
    ("FEDEX", re.compile(r"\b(\d{12}|\d{15}|\d{20}|\d{22})\b")),
    ("USPS",  re.compile(r"\b(9[24]\d{20}|9\d{21}|[A-Z]{2}\d{9}US)\b")),
]


# ---------------------------------------------------------------- eBay side
def _f(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def ebay_economics(ebay_order, line_item=None, ad_rate=DEFAULT_AD_RATE):
    """What the eBay sale is actually worth to us.

    Uses the REAL fee eBay charged on this order (totalMarketplaceFee) rather
    than a modelled rate -- eBay charges the final value fee on the collected
    sales tax too, so a modelled "13.25% of the item price" understates it by
    a couple of dollars on a taxed order.
    """
    lis = ebay_order.get("lineItems") or []
    li = line_item or (lis[0] if lis else {})
    qty = int(li.get("quantity") or 1)
    item_total = _f((li.get("total") or li.get("lineItemCost") or {}).get("value"))
    buyer_shipping = _f(((li.get("deliveryCost") or {}).get("shippingCost") or {}).get("value"))
    gross = item_total + buyer_shipping

    fee = ebay_order.get("totalMarketplaceFee")
    if fee is not None:
        marketplace_fee = _f(fee.get("value"))
        fee_source = "actual (totalMarketplaceFee)"
    else:
        tax = sum(_f((t.get("amount") or {}).get("value"))
                  for t in (li.get("ebayCollectAndRemitTaxes") or []))
        marketplace_fee = FALLBACK_FVF_RATE * (gross + tax) + FALLBACK_PER_ORDER_FEE
        fee_source = "modelled ({:.2f}% + ${:.2f})".format(
            FALLBACK_FVF_RATE * 100, FALLBACK_PER_ORDER_FEE)

    promoted = bool((li.get("properties") or {}).get("soldViaAdCampaign"))
    ad_fee = round(ad_rate * item_total, 2) if promoted else 0.0

    return {
        "quantity": qty,
        "item_total": round(item_total, 2),
        "buyer_shipping": round(buyer_shipping, 2),
        "gross": round(gross, 2),
        "marketplace_fee": round(marketplace_fee, 2),
        "fee_source": fee_source,
        "promoted": promoted,
        "ad_rate": ad_rate if promoted else 0.0,
        "ad_fee": ad_fee,
        "net_proceeds": round(gross - marketplace_fee - ad_fee, 2),
    }


def ship_to(ebay_order):
    """Buyer shipping details from the eBay order, or {} if absent."""
    for ins in ebay_order.get("fulfillmentStartInstructions") or []:
        st = (ins.get("shippingStep") or {}).get("shipTo") or {}
        if not st:
            continue
        addr = st.get("contactAddress") or {}
        return {
            "name": st.get("fullName") or "",
            "line1": addr.get("addressLine1") or "",
            "line2": addr.get("addressLine2") or "",
            "city": addr.get("city") or "",
            "state": addr.get("stateOrProvince") or "",
            "postal": addr.get("postalCode") or "",
            "country": addr.get("countryCode") or "US",
            "phone": (st.get("primaryPhone") or {}).get("phoneNumber") or "",
            "min_delivery": ins.get("minEstimatedDeliveryDate") or "",
            "max_delivery": ins.get("maxEstimatedDeliveryDate") or "",
        }
    return {}


def promised_delivery(ebay_order, line_item=None):
    """The date we told the buyer the item would arrive by, as a datetime."""
    lis = ebay_order.get("lineItems") or []
    li = line_item or (lis[0] if lis else {})
    instr = li.get("lineItemFulfillmentInstructions") or {}
    return _parse_dt(instr.get("maxEstimatedDeliveryDate")) or _parse_dt(
        (ship_to(ebay_order) or {}).get("max_delivery"))


def _parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


# --------------------------------------------------------------- cost side
def tax_rate_for(state):
    return STATE_TAX.get((state or "").strip().upper(), DEFAULT_TAX)


def landed_cost(offer, state, quantity=1, tax_shipping=True):
    """Total cash out of pocket to get `quantity` of `offer` to `state`.

    Shipping is taxed in most states that tax at all, so it is included in the
    taxable base by default -- again, erring toward over-estimating cost.
    """
    rate = tax_rate_for(state)
    items = round(offer.price * quantity, 2)
    ship = round(offer.shipping, 2)
    taxable = items + (ship if tax_shipping else 0.0)
    tax = round(taxable * rate, 2)
    return {
        "item_cost": items,
        "shipping": ship,
        "tax_rate": rate,
        "tax": tax,
        "landed": round(items + ship + tax, 2),
        "tax_is_estimate": True,
    }


def delivery_verdict(offer, promised, now=None):
    """(ok, note) -- can this offer land by the date we promised the buyer?

    An offer with no delivery estimate is NOT treated as a pass; it is
    'unknown', because silently assuming on-time is exactly how you eat a late
    shipment defect.
    """
    now = now or datetime.now(timezone.utc)
    est = _parse_dt(offer.max_delivery)
    if promised is None:
        return "unknown", "eBay order carries no promised delivery date"
    if est is None:
        return "unknown", "{} gives no delivery estimate".format(offer.source)
    slack = (promised - est).total_seconds() / 86400.0
    if slack >= 0:
        return "ok", "arrives {:%m-%d}, promised {:%m-%d} ({:.1f}d slack)".format(est, promised, slack)
    return "late", "arrives {:%m-%d}, promised {:%m-%d} ({:.1f}d LATE)".format(est, promised, -slack)


# --------------------------------------------------------------- evaluation
def evaluate(offers, econ, state, min_profit=0.0, min_margin=0.0, promised=None,
             max_spend=None):
    """Rank offers by profit. Returns a list of decision dicts, best first.

    Each decision says why it is or is not viable; nothing is filtered out
    silently, so the dry-run report can show the near-misses too.
    """
    out = []
    qty = econ["quantity"]
    for o in offers:
        cost = landed_cost(o, state, qty)
        profit = round(econ["net_proceeds"] - cost["landed"], 2)
        margin = round(profit / econ["gross"], 4) if econ["gross"] else 0.0
        dv, dnote = delivery_verdict(o, promised)

        blockers = []
        if not o.in_stock:
            blockers.append("out of stock")
        if profit < min_profit:
            blockers.append("profit ${:.2f} < ${:.2f} floor".format(profit, min_profit))
        if margin < min_margin:
            blockers.append("margin {:.1%} < {:.1%} floor".format(margin, min_margin))
        if max_spend is not None and cost["landed"] > max_spend:
            blockers.append("landed ${:.2f} > ${:.2f} spend cap".format(cost["landed"], max_spend))
        if dv == "late":
            blockers.append("would miss the promised delivery date")

        out.append({
            "offer": o.to_dict(),
            "cost": cost,
            "profit": profit,
            "margin": margin,
            "delivery": dv,
            "delivery_note": dnote,
            "viable": not blockers,
            "blockers": blockers,
            "capability": ORDER_CAPABILITY.get(o.source, {}),
        })
    out.sort(key=lambda d: (not d["viable"], -d["profit"]))
    return out


# ------------------------------------------------------------- order intent
def build_order_ticket(case, decision, ship):
    """A complete, human-checkable statement of the order we WOULD place.

    This is the deliverable of the dry run -- everything a human (or a future
    checkout driver) needs, with nothing bought.
    """
    o = decision["offer"]
    return {
        "generated": datetime.now(timezone.utc).isoformat(),
        "status": "DRY_RUN_INTENT",
        "ebay_order_id": case["ebay_order_id"],
        "ebay_line_item_id": case["line_item_id"],
        "ebay_item_id": case["ebay_item_id"],
        "priceyak_order_id": case["py_order_id"],
        "asin_blocked": case["asin"],
        "product": case["title"],
        "buy_from": {
            "source": o["source"],
            "source_id": o["source_id"],
            "url": o["url"],
            "seller": o["seller"],
            "listed_title": o["title"],
            "match_confidence": o["match"],
            "unit_price": o["price"],
            "shipping": o["shipping"],
            "quantity": case["quantity"],
        },
        "economics": {
            "ebay_gross": case["econ"]["gross"],
            "ebay_marketplace_fee": case["econ"]["marketplace_fee"],
            "ebay_ad_fee": case["econ"]["ad_fee"],
            "ebay_net_proceeds": case["econ"]["net_proceeds"],
            "landed_cost": decision["cost"]["landed"],
            "estimated_tax": decision["cost"]["tax"],
            "estimated_tax_rate": decision["cost"]["tax_rate"],
            "profit": decision["profit"],
            "margin": decision["margin"],
        },
        "delivery": {
            "promised_to_buyer": case.get("promised"),
            "source_estimate_max": o["max_delivery"],
            "verdict": decision["delivery"],
            "note": decision["delivery_note"],
        },
        "ship_to": ship,
        "ordering_capability": decision["capability"],
        "next_step": "REVIEW ONLY -- no checkout was submitted.",
    }


# ------------------------------------------------------------ tracking sync
def detect_carrier(text):
    """(carrier, tracking) parsed out of a shipment email body, or (None, None).

    UPS first because 1Z... is unambiguous; USPS before FedEx because several
    USPS formats are also plausible FedEx lengths.
    """
    for carrier, rx in (CARRIER_PATTERNS[0], CARRIER_PATTERNS[2], CARRIER_PATTERNS[1]):
        m = rx.search(text or "")
        if m:
            return carrier, m.group(1)
    return None, None


def push_tracking_to_ebay(ebay_token, ebay_order_id, line_item_id, quantity,
                          carrier, tracking, shipped_date=None, live=False):
    """Upload tracking to eBay (Sell Fulfillment createShippingFulfillment).

    This is what actually clears the late-shipment / tracking-uploaded metric.
    Returns (status_code, body). With live=False it returns (0, <the payload it
    would have sent>) and touches nothing.
    """
    url = ("https://api.ebay.com/sell/fulfillment/v1/order/{}/shipping_fulfillment"
           .format(ebay_order_id))
    payload = {
        "lineItems": [{"lineItemId": str(line_item_id), "quantity": int(quantity)}],
        "shippedDate": shipped_date or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "shippingCarrierCode": carrier,
        "trackingNumber": tracking,
    }
    if not live:
        return 0, "[DRY] POST {} {}".format(url, json.dumps(payload))
    r = requests.post(url, headers={
        "Authorization": "Bearer " + ebay_token,
        "Content-Type": "application/json",
        "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
    }, json=payload, timeout=40)
    return r.status_code, r.text[:300]


def mark_priceyak_external(py_token, account_id, py_order_id, note,
                           tracking=None, live=False):
    """Close the PriceYak order out the way the manual SOP does.

    The comment is the part we KNOW works -- ai_priceyak_update_comments.py has
    been writing frontend_details.orderNotes through this same PUT for months,
    and pnl_month.py already parses the cost back out of a note like
    "Ordered manually 52.43 on amazon" for COGS. The note is written in that
    exact shape so the P&L keeps working.

    Whether the SAME PUT accepts partner_tracking_number / marked_shipped /
    state=fulfilled_externally is UNVERIFIED -- no existing script writes those
    fields, and confirming it requires a real write. With live=False this
    reports the payload it would send; run the driver with --probe-priceyak
    once on a throwaway order to find out before trusting it.
    """
    url = "https://www.priceyak.com/v0/account/{}/orders/{}".format(account_id, py_order_id)
    payload = {"frontend_details": {"orderNotes": note}}
    if tracking:
        payload["partner_tracking_number"] = tracking
        payload["marked_shipped"] = True
    if not live:
        return 0, "[DRY] PUT {} {}".format(url, json.dumps(payload))
    r = requests.put(url, headers={
        "Authorization": "Bearer " + py_token,
        "Content-Type": "application/json", "Accept": "*/*",
    }, json=payload, timeout=40)
    return r.status_code, r.text[:300]


def external_note(source, landed_cost_usd, when=None):
    """Order comment in the shape pnl_month.parse_note_cost already understands."""
    when = when or datetime.now()
    return "Ordered externally {:.2f} on {} {}/{}/{}".format(
        landed_cost_usd, source, when.month, when.day, when.year)


# ------------------------------------------- substitute-source ordering
# Randy's mechanism: rather than buying at the alternate retailer by hand, point
# the PriceYak LISTING at a different source product and let PriceYak place the
# order itself. The buyer's address, the payment method and the tracking upload
# all already work on that path, so this turns a manual rescue into two API
# calls.
#
# ENDPOINT PROVENANCE -- captured from PriceYak's own shipped frontend, not
# guessed. The Meteor bundle at
#   https://www.priceyak.com/4fea552d1bb1512284c340b79fc4dfab405363d1.js
# binds the product-tagger field on the listing page like this (de-minified):
#
#   "blur .zn-product-tagger-id": function (e) {
#       n = $(e.target).closest(".zn-product-tagger");
#       a = { product_id: $(e.target).val().trim(),
#             source:     n.find(".zn-product-tagger-market").val().trim() };
#       t = n.data("listing-id");
#       if (a.product_id && a.source)
#           return apiPutPromise("/account/" + Session.get("storeId")
#                                + "/listings/" + t, { data: { product: a } })
#                  .then(function () { return alertSuccess("Product id updated!") });
#   }
#
# with, in the same bundle's apiclient module:
#   global.API_BASE      = "https://www.priceyak.com/v0"
#   this.apiPutPromise   = _.partial(_httpPromise, "put")
# and Meteor's HTTP helper sending `data` as the JSON request body.
#
# So the call the page itself makes is exactly:
#   PUT https://www.priceyak.com/v0/account/{account_id}/listings/{listing_id}
#   {"product": {"product_id": "<new id>", "source": "<market>"}}
#
# VERIFIED WITHOUT MUTATING ANYTHING (2026-09-23):
#   * OPTIONS on that exact path returns  Allow: PUT, HEAD, OPTIONS, GET
#   * GET on it returns the same "product" sub-object shape the tagger writes:
#     {"product_id": "B0BRBSFS2C", "source": "amazon", "valid": true}
#     ("valid" is server-side; the tagger sends only product_id + source)
#   * ai_priceyak_price_optimizer.py has been PUTting override_pricer to this
#     same /listings/{id} path in production for months.
# No PUT was ever sent during this work.
PY_API_BASE = "https://www.priceyak.com/v0"

# Source markets PriceYak's own listing page offers, read from the bundle's
# sourceMarkets = _.pick(i, [...]) list. Each is additionally gated per store by
# a feature flag (hasFeature/sourceFeatureFlag), which the account API does not
# expose -- so presence here means "PriceYak supports it", NOT "this store may
# use it".
#
# MEASURED 2026-09-23: all 3,493 listings on this store are source "amazon".
# Presence in this tuple means "PriceYak supports it", NOT "this store may use
# it" -- see MARKET_STATUS for what is actually usable here.
PRICEYAK_SOURCE_MARKETS = (
    "amazon", "amazon_uk", "amazon_ca", "amazon_de", "amazon_fr", "amazon_in",
    "walmart", "aliexpress", "aliexpress_de", "costco", "samsclub", "bjs",
    "ebay", "homedepot", "newegg",
)

# Per-market readiness on THIS store. Three states, because "PriceYak offers it"
# and "we have ever successfully bought through it" are different questions.
#
#   proven         we order through it every day; nothing to prove
#   needs_testing  the store owner confirms ordering is ENABLED, but no order has
#                  ever actually been placed through it. Eligible -- and every
#                  plan carries needs_testing=True so the first one gets watched
#                  rather than fired and forgotten.
#   unconfirmed    not known to be enabled here. Never eligible.
#
# newegg: Randy confirmed 2026-09-23 that Newegg ordering is enabled on the
# PriceYak store but has NEVER been tested. Note the listing side is untested
# too -- 0 of 3,493 listings are source "newegg" -- so the first real order is a
# genuine first run of that whole path. See NEWEGG_ORDER_TEST_PLAN.md.
#
# homedepot: NOT confirmed by Randy. Stays unconfirmed until he says otherwise.
MARKET_STATUS = {
    "amazon": "proven",
    "newegg": "needs_testing",
}
DEFAULT_MARKET_STATUS = "unconfirmed"


def market_status(market):
    """'proven' | 'needs_testing' | 'unconfirmed' for a PriceYak source market."""
    return MARKET_STATUS.get(market, DEFAULT_MARKET_STATUS)

# alt_source names its sources slightly differently from PriceYak's markets.
OFFER_SOURCE_TO_PY_MARKET = {
    "amazon_retail": "amazon",
    # A DIFFERENT ASIN for the identical product -- the substitute the swap
    # mechanism actually exists for. Same PriceYak market, so it is "proven".
    "amazon_alt": "amazon",
    "amazon_3p": "amazon",
    "ebay": "ebay",
    "homedepot": "homedepot",
    "newegg": "newegg",
}


def swap_listing_product(py_token, account_id, listing_id, product_id,
                         source="amazon", live=False):
    """Point a PriceYak listing at a different source product.

    Step (i) of the substitute-order mechanism -- the exact call the listing
    page's product tagger makes (see the provenance note above). Returns
    (status_code, body). With live=False it returns (0, <the request it would
    have sent>) and touches nothing.
    """
    if source not in PRICEYAK_SOURCE_MARKETS:
        raise ValueError(
            "{!r} is not a PriceYak source market. Known: {}".format(
                source, ", ".join(PRICEYAK_SOURCE_MARKETS)))
    url = "{}/account/{}/listings/{}".format(PY_API_BASE, account_id, listing_id)
    payload = {"product": {"product_id": product_id, "source": source}}
    if not live:
        return 0, "[DRY] PUT {} {}".format(url, json.dumps(payload))
    r = requests.put(url, headers={
        "Authorization": "Bearer " + py_token,
        "Content-Type": "application/json", "Accept": "*/*",
    }, json=payload, timeout=40)
    return r.status_code, r.text[:300]


def trigger_order(py_token, account_id, py_order_id, live=False):
    """Step (ii): make PriceYak place the order, now against the swapped product.

    Same endpoint and body ai_priceyak_order_monitor.retry_order uses, verified
    live 2026-09-23: the endpoint REQUIRES a JSON body (none -> HTTP 400),
    {"force": true} places immediately, and PriceYak stamps an idempotency key
    per attempt so a duplicate call cannot produce two orders.
    """
    url = "{}/account/{}/orders/{}/retry".format(PY_API_BASE, account_id, py_order_id)
    payload = {"force": True}
    if not live:
        return 0, "[DRY] POST {} {}".format(url, json.dumps(payload))
    r = requests.post(url, headers={
        "Authorization": "Bearer " + py_token,
        "Content-Type": "application/json", "Accept": "*/*",
    }, json=payload, timeout=30)
    return r.status_code, r.text[:300]


def substitute_order_plan(account_id, listing_id, py_order_id, offer,
                          current_product_id=""):
    """The full two-call plan, as data, so a ticket can show it and a human can
    check it before anything is sent.

    `eligible` is False when the chosen offer's marketplace is not one PriceYak
    can order from, or is one this store has never used -- in that case the only
    honest answer is "buy it by hand", and `blockers` says why.
    """
    market = OFFER_SOURCE_TO_PY_MARKET.get(offer.get("source"))
    status = market_status(market) if market else DEFAULT_MARKET_STATUS
    blockers, warnings = [], []
    if market is None:
        blockers.append("{} is not a PriceYak source market".format(offer.get("source")))
    elif status == "unconfirmed":
        blockers.append(
            "ordering from '{}' is NOT confirmed enabled on this store -- ask "
            "PriceYak (or Randy) before pointing a live order at it. Swapping to a "
            "market the store cannot buy from would strand the order.".format(market))
    elif status == "needs_testing":
        warnings.append(
            "ordering from '{}' is ENABLED but has NEVER been exercised on this "
            "store (0 of 3,493 listings are source '{}', so the listing path is "
            "untested too). Treat the first one as a supervised test -- see "
            "NEWEGG_ORDER_TEST_PLAN.md.".format(market, market))
    if not listing_id:
        blockers.append("no PriceYak listing id on the order")
    if offer.get("source_id") and offer.get("source_id") == current_product_id:
        blockers.append(
            "the substitute is the SAME product id the listing already points at "
            "({}), so swapping changes nothing".format(current_product_id))

    return {
        "mechanism": "swap the listing's source product, then let PriceYak order",
        "eligible": not blockers,
        "needs_testing": status == "needs_testing",
        "market_status": status,
        "blockers": blockers,
        "warnings": warnings,
        "priceyak_market": market,
        "from_product_id": current_product_id,
        "to_product_id": offer.get("source_id"),
        "calls": [
            {"step": 1, "what": "point the listing at the substitute product",
             "method": "PUT",
             "url": "{}/account/{}/listings/{}".format(PY_API_BASE, account_id, listing_id),
             "body": {"product": {"product_id": offer.get("source_id"), "source": market}}},
            {"step": 2, "what": "place the order (buyer address flows from the original order)",
             "method": "POST",
             "url": "{}/account/{}/orders/{}/retry".format(PY_API_BASE, account_id, py_order_id),
             "body": {"force": True}},
        ],
        "note": ("Buyer shipping details are NOT sent: PriceYak already holds them on "
                 "the order (shipping_address) and reuses them on the retry."),
    }

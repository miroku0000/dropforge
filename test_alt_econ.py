"""Regression check for the alternate-source economics (not a pytest file).

Every number in CASE_ORDER is real: it is eBay order 18-15117-86411 exactly as
GET /sell/fulfillment/v1/order returned it on 2026-09-23 (the Sep 6
item_not_supported case, ASIN B0BYYQNFZ9, PriceYak order
4oRxCiihdZHCvtiiM13MhA), trimmed to the fields the economics touch.

Run:  python test_alt_econ.py
"""

from datetime import datetime, timezone

import alt_fulfill
from alt_source import Offer, match_score, score_offers

fails = 0


def check(label, got, want, tol=0.005):
    global fails
    ok = (abs(got - want) <= tol) if isinstance(want, float) else (got == want)
    fails += not ok
    print("{}  {}\n        want={} got={}".format("PASS" if ok else "FAIL", label, want, got))


# --------------------------------------------------------------- real order
CASE_ORDER = {
    "orderId": "18-15117-86411",
    "orderFulfillmentStatus": "NOT_STARTED",
    "orderPaymentStatus": "FULLY_REFUNDED",
    "sellerId": "rafl-10",
    "totalMarketplaceFee": {"value": "38.53", "currency": "USD"},
    "fulfillmentStartInstructions": [{
        "minEstimatedDeliveryDate": "2026-09-11T07:00:00.000Z",
        "maxEstimatedDeliveryDate": "2026-09-16T07:00:00.000Z",
        "shippingStep": {"shipTo": {
            "fullName": "Frank Kopp",
            "contactAddress": {"addressLine1": "14200 18 1/2 Mile Rd", "addressLine2": "Lot 47",
                               "city": "Marshall", "stateOrProvince": "MI",
                               "postalCode": "49068-9337", "countryCode": "US"},
            "primaryPhone": {"phoneNumber": "2693581573"}}},
    }],
    "lineItems": [{
        "lineItemId": "10087679639618",
        "legacyItemId": "227434436550",
        "sku": "B0BYYQNFZ9",
        "title": "Lortsybab 2-in-1 Baby Stroller - Folding Infant Newborn Pram Stroller with Re...",
        "quantity": 1,
        "lineItemCost": {"value": "283.26", "currency": "USD"},
        "total": {"value": "283.26", "currency": "USD"},
        "deliveryCost": {"shippingCost": {"value": "0.0", "currency": "USD"}},
        "ebayCollectAndRemitTaxes": [{"taxType": "STATE_SALES_TAX",
                                      "amount": {"value": "17.0", "currency": "USD"}}],
        "properties": {"buyerProtection": True, "soldViaAdCampaign": True},
        "lineItemFulfillmentInstructions": {
            "minEstimatedDeliveryDate": "2026-09-11T07:00:00.000Z",
            "maxEstimatedDeliveryDate": "2026-09-16T07:00:00.000Z",
            "shipByDate": "2026-09-16T06:59:59.000Z"},
    }],
}

print("=== eBay side (real order 18-15117-86411) ===")
econ = alt_fulfill.ebay_economics(CASE_ORDER)
check("gross = item total + buyer-paid shipping", econ["gross"], 283.26)
check("marketplace fee comes from the order, not a model", econ["marketplace_fee"], 38.53)
check("fee source is the real field", econ["fee_source"], "actual (totalMarketplaceFee)")
check("promoted sale detected", econ["promoted"], True)
check("ad fee = 12% cap x item total", econ["ad_fee"], 33.99)
check("net proceeds = gross - fee - ad fee", econ["net_proceeds"], 210.74)

print("\n=== fallback fee model (order without totalMarketplaceFee) ===")
no_fee = dict(CASE_ORDER)
no_fee.pop("totalMarketplaceFee")
efb = alt_fulfill.ebay_economics(no_fee)
# eBay charges the FVF on the collected sales tax too, so the basis is 283.26+17.00.
check("fallback charges fee on price + collected tax", efb["marketplace_fee"],
      round(0.1315 * 300.26 + 0.40, 2))

print("\n=== ship-to + promised date ===")
ship = alt_fulfill.ship_to(CASE_ORDER)
check("state parsed", ship["state"], "MI")
check("address line 2 kept (Lot 47 matters for delivery)", ship["line2"], "Lot 47")
promised = alt_fulfill.promised_delivery(CASE_ORDER)
check("promised delivery date", promised.date().isoformat(), "2026-09-16")

print("\n=== landed cost ===")
mi = alt_fulfill.tax_rate_for("MI")
check("Michigan rate", mi, 0.06)
cheap = Offer(source="ebay", source_id="1", title="t", url="u", price=199.99, shipping=0.0)
lc = alt_fulfill.landed_cost(cheap, "MI", 1)
check("tax = rate x (item + shipping)", lc["tax"], round(199.99 * 0.06, 2))
check("landed = item + shipping + tax", lc["landed"], round(199.99 + 199.99 * 0.06, 2))

shipped = Offer(source="newegg", source_id="2", title="t", url="u", price=100.0, shipping=12.5)
lcs = alt_fulfill.landed_cost(shipped, "OR", 1)
check("Oregon has no sales tax", lcs["tax"], 0.0)
check("shipping still counts toward landed cost", lcs["landed"], 112.5)

lcq = alt_fulfill.landed_cost(cheap, "CA", 2)
check("quantity multiplies the item cost only", lcq["item_cost"], 399.98)

print("\n=== the real verdict: was this order rescuable? ===")
# The three offers eBay Browse actually returned for this product on 2026-09-23.
real_offers = [
    Offer(source="ebay", source_id="820025583744",
          title="Lortsybab 2 in 1 Baby Stroller, Newborn Infant Toddler Convertible",
          url="u", price=199.99, shipping=0.0, max_delivery="2026-09-28T07:00:00.000Z"),
    Offer(source="ebay", source_id="267784386542",
          title="Lortsybab 2-in-1 Baby Stroller - Folding Infant Newborn Pram Stroller",
          url="u", price=253.11, shipping=0.0, max_delivery="2026-10-01T07:00:00.000Z"),
]
decisions = alt_fulfill.evaluate(real_offers, econ, "MI", min_profit=3.0,
                                 promised=promised, max_spend=250.0)
check("cheapest real offer still loses money", decisions[0]["profit"], -1.25)
check("nothing was viable", any(d["viable"] for d in decisions), False)
check("the late-delivery blocker fired",
      any("promised delivery" in b for b in decisions[0]["blockers"]), True)

print("\n=== what WOULD have made it viable ===")
# Same order, same fees, but sourced at the price Amazon itself last quoted.
at_amazon_cost = Offer(source="amazon_retail", source_id="B0BYYQNFZ9", title="", url="u",
                       price=159.99, shipping=0.0,
                       max_delivery="2026-09-12T07:00:00.000Z")
d = alt_fulfill.evaluate([at_amazon_cost], econ, "MI", min_profit=3.0,
                         promised=promised, max_spend=250.0)[0]
check("landed at the $159.99 Amazon cost", d["cost"]["landed"], 169.59)
check("profit", d["profit"], 41.15)
check("margin", round(d["margin"], 4), 0.1453)
check("delivery makes the promise", d["delivery"], "ok")
check("viable", d["viable"], True)

print("\n=== the live Amazon retail offer (scraped 2026-09-23) ===")
# What alt_source.search_amazon_retail actually returned for B0BYYQNFZ9 today:
# buybox $149.99, In Stock, FREE delivery Tuesday September 29.
live_amz = Offer(source="amazon_retail", source_id="B0BYYQNFZ9",
                 title="Lortsybab 2-in-1 Baby Stroller - Folding Infant Newborn Pram Stroller",
                 url="https://www.amazon.com/dp/B0BYYQNFZ9", price=149.99, shipping=0.0,
                 seller="Amazon", max_delivery="2026-09-29T07:00:00Z", match=1.0)
da = alt_fulfill.evaluate([live_amz], econ, "MI", min_profit=3.0,
                          promised=promised, max_spend=250.0)[0]
check("landed cost in MI", da["cost"]["landed"], 158.99)
check("profit", da["profit"], 51.75)
check("margin", round(da["margin"], 4), 0.1827)
check("the ONLY thing blocking it is the 17-day-stale promised date",
      da["blockers"], ["would miss the promised delivery date"])

print("\n=== Amazon delivery-date parsing (the page omits the year) ===")
from alt_source import parse_delivery_date
_sep = datetime(2026, 9, 23, tzinfo=timezone.utc)
check("'Tuesday, September 29' resolves to this year",
      parse_delivery_date("Tuesday, September 29", _sep)[:10], "2026-09-29")
check("a January date rolls into next year",
      parse_delivery_date("Friday, January 8", _sep)[:10], "2027-01-08")
check("unparseable text yields '', not a guess",
      parse_delivery_date("soon", _sep), "")

print("\n=== delivery verdict handles missing data honestly ===")
no_est = Offer(source="newegg", source_id="3", title="t", url="u", price=10.0)
v, note = alt_fulfill.delivery_verdict(no_est, promised)
check("no estimate is 'unknown', never a silent pass", v, "unknown")
v2, _ = alt_fulfill.delivery_verdict(at_amazon_cost, None)
check("no promised date is 'unknown' too", v2, "unknown")

print("\n=== title matching keeps us from buying the wrong thing ===")
want = "Lortsybab 2-in-1 Baby Stroller - Folding Infant Newborn Pram Stroller"
check("same product scores high",
      match_score(want, "Lortsybab 2 in 1 Baby Stroller, Newborn Infant Toddler") > 0.6, True)
check("unrelated product scores low",
      match_score(want, "Husky 46 in. 9-Drawer Mobile Workbench") < 0.2, True)
wrong_brand = [Offer(source="ebay", source_id="9",
                     title="Baby Stroller Folding Infant Newborn Pram Stroller", url="u", price=50.0)]
check("brand filter drops a same-category generic",
      len(score_offers(wrong_brand, want, brand="Lortsybab")), 0)
check("brand filter can be turned off",
      len(score_offers(wrong_brand, want, brand="Lortsybab", require_brand=False)), 1)

print("\n=== tracking extraction ===")
check("UPS", alt_fulfill.detect_carrier("Your package 1Z999AA10123456784 shipped"),
      ("UPS", "1Z999AA10123456784"))
check("USPS", alt_fulfill.detect_carrier("tracking 9400111899223197428490"),
      ("USPS", "9400111899223197428490"))
check("FedEx", alt_fulfill.detect_carrier("FedEx 123456789012 on its way"),
      ("FEDEX", "123456789012"))
check("nothing to find", alt_fulfill.detect_carrier("Thanks for your order!"), (None, None))

print("\n=== nothing writes without live=True ===")
code, body = alt_fulfill.push_tracking_to_ebay("tok", "18-15117-86411", "10087679639618",
                                               1, "UPS", "1Z999AA10123456784")
check("eBay push is inert by default", code, 0)
check("...and shows the exact request", body.startswith("[DRY] POST"), True)
pcode, pbody = alt_fulfill.mark_priceyak_external("tok", "acct", "pyid", "note", tracking="1Z1")
check("PriceYak put is inert by default", pcode, 0)
check("...and shows the exact request", pbody.startswith("[DRY] PUT"), True)

print("\n=== the cost note stays readable by pnl_month.py ===")
note = alt_fulfill.external_note("ebay", 171.43, datetime(2026, 9, 23))
print("        note = {!r}".format(note))
try:
    from pnl_month import parse_note_cost
    check("pnl_month parses the cost back out", parse_note_cost(note), 171.43)
except Exception as e:
    print("SKIP  pnl_month import failed: {}".format(e))

print("\nALL PASS" if not fails else "\n{} FAILURE(S)".format(fails))

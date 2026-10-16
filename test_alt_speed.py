"""Regression check for the delivery-speed recovery path (not a pytest file).

Every number below is real. CASE_ORDER is eBay order 27-15081-55348 exactly as
GET /sell/fulfillment/v1/order returned it on 2026-09-23, and PY_ORDER is the
PriceYak order behind it (LwFpZvsJQi5FRrm1mkH8Wz, ASIN B0HBBY3RW1, the
2026-09-01 max_delivery_days_exceeded case), both trimmed to the fields the
speed logic touches.

Run:  python test_alt_speed.py
"""

from datetime import datetime, timezone

import alt_speed
import alt_fulfill
from alt_source import Offer

fails = 0


def check(label, got, want, tol=0.005):
    global fails
    if isinstance(want, float) and isinstance(got, (int, float)):
        ok = abs(got - want) <= tol
    else:
        ok = got == want
    fails += not ok
    print("{}  {}\n        want={} got={}".format("PASS" if ok else "FAIL", label, want, got))


# ----------------------------------------------------------------- real data
PY_ORDER = {
    "id": "LwFpZvsJQi5FRrm1mkH8Wz",
    "created_time": 1756762712,          # 2026-09-01T17:38:32
    "state": "failure",
    "failure_reason": "max_delivery_days_exceeded",
    "cancelled": True,
    "retry_count": 4,
    "retry_settings": {"advanced_retry": True, "max_price": 12986,
                       "sscf": {"allow_amazon": True, "allow_fba": True,
                                "allow_merchant": True, "ao_allow_oos": False,
                                "handling_days_max": 15},
                       "zma_flags": [], "zma_priority_bid": 0},
    "items": [{"product_id": "B0HBBY3RW1", "price": 13710, "source_price": 7499,
               "quantity": 1, "listing": {"itemid": 227490204578}}],
}

CASE_ORDER = {
    "orderId": "27-15081-55348",
    "totalMarketplaceFee": {"value": "19.25", "currency": "USD"},
    "lineItems": [{
        "lineItemId": "10087706931527",
        "legacyItemId": "227490204578",
        "sku": "B0HBBY3RW1",
        "title": "35oz Solid Copper Tumbler with Lid & Braided Handle 35 Ounces",
        "quantity": 1,
        "lineItemCost": {"value": "137.1", "currency": "USD"},
        "total": {"value": "137.1", "currency": "USD"},
        "deliveryCost": {"shippingCost": {"value": "0.0", "currency": "USD"}},
        "ebayCollectAndRemitTaxes": [{"taxType": "STATE_SALES_TAX",
                                      "amount": {"value": "11.31", "currency": "USD"}}],
        "properties": {"soldViaAdCampaign": True},
        "lineItemFulfillmentInstructions": {
            "minEstimatedDeliveryDate": "2026-09-04T07:00:00.000Z",
            "maxEstimatedDeliveryDate": "2026-09-11T07:00:00.000Z",
            "shipByDate": "2026-09-11T06:59:59.000Z"},
    }],
    "fulfillmentStartInstructions": [{
        "shippingStep": {"shipTo": {
            "fullName": "Seafood Shack",
            "contactAddress": {"addressLine1": "715 Texas Ave", "addressLine2": "Ste I",
                               "city": "Bridge City", "stateOrProvince": "TX",
                               "postalCode": "77611-4242", "countryCode": "US"}}}}],
}

# "now" is pinned so the business-day maths is deterministic. 2026-09-02 is the
# Wednesday after the order was placed -- i.e. the moment recovery would run.
NOW = datetime(2026, 9, 2, 12, 0, 0, tzinfo=timezone.utc)
PROMISED = datetime(2026, 9, 11, 7, 0, 0, tzinfo=timezone.utc)

print("=== the allowed window comes off the ORDER, not a global setting ===")
check("handling_days_max for this order", alt_speed.allowed_window_days(PY_ORDER), 15)
check("absent retry_settings -> None", alt_speed.allowed_window_days({}), None)
check("null sscf -> None", alt_speed.allowed_window_days({"retry_settings": {"sscf": None}}), None)

print("\n=== eBay economics on the real order ===")
econ = alt_fulfill.ebay_economics(CASE_ORDER, ad_rate=0.12)
check("gross", econ["gross"], 137.10)
check("marketplace fee is the ACTUAL one", econ["marketplace_fee"], 19.25)
check("fee source", econ["fee_source"], "actual (totalMarketplaceFee)")
check("promoted sale detected", econ["promoted"], True)
check("ad fee at the 12% cap", econ["ad_fee"], 16.45)
check("net proceeds", econ["net_proceeds"], 101.40)

print("\n=== step 1: is a re-quoted ETA back inside the window? ===")
v, used, win = alt_speed.window_verdict("2026-09-10T07:00:00Z", PY_ORDER,
                                        ordered_at="2026-09-02T00:00:00Z", now=NOW)
check("8 days out vs a 15-day window -> inside", v, "inside")
check("  days used", used, 8.3)
v, used, win = alt_speed.window_verdict("2026-09-30T07:00:00Z", PY_ORDER,
                                        ordered_at="2026-09-02T00:00:00Z", now=NOW)
check("28 days out vs a 15-day window -> outside", v, "outside")
v, _, _ = alt_speed.window_verdict("", PY_ORDER, now=NOW)
check("no ETA -> unknown, never assumed good", v, "unknown")
v, _, _ = alt_speed.window_verdict("2026-09-10T07:00:00Z", {}, now=NOW)
check("no window on the order -> unknown", v, "unknown")

print("\n=== step 2: let PriceYak self-heal first (8 of 11 do) ===")
young = dict(PY_ORDER, cancelled=False, retry_count=0,
             created_time=NOW.timestamp() - 2 * 3600)
go, why = alt_speed.should_source_alternates(young, now=NOW.timestamp())
check("2h old, 0 retries -> WAIT", go, False)
old = dict(PY_ORDER, cancelled=False, retry_count=4,
           created_time=NOW.timestamp() - 40 * 3600)
go, why = alt_speed.should_source_alternates(old, now=NOW.timestamp())
check("40h old, 4 retries -> go shopping", go, True)
retried = dict(PY_ORDER, cancelled=False, retry_count=3,
               created_time=NOW.timestamp() - 1 * 3600)
go, why = alt_speed.should_source_alternates(retried, now=NOW.timestamp())
check("young but already 3 retries -> go shopping", go, True)
go, why = alt_speed.should_source_alternates(PY_ORDER, now=NOW.timestamp())
check("cancelled order -> never", go, False)

print("\n=== step 4 input: expedited shipping must be able to kill a deal ===")
# Real current Amazon buybox for this ASIN, measured 2026-09-23: $67.67.
amz = Offer(source="amazon_retail", source_id="B0HBBY3RW1", title="35oz Solid Copper Tumbler",
            url="https://www.amazon.com/dp/B0HBBY3RW1", price=67.67, shipping=0.0,
            seller="Amazon", max_delivery="2026-09-28T07:00:00Z", match=1.0)
std = alt_speed.landed_cost_with_shipping(amz, "TX", 1, None)
check("standard landed (TX 8.20% on 67.67)", std["landed"], 73.22)
check("  standard is not flagged expedited", std["shipping_is_expedited"], False)
check("  profit on standard", round(econ["net_proceeds"] - std["landed"], 2), 28.18)

exp = alt_speed.landed_cost_with_shipping(amz, "TX", 1, 24.99)
check("overnight landed (shipping is taxed too)", exp["landed"], 100.26)
check("  flagged expedited", exp["shipping_is_expedited"], True)
check("  profit still positive at $24.99 expedite", round(econ["net_proceeds"] - exp["landed"], 2), 1.14)

# The gate that matters: a tier expensive enough to flip the deal negative.
killer = alt_speed.landed_cost_with_shipping(amz, "TX", 1, 45.00)
check("expensive expedite flips it NEGATIVE", round(econ["net_proceeds"] - killer["landed"], 2) < 0, True)

print("\n=== step 3: on-time is a HARD gate, and speed outranks price ===")
# Cheap but late vs dearer but on time. Ranking must prefer the on-time one.
cheap_late = Offer(source="ebay", source_id="1", title="35oz Solid Copper Tumbler",
                   url="http://x", price=50.00, shipping=0.0,
                   max_delivery="2026-09-20T07:00:00Z", match=1.0)
dear_ontime = Offer(source="ebay", source_id="2", title="35oz Solid Copper Tumbler",
                    url="http://y", price=80.00, shipping=0.0,
                    max_delivery="2026-09-08T07:00:00Z", match=1.0)
ds = alt_speed.evaluate_for_speed([cheap_late, dear_ontime], econ, "TX", PROMISED,
                                  tiers=(alt_speed.DEFAULT_EXPEDITE_TIERS[0],),
                                  min_profit=3.0, now=NOW)
check("cheaper-but-late is NOT viable", next(d for d in ds if d["offer"]["source_id"] == "1")["viable"], False)
check("dearer-but-on-time IS viable", next(d for d in ds if d["offer"]["source_id"] == "2")["viable"], True)
check("on-time ranks first despite costing more", ds[0]["offer"]["source_id"], "2")
check("  and it is the cheaper of the two? no -- price lost to speed",
      ds[0]["offer"]["price"] > ds[1]["offer"]["price"], True)

oos = Offer(source="ebay", source_id="3", title="35oz Solid Copper Tumbler", url="http://z",
            price=60.0, shipping=0.0, max_delivery="2026-09-05T07:00:00Z",
            in_stock=False, match=1.0)
ds2 = alt_speed.evaluate_for_speed([oos], econ, "TX", PROMISED,
                                   tiers=(alt_speed.DEFAULT_EXPEDITE_TIERS[0],), now=NOW)
check("out of stock is never viable", ds2[0]["viable"], False)

no_eta = Offer(source="newegg", source_id="4", title="35oz Solid Copper Tumbler",
               url="http://w", price=60.0, shipping=0.0, match=1.0)
ds3 = alt_speed.evaluate_for_speed([no_eta], econ, "TX", PROMISED,
                                   tiers=(alt_speed.DEFAULT_EXPEDITE_TIERS[0],), now=NOW)
check("no delivery estimate is NOT assumed on-time", ds3[0]["viable"], False)
check("  and says why", "no delivery estimate" in " ".join(ds3[0]["blockers"]), True)

print("\n=== assumptions are labelled, never passed off as observed ===")
std_tier = alt_speed.DEFAULT_EXPEDITE_TIERS[0]
check("standard tier is observed", std_tier.basis.startswith("observed"), True)
for t in alt_speed.DEFAULT_EXPEDITE_TIERS[1:]:
    check("{} tier is labelled ASSUMED".format(t.label), t.basis.startswith("ASSUMED"), True)
t = alt_speed.parse_tier_arg("2-day:2:9.99")
check("--expedite-tier parses label", t.label, "2-day")
check("  days", t.days, 2)
check("  cost", t.cost, 9.99)
check("  and is marked assumed", t.basis.startswith("ASSUMED"), True)

print("\n=== observed shipping options beat assumptions when published ===")
with_opts = Offer(source="ebay", source_id="5", title="35oz Solid Copper Tumbler",
                  url="http://v", price=70.0, shipping=0.0, match=1.0,
                  raw={"shippingOptions": [
                      {"shippingServiceName": "USPS Ground",
                       "shippingCost": {"value": "0.0"},
                       "maxEstimatedDeliveryDate": "2026-09-09T07:00:00Z"}]})
obs = alt_speed.observed_tiers(with_opts)
check("published option is read", len(obs), 1)
check("  and marked observed", obs[0][0].basis.startswith("observed"), True)

print("\n=== alternate-ASIN identity: reject anything not clearly identical ===")
import alt_source as S

STROLLER = "Lortsybab 2-in-1 Baby Stroller Folding Infant Newborn Pram Reversible Seat"
same, why = S.is_same_product(STROLLER, STROLLER + " Black", "Lortsybab")
check("same product, extra words -> SAME", same, True)

for label, cand, brand in [
    ("accessory ('compatible with')", "Stroller Organizer compatible with Lortsybab 2-in-1 Pram", "Lortsybab"),
    ("accessory ('replacement for')", "Replacement for Lortsybab 2-in-1 Stroller Wheel Set", "Lortsybab"),
    ("rain cover ('cover for')", "Rain Cover for Lortsybab 2-in-1 Baby Stroller Pram", "Lortsybab"),
    ("different brand", "Besrey 2-in-1 Baby Stroller Folding Infant Newborn Pram Reversible", "Lortsybab"),
]:
    ok, why = S.is_same_product(STROLLER, cand, brand)
    check("  reject: " + label, ok, False)

# The model-token guard is what separates near-identical but DIFFERENT products.
ok, why = S.is_same_product("Logitech MX Master 3S Wireless Mouse",
                            "Logitech MX Master 2S Wireless Mouse", "Logitech")
check("MX Master 2S is NOT a substitute for 3S", ok, False)
check("  because no model token matches", "model token" in why, True)
ok, _ = S.is_same_product("Logitech MX Master 3S Wireless Mouse",
                          "Logitech MX Master 3S Performance Wireless Mouse Black", "Logitech")
check("MX Master 3S in another title IS the same", ok, True)

# Price sanity: a 'match' at a wildly different price is a different item.
ok, why = S.is_same_product(STROLLER, STROLLER, "Lortsybab", price=19.99, ref_price=159.99)
check("$19.99 vs a $159.99 reference -> reject", ok, False)
check("  and says it is a price-band reject", "price" in why, True)
ok, _ = S.is_same_product(STROLLER, STROLLER, "Lortsybab", price=149.99, ref_price=159.99)
check("$149.99 vs $159.99 -> fine", ok, True)

# Pack quantity must match EXACTLY -- the repo's is_multipack only flags bulk
# (>= 10), so a 4-pack would otherwise sail through.
ok, why = S.is_same_product(STROLLER, STROLLER + " 4 Pack", "Lortsybab", want_multipack=False)
check("a 4-pack is not a substitute for a single", ok, False)
check("  and says the pack count differs", "pack quantity" in why, True)
check("pack_quantity: plain title -> 1", S.pack_quantity(STROLLER), 1)
check("pack_quantity: '4 Pack' -> 4", S.pack_quantity("Widget 4 Pack"), 4)
check("pack_quantity: 'Set of 6' -> 6", S.pack_quantity("Widget Set of 6"), 6)
check("pack_quantity: '2-in-1' is not a pack count",
      S.pack_quantity("Lortsybab 2-in-1 Baby Stroller"), 1)
ok, _ = S.is_same_product("Widget 2 Pack", "Widget 2 Pack Blue", "")
check("matching pack counts are fine", ok, True)

check("model_tokens pulls the designations",
      S.model_tokens("Logitech MX Master 3S Mouse 990") == {"3s", "990"}, True)

print("\n=== variation families are rejected by default ===")
# Real markup shape from amazon.com/dp/B0BYYQMF45, captured 2026-09-23.
VAR_HTML = ('x"dimensionValuesDisplayData":{"B0C6FGLLTB":["Black"],"B0BYYQMF45":["grey"]},'
            'y"variationValues":{"color_name":["Black","grey"]}z')
has, dims, sibs, orig_sib = S.variation_info(VAR_HTML, "B0BYYQNFZ9")
check("variation family detected", has, True)
check("  dimension read", dims, ["color_name"])
check("  siblings read", sorted(sibs), ["B0BYYQMF45", "B0C6FGLLTB"])
check("  original is not in this family", orig_sib, False)
has2, dims2, sibs2, _ = S.variation_info("<html>no variations here</html>", "B0X")
check("a page with no variations reports none", has2, False)
check("  and no dimensions", dims2, [])

print("\n=== auto-ship-late rule: boundaries ===")


def late_decision(days_late, profit, in_stock=True, extra_blockers=()):
    """A decision blocked ONLY by lateness, unless extra_blockers says otherwise."""
    blockers = ["arrives {:.1f}d AFTER the promised date".format(days_late)] + list(extra_blockers)
    return {"offer": {"source": "ebay", "source_id": "z", "in_stock": in_stock,
                      "price": 10.0, "url": "http://z", "title": "t"},
            "tier": {"label": "standard", "cost": 0.0, "basis": "observed"},
            "cost": {"landed": 1.0}, "profit": profit, "margin": 0.1,
            "eta": "2026-09-14T07:00:00+00:00", "eta_basis": "observed",
            "days_early": -days_late, "viable": False, "blockers": blockers}


# days late: 3 passes, 4 does not
d, why = alt_speed.auto_ship_late([late_decision(3.0, 20.0)])
check("3 days late -> auto ship", d is not None, True)
d, why = alt_speed.auto_ship_late([late_decision(4.0, 20.0)])
check("4 days late -> escalate", d is None, True)
check("  and says which limit it broke", "limit 3" in why, True)
d, _ = alt_speed.auto_ship_late([late_decision(3.01, 20.0)])
check("3.01 days late -> escalate", d is None, True)

# profit: 15.00 passes, 14.99 does not
d, _ = alt_speed.auto_ship_late([late_decision(1.0, 15.00)])
check("$15.00 profit -> auto ship", d is not None, True)
d, why = alt_speed.auto_ship_late([late_decision(1.0, 14.99)])
check("$14.99 profit -> escalate", d is None, True)
check("  and says the floor", "floor $15.00" in why, True)

# both boundaries together
d, _ = alt_speed.auto_ship_late([late_decision(3.0, 15.00)])
check("exactly on both limits -> auto ship", d is not None, True)

print("\n=== auto-ship-late refuses anything but lateness ===")
d, _ = alt_speed.auto_ship_late([late_decision(1.0, 50.0, in_stock=False)])
check("out of stock is never auto-shipped", d is None, True)
d, _ = alt_speed.auto_ship_late(
    [late_decision(1.0, 50.0, extra_blockers=["landed $300.00 > $250.00 spend cap"])])
check("over the spend cap is never auto-shipped", d is None, True)
d, why = alt_speed.auto_ship_late([late_decision(1.0, 50.0)], exhausted=False)
check("refuses when the cheaper options were not exhausted", d is None, True)
check("  and says so", "not exhausted" in why, True)
on_time = dict(late_decision(1.0, 50.0), viable=True, days_early=2.0, blockers=[])
d, _ = alt_speed.auto_ship_late([on_time])
check("an on-time offer is not this function's business", d is None, True)

print("\n=== auto-ship-late picks the most profitable qualifying candidate ===")
d, _ = alt_speed.auto_ship_late([late_decision(1.0, 16.0), late_decision(3.0, 40.0),
                                 late_decision(2.0, 25.0)])
check("takes the $40 one", d["profit"], 40.0)

print("\n=== nothing in this module orders anything ===")
src = open("alt_speed.py", encoding="utf-8").read()
check("no POST/PUT anywhere in alt_speed", ("requests.post" in src) or ("requests.put" in src), False)

# ---------------------------------------------------------------------------
# Substitute-source ordering: swap the listing's product, then let PriceYak buy.
# The endpoint below is the one PriceYak's own frontend calls -- see the
# provenance note in alt_fulfill.py. These tests pin the REQUEST SHAPE so a
# future edit cannot quietly change what would be sent.
# ---------------------------------------------------------------------------
print("\n=== substitute order: the exact calls, and nothing sent ===")
ACCOUNT = "BvAKVBnBLTYafvUAYHCwie"
LISTING = "CUfn62aycjnjgLJ82LLrzE"          # real shape: order.items[0].listing.id

code, body = alt_fulfill.swap_listing_product(
    "tok", ACCOUNT, LISTING, "B0NEWASIN1", source="amazon", live=False)
check("swap is inert by default", code, 0)
check("  targets the listing endpoint the tagger uses",
      "https://www.priceyak.com/v0/account/{}/listings/{}".format(ACCOUNT, LISTING) in body, True)
check("  sends {product:{product_id,source}} and nothing else",
      '{"product": {"product_id": "B0NEWASIN1", "source": "amazon"}}' in body, True)
check("  and is a PUT", body.startswith("[DRY] PUT "), True)

code, body = alt_fulfill.trigger_order("tok", ACCOUNT, "LwFpZvsJQi5FRrm1mkH8Wz", live=False)
check("trigger is inert by default", code, 0)
check("  POSTs the retry endpoint", "/orders/LwFpZvsJQi5FRrm1mkH8Wz/retry" in body, True)
check("  with the body that actually places it", '{"force": true}' in body, True)

try:
    alt_fulfill.swap_listing_product("tok", ACCOUNT, LISTING, "X", source="temu", live=False)
    check("unknown market is rejected", False, True)
except ValueError:
    check("unknown market is rejected", True, True)

print("\n=== eligibility is honest about what this store can actually order ===")
amz_sub = {"source": "amazon_retail", "source_id": "B0DIFFERENT"}
plan = alt_fulfill.substitute_order_plan(ACCOUNT, LISTING, "PYORDER", amz_sub, "B0HBBY3RW1")
check("a different Amazon ASIN is eligible", plan["eligible"], True)
check("  market maps to amazon", plan["priceyak_market"], "amazon")
check("  two calls, in order", [c["method"] for c in plan["calls"]], ["PUT", "POST"])
check("  step 1 body", plan["calls"][0]["body"],
      {"product": {"product_id": "B0DIFFERENT", "source": "amazon"}})
check("  step 2 body", plan["calls"][1]["body"], {"force": True})

same = alt_fulfill.substitute_order_plan(ACCOUNT, LISTING, "PYORDER",
                                         {"source": "amazon_retail", "source_id": "B0HBBY3RW1"},
                                         "B0HBBY3RW1")
check("swapping to the SAME product id is refused", same["eligible"], False)
check("  and says why", any("SAME product id" in b for b in same["blockers"]), True)

check("amazon is proven", alt_fulfill.market_status("amazon"), "proven")
check("newegg needs testing (Randy: enabled, never tested)",
      alt_fulfill.market_status("newegg"), "needs_testing")
check("homedepot is unconfirmed (Randy did NOT confirm it)",
      alt_fulfill.market_status("homedepot"), "unconfirmed")
check("an unknown market defaults to unconfirmed",
      alt_fulfill.market_status("walmart"), "unconfirmed")

# Newegg: eligible, but every plan must carry the needs_testing flag so a first
# live order is supervised rather than fired and forgotten.
ne = alt_fulfill.substitute_order_plan(ACCOUNT, LISTING, "PYORDER",
                                       {"source": "newegg", "source_id": "N82E16817139332"}, "B0X")
check("newegg substitute IS eligible", ne["eligible"], True)
check("  and is flagged needs_testing", ne["needs_testing"], True)
check("  with no blockers", ne["blockers"], [])
check("  but a warning that it has never been exercised",
      any("NEVER been exercised" in w for w in ne["warnings"]), True)
check("  step 1 sends the Newegg item number and source newegg",
      ne["calls"][0]["body"], {"product": {"product_id": "N82E16817139332", "source": "newegg"}})
check("  step 2 is the same retry call as amazon", ne["calls"][1]["body"], {"force": True})

# The request shape must be identical to amazon's apart from the two values.
_, amz_body = alt_fulfill.swap_listing_product("t", ACCOUNT, LISTING, "X", source="amazon", live=False)
_, ne_body = alt_fulfill.swap_listing_product("t", ACCOUNT, LISTING, "X", source="newegg", live=False)
check("newegg PUT is byte-identical to amazon's apart from the market",
      amz_body.replace('"amazon"', '"M"'), ne_body.replace('"newegg"', '"M"'))

hd = alt_fulfill.substitute_order_plan(ACCOUNT, LISTING, "PYORDER",
                                       {"source": "homedepot", "source_id": "312345678"}, "B0X")
check("home depot is a PriceYak market...", hd["priceyak_market"], "homedepot")
check("  ...but stays NOT eligible (unconfirmed by Randy)", hd["eligible"], False)
check("  and is not flagged needs_testing", hd["needs_testing"], False)
check("  and the blocker says it is not confirmed",
      any("NOT confirmed enabled" in b for b in hd["blockers"]), True)

check("a proven market carries no needs_testing flag",
      alt_fulfill.substitute_order_plan(ACCOUNT, LISTING, "PYORDER", amz_sub, "B0HBBY3RW1")["needs_testing"],
      False)

nolid = alt_fulfill.substitute_order_plan(ACCOUNT, None, "PYORDER", amz_sub, "B0X")
check("no listing id -> not eligible", nolid["eligible"], False)

check("buyer address is never re-sent (PriceYak already holds it)",
      "NOT sent" in plan["note"], True)

print("\nALL PASS" if not fails else "\n{} FAILURE(S)".format(fails))

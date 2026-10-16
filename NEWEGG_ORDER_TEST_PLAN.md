# Newegg substitute-ordering — first live test plan

**Status: awaiting Randy's approval. Nothing live has been run.**

Randy confirmed (2026-09-23) that Newegg ordering is **enabled** on the PriceYak
store but has **never been tested**. `alt_fulfill.MARKET_STATUS` now marks it
`needs_testing`: substitute plans targeting Newegg are `eligible: True` but every
one carries `needs_testing: True` and a warning, so a first order gets watched
rather than fired and forgotten.

Home Depot was **not** confirmed and stays `unconfirmed` / `eligible: False`.

---

## What is already verified (no order placed)

| Check | Result |
|---|---|
| `PUT /v0/account/{acct}/listings/{id}` allowed | `OPTIONS` → `Allow: PUT, HEAD, OPTIONS, GET` |
| Request body shape | `{"product": {"product_id": ..., "source": ...}}` — captured from PriceYak's own frontend bundle |
| Newegg request vs Amazon request | **byte-identical** apart from `product_id` and `source` (test: `test_alt_speed.py`) |
| `newegg` is a PriceYak source market | present in the bundle's `sourceMarkets` list |
| Newegg item-id format | `N82E…` / `0TP-…` / `9SI…`, uppercase — matches what `batch_uploader_newegg.py` submits and what `alt_source.search_newegg` emits |
| Newegg scraper works | 12 offers each for two tech queries on 2026-09-23 |

## What is NOT verified, and is the real risk

1. **The server has never accepted `source: "newegg"` from this account.** The
   request shape is right; whether PriceYak validates the item and can order it
   here is unproven. Only a real call settles it.
2. **The Newegg listing path is untested too.** 0 of 3,493 listings on this store
   are `source: "newegg"` — the uploader exists but nothing it produced has ever
   gone live. So this is a first run of the whole Newegg path, not just ordering.
3. **Newegg is a tech retailer.** It returned nothing for `35oz copper tumbler`.
   Realistically it can only substitute for electronics/computing items, so it
   will rarely be the answer for this store's mixed inventory.
4. **Item-id kinds are not equal.** `N82E…` = sold and shipped by Newegg.
   `9SI…` / `0TP-…` = Newegg **Marketplace** third-party sellers, with their own
   stock, shipping speed and return rules. Use `N82E…` only for the first test.

---

## Phase 0 — prove the swap is accepted, with **zero** money at risk

This tests the one genuinely unknown thing (does the server accept
`source: "newegg"` from this account?) **without placing any order**.

1. Pick a listing that is **already inactive or ended** (`active: false`, or one
   already delisted). Do not use a live listing — changing a live listing's
   source product can make PriceYak reprice and revise it on eBay.
2. Record its current product:
   `GET /v0/account/{acct}/listings/{lid}` → save `product` verbatim.
3. Swap it to a real, in-stock, Newegg-sold item:
   `PUT /v0/account/{acct}/listings/{lid}`
   `{"product": {"product_id": "N82E…", "source": "newegg"}}`
4. **Verify:** `GET` the listing again.
   - `product.source == "newegg"` and `product.valid == true` → the market is
     accepted. Proceed to Phase 1.
   - `product.valid == false`, an error, or a 4xx → **stop**. Newegg ordering is
     not usable from the API here regardless of the UI setting. Report to Randy.
5. **Always swap back** to the saved product from step 2, whatever the outcome.

Exposure: **$0.** No order endpoint is called.

Run it with: `python ai_alt_speed_recovery.py … ` — no. Phase 0 is deliberately a
hand-run pair of calls, because nothing in the pipeline should be able to swap a
listing's product outside a rescue.

---

## Phase 1 — one real order, chosen to be the least risky one available

Only after Phase 0 passes.

### Choosing the item

Require **all** of:

- `N82E…` item id — sold *and* shipped by Newegg, not a Marketplace seller.
- Landed cost **≤ $80**. That caps the loss if it goes wrong.
- Profit still positive at the 12% ad-rate cap, with ≥ $10 of margin.
- Newegg shows it **in stock**, not backordered / pre-order / "auto-notify".
- Buyer's promised delivery date is **≥ 5 days out** — enough slack to cancel and
  fall back to a manual Amazon purchase if Newegg stalls.
- Ship-to is a normal US residential/commercial address: **no PO box, no APO/FPO,
  no freight-forwarder**.
- The buyer is **not** already waiting on a late order, and has no open case.
- Title match ≥ 0.8 against the eBay line-item title, brand confirmed present.

If no open case meets all of these, **wait**. There is no deadline here — 8 of 11
delivery-window failures self-heal anyway, and forcing a marginal first test is
how you turn an experiment into a defect.

### Running it

```
# 1. Dry run first, and read every line of the plan it prints.
python ai_alt_speed_recovery.py --py-order <ID> --max-cases 1 --no-push

# 2. Only if the printed plan is exactly what you intend, execute the two calls
#    by hand. There is deliberately no --live flag that does this for you.
PUT  /v0/account/{acct}/listings/{lid}   {"product":{"product_id":"N82E…","source":"newegg"}}
POST /v0/account/{acct}/orders/{oid}/retry   {"force": true}
```

### Verification checkpoints

| When | Check | Pass | Fail → action |
|---|---|---|---|
| Right after PUT | `GET` listing | `product.source == "newegg"`, `valid == true` | swap back, stop, do not retry |
| Right after POST | `GET` order | HTTP 200; `failure_reason` not set | see failure table below |
| +15 min | `GET` order | `placed_time` and `zinc_order_id` set | if still empty after 2h, treat as stuck |
| +1–2 h | Newegg account / email | order confirmation with a Newegg order number | if none, the order did not reach Newegg |
| +24–48 h | `GET` order | `fulfillment_tracking_number` or `partner_tracking_number` | if none by the ship-by date, cancel and fall back |
| On tracking | eBay order | tracking uploaded by Step 0-ALT-B | push by hand if the sync missed it |
| On delivery | eBay + PriceYak | delivered, no case opened | normal returns process |

Failure reasons to expect and what they'd mean:
`item_not_supported` → Newegg item not orderable through PriceYak.
`max_price_exceeded` → the listing's `max_price` is below the Newegg price; that
is a listing setting, not a Newegg problem.
`product_unavailable` → out of stock between scrape and order.

### How to cancel / abort

- **Before the POST:** swap the listing product back. Nothing was bought.
- **After the POST, before Newegg ships:** cancel on **newegg.com** directly with
  the Newegg order number — that is the authoritative channel and it is fastest.
  The PriceYak order object carries `zinc_cancel_id` / `zinc_cancel_state` /
  `zinc_cancel_failure_reason` fields, so a PriceYak-side cancel path exists, but
  **I have not verified its endpoint** and will not guess it. Use the PriceYak UI
  or support for that side.
- **After it ships:** let it deliver, then RMA through Newegg. Worst case is the
  item cost plus return shipping, which the ≤ $80 cap bounds.
- **Either way:** swap the listing's product back to the original ASIN once the
  test concludes, so the listing does not keep selling a Newegg item.

### Go / no-go for enabling Newegg generally

Promote `newegg` from `needs_testing` to `proven` in `alt_fulfill.MARKET_STATUS`
only after **three** consecutive orders that each: were accepted by the API,
reached Newegg, shipped with tracking inside the handling window, and delivered
without a case. One success is not enough to distinguish "works" from "got lucky".

---

## Decisions for Randy

1. Approve Phase 0? It costs nothing and answers the only real unknown.
2. Which inactive listing may I use for the Phase 0 swap-and-revert?
3. Confirm the ≤ $80 cap and ≥ $10 margin floor for the first live order, or set
   your own.
4. `N82E…`-only for the first test — agreed? (It rules out Newegg Marketplace
   sellers, which behave like third-party Amazon sellers.)
5. Home Depot: still unconfirmed. Want me to ask PriceYak, or leave it off?

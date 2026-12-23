# Manual Amazon fulfillment on ruby

Use ruby and the store's existing signed-in Chrome profile. The local
`manual-amazon-click-through-queue.local.md` file in the repository root is
the handoff and tracking queue. Update it as each order advances.

## Before opening Amazon

- If a human-verification page was left open, wait for Randy to confirm he
  clicked it before opening, reloading, or navigating any Amazon page.
- Read the current PriceYak state, notes, Amazon order number, and tracking
  fields. Check the store mailbox for Amazon confirmations by ASIN and item
  name. Match any candidate confirmation to the specific eBay sale. Keep
  duplicate checks to PriceYak and the store mailbox. Escalate inconclusive
  matches to Randy. Reserve Amazon order-page visits for batched tracking sweeps.
- Verify the eBay order is paid and open, confirm its quantity, ASIN, and
  ship-by date, and process in ship-by order. Lock stuck orders in PriceYak
  before cart or checkout work. Preserve existing notes and append the date,
  reason, manual fulfillment plan, Randy click-through status, and pending
  tracking. Read back both the actual lock and the comment.

## Prepare one order and hand it off

- Prepare at most one order per browser session burst. Space bursts by hours.
  Reuse the same signed-in Chrome profile and session each time. Keep navigation
  slow, read each page before acting, and take variable pauses according to how
  long the review takes. Avoid rapid navigation, fixed-interval sequences, and
  fresh logins.
- If “I am human” appears, stop all Amazon work immediately and leave the tab
  open. Tell Randy the page title and visible gate text and that he needs to
  click it. Leave the challenge for Randy and wait for his confirmation before
  resuming. Do not try alternative navigation, fresh sessions, or repeated
  retries through the challenge.
- Use one order at a time. Verify that the cart contains the exact ASIN,
  variant, and quantity. Read the shipping name, street lines, city, state,
  and ZIP from the live eBay order on ruby and compare character-for-character
  with Amazon before purchase. Use USPS standardization where available and
  hold the order if the address is invalid or cannot be verified. Full buyer
  addresses stay on ruby. In the checklist and reports, record only city/ZIP.
- Record the expected pre-tax total. Before handoff, verify the final
  tax-inclusive total, delivery estimate to the buyer, ship-by date, and
  margin against the 17% target and 15% backstop. Record any Randy-approved
  margin exception. Flag an unapproved backstop breach and give Randy the
  observed price and allowable cost. Use the existing store payment method and
  never enter or print card details.
- Prepare to the furthest available safe point and record the next click for
  Randy. During click-through prep, Randy submits the purchase. The checklist
  records buyer, eBay order ID, ASIN, city/ZIP, pre-tax total, margin decision,
  verified lock/comment, and next action. A queued order remains pending until
  a matching Amazon confirmation is available.

## Confirmation and tracking

- Immediately after each confirmed purchase, put the standard fulfillment line
  first in the PriceYak comment and preserve the earlier notes below it. Use the
  actual charged total including tax and shipping, with two decimal places.

  ```text
  manual Amazon order -- cost = $58.07 -- Amazon order 111-1111111-1111111 -- ordered 12/12/2026 PT, gift flagged, ETA 12/12/2026, 5-10 PM as shown by Amazon, tracking pending.
  ```

  `pnl_month.py` gives the first `=` amount priority over `for` and other dollar
  amounts. Read back the exact PriceYak comment and lock, then run
  `parse_note_cost` on the comment and `cost_of` on the live order. Verify the
  charged total and the `note` cost source before starting the next order.
  Record the parser result and order details in the queue. If PriceYak or the
  mailbox already shows a matching purchase, reconcile it and skip checkout.
- Give every confirmed manual order a tracking follow-up in the local queue.
  Keep it pending until eBay and PriceYak read-back verify the update. Use
  shipped emails as they arrive. For orders still pending, visit Amazon's Your
  Orders page once per batch, preferably in a session Randy has gate-cleared.
  Keep the sweep separate from checkout. Check each pending order by Amazon
  order number at a deliberate pace. Record the check date and result on each
  row, including orders that still await a carrier or tracking number.
- Match each shipment to the Amazon order number and eBay line items. Check
  existing eBay fulfillment first, upload the carrier and tracking number if
  needed, and read back the eBay fulfillment. Append the carrier, tracking
  number, and eBay verification to the PriceYak comment and read it back.
  Record both read-backs in the queue. Carry unresolved rows into the next batch.
- Leave buyer messaging, listings, and prices outside this workflow.

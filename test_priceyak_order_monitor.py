"""Regression check for the waiting bucket + age gate (not a pytest file)."""
import time
from ai_priceyak_order_monitor import classify

NOW = time.time()
H = 3600.0


def order(**kw):
    base = dict(id="x", state="success", failure_reason=None, cancelled=False,
                created_time=NOW - 3 * H, zinc_order_id="z", placed_time=NOW,
                marked_shipped=None, fulfillment_tracking_number=None,
                partner_tracking_number=None, frontend_details=None,
                buyer_username="b", destination_order_id="1")
    base.update(kw)
    return base


CASES = [
    # (label, order, expected bucket or None)
    ("today's real order as it was at 19:23 UTC",
     order(id="4aWyTXkDXqpvv8WmzAYi8J", state="skipped", failure_reason="delayed",
           zinc_order_id=None, placed_time=None, created_time=NOW - 3.3 * H), "waiting"),
    ("same order 30min old -- too fresh, PriceYak still has time",
     order(state="skipped", failure_reason="delayed", zinc_order_id=None,
           placed_time=None, created_time=NOW - 0.5 * H), None),
    ("ancient state=created order (314d) -- age gate must block",
     order(state="created", zinc_order_id=None, placed_time=None,
           created_time=NOW - 314 * 24 * H), None),
    ("ancient failure (1215d) -- age gate must block",
     order(state="failure", failure_reason="internal_error", zinc_order_id=None,
           placed_time=None, created_time=NOW - 1215 * 24 * H), None),
    ("recent transient failure -- still retries",
     order(state="failure", failure_reason="internal_error",
           created_time=NOW - 5 * H), "retry"),
    ("funding failure -- add_money, never retried",
     order(state="failure", failure_reason="insufficient_zma_balance"), "add_money"),
    ("item_not_supported, fresh -- surfaced for alternate sourcing, never retried",
     order(state="failure", failure_reason="item_not_supported"), "unsupported"),
    ("item_not_supported, 40d old -- sale is long gone, not reported",
     order(state="failure", failure_reason="item_not_supported",
           created_time=NOW - 40 * 24 * H), None),
    ("order_probably_placed -- NEVER retry, the order may already be live (double-order)",
     order(state="failure", failure_reason="order_probably_placed",
           created_time=NOW - 5 * H), None),
    ("order_probably_placed, never placed per our fields -- still never retry",
     order(state="failure", failure_reason="order_probably_placed",
           zinc_order_id=None, placed_time=None, created_time=NOW - 5 * H), None),
    ("cancelled waiting order -- ignored",
     order(state="skipped", failure_reason="delayed", cancelled=True,
           zinc_order_id=None, placed_time=None), None),
    ("waiting order with a cancel note -- ignored",
     order(state="skipped", failure_reason="delayed", zinc_order_id=None,
           placed_time=None, frontend_details={"orderNotes": "buyer cancelled"}), None),
    ("locked waiting order -- never auto-triggered",
     order(state="skipped", failure_reason="delayed", zinc_order_id=None,
           placed_time=None, frontend_details={"orderNotes": "locked, ordered externally"}), None),
    ("placed but no tracking after 48h -- still the old stuck bucket",
     order(state="success", created_time=NOW - 48 * H), "stuck"),
    ("placed 3h ago, no tracking -- not yet stuck, and NOT waiting",
     order(state="success", created_time=NOW - 3 * H), None),
    ("shipped order -- ignored",
     order(marked_shipped=True, created_time=NOW - 200 * H), None),
    ("fulfilled externally, never placed -- ignored, user handled it",
     order(state="fulfilled_externally", zinc_order_id=None, placed_time=None,
           created_time=NOW - 200 * H), None),
    # --- delivery-window failures (ai_alt_speed_recovery.py) -----------------
    ("max_delivery_days_exceeded -- own bucket, NOT double-counted into retry",
     order(state="failure", failure_reason="max_delivery_days_exceeded",
           created_time=NOW - 20 * H), "speed"),
    ("max_delivery_days_exceeded but locked -- left alone",
     order(state="failure", failure_reason="max_delivery_days_exceeded",
           frontend_details={"orderNotes": "locked"},
           created_time=NOW - 20 * H), None),
    ("max_delivery_days_exceeded but ancient -- never retried",
     order(state="failure", failure_reason="max_delivery_days_exceeded",
           created_time=NOW - 200 * 24 * H), None),
]

NAMES = ("add_money", "retry", "waiting", "stuck", "unsupported", "speed")
fails = 0
for label, o, want in CASES:
    buckets = classify([o], 24, NOW, 2.0, 30.0)
    got = next((n for n, b in zip(NAMES, buckets) if b), None)
    ok = got == want
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {label}\n        want={want} got={got}")

# all together, to be sure nothing double-counts
allb = classify([o for _, o, _ in CASES], 24, NOW, 2.0, 30.0)
total = sum(len(b) for b in allb)
expected = sum(1 for _, _, w in CASES if w)
print(f"\ncombined: {dict(zip(NAMES, (len(b) for b in allb)))} -> {total} flagged, expected {expected}")
fails += total != expected
print("\nALL PASS" if not fails else f"\n{fails} FAILURE(S)")

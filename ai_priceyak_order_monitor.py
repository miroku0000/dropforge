"""
PriceYak order monitor -- catch failed / stuck orders before they hurt you.

Scans recent PriceYak orders and reports problems, pushing an alert via notify.py:

  * FAILED for insufficient funds  -> you need to ADD MONEY to the managed
    account (retrying is pointless until funded). failure_reason
    insufficient_zma_balance (and payment_info_problem = a payment issue).

  * FAILED for some other reason    -> RETRY the order
    (POST /v0/account/{id}/orders/{order_id}/retry). Skipped if the order is
    cancelled (cancelled flag OR an orderNotes "Cancelled" comment) or locked.

  * WAITING, never attempted >N h   -> TRIGGER the order attempt. PriceYak is
    sitting on the order, sliding auto_place_time forward ~1h at a time, and no
    zinc_order_id / placed_time was ever set. Stuck-order SOP case (a). This is
    invisible to the failure buckets, so it gets its own.

  * Not shipped / no tracking >N h  -> a stuck order needing attention
    (your workflow assigns tracking + marks shipped as soon as you order on
    Amazon, so an old order with neither is a red flag).

  * FAILED item_not_supported       -> Amazon will NEVER buy this ASIN, so the
    eBay order needs an ALTERNATE SOURCE or it ends in a seller cancellation.
    Reported (never retried) so the alert lands within the hour this task runs
    rather than at the next airotate; work the case with
    ai_alt_source_fulfillment.py. Only orders young enough to still be
    rescuable (--unsupported-days) are reported.

  * FAILED max_delivery_days_exceeded -> the source's quoted ETA blew past this
    order's retry_settings.sscf.handling_days_max. The item IS buyable, just
    slow, so the ASIN is never blacklisted. These are still RETRIED (measured
    2026-09-23 over 1200 orders: 11 cases, 8 self-healed on PriceYak's own
    advanced_retry) and also reported in their own SPEED bucket so
    ai_alt_speed_recovery.py can work the ones that do not recover.

Order state (from PriceYak): success | fulfilled_externally | skipped | failure.
"handled" = marked_shipped, or has a tracking number, or fulfilled_externally.
Note "skipped" does NOT reliably mean cancelled -- a fresh waiting order shows
state "skipped" with failure_reason "delayed" and cancelled false.

Retry is OFF by default (it places a real Amazon order). Use --retry to enable;
--dry-run shows what it would act on. Funding failures, cancelled/locked orders,
and anything older than --max-age-days are never touched.

Usage:
    python ai_priceyak_order_monitor.py                  # detect + alert only
    python ai_priceyak_order_monitor.py --retry          # retry failures + trigger waiting
    python ai_priceyak_order_monitor.py --retry --dry-run
    python ai_priceyak_order_monitor.py --scan 500 --untracked-hours 24
"""

import re
import time
import argparse
import logging

import requests
from notify import send
import cancel_request_draft

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

import config
PY_ACCOUNT_ID = config.PY_ACCOUNT_ID
PY_API_KEY = config.PY_API_KEY

# Failures that mean "fix the money", not "retry".
FUNDING_REASONS = {"insufficient_zma_balance", "payment_info_problem"}

# Failures that must never be retried.
#   item_not_supported   -- Amazon will never fulfil it; handled separately by
#                           ai_priceyak_blacklist_unsupported.py (blacklist the
#                           ASIN + end the listing).
#   order_probably_placed -- PriceYak could not confirm the result of its own
#                           attempt. The order may well be live on Amazon, so a
#                           retry risks buying the item TWICE. Always resolve
#                           this one by hand.
NO_RETRY_REASONS = {"item_not_supported", "order_probably_placed"}

# Failures that are about DELIVERY SPEED, not availability. PriceYak refused
# because the source's quoted ETA blew past retry_settings.sscf.handling_days_max
# for that order -- the item is perfectly buyable, it was just slow.
#
# Measured 2026-09-23 over the last 1200 orders: 11 occurrences, of which 8
# SELF-HEALED (state=success, not cancelled) once PriceYak's own advanced_retry
# re-quoted, 2 were cancelled and 1 was fulfilled externally. Re-triggering is
# therefore the correct action and these stay in the retry set -- the separate
# bucket exists so they are visible in the digest and so
# ai_alt_speed_recovery.py (airotate Step 0-ALT-S) has a signal to work from.
#
# These are NEVER blacklisted: ai_priceyak_blacklist_unsupported.py filters on
# failure_reason == "item_not_supported" before it does anything, so a reason in
# here is inert on that path. Keep it that way -- blacklisting a slow-but-
# available ASIN would throw away a sellable product.
SPEED_REASONS = {"max_delivery_days_exceeded"}


def py_login():
    r = requests.post(
        f"https://www.priceyak.com/v0/account/{PY_ACCOUNT_ID}/api_login",
        json={"api_key": PY_API_KEY}, timeout=30,
    )
    r.raise_for_status()
    return r.json()["token"]


def fetch_recent_orders(token, scan):
    headers = {"Authorization": "Bearer " + token, "Accept": "*/*"}
    orders, offset = [], 0
    while offset < scan:
        r = requests.get(
            f"https://www.priceyak.com/v0/account/{PY_ACCOUNT_ID}/orders",
            headers=headers, params={"count": 100, "offset": offset}, timeout=60,
        )
        r.raise_for_status()
        data = r.json().get("data", [])
        orders.extend(data)
        offset += len(data)
        if not data:
            break
    return orders[:scan]


def retry_order(token, order_id):
    """Trigger the source-marketplace order attempt.

    The endpoint REQUIRES a JSON body -- posting none returns HTTP 400. An empty
    body ({}) only re-queues the order (auto_place_time stays in the future);
    {"force": true} places it now. PriceYak stamps an idempotency key per
    attempt, so a duplicate call cannot produce a second Amazon order.
    """
    r = requests.post(
        f"https://www.priceyak.com/v0/account/{PY_ACCOUNT_ID}/orders/{order_id}/retry",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json", "Accept": "*/*"},
        json={"force": True}, timeout=30,
    )
    return r.status_code, r.text[:200]


def _notes(o):
    return ((o.get("frontend_details") or {}).get("orderNotes") or "")


def _handled(o):
    return (bool(o.get("marked_shipped"))
            or bool(o.get("fulfillment_tracking_number") or o.get("partner_tracking_number"))
            or o.get("state") == "fulfilled_externally")


# Comment conventions are STATUS notes, so the cancel word sits at the FRONT:
# "cancelled", "Cancelled out of stock", "buyer cancelled", "cancelled because
# canada", "requested cancellation". A bare `"cancel" in note` test also fired
# on any passing mention deep inside a long freeform note -- e.g. a manual
# fulfilment note recording that a DUPLICATE Amazon order was cancelled, which
# would make this (live) order look cancelled and silently drop it from
# stuck-order alerting. Anchor to the status position instead.
NOTE_STATUS_WINDOW = 40
_CANCEL_TOKEN = re.compile(r"\bcancell?ed\b|\bcanclled\b|\bcancell?ation\b", re.I)
# "lock" also matched "unlocked"/"locker"; require the actual word.
_LOCK_TOKEN = re.compile(r"\block(?:ed)?\b", re.I)


def note_says_cancelled(note):
    """True when the comment states a cancellation, not merely mentions one."""
    n = (note or "").strip()
    if not n:
        return False
    m = _CANCEL_TOKEN.search(n)
    return bool(m) and m.start() <= NOTE_STATUS_WINDOW


def _is_cancelled(o):
    return bool(o.get("cancelled")) or note_says_cancelled(_notes(o))


def _is_locked(o):
    return o.get("disable_ao") is True or bool(_LOCK_TOKEN.search(_notes(o)))


def _never_placed(o):
    """No order attempt was ever made at the source marketplace."""
    return not (o.get("zinc_order_id") or o.get("placed_time"))


def classify(orders, untracked_hours, now, waiting_hours=2.0, max_age_days=30.0,
             unsupported_days=7.0):
    """Sort orders into add_money / retry / waiting / stuck / unsupported / speed.

    "waiting" = never attempted at the source and not a failure -- PriceYak is
    sitting on it, sliding auto_place_time forward ~1h at a time. state is
    "created" or "skipped" with failure_reason "delayed"; note that "skipped" is
    NOT always cancelled and "delayed" on its own is usually transient, so the
    real signal is the missing zinc_order_id. These need the order attempt
    triggered (stuck-order SOP case a) and would otherwise stay invisible until
    they aged past --untracked-hours.

    "unsupported" = item_not_supported, young enough that the eBay sale is
    probably still alive. These are never retried (Amazon refuses the ASIN
    permanently) -- they are surfaced so an alternate source can be found
    before the order has to be cancelled.

    "speed" = max_delivery_days_exceeded. Disjoint from "retry" so the counts
    never double-count, but folded back into the retry set by main() because
    re-triggering is exactly what makes 8 of every 11 of these self-heal.

    Anything older than max_age_days is never actionable: retrying a year-old
    order buys real stock against an eBay order that closed long ago.
    """
    add_money, retry, waiting, stuck, unsupported, speed = [], [], [], [], [], []
    too_old = 0
    max_age_h = max_age_days * 24
    for o in orders:
        if _is_cancelled(o):
            continue
        age_h = (now - (o.get("created_time") or now)) / 3600.0
        reason = o.get("failure_reason")
        rec = {
            "id": o.get("id"), "buyer": o.get("buyer_username", ""),
            "ebay_order": o.get("destination_order_id", ""),
            "reason": reason, "age_h": age_h, "locked": _is_locked(o),
            "state": o.get("state"),
            "title": (((o.get("items") or [{}])[0].get("listing") or {}).get("title") or ""),
        }
        if o.get("state") == "failure":
            if reason in FUNDING_REASONS:
                add_money.append(rec)
            elif reason in NO_RETRY_REASONS:
                # Never retried. item_not_supported still gets surfaced while the
                # eBay sale is young enough to rescue from another retailer.
                if reason == "item_not_supported" and age_h <= unsupported_days * 24:
                    unsupported.append(rec)
                continue
            elif reason in SPEED_REASONS:
                # Still retried (see main); bucketed separately for visibility.
                if _is_locked(o):
                    continue
                elif age_h > max_age_h:
                    too_old += 1
                else:
                    speed.append(rec)
            elif _is_locked(o):
                continue  # locked: leave it (PriceYak won't retry it anyway)
            elif age_h > max_age_h:
                too_old += 1
            else:
                retry.append(rec)
        elif _handled(o):
            continue
        elif _never_placed(o) and age_h > waiting_hours:
            if age_h > max_age_h:
                too_old += 1
            elif not _is_locked(o):
                waiting.append(rec)
        elif age_h > untracked_hours:
            stuck.append(rec)
    if too_old:
        log.info(f"{too_old} failed/waiting order(s) older than {max_age_days:.0f}d ignored (never retry those).")
    return add_money, retry, waiting, stuck, unsupported, speed


def main():
    ap = argparse.ArgumentParser(description="Monitor PriceYak orders: failures, funding, untracked")
    ap.add_argument("--scan", type=int, default=300, help="Recent orders to scan (default 300)")
    ap.add_argument("--untracked-hours", type=float, default=24, help="Flag unshipped/untracked orders older than this (default 24)")
    ap.add_argument("--waiting-hours", type=float, default=2, help="Flag never-attempted orders older than this (default 2)")
    ap.add_argument("--max-age-days", type=float, default=30, help="Never retry/trigger orders older than this (default 30)")
    ap.add_argument("--unsupported-days", type=float, default=7, help="Report item_not_supported failures newer than this (default 7)")
    ap.add_argument("--retry", action="store_true", help="Actually retry eligible failures and trigger waiting orders")
    ap.add_argument("--max-retry", type=int, default=10, help="Cap retries per run (default 10)")
    ap.add_argument("--dry-run", action="store_true", help="With --retry, show what would retry without doing it")
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()

    now = time.time()
    token = py_login()
    orders = fetch_recent_orders(token, args.scan)
    log.info(f"Scanned {len(orders)} recent order(s).")

    add_money, retry, waiting, stuck, unsupported, speed = classify(
        orders, args.untracked_hours, now, args.waiting_hours, args.max_age_days,
        args.unsupported_days)
    log.info(f"add-money: {len(add_money)} | retry: {len(retry)} | waiting: {len(waiting)} "
             f"| stuck-untracked: {len(stuck)} | unsupported: {len(unsupported)} | speed: {len(speed)}")

    # Act if asked. Waiting orders were never attempted at the source, so
    # triggering them is the safer half -- do those first.
    # Speed failures are re-triggered too: PriceYak re-quotes on retry and that is
    # what resolves 8 of every 11 of them without anyone buying anything else.
    actionable = waiting + retry + speed
    retried = []
    if args.retry and actionable:
        for rec in actionable[: args.max_retry]:
            if args.dry_run:
                log.info(f"[DRY] would retry {rec['id']} ({rec['reason']})")
                retried.append((rec, "dry-run"))
            else:
                code, body = retry_order(token, rec["id"])
                log.info(f"retry {rec['id']} ({rec['reason']}) -> HTTP {code}: {body}")
                retried.append((rec, f"HTTP {code}"))

    # Orders the supplier still cannot fill after two days: write a "please cancel"
    # message for Randy to send. Draft only -- see cancel_request_draft.py.
    cancel_due = [r for r in retry if cancel_request_draft.due(r)]
    if not args.dry_run:
        for rec in cancel_due:
            try:
                path = cancel_request_draft.write(rec)
                if path:
                    log.info(f"cancel-request draft written: {path}")
            except OSError as e:
                log.warning(f"cancel-request draft for {rec['ebay_order']} not written ({e})")

    # Console report
    print("=" * 64)
    print(f"PRICEYAK ORDER MONITOR  (scanned {len(orders)})")
    print(f"  add-money (funding failures): {len(add_money)}")
    print(f"  retry candidates:             {len(retry)}")
    print(f"  waiting / never attempted:    {len(waiting)}")
    print(f"  stuck / untracked >{args.untracked_hours:.0f}h:        {len(stuck)}")
    print(f"  unsupported (need alt source): {len(unsupported)}")
    print(f"  speed (delivery window blown): {len(speed)}")
    print(f"  ask buyer to cancel (draft):   {len(cancel_due)}")
    for label, group in (("ADD MONEY", add_money), ("UNSUPPORTED", unsupported),
                         ("SPEED", speed), ("WAITING", waiting), ("RETRY", retry),
                         ("STUCK", stuck)):
        for r in group[:10]:
            print(f"    [{label}] {r['id']} buyer={r['buyer']} state={r.get('state')} "
                  f"reason={r['reason']} age={r['age_h']:.0f}h")
    print("=" * 64)

    if args.no_push:
        return

    # Push only when there's something actionable.
    if not (add_money or retry or waiting or stuck or unsupported or speed):
        log.info("No order problems; no push sent.")
        return

    lines, prio = [], "default"
    if add_money:
        prio = "high"
        lines.append(f"ADD MONEY: {len(add_money)} order(s) FAILED for insufficient PriceYak funds.")
    if unsupported:
        prio = "high"
        lines.append(f"UNSUPPORTED: {len(unsupported)} paid order(s) Amazon will never fill -- "
                     f"find an alternate source before cancelling "
                     f"(python ai_alt_source_fulfillment.py).")
        for r in unsupported[:8]:
            lines.append(f"  {r['id']} {r['buyer']} ebay={r['ebay_order']} ({r['age_h']:.0f}h)")
    if speed:
        lines.append(f"SPEED: {len(speed)} order(s) failed the delivery window "
                     f"(max_delivery_days_exceeded). "
                     f"{'Re-triggered' if (args.retry and not args.dry_run) else 'Need a re-trigger'} "
                     f"-- 8 of 11 self-heal that way; the rest need "
                     f"ai_alt_speed_recovery.py.")
        for r in speed[:8]:
            lines.append(f"  {r['id']} {r['buyer']} ebay={r['ebay_order']} ({r['age_h']:.0f}h)")
    if waiting:
        prio = "high"
        if args.retry and not args.dry_run:
            lines.append(f"TRIGGERED {len(waiting)} waiting order(s) never attempted at the source.")
        else:
            lines.append(f"WAITING: {len(waiting)} order(s) never attempted at the source -- trigger them.")
        for r in waiting[:8]:
            lines.append(f"  {r['id']} {r['buyer']} ({r.get('state')}/{r['reason']}, {r['age_h']:.0f}h)")
    if retry:
        if args.retry and not args.dry_run:
            ok = sum(1 for _, st in retried if st == "HTTP 200")
            lines.append(f"ACTED on {len(retried)} order(s) ({ok} accepted); {max(0, len(actionable) - args.max_retry)} over cap.")
        else:
            lines.append(f"RETRY: {len(retry)} order(s) failed (non-funding) and need a retry.")
        for r in retry[:8]:
            lines.append(f"  {r['id']} {r['buyer']} ({r['reason']})")
    if cancel_due:
        prio = "high"
        lines.append(f"ASK BUYER TO CANCEL: {len(cancel_due)} order(s) out of stock at the supplier for "
                     f"{cancel_request_draft.DRAFT_AFTER_HOURS}h+. A message is drafted (not sent) in "
                     f"{cancel_request_draft.DRAFT_DIR}. Do NOT cancel as out of stock -- that is a defect.")
        for r in cancel_due[:8]:
            lines.append(f"  ebay={r['ebay_order']} {r['buyer']} ({r['age_h']:.0f}h)")
    if stuck:
        lines.append(f"STUCK: {len(stuck)} order(s) >{args.untracked_hours:.0f}h with no tracking.")
        for r in stuck[:8]:
            lines.append(f"  {r['id']} {r['buyer']} age {r['age_h']:.0f}h")

    title = ("PriceYak: ADD MONEY (orders failing)" if add_money
             else f"PriceYak: {len(unsupported)} order(s) need an alternate source" if unsupported
             else "PriceYak: order never attempted" if waiting
             else "PriceYak: orders need attention")
    send(title, "\n".join(lines), priority=prio, tags="rotating_light" if add_money else "warning")


if __name__ == "__main__":
    main()

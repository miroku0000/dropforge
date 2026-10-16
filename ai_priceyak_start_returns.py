"""
For each new eBay return that needs a label, try to start a return on PriceYak
(Amazon "gift return"). If that fails (it usually does), open a PriceYak case
with reason "Returns -> Request a return label" so support will reply with the
return-shipping-label URL.

Script B (ai_ebay_upload_return_labels.py) handles the second half: detects
when the label URL is available on the PriceYak order page, downloads it, and
uploads it to the matching eBay return case.

State is stored in data/return_state.json so we don't act on a return twice.

Usage:
    python ai_priceyak_start_returns.py [--dry-run]
"""

import os
import sys
import json
import time
import requests
from datetime import datetime

from playwright.sync_api import sync_playwright

import ebay_utils
from playwright_browser import launch_ebay_browser
from priceyakblacklistadd import ACCOUNT_ID as PY_ACCOUNT_ID, API_KEY as PY_API_KEY, login as py_login

try:
    from notify import send as notify_send
except Exception:  # notify is optional
    def notify_send(title, message, priority="default", tags=None):
        return False

DATA_DIR = os.path.join("d:\\", "zikprocessor", "data")
STATE_FILE = os.path.join(DATA_DIR, "return_state.json")

POST_ORDER_BASE = "https://api.ebay.com/post-order/v2"

# eBay return states we act on -- buyer has requested a return and the seller
# needs to provide a label / make a decision. RETURN_LABEL_PENDING is the
# same intent as ITEM_READY_TO_SHIP -- both mean "seller must provide a label".
ACTIONABLE_STATES = {"ITEM_READY_TO_SHIP", "RETURN_LABEL_PENDING"}

# PriceYak's "Start Gift Return" button is wrapped in `Blaze.If(isAdmin())` in
# their own frontend -- it is a staff-only control, and this account gets
# `HTTP 403 addax/gift_return not enabled on this account`. Attempting it just
# burns a request and writes a scary-looking `failed:` into state on every
# return. Flip this back on if PriceYak ever enables the feature for us.
GIFT_RETURN_ENABLED = False


# ----------------------------------------------------------------------------
# eBay Post-Order API
# ----------------------------------------------------------------------------
def ebay_headers():
    tok = ebay_utils.load_credentials()["token"]
    return {
        "Authorization": "TOKEN " + tok,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
    }


def get_returns(headers, limit=50, offset=0):
    """Fetch returns from eBay Post-Order, paginated."""
    out = []
    while True:
        r = requests.get(
            f"{POST_ORDER_BASE}/return/search?limit={limit}&offset={offset}",
            headers=headers,
            timeout=60,
        )
        r.raise_for_status()
        d = r.json()
        members = d.get("members", []) or []
        out.extend(members)
        po = d.get("paginationOutput") or {}
        total = int(po.get("totalEntries") or 0)
        offset += limit
        if offset >= total or not members:
            break
    return out


def get_transaction_id(headers, return_id):
    """eBay transactionId for a return, or None.

    `return/search` does not carry itemDetail, so this needs the detail call.
    It is the only reliable join to PriceYak: transactionId is exactly the
    PriceYak order's `destination_order_id` (verified on 8/8 live returns).
    """
    try:
        r = requests.get(f"{POST_ORDER_BASE}/return/{return_id}", headers=headers, timeout=60)
        if not r.ok:
            return None
        return ((r.json().get("detail") or {}).get("itemDetail") or {}).get("transactionId")
    except Exception:
        return None


# ----------------------------------------------------------------------------
# PriceYak helpers
# ----------------------------------------------------------------------------
def py_browser_fetch(page, method, path, body=None, limit=2000):
    """Call the PriceYak API from inside the logged-in browser session.

    The case endpoints are USER-scoped (`/v0/addax/...`, no `/account/<id>/`
    prefix) and answer 403 to the account api_login token -- only the session
    cookie the web app itself uses gets in. Mirrors the front end's
    `apiPostPromise(path, {data: body})`, whose helper puts `body` on the wire
    at the TOP level (it is a jQuery-style ajax option, not a wrapper key --
    same finding as priceyakblacklistadd.post_blacklist).

    Returns (status_code, response_text). `limit` truncates the body to keep
    error text short; pass limit=None when the body is data you need to parse,
    or long JSON comes back cut mid-string.
    """
    res = page.evaluate(
        """async ({method, path, body, limit}) => {
            const opts = {method: method, credentials: 'include',
                          headers: {'Content-Type': 'application/json'}};
            if (body !== null) { opts.body = JSON.stringify(body); }
            const r = await fetch(path, opts);
            const t = await r.text();
            return {status: r.status, body: (limit ? t.slice(0, limit) : t)};
        }""",
        {"method": method, "path": path, "body": body, "limit": limit},
    )
    return res["status"], res["body"]


def py_gift_return(page, py_order_id):
    """Try to initiate an Amazon gift return. Returns (success, message).

    The path takes the PRICEYAK order id (the UI's `data-ao-id`, 22 chars), NOT
    the 32-char zinc_order_id: the URL rule only matches PriceYak-shaped ids, so
    a zinc id never matched a route and every call came back as a bare HTML 404
    that looked like "the endpoint is gone". That single wrong id is why 0-RET-A
    failed on every return from 2026-06 to 2026-10.
    """
    status, text = py_browser_fetch(
        page,
        "POST",
        f"/v0/account/{PY_ACCOUNT_ID}/addax/orders/{py_order_id}/gift_return",
        {"status_only": False, "require_zinc": False},
    )
    if 200 <= status < 300:
        return True, "queued"
    return False, f"HTTP {status}: {text[:200]}"


def py_get_case_messages(page, zinc_order_id):
    """Existing case messages for an order, or None if we could not tell.

    An order with no case answers 200 with `messages: []`, so this is a cheap,
    reliable "is a case already open?" check -- including cases a human opened
    by hand, which our own state file knows nothing about.
    """
    status, text = py_browser_fetch(page, "GET",
                                    f"/v0/addax/orders/{zinc_order_id}/case", limit=None)
    if status != 200:
        return None
    try:
        return json.loads(text).get("messages") or []
    except Exception:
        return None


def py_open_case(page, zinc_order_id, message):
    """Open a case asking for a return label. Returns (success, message).

    This one takes the ZINC order id and has no `/account/<id>/` prefix -- the
    old code had both of those backwards relative to gift_return.
    """
    status, text = py_browser_fetch(
        page,
        "POST",
        f"/v0/addax/orders/{zinc_order_id}/case",
        {"reason": "return.request_label", "message": message},
    )
    if 200 <= status < 300:
        return True, "opened"
    return False, f"HTTP {status}: {text[:200]}"


def py_find_order_by_buyer(token, buyer_username):
    """Return list of PriceYak orders for a buyer (most-recent first if possible)."""
    h = {"Authorization": "Bearer " + token}
    r = requests.get(
        f"https://www.priceyak.com/v0/account/{PY_ACCOUNT_ID}/orders?buyer_username={buyer_username}&count=20",
        headers=h,
        timeout=60,
    )
    r.raise_for_status()
    return r.json().get("data", []) or []






# ----------------------------------------------------------------------------
# State
# ----------------------------------------------------------------------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        return json.load(open(STATE_FILE, "r", encoding="utf-8"))
    except Exception:
        return {}


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    json.dump(state, open(STATE_FILE, "w", encoding="utf-8"), indent=1)


def match_priceyak_order(orders, txn_id=None):
    """Pick the PriceYak order behind an eBay return. Returns (order, how).

    Preferred: exact `destination_order_id == eBay transactionId`. The old
    "most recent non-cancelled order for this buyer" heuristic silently picks
    the WRONG order for a repeat buyer, which means opening a case against the
    wrong order and mailing someone else's label -- so it is now only a
    last resort, and the caller records which one was used.
    """
    if not orders:
        return None, "no orders"
    candidates = [o for o in orders if not o.get("cancelled")]
    if not candidates:
        return None, "all orders cancelled"
    if txn_id:
        exact = [o for o in candidates if str(o.get("destination_order_id") or "") == str(txn_id)]
        if len(exact) == 1:
            return exact[0], "exact:transaction_id"
        if len(exact) > 1:
            return None, f"ambiguous: {len(exact)} orders share destination_order_id {txn_id}"
    candidates.sort(key=lambda o: o.get("created_time") or 0, reverse=True)
    return candidates[0], ("fallback:most_recent_for_buyer" if txn_id
                           else "fallback:most_recent_for_buyer (no transactionId)")


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def handled(rec):
    """True when a previous run actually got somewhere on this return.

    `attempted` alone is NOT enough: a run where both gift_return and the case
    POST failed used to set attempted=True and then never look at the return
    again, so a transient failure buried it forever. Only a queued gift return,
    an open case, or an external order means there is nothing left to do.
    """
    if not rec.get("attempted"):
        return bool(rec.get("external_order"))
    return bool(rec.get("case_opened")
                or rec.get("external_order")
                or str(rec.get("gift_return", "")).startswith("queued"))


def process_return(page, pt, eh, r, state, dry):
    rid = str(r.get("returnId"))
    buyer = r.get("buyerLoginName") or ""
    ebay_oid = r.get("orderId")
    print("")
    print(f"=== eBay return {rid}  buyer={buyer}  eBay orderId={ebay_oid} ===")

    txn_id = get_transaction_id(eh, rid)
    py_orders = py_find_order_by_buyer(pt, buyer) if buyer else []
    match, how = match_priceyak_order(py_orders, txn_id)
    if match:
        print(f"  match via {how} (eBay transactionId={txn_id})")
        if how.startswith("fallback") and len(py_orders) > 1:
            print(f"  WARNING: guessed among {len(py_orders)} orders for this buyer -- "
                  f"verify before trusting the label.")
    if not match:
        # No PriceYak order behind this eBay sale -> the item was sourced
        # externally (not fulfilled through PriceYak/Amazon). There is no
        # PriceYak return label to request, so we must NOT open a PriceYak
        # case or run gift_return. Flag it for manual handling and let
        # Script B skip it entirely.
        print(f"  EXTERNAL ORDER (no PriceYak order for buyer={buyer!r}): {how} -> manual label, skipping PriceYak.")
        state[rid] = {
            "ebay_return_id": rid,
            "ebay_order_id": ebay_oid,
            "buyer": buyer,
            "attempted": False,
            "external_order": True,
            "needs_manual_label": True,
            "case_opened": False,
            "error": f"no_priceyak_order ({how})",
            "updated": datetime.now().isoformat(timespec="seconds"),
        }
        return

    py_oid = match.get("id")
    zinc_oid = match.get("zinc_order_id")
    py_dest = match.get("destination_order_id")
    print(f"  matched PriceYak order id={py_oid} zinc={zinc_oid} dest_oid={py_dest}")

    rec = {
        "ebay_return_id": rid,
        "ebay_order_id": ebay_oid,
        "buyer": buyer,
        "priceyak_order_id": py_oid,
        "zinc_order_id": zinc_oid,
        "attempted": True,
        "case_opened": False,
        "matched_by": how,
        "ebay_transaction_id": txn_id,
        "updated": datetime.now().isoformat(timespec="seconds"),
    }

    # A case may already exist -- opened by an earlier run, or by hand. Ask
    # PriceYak instead of trusting our own state, so we never double-open.
    existing = py_get_case_messages(page, zinc_oid) if zinc_oid else None
    if existing:
        print(f"  case already open on PriceYak ({len(existing)} message(s)) -> nothing to do.")
        rec["gift_return"] = "skipped:case_already_open"
        rec["case_opened"] = True
        rec["case_status"] = "pre-existing"
        state[rid] = rec
        return

    ret_state = ((match.get("summary_state") or {}).get("return") or {}).get("state")
    if ret_state == "return_error":
        print(f"  PriceYak order already in return_error state -> case likely already open; skipping gift_return.")
        rec["gift_return"] = "skipped:already_return_error"
        rec["case_opened"] = True
        state[rid] = rec
        return

    if dry:
        if GIFT_RETURN_ENABLED:
            print(f"  [DRY RUN] would POST gift_return on priceyak_order_id={py_oid}")
        print(f"  [DRY RUN] would open a case on zinc_order_id={zinc_oid}")
        return

    # 1) Try gift return (normally skipped -- see GIFT_RETURN_ENABLED)
    if GIFT_RETURN_ENABLED:
        ok, msg = py_gift_return(page, py_oid)
        print(f"  gift_return -> ok={ok} msg={msg}")
        rec["gift_return"] = "queued" if ok else f"failed: {msg}"
    else:
        ok = False
        print("  gift_return skipped (admin-only on PriceYak; 403 for this account)")
        rec["gift_return"] = "skipped:not_enabled_on_account"

    # 2) If gift_return errored synchronously, open a case for a return label
    if not ok:
        cm = (
            "Auto-generated request from seller's automation. The Amazon return "
            "could not be initiated automatically. Please reply with a return "
            "shipping label for this order. Thanks!"
        )
        cok, cmsg = py_open_case(page, zinc_oid, cm)
        print(f"  open_case -> ok={cok} msg={cmsg}")
        rec["case_opened"] = cok
        rec["case_status"] = "opened" if cok else f"failed: {cmsg}"
        # Phone-notify on each case action so the user knows returns are
        # being handled -- opened cases (good news) and failed opens (needs
        # manual attention).
        if cok:
            notify_send(
                f"PriceYak case opened for {buyer}'s return",
                f"eBay return {rid} (order {ebay_oid}) -- asked support for a "
                f"return label. PriceYak order {py_oid}.",
                priority="default",
                tags="package",
            )
        else:
            notify_send(
                f"PriceYak case FAILED to open for {buyer}",
                f"eBay return {rid} (order {ebay_oid}) -- couldn't open a PriceYak "
                f"case: {cmsg[:200]}. Handle manually.",
                priority="high",
                tags="warning",
            )

    state[rid] = rec


def main():
    dry = "--dry-run" in sys.argv
    state = load_state()
    eh = ebay_headers()
    pt = py_login(PY_ACCOUNT_ID, PY_API_KEY)

    returns = get_returns(eh)
    print(f"eBay returns total: {len(returns)}")
    actionable = [r for r in returns if r.get("state") in ACTIONABLE_STATES]
    print(f"actionable (state in {sorted(ACTIONABLE_STATES)}): {len(actionable)}")

    todo = [r for r in actionable if not handled(state.get(str(r.get("returnId")), {}))]
    print(f"needing work (not already queued/cased): {len(todo)}")
    if not todo:
        print("Nothing to do.")
        return

    # Both write endpoints are reached through the logged-in web session: the
    # case route is user-scoped and 403s the account token, and using one auth
    # path for both keeps this identical to what the UI does.
    with sync_playwright() as p:
        context = launch_ebay_browser(p)
        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.goto(f"https://www.priceyak.com/stores/{PY_ACCOUNT_ID}/orders",
                      wait_until="load", timeout=60000)
            page.wait_for_timeout(3000)
            if "/login" in page.url or "signin" in page.url.lower():
                raise RuntimeError(f"PriceYak session is not logged in (at {page.url}). "
                                   "Log in once in the persistent profile and re-run.")
            for r in todo:
                try:
                    process_return(page, pt, eh, r, state, dry)
                except Exception as e:
                    print(f"  ERROR on return {r.get('returnId')}: {e}")
                # be gentle with the PriceYak API
                time.sleep(0.5)
        finally:
            context.close()

    if not dry:
        save_state(state)
    print("")
    print(f"Processed {len(todo)} return(s) needing work. State -> {STATE_FILE}")


if __name__ == "__main__":
    main()

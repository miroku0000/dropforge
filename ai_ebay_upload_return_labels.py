"""
Script B: For each tracked return that still owes eBay a label, read the
PriceYak support case over its API, take the support-supplied return-label URL,
download the PDF, and upload it to the eBay return case as a UPS return
shipping label.

Reads the case through `GET /v0/addax/orders/{zinc_order_id}/case`, which hands
back structured messages (`extra.label_url`, `extra.tracking_number`,
`extra.return_by_date`) instead of the rendered order page. The old approach
loaded the page and regexed the visible text, which broke silently the moment
Zinc moved labels to a new host -- and cost a 7-second render wait per return.
One navigation now serves every return in the run.

Reads/writes state in data/return_state.json (populated by Script A,
ai_priceyak_start_returns.py).

Usage:
    python ai_ebay_upload_return_labels.py [--dry-run]
"""

import os
import re
import sys
import json
import base64
from datetime import datetime

import requests
from playwright.sync_api import sync_playwright
from playwright_browser import launch_ebay_browser

import ebay_utils
import return_label_address as addrgate
from ai_priceyak_start_returns import py_browser_fetch

try:
    from notify import send as notify_send
except Exception:  # notify is optional
    def notify_send(title, message, priority="default", tags=None):
        return False

import config
ACCOUNT_ID = config.PY_ACCOUNT_ID
DATA_DIR = os.path.join("d:\\", "zikprocessor", "data")
STATE_FILE = os.path.join(DATA_DIR, "return_state.json")
LABELS_DIR = os.path.join(DATA_DIR, "return_labels")

POST_ORDER_BASE = "https://api.ebay.com/post-order/v2"

# Only a fallback now: the label normally arrives as `extra.label_url` on the
# case message. Older support replies pasted the URL into the message text and
# nothing else, so scan the body too. Two hosts seen in the wild -- the older
# coyotedownloads S3 bucket and (2026-10-15) objects.zincapi.com.
LABEL_URL_RE = re.compile(
    r"https?://(?:coyotedownloads\.s3\.amazonaws\.com|objects\.zincapi\.com)/\S+?\.pdf[^\s]*"
)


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


# ----------------------------------------------------------------------------
# Read the label out of the PriceYak support case
# ----------------------------------------------------------------------------
def resolve_zinc_order_id(page, py_order_id):
    """Look up an order's zinc_order_id (older state records predate the field)."""
    status, text = py_browser_fetch(page, "GET",
                                    f"/v0/account/{ACCOUNT_ID}/orders/{py_order_id}", limit=None)
    if status != 200:
        return None
    try:
        return json.loads(text).get("zinc_order_id")
    except Exception:
        return None


def label_from_case(page, zinc_order_id):
    """(info, reason). info is {label_url, tracking, return_by} or None.

    Zinc's reply carries the label as structured data, so there is no rendering
    or regexing in the happy path -- and `tracking_number` comes along free,
    which eBay accepts on the label submission.
    """
    status, text = py_browser_fetch(page, "GET",
                                    f"/v0/addax/orders/{zinc_order_id}/case", limit=None)
    if status != 200:
        return None, f"case lookup HTTP {status}: {text[:120]}"
    try:
        messages = json.loads(text).get("messages") or []
    except Exception as e:
        return None, f"case lookup returned unparseable body: {e}"
    if not messages:
        return None, "no case opened on PriceYak yet"

    for m in sorted(messages, key=lambda m: m.get("created_time") or 0, reverse=True):
        extra = m.get("extra") or {}
        url = extra.get("label_url")
        if not url:
            hit = LABEL_URL_RE.search(m.get("message") or "")
            url = hit.group(0) if hit else None
        if url:
            return {
                "label_url": url,
                "tracking": extra.get("tracking_number"),
                "return_by": extra.get("return_by_date"),
            }, "ok"
    return None, f"support has not sent a label yet ({len(messages)} case message(s))"


# ----------------------------------------------------------------------------
# Download PDF (the URL is presigned, no auth needed)
# ----------------------------------------------------------------------------
def download_pdf(url, dest):
    r = requests.get(url, timeout=120, stream=True)
    r.raise_for_status()
    with open(dest, "wb") as f:
        for chunk in r.iter_content(64 * 1024):
            f.write(chunk)
    sz = os.path.getsize(dest)
    head = open(dest, "rb").read(8)
    if not head.startswith(b"%PDF"):
        raise RuntimeError(f"download is not a PDF (first 8 bytes: {head!r})")
    return sz


# ----------------------------------------------------------------------------
# Upload to eBay Post-Order API
#
# Endpoints (eBay Post-Order Return API):
#   POST /post-order/v2/return/{returnId}/file/upload          -> fileId
#   POST /post-order/v2/return/{returnId}/add_shipping_label   -> show it to buyer
#
# NOT `decide`: that call's decision enum is only APPROVE / DECLINE /
# OFFER_PARTIAL_REFUND / PROVIDE_RMA -- there is no PROVIDE_LABEL, which is why
# it answered 400 errorId 1616 "Invalid Input". eBay's documented flow for a
# seller-supplied label is upload the file, then add_shipping_label with
# labelAction=UPLOAD_LABEL and the fileId from step 1.
# ----------------------------------------------------------------------------
def ebay_upload_label_to_return(return_id, pdf_path, carrier="UPS", tracking=None):
    tok = ebay_utils.load_credentials()["token"]
    auth = {"Authorization": "TOKEN " + tok, "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}

    # 1) Upload the file. This endpoint is JSON + base64, NOT multipart: a
    #    multipart body is rejected with 415 / errorId 2005 ("Unsupported or not
    #    specified media type") before any validation runs. Verified against the
    #    live API -- the required fields are `data` (base64 bytes), `fileName`
    #    and `filePurpose`; the old `fileType: RETURN_LABEL` field does not exist.
    #    eBay sniffs the decoded bytes, so bad data fails with 1630 "File format
    #    is not supported" rather than a media-type error.
    with open(pdf_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    h_upload = dict(auth)
    h_upload["Content-Type"] = "application/json"
    h_upload["Accept"] = "application/json"
    r1 = requests.post(
        f"{POST_ORDER_BASE}/return/{return_id}/file/upload",
        headers=h_upload,
        json={
            "data": b64,
            "fileName": os.path.basename(pdf_path),
            "filePurpose": "LABEL_RELATED",
            "fileFormat": "PDF",
        },
        timeout=120,
    )
    if not r1.ok:
        return False, f"file/upload {r1.status_code}: {r1.text[:400]}"
    try:
        up = r1.json()
    except Exception:
        return False, f"file/upload non-JSON response: {r1.text[:400]}"
    file_id = up.get("fileId") or up.get("id") or (up.get("fileReferenceId"))
    if not file_id:
        return False, f"file/upload returned no fileId: {up}"

    # 2) Make the uploaded file available to the buyer as the return label.
    #    PriceYak/Zinc returns Amazon return labels, which are UPS Ground.
    #    trackingNumber is optional -- the label is a flat image, so we only
    #    send one when the caller managed to read it off the label.
    body = {
        "labelAction": "UPLOAD_LABEL",
        "fileId": file_id,
        "carrierEnum": carrier,
    }
    if tracking:
        body["trackingNumber"] = tracking
    h_json = dict(auth)
    h_json["Content-Type"] = "application/json"
    h_json["Accept"] = "application/json"
    r2 = requests.post(
        f"{POST_ORDER_BASE}/return/{return_id}/add_shipping_label",
        headers=h_json,
        json=body,
        timeout=120,
    )
    if not r2.ok:
        return False, f"add_shipping_label {r2.status_code}: {r2.text[:400]} | file_id={file_id}"
    return True, f"label provided (fileId={file_id}, carrier={carrier})"


# ----------------------------------------------------------------------------
# Ask eBay whether a label is still owed
#
# Our own `case_opened` flag is unreliable: a case opened by hand on PriceYak
# never sets it, so those returns were skipped forever. eBay is the authority on
# whether we still owe a label. RETURN_LABEL_PENDING and ITEM_READY_TO_SHIP both
# mean "seller must provide a label", but ITEM_READY_TO_SHIP is ALSO the state
# right after a label was provided -- so a SELLER_PROVIDE_LABEL anywhere in the
# response history means we are done (including a label a human uploaded).
# ----------------------------------------------------------------------------
LABEL_PENDING_STATES = {"RETURN_LABEL_PENDING", "ITEM_READY_TO_SHIP"}

# How close to eBay's seller deadline we start shouting. A return that runs out
# the clock gets escalated by the buyer and counts against seller metrics --
# return 5328692079 did exactly that on 2026-09-15 while its case sat unanswered.
DEADLINE_ALERT_HOURS = 48


def ebay_return_needs_label(return_id):
    """(needs_label, reason, respond_by). needs_label is None when eBay could not be asked.

    `respond_by` is eBay's seller deadline (ISO string) when one is published.
    NOTE: `sellerResponseDue.activityDue` stays on SELLER_PROVIDE_LABEL even on
    returns we have already labelled, so it is NOT a usable "owes a label"
    signal -- the responseHistory check below is the authority, and the deadline
    is only ever acted on for returns this function says still need a label.
    """
    tok = ebay_utils.load_credentials()["token"]
    h = {"Authorization": "TOKEN " + tok,
         "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
         "Accept": "application/json"}
    try:
        r = requests.get(f"{POST_ORDER_BASE}/return/{return_id}", headers=h, timeout=60)
    except Exception as e:
        return None, f"eBay lookup failed: {e}", None
    if not r.ok:
        return None, f"eBay lookup {r.status_code}: {r.text[:160]}", None
    try:
        body = r.json()
        hist = ((body.get("detail") or {}).get("responseHistory")) or []
    except Exception as e:
        return None, f"eBay lookup returned unparseable body: {e}", None
    respond_by = (((body.get("summary") or {}).get("sellerResponseDue") or {})
                  .get("respondByDate") or {}).get("value")
    if not hist:
        return None, "eBay returned no response history", respond_by
    if any(e.get("activity") == "SELLER_PROVIDE_LABEL" for e in hist):
        return False, "label already provided to eBay", respond_by
    state = hist[-1].get("toState")
    if state not in LABEL_PENDING_STATES:
        return False, f"eBay state {state}, no label owed", respond_by
    return True, f"eBay state {state}", respond_by


def hours_until(iso_ts):
    """Hours from now until an eBay timestamp, or None if unparseable."""
    if not iso_ts:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return (datetime.strptime(iso_ts, fmt) - datetime.utcnow()).total_seconds() / 3600.0
        except ValueError:
            continue
    return None


def alert_if_deadline_near(rec, ebay_rid, reason):
    """Shout when a return still owes a label and eBay's clock is nearly up.

    Only ever called for returns ebay_return_needs_label() says still need one,
    so an already-labelled return can never trigger this.
    """
    hrs = hours_until(rec.get("respond_by"))
    if hrs is None or hrs > DEADLINE_ALERT_HOURS:
        return False
    when = "OVERDUE" if hrs < 0 else f"{hrs:.0f}h left"
    print(f"  *** DEADLINE {when} (respond by {rec.get('respond_by')}) -- alerting")
    notify_send(
        f"eBay return {ebay_rid} still needs a label -- {when}",
        f"{reason} Buyer {rec.get('buyer') or '?'}. eBay deadline "
        f"{rec.get('respond_by')}. Provide a label manually or the buyer can "
        f"escalate and it counts against seller metrics.",
        priority="high",
        tags="warning",
    )
    return True


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    dry = "--dry-run" in sys.argv
    os.makedirs(LABELS_DIR, exist_ok=True)
    state = load_state()

    # Externally-sourced orders have no PriceYak order behind them, so there is
    # no PriceYak label to fetch -- never touch those here. Script A flags them
    # with external_order/needs_manual_label.
    external = [r for r in state.values() if r.get("external_order")]
    if external:
        print(f"Skipping {len(external)} external order(s) (manual label needed): "
              + ", ".join(str(r.get("ebay_return_id")) for r in external))

    # NOTE: deliberately NOT filtered on `case_opened` -- see
    # ebay_return_needs_label(). eBay decides; our bookkeeping only records.
    pending = []
    for rec in state.values():
        if rec.get("label_uploaded") or rec.get("external_order"):
            continue
        rid = rec.get("ebay_return_id")
        if not rid:
            print(f"  [skip] state record has no ebay_return_id: {rec}")
            continue
        needs, why, respond_by = ebay_return_needs_label(rid)
        if respond_by:
            rec["respond_by"] = respond_by
        if needs is None:
            print(f"  [{rid}] cannot determine state, skipping: {why}")
            continue
        if not needs:
            print(f"  [{rid}] nothing to do: {why}")
            if why.startswith("label already provided"):
                # Someone (a human, or an earlier run) already satisfied eBay.
                # Record that so we stop re-checking it every run.
                rec["label_uploaded"] = True
                rec.setdefault("label_source", "provided outside this script")
            continue
        pending.append(rec)

    print(f"Returns to look for labels on: {len(pending)}")
    if not pending:
        # Still persist any "already provided" marks made above.
        if not dry:
            save_state(state)
        return

    with sync_playwright() as p:
        context = launch_ebay_browser(p)
        page = context.pages[0] if context.pages else context.new_page()
        try:
            # One navigation for the whole run: the in-page fetch has to be
            # same-origin, and nothing after this renders anything.
            page.goto(f"https://www.priceyak.com/stores/{ACCOUNT_ID}/orders",
                      wait_until="load", timeout=60000)
            page.wait_for_timeout(2000)
            if "/login" in page.url or "signin" in page.url.lower():
                raise RuntimeError(f"PriceYak session is not logged in (at {page.url}). "
                                   "Log in once in the persistent profile and re-run.")

            for rec in pending:
                py_oid = rec.get("priceyak_order_id")
                ebay_rid = rec.get("ebay_return_id")
                if not (py_oid and ebay_rid):
                    print(f"  [skip] state missing priceyak_order_id or ebay_return_id: {rec}")
                    continue
                print("")
                print(f"=== eBay return {ebay_rid}  pyak {py_oid} ===")

                zinc_oid = rec.get("zinc_order_id")
                if not zinc_oid:
                    zinc_oid = resolve_zinc_order_id(page, py_oid)
                    if zinc_oid:
                        rec["zinc_order_id"] = zinc_oid
                if not zinc_oid:
                    print(f"  [skip] no zinc_order_id for PriceYak order {py_oid}")
                    continue

                try:
                    info, why = label_from_case(page, zinc_oid)
                except Exception as e:
                    print(f"  case lookup failed: {e}")
                    continue
                if not info:
                    print(f"  {why}")
                    alert_if_deadline_near(rec, ebay_rid, f"PriceYak: {why}.")
                    continue

                label_url = info["label_url"]
                extras = []
                if info.get("tracking"):
                    extras.append(f"tracking={info['tracking']}")
                if info.get("return_by"):
                    extras.append(f"return_by={info['return_by']}")
                print(f"  label URL: {label_url[:110]}..." + ("  " + " ".join(extras) if extras else ""))

                pdf_path = os.path.join(LABELS_DIR, f"{ebay_rid}.pdf")
                if dry:
                    print(f"  [DRY RUN] would download to {pdf_path} and upload to eBay")
                    continue

                try:
                    sz = download_pdf(label_url, pdf_path)
                    print(f"  downloaded {sz} bytes -> {pdf_path}")
                except Exception as e:
                    print(f"  download failed: {e}")
                    rec["last_download_error"] = str(e)[:200]
                    continue

                # --- destination-address gate (CHANGE ORDER 2026-11-06-ADDRGATE) ---
                # Return 5330430979 shipped to a residential apartment, was never
                # delivered, and cost $91.07. Nothing reaches the buyer until the
                # SHIP TO block has been read off the label and checked.
                verdict, gdetail = addrgate.gate(ebay_rid, pdf_path)
                print("  " + addrgate.describe(verdict, gdetail))
                rec["address_check"] = {
                    "verdict": verdict,
                    "checked_at": gdetail.get("checked_at"),
                    "extracted": gdetail.get("extracted"),
                    "standardized": (gdetail.get("usps") or {}).get("standardized"),
                    "zip4": (gdetail.get("usps") or {}).get("zip4"),
                    "validator": "usps-zip-lookup + census-geocoder",
                    "destination_kind": gdetail.get("destination_kind"),
                    "note": gdetail.get("note"),
                }
                if verdict not in addrgate.PASSING:
                    print(f"  [ADDRGATE] UPLOAD BLOCKED ({verdict}) -- label quarantined, "
                          f"not sent to the buyer. Review before releasing.")
                    rec["label_blocked_by_address_gate"] = verdict
                    rec["label_blocked_at"] = datetime.now().isoformat(timespec="seconds")
                    # Unconditional: alert_if_deadline_near() only speaks when
                    # eBay's clock is nearly up, so on its own a block raised on
                    # day 1 of a 30-day window would sit silent. A held label is
                    # a same-day decision for Randy, not a deadline problem.
                    notify_send(
                        f"Return label BLOCKED ({verdict}) -- eBay return {ebay_rid}",
                        addrgate.describe(verdict, gdetail)
                        + f"  Buyer {rec.get('buyer') or '?'}. Label quarantined, NOT sent. "
                          "Review data/return_label_address_checks.json before releasing.",
                        priority="high",
                        tags="warning",
                    )
                    alert_if_deadline_near(
                        rec, ebay_rid,
                        f"Return label BLOCKED by address gate ({verdict}): "
                        f"{gdetail.get('note') or 'see return_label_address_checks.json'}")
                    continue
                rec.pop("label_blocked_by_address_gate", None)

                ok, msg = ebay_upload_label_to_return(ebay_rid, pdf_path,
                                                      tracking=info.get("tracking"))
                print(f"  eBay upload -> ok={ok}  msg={msg}")
                if ok:
                    rec["label_uploaded"] = True
                    rec["label_url"] = label_url
                    rec["label_pdf"] = pdf_path
                    if info.get("tracking"):
                        rec["label_tracking"] = info["tracking"]
                    if info.get("return_by"):
                        rec["return_by_date"] = info["return_by"]
                    rec["uploaded_at"] = datetime.now().isoformat(timespec="seconds")
                else:
                    rec["last_upload_error"] = msg
                    rec["last_upload_attempt"] = datetime.now().isoformat(timespec="seconds")
                    alert_if_deadline_near(rec, ebay_rid,
                                           f"Label found but eBay upload failed: {msg[:160]}.")
        finally:
            context.close()

    if not dry:
        save_state(state)
    print("\nDone.")


if __name__ == "__main__":
    main()

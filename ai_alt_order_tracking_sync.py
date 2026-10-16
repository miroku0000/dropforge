"""
Tracking sync for alternate-source orders  (airotate Step 0-ALT-B).

Once an alternate-source order (see ai_alt_source_fulfillment.py) actually
ships, the retailer emails a shipment confirmation. Today Randy reads that
email, copies the tracking number into eBay by hand, and writes a cost note on
the PriceYak order. This script does all three:

    1. read the order tickets in data/alt_orders/ that are marked PLACED
    2. find the shipment email in Gmail over IMAP (gmail_address /
       gmail_app_password from credentials.txt -- the SAME secrets
       ai_priceyak_return_case_followup.py already uses for SMTP)
    3. extract carrier + tracking number
    4. POST the tracking to eBay (Sell Fulfillment createShippingFulfillment)
       -> this is what clears the tracking-uploaded metric
    5. PUT the PriceYak order: cost note in the shape pnl_month.py parses, and
       (unverified, see alt_fulfill.mark_priceyak_external) the tracking number

TICKET LIFECYCLE
    DRY_RUN_INTENT  written by ai_alt_source_fulfillment.py. Ignored here.
    PLACED          you ordered it. Add these keys to the ticket by hand:
                        "status": "PLACED"
                        "alt_order_number": "112-1234567-1234567"
                        "alt_order_placed": "2026-09-23"
                        "alt_actual_cost": 171.43        (optional, defaults to
                                                          the ticket estimate)
    SHIPPED         this script found tracking and pushed it. Terminal.

Nothing here writes to eBay or PriceYak unless --live is passed. Without it
every call is printed as the exact request it would have made.

KNOWN GAP (measured 2026-09-23): the gmail_app_password in credentials.txt
authenticates for SMTP but Gmail rejects it for IMAP with
[AUTHENTICATIONFAILED]. Until IMAP is enabled and a fresh App Password is
minted, use --tracking CARRIER:NUMBER to supply the tracking by hand -- that
path is fully wired and still does the eBay + PriceYak push for you.

Usage:
    python ai_alt_order_tracking_sync.py                 # dry run over all PLACED tickets
    python ai_alt_order_tracking_sync.py --live          # actually push tracking
    python ai_alt_order_tracking_sync.py --days 14 --no-push
    python ai_alt_order_tracking_sync.py --tracking UPS:1Z999AA10123456784 --live
"""

import os
import re
import sys
import json
import email
import imaplib
import argparse
import logging
from email.header import decode_header
from datetime import datetime, timedelta, timezone

import config
import alt_fulfill
from ebay_limits import _load_token as load_ebay_token

try:
    from notify import send as notify_send
except Exception:
    def notify_send(title, message, priority="default", tags=None):
        return False

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

TICKET_DIR = os.path.join("..", "data", "alt_orders")
IMAP_HOST = "imap.gmail.com"

# Senders that ship things we might have bought. Used to narrow the IMAP
# search; the order number still has to appear in the message.
SHIP_SENDERS = {
    "ebay": ["ebay@ebay.com", "@ebay.com"],
    "homedepot": ["@homedepot.com", "@email.homedepot.com"],
    "newegg": ["@newegg.com", "@email.newegg.com"],
    "amazon_retail": ["shipment-tracking@amazon.com", "@amazon.com"],
}


# ------------------------------------------------------------------- tickets
def load_tickets(outdir, statuses=("PLACED",)):
    out = []
    if not os.path.isdir(outdir):
        return out
    for name in sorted(os.listdir(outdir)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(outdir, name)
        try:
            with open(path, encoding="utf-8") as f:
                t = json.load(f)
        except (OSError, ValueError) as e:
            log.warning("Unreadable ticket %s: %s", name, e)
            continue
        if (t.get("status") or "").upper() in statuses:
            out.append((path, t))
    return out


def save_ticket(path, ticket):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ticket, f, indent=2)


# ---------------------------------------------------------------------- IMAP
def gmail_creds():
    """(address, app_password) -- config reads them from credentials.txt."""
    return config.GMAIL_ADDRESS or None, config.GMAIL_APP_PASSWORD or None


def _decode(part):
    try:
        payload = part.get_payload(decode=True)
        if payload is None:
            return ""
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, "replace")
    except Exception:
        return ""


def message_text(msg):
    if not msg.is_multipart():
        return _decode(msg)
    chunks = []
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "text/html"):
            chunks.append(_decode(part))
    return "\n".join(chunks)


def _subject(msg):
    try:
        parts = decode_header(msg.get("Subject") or "")
        return "".join(p.decode(enc or "utf-8", "replace") if isinstance(p, bytes) else p
                       for p, enc in parts)
    except Exception:
        return msg.get("Subject") or ""


def find_shipment_email(imap, order_number, since_days=30):
    """Newest message mentioning `order_number`. Returns (subject, body) or None.

    Searched across ALL MAIL (Gmail's raw search is not available over plain
    IMAP TEXT search, so this is a body search restricted by date).
    """
    since = (datetime.now() - timedelta(days=since_days)).strftime("%d-%b-%Y")
    try:
        imap.select('"[Gmail]/All Mail"', readonly=True)
    except Exception:
        imap.select("INBOX", readonly=True)
    typ, data = imap.search(None, "SINCE", since, "TEXT", '"{}"'.format(order_number))
    if typ != "OK" or not data or not data[0]:
        return None
    ids = data[0].split()
    for mid in reversed(ids):                     # newest first
        typ, raw = imap.fetch(mid, "(RFC822)")
        if typ != "OK" or not raw or not raw[0]:
            continue
        msg = email.message_from_bytes(raw[0][1])
        body = message_text(msg)
        if order_number in body or order_number in _subject(msg):
            return _subject(msg), body
    return None


# ---------------------------------------------------------------------- main
def process(ticket, path, imap, ebay_token, py_token, since_days, live, manual=None):
    """Returns (outcome, detail). outcome in: shipped | no-email | no-tracking | error.

    `manual` is an optional (carrier, tracking) pair that bypasses the email
    hunt -- useful when the retailer shows tracking on its order page but never
    emails it, and the only way to exercise the push path while Gmail IMAP is
    unavailable.
    """
    num = (ticket.get("alt_order_number") or "").strip()
    if not num and not manual:
        return "error", "ticket is PLACED but has no alt_order_number"

    if manual:
        carrier, tracking = manual
        subject = "(supplied on the command line)"
    else:
        if imap is None:
            return "error", "no Gmail IMAP session and no --tracking override"
        found = find_shipment_email(imap, num, since_days)
        if not found:
            return "no-email", "no email mentioning {} in the last {}d".format(num, since_days)
        subject, body = found
        carrier, tracking = alt_fulfill.detect_carrier(body)
    if not tracking:
        return "no-tracking", "email found ({}) but no tracking number in it".format(subject[:48])

    qty = (ticket.get("buy_from") or {}).get("quantity") or 1
    code, resp = alt_fulfill.push_tracking_to_ebay(
        ebay_token, ticket["ebay_order_id"], ticket["ebay_line_item_id"],
        qty, carrier, tracking, live=live)
    log.info("  eBay createShippingFulfillment -> %s %s", code or "DRY", resp)
    if live and code not in (200, 201):
        return "error", "eBay rejected the tracking upload (HTTP {}): {}".format(code, resp)

    cost = ticket.get("alt_actual_cost")
    if cost is None:
        cost = (ticket.get("economics") or {}).get("landed_cost") or 0.0
    note = alt_fulfill.external_note((ticket.get("buy_from") or {}).get("source", "alt"), float(cost))
    pcode, presp = alt_fulfill.mark_priceyak_external(
        py_token, config.PY_ACCOUNT_ID, ticket["priceyak_order_id"], note,
        tracking=tracking, live=live)
    log.info("  PriceYak PUT -> %s %s", pcode or "DRY", presp)

    if live:
        ticket["status"] = "SHIPPED"
        ticket["tracking"] = {"carrier": carrier, "number": tracking,
                              "source_email": subject[:120],
                              "synced": datetime.now(timezone.utc).isoformat()}
        save_ticket(path, ticket)
    return "shipped", "{} {} (eBay HTTP {}, PriceYak HTTP {})".format(carrier, tracking, code, pcode)


def main():
    ap = argparse.ArgumentParser(description="Push alternate-source order tracking into eBay + PriceYak")
    ap.add_argument("--outdir", default=TICKET_DIR)
    ap.add_argument("--days", type=int, default=30, help="How far back to search Gmail (default 30)")
    ap.add_argument("--tracking", metavar="CARRIER:NUMBER",
                    help="Skip the email hunt and use this tracking for every PLACED ticket "
                         "(e.g. UPS:1Z999AA10123456784). Carrier must be a code eBay accepts.")
    ap.add_argument("--live", action="store_true", help="Actually POST/PUT. Default is a dry run.")
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()

    manual = None
    if args.tracking:
        if ":" not in args.tracking:
            sys.exit("--tracking wants CARRIER:NUMBER, e.g. UPS:1Z999AA10123456784")
        c, _, n = args.tracking.partition(":")
        manual = (c.strip().upper(), n.strip())

    tickets = load_tickets(args.outdir)
    if not tickets:
        print("No PLACED tickets in {}. Nothing to sync.".format(args.outdir))
        return

    ebay_token = load_ebay_token()
    py_token = None
    try:
        import ai_alt_source_fulfillment as drv
        py_token = drv.py_login()
    except Exception as e:
        log.warning("PriceYak login failed (%s) -- eBay push will still run.", e)

    # Gmail is only needed when we have to hunt for the tracking number.
    imap = None
    if not manual:
        addr, app_pw = gmail_creds()
        if not (addr and app_pw):
            sys.exit("Gmail IMAP needs gmail_address + gmail_app_password in credentials.txt "
                     "(the same pair ai_priceyak_return_case_followup.py uses), or pass "
                     "--tracking CARRIER:NUMBER. Nothing was done.")
        try:
            imap = imaplib.IMAP4_SSL(IMAP_HOST)
            imap.login(addr, app_pw.replace(" ", ""))
        except imaplib.IMAP4.error as e:
            # Measured 2026-09-23: the app password in credentials.txt authenticates
            # for SMTP but Gmail rejects it for IMAP ([AUTHENTICATIONFAILED]). Either
            # IMAP is switched off in Gmail settings or the app password predates a
            # password change. Fail with the fix, not a traceback.
            sys.exit("Gmail IMAP login failed for {}: {}\n"
                     "  Fix: enable IMAP (Gmail > Settings > Forwarding and POP/IMAP) and\n"
                     "  mint a fresh App Password, then update gmail_app_password in\n"
                     "  credentials.txt. Until then use --tracking CARRIER:NUMBER.\n"
                     "  Nothing was written.".format(addr, e))

    results = []
    try:
        for path, t in tickets:
            print("-" * 72)
            print("TICKET {}  order {} @ {}  ({})".format(
                os.path.basename(path), t.get("alt_order_number"),
                (t.get("buy_from") or {}).get("source"), "LIVE" if args.live else "DRY RUN"))
            try:
                outcome, detail = process(t, path, imap, ebay_token, py_token, args.days,
                                          args.live, manual)
            except Exception as e:
                outcome, detail = "error", str(e)
            print("  {}: {}".format(outcome.upper(), detail))
            results.append((t, outcome, detail))
    finally:
        try:
            if imap is not None:
                imap.logout()
        except Exception:
            pass

    shipped = [r for r in results if r[1] == "shipped"]
    errors = [r for r in results if r[1] == "error"]
    print("=" * 72)
    print("{} ticket(s): {} shipped, {} waiting, {} error(s).{}".format(
        len(results), len(shipped), len(results) - len(shipped) - len(errors), len(errors),
        "  (DRY RUN -- nothing was written)" if not args.live else ""))

    if args.no_push or not (shipped or errors):
        return
    lines = ["{} alt-source order(s) synced to eBay.".format(len(shipped))] if shipped else []
    for t, _, detail in shipped[:8]:
        lines.append("  {} -> {}".format(t.get("ebay_order_id"), detail))
    for t, _, detail in errors[:8]:
        lines.append("  ERROR {}: {}".format(t.get("ebay_order_id"), detail))
    notify_send("Alt-source tracking sync", "\n".join(lines),
                priority="high" if errors else "default",
                tags="rotating_light" if errors else "package")


if __name__ == "__main__":
    main()

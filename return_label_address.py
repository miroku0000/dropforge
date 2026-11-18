"""
Pre-upload destination-address gate for Amazon/PriceYak return labels.

WHY THIS EXISTS
---------------
eBay case 5389071110 (return 5330430979, buyer the_dream.store) cost $91.07 on
2026-11-06. The Amazon return label we uploaded on Oct 5 shipped to

    RETURNS DEPARTMENT / FITZGERALD MATTHIEU CARENAN
    3851 SW 160TH AVE APT 301 / MIRAMAR FL 33027

UPS never delivered it: "street number incorrect" (Oct 29), "unable to obtain a
correct address for the receiver" (Oct 30), Returned to Sender at Hebron KY
(Nov 3). eBay refunded the buyer and recovered the money from us.

READ THIS BEFORE TRUSTING THE GATE
----------------------------------
USPS considers that address VALID and deliverable, standardizing it to
`3851 SW 160TH AVE APT 301, MIRAMAR FL 33027-4690` with the apartment accepted.
So pure address validation would NOT have blocked that label. The signal that
distinguishes it from a good label is the DESTINATION TYPE: good Amazon return
labels go to an Amazon returns facility ("IND8 E4 AMAZON RETURNS, 710 S GIRLS
SCHOOL RD, INDIANAPOLIS IN"); that one went to a named individual at a
residential apartment. Both checks run; either can hold an upload.

PIPELINE
--------
    extract_ship_to(pdf)  -> OCR the SHIP TO block off the label image
    validate_address(...) -> USPS (authoritative) + Census (cross-check)
    classify_destination  -> returns facility vs residential/third party
    gate(return_id, pdf)  -> VALID | INVALID | RISK_REVIEW | UNVERIFIABLE

VERDICTS (fail loud; a check that did not run is never a pass)
    VALID         -> caller may upload
    INVALID       -> block; validator could not find/confirm the address
    RISK_REVIEW   -> hold; address is deliverable but the destination looks
                     like a residential/third-party address, not a returns hub
    UNVERIFIABLE  -> hold; extraction failed or no validator could be reached
"""

import os
import io
import re
import json
import zlib
import base64
import datetime

import requests

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
CHECKS_FILE = os.path.join(DATA_DIR, "return_label_address_checks.json")
QUARANTINE_DIR = os.path.join(DATA_DIR, "return_labels_quarantine")

# Local vision model on ruby. gemma3:4b is multimodal; gemma3:1b is NOT.
OLLAMA_HOSTS = ("http://100.82.16.65:11434", "http://localhost:11434")
VISION_MODEL = os.environ.get("ADDRGATE_VISION_MODEL", "gemma3:4b")

USPS_LOOKUP_URL = "https://tools.usps.com/zip-code-lookup.htm?byaddress"
CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
CDP_URL = "http://127.0.0.1:19222"

VERDICT_VALID = "VALID"
VERDICT_INVALID = "INVALID"
VERDICT_RISK = "RISK_REVIEW"
VERDICT_UNVERIFIABLE = "UNVERIFIABLE"
PASSING = (VERDICT_VALID,)

# Tokens that mark a destination as a carrier/marketplace returns facility
# rather than someone's home. Derived from known-good labels.
FACILITY_TOKENS = (
    "amazon returns", "amazon return", "amzn", "returns center", "return center",
    "fulfillment center", "distribution center", "returns processing",
    "ups returns", "fedex returns", "newgistics", "optoro", "happy returns",
    "returnly", "liquidity services", "inmar",
    # Carrier-operated returns hubs seen on real Amazon labels.
    "ups pl", "ups place", "ups scs", "fedex supply chain",
)
# A ZIP+4 ending -9998/-9997 is a USPS "unique"/bulk ZIP: always an
# organisation's own facility, never a dwelling.
FACILITY_ZIP4_RE = re.compile(r"-(9998|9997)\b")
# An Amazon fulfilment-centre code such as IND8, RIC2, ONT8 -- 3 letters + digit.
FC_CODE_RE = re.compile(r"\b[A-Z]{3}\d{1,2}\b")
RESIDENTIAL_TOKENS = ("apt", "apartment", "unit", "#", "ste", "suite", "trlr", "lot")


# --------------------------------------------------------------------------- #
#  Step 1 -- extraction
# --------------------------------------------------------------------------- #
def extract_label_images(pdf_path, min_pixels=200_000):
    """Yield PIL images embedded in the PDF, largest first.

    Amazon return-label PDFs put the whole label in one image XObject; the text
    layer holds only page chrome (verified: pdftotext returns the instructions
    and the RMA URL but never the SHIP TO block). Handles the two encodings
    observed in our archive: FlateDecode raw bitmaps and DCTDecode JPEG.
    """
    from PIL import Image

    blob = open(pdf_path, "rb").read()
    out = []
    for m in re.finditer(rb"/Subtype\s*/Image(.{0,500}?)stream\r?\n", blob, re.S):
        hdr, start = m.group(1), m.end()
        end = blob.find(b"endstream", start)
        if end < 0:
            continue
        raw = blob[start:end]
        wm = re.search(rb"/Width\s+(\d+)", hdr)
        hm = re.search(rb"/Height\s+(\d+)", hdr)
        if not (wm and hm):
            continue
        w, h = int(wm.group(1)), int(hm.group(1))
        if w * h < min_pixels:
            continue
        try:
            if b"DCTDecode" in hdr or raw[:3] == b"\xff\xd8\xff":
                img = Image.open(io.BytesIO(raw))
                img.load()
            else:
                data = zlib.decompress(raw)
                n = len(data) // (w * h)
                mode = {1: "L", 3: "RGB", 4: "CMYK"}.get(n)
                if not mode:
                    continue
                img = Image.frombytes(mode, (w, h), data[: w * h * n])
            out.append(img)
        except Exception:
            continue
    out.sort(key=lambda i: i.size[0] * i.size[1], reverse=True)
    return out


def _ollama_vision(img, prompt, timeout=420):
    """Run the local vision model over one image. Returns text, or None."""
    buf = io.BytesIO()
    img.convert("L").save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode()
    payload = {
        "model": VISION_MODEL,
        "prompt": prompt,
        "images": [b64],
        "stream": False,
        "options": {"temperature": 0},
    }
    for host in OLLAMA_HOSTS:
        try:
            r = requests.post(host + "/api/generate", json=payload, timeout=timeout)
            if r.status_code == 200:
                return r.json().get("response", "")
        except Exception:
            continue
    return None


SHIP_TO_PROMPT = (
    "Look at this image. Return strict JSON only, no commentary, with keys: "
    "is_shipping_label (true only if this is a parcel shipping label with a "
    'carrier barcode), has_ship_to (true only if a "SHIP TO:" block is '
    "actually printed), tracking (the carrier tracking number if printed, else "
    '""), name, company, street1, street2, city, state, zip. '
    'Read the address ONLY from the printed "SHIP TO:" block. If there is no '
    "such block, set has_ship_to false and leave every address field empty. "
    "Never guess or invent an address."
)

# Deliberately loose: OCR routinely reads the UPS "1Z" prefix as "12", so this
# only asserts "a carrier-tracking-shaped token is printed", not its exact form.
TRACKING_RE = re.compile(r"[0-9A-Z]{14,24}")

# Placeholder addresses a vision model falls back on when there is no real
# SHIP TO block. Observed on 5331596462.pdf (an Amazon shopping-page capture),
# which returns "John Doe / 123 Main St / Seattle WA" on every read -- the
# hallucination is stable, so read-agreement alone will not catch it.
PLACEHOLDER_RE = re.compile(
    r"\b(123 main|1234 main|john doe|jane doe|anytown|your name|recipient name|"
    r"123 any|sample street|example)\b", re.I)


def _norm_cmp(v):
    return re.sub(r"[^a-z0-9]", "", str(v or "").lower())


def _normalize_street1(addr):
    """Some labels print the whole destination on one line, and the model then
    returns city/state/zip inside street1. Trim it back to the street so the
    USPS form and `oneline` do not double up."""
    s1 = addr.get("street1", "")
    if "," in s1:
        head = s1.split(",")[0].strip()
        tail = s1[len(s1.split(",")[0]):]
        if head and re.search(r"\b[A-Z]{2}\b\s*\d{5}", tail) or (
                addr.get("city") and addr["city"].lower() in tail.lower()):
            addr["street1"] = head
    return addr


def _parse_json_blob(text):
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def extract_ship_to(pdf_path):
    """Extract the SHIP TO address from a label PDF.

    Returns (address_dict_or_None, method, note). Labels print rotated, so each
    candidate image is tried at 0/90/180/270 degrees until the model returns a
    block with a street and a state.
    """
    if not os.path.exists(pdf_path):
        return None, "none", f"pdf not found: {pdf_path}"
    try:
        imgs = extract_label_images(pdf_path)
    except Exception as e:
        return None, "none", f"image extraction failed: {e}"
    if not imgs:
        return None, "none", "no embedded label image found in PDF"

    method = f"ollama-vision:{VISION_MODEL}"
    saw_non_label = False
    for idx, img in enumerate(imgs[:2]):
        for rot in (-90, 0, 90, 180):
            cand = img.rotate(rot, expand=True) if rot else img
            raw = _ollama_vision(cand, SHIP_TO_PROMPT)
            if raw is None:
                return None, method, "vision model unreachable (Ollama down?)"
            got = _parse_json_blob(raw)
            if not got:
                continue
            # A vision model asked to find a SHIP TO block on a page that has
            # none will invent one (observed: 5331596462.pdf, an Amazon
            # shopping-page capture, yielded two different fake addresses on
            # two runs). Require the label markers before trusting anything.
            if not (got.get("is_shipping_label") and got.get("has_ship_to")):
                saw_non_label = True
                continue
            if not TRACKING_RE.search(str(got.get("tracking", "")).replace(" ", "")):
                saw_non_label = True
                continue
            if not (str(got.get("street1", "")).strip() and str(got.get("state", "")).strip()):
                continue

            # Second, independent read. Hallucinations are non-deterministic;
            # a real printed address reads the same twice.
            again = _parse_json_blob(_ollama_vision(cand, SHIP_TO_PROMPT)) or {}
            n1 = _norm_cmp(got.get("street1"))
            n2 = _norm_cmp(again.get("street1"))
            if not n2 or n1 != n2:
                return None, method, (
                    "two reads of the same image disagreed on street1 "
                    f"({got.get('street1')!r} vs {again.get('street1')!r}) -- refusing to trust OCR")

            out = {k: str(got.get(k, "") or "").strip() for k in
                   ("name", "company", "street1", "street2", "city", "state", "zip")}
            out = _normalize_street1(out)
            blob = " ".join(out.values())
            if PLACEHOLDER_RE.search(blob):
                return None, method, (
                    "model returned a placeholder address "
                    f"({out.get('street1')!r}) -- treating as no readable label")
            return out, method, f"image #{idx}, rotation {rot}, confirmed by a second read"
    if saw_non_label:
        return None, method, "image is not a shipping label with a SHIP TO block"
    return None, method, "model never produced a usable SHIP TO block"


# --------------------------------------------------------------------------- #
#  Step 2 -- validation
# --------------------------------------------------------------------------- #
def census_lookup(oneline, timeout=60):
    """Free, no-account US address match. Cross-check only -- it interpolates
    street-number ranges and ignores secondary units, so it is NOT sufficient
    on its own (it matches the Miramar address that UPS could not deliver)."""
    try:
        r = requests.get(CENSUS_URL, timeout=timeout, params={
            "address": oneline, "benchmark": "Public_AR_Current", "format": "json"})
        if r.status_code != 200:
            return {"ok": False, "error": f"HTTP {r.status_code}"}
        matches = r.json().get("result", {}).get("addressMatches", [])
        if not matches:
            return {"ok": True, "found": False, "matched": None}
        c = matches[0]
        return {"ok": True, "found": True, "matched": c.get("matchedAddress"),
                "components": c.get("addressComponents", {})}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def usps_lookup(street1, street2, city, state, page=None, timeout_ms=120000):
    """USPS ZIP Code Lookup by address -- the authoritative, no-cost reference.

    Driven through the existing Playwright profile over CDP; no account, no API
    key, no signup. `page` lets a caller reuse an open page; otherwise one is
    opened and closed here. Returns a dict with ok/found/standardized/zip4.
    """
    own_browser = page is None
    pw = browser = None
    try:
        if own_browser:
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            browser = pw.chromium.connect_over_cdp(CDP_URL)
            page = browser.contexts[0].new_page()

        # The form hides itself once results render, so navigate per lookup.
        page.goto(USPS_LOOKUP_URL, wait_until="domcontentloaded", timeout=timeout_ms)
        page.wait_for_timeout(5000)
        page.fill("#tAddress", street1)
        if page.locator("#tApt").count():
            page.fill("#tApt", street2 or "")
        page.fill("#tCity", city)
        if state:
            page.select_option("#tState", state.upper())
        page.click("#zip-by-address")
        page.wait_for_timeout(5000)

        # The results div renders "Loading..." first; reading through it used to
        # capture the spinner as the standardized address. Poll until it settles.
        text = ""
        for _ in range(12):
            if page.locator("#zipByAddressDiv").count():
                text = page.locator("#zipByAddressDiv").inner_text(timeout=10000)
            else:
                text = page.locator("body").inner_text()
            if text.strip() and "loading" not in text.strip().lower()[:40]:
                break
            page.wait_for_timeout(2000)
        if "loading" in text.strip().lower()[:40]:
            return {"ok": False, "error": "USPS results never settled (still Loading)"}
        lines = [x.strip() for x in text.splitlines() if x.strip()]
        blob = " | ".join(lines)

        low = blob.lower()
        if ("we could not find" in low or "address not found" in low
                or "could not be found" in low or not lines):
            return {"ok": True, "found": False, "raw": blob[:500]}

        zip4 = None
        zm = re.search(r"\b(\d{5})-(\d{4})\b", blob)
        if zm:
            zip4 = f"{zm.group(1)}-{zm.group(2)}"
        std = lines[0] if lines else ""
        std_city_state_zip = lines[1] if len(lines) > 1 else ""
        return {
            "ok": True, "found": True, "zip4": zip4,
            "standardized": std,
            "standardized_city_state_zip": std_city_state_zip,
            "raw": blob[:500],
            # USPS prints an apartment RANGE when a required unit is missing.
            "needs_secondary_unit": bool(re.search(r"\bAPT \(Range", blob, re.I)),
        }
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        if own_browser:
            try:
                if page:
                    page.close()
            except Exception:
                pass
            try:
                if pw:
                    pw.stop()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
#  Step 2b -- destination-type risk (the check that catches the Miramar case)
# --------------------------------------------------------------------------- #
def classify_destination(addr):
    """Is this a returns facility, or somebody's flat?

    Returns (kind, reason) where kind is 'facility' | 'residential' | 'unknown'.
    Good Amazon labels name a returns operation and often carry a fulfilment
    centre code. The label that cost us $91.07 named an individual at an
    apartment, which is what separates it from every good label we hold.
    """
    joined = " ".join(filter(None, [addr.get("name"), addr.get("company"),
                                    addr.get("street1"), addr.get("street2")]))
    low = joined.lower()
    for tok in FACILITY_TOKENS:
        if tok in low:
            return "facility", f"destination names a returns operation ({tok!r})"
    if FC_CODE_RE.search(joined.upper()) and "return" in low:
        return "facility", "destination carries a fulfilment-centre code"
    if FACILITY_ZIP4_RE.search(" ".join(filter(None, [addr.get("zip"), addr.get("street1"),
                                                      addr.get("street2")]))):
        return "facility", "destination uses a unique/bulk ZIP+4 (-9998/-9997), i.e. an org facility"
    unit = (addr.get("street2") or "")
    if any(t in unit.lower() for t in RESIDENTIAL_TOKENS) or re.search(
            r"\b(apt|unit|#)\s*\w+", (addr.get("street1") or ""), re.I):
        return "residential", "destination is a secondary unit (apartment/suite), not a facility"
    return "unknown", "destination does not look like a known returns facility"


# --------------------------------------------------------------------------- #
#  Step 3/4 -- the gate
# --------------------------------------------------------------------------- #
def _load_checks():
    if os.path.exists(CHECKS_FILE):
        try:
            with open(CHECKS_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_checks(d):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(CHECKS_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2, sort_keys=True)


def oneline(addr):
    bits = [addr.get("street1", "")]
    if addr.get("street2"):
        bits.append(addr["street2"])
    tail = " ".join(x for x in (addr.get("city"), addr.get("state"), addr.get("zip")) if x)
    return ", ".join(x for x in (", ".join(b for b in bits if b), tail) if x)


def check_address(addr, page=None):
    """Validate one extracted address. Returns (verdict, detail_dict)."""
    detail = {"extracted": addr, "oneline": oneline(addr)}

    usps = usps_lookup(addr.get("street1", ""), addr.get("street2", ""),
                       addr.get("city", ""), addr.get("state", ""), page=page)
    detail["usps"] = usps
    census = census_lookup(detail["oneline"])
    detail["census"] = census

    kind, why = classify_destination(addr)
    detail["destination_kind"] = kind
    detail["destination_reason"] = why

    if not usps.get("ok"):
        if census.get("ok") and census.get("found"):
            detail["note"] = "USPS unreachable; Census found the address but cannot confirm deliverability"
        return VERDICT_UNVERIFIABLE, detail
    if not usps.get("found"):
        detail["note"] = "USPS could not find the address"
        return VERDICT_INVALID, detail
    if usps.get("needs_secondary_unit"):
        detail["note"] = "USPS reports a required apartment/suite that the label does not specify"
        return VERDICT_INVALID, detail

    # Address is real and deliverable per USPS.
    if kind == "facility":
        return VERDICT_VALID, detail
    detail["note"] = ("address is USPS-deliverable but the destination is not a recognised "
                      "returns facility -- holding for review (this is the Miramar pattern)")
    return VERDICT_RISK, detail


def gate(return_id, pdf_path, page=None, quarantine=True):
    """Full gate for one label. Returns (verdict, detail). Never raises."""
    now = datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"
    try:
        addr, method, note = extract_ship_to(pdf_path)
        if not addr:
            verdict, detail = VERDICT_UNVERIFIABLE, {
                "extracted": None, "extraction_method": method, "extraction_note": note,
                "note": "could not read the SHIP TO block off the label"}
        else:
            verdict, detail = check_address(addr, page=page)
            detail["extraction_method"] = method
            detail["extraction_note"] = note
    except Exception as e:
        verdict = VERDICT_UNVERIFIABLE
        detail = {"note": f"gate crashed: {type(e).__name__}: {e}"}

    detail["verdict"] = verdict
    detail["checked_at"] = now
    detail["pdf"] = pdf_path
    detail["return_id"] = str(return_id)

    checks = _load_checks()
    checks[str(return_id)] = detail
    _save_checks(checks)

    if verdict not in PASSING and quarantine and os.path.exists(pdf_path):
        try:
            os.makedirs(QUARANTINE_DIR, exist_ok=True)
            import shutil
            dest = os.path.join(QUARANTINE_DIR, os.path.basename(pdf_path))
            shutil.copy2(pdf_path, dest)
            detail["quarantined_to"] = dest
            checks[str(return_id)] = detail
            _save_checks(checks)
        except Exception as e:
            detail["quarantine_error"] = str(e)[:200]
    return verdict, detail


def describe(verdict, detail):
    """One-line human summary for run output and the daily check-in."""
    a = detail.get("extracted") or {}
    who = " / ".join(x for x in (a.get("name"), a.get("company")) if x)
    where = detail.get("oneline") or "(address not extracted)"
    usps = detail.get("usps") or {}
    std = usps.get("standardized") or ""
    zip4 = usps.get("zip4") or ""
    bits = [f"[ADDRGATE][{verdict}] return {detail.get('return_id')}"]
    if who:
        bits.append(f"to={who}")
    bits.append(f"addr={where}")
    if std:
        bits.append(f"usps={std} {zip4}".strip())
    bits.append(f"dest_kind={detail.get('destination_kind')}")
    if detail.get("note"):
        bits.append(f"-- {detail['note']}")
    return " | ".join(bits)


def open_holds():
    """Every return currently blocked or held, for the daily check-in."""
    return {rid: d for rid, d in _load_checks().items()
            if d.get("verdict") not in PASSING and not d.get("cleared_by_human")}

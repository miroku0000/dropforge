"""
Static, reusable Amazon order placer. NO LLM anywhere in this file.

Given an ASIN and a ship-to address, verify the item, verify the price against
a hard guard, and (only with --execute) place the order. Default is DRY-RUN:
it reads and reports, and never touches the cart.

Built on amazon_session.py, which carries the Randy-approved session rules
(persistent profile over CDP, one tab, 3-8s pacing, one navigation attempt, and
mouse movement before clicks).

HUMAN CHECKPOINT BEHAVIOUR (Randy, 2026-12-17)
    Auto-clear is on unless --no-auto-clear is supplied. If still gated, poll
    until Randy clears it by hand. Once cleared it resumes the SAME order flow
    in the SAME session -- no restart, no re-login, no new tab. Polling is a
    read of the already-open tab (no navigation, no refresh), so waiting cannot
    deepen a soft block. --gate-timeout limits automatic actions only.
    Manual waiting continues until the challenge clears or the tab closes.

USAGE
    python amazon_order.py --asin B0FMKP6FLQ \
        --name "Test Name" --address "1 Test St" \
        --city Portland --state OR --zip 97217 \
        --qty 1 --max-price 63.27 --gift

    --review adds to cart and stops at verified checkout. Clean up afterwards.
    Only --execute can submit an order.

    --gate-timeout 1800   seconds allowed for automatic clearance (default 1800)
    --gate-poll 15        seconds between checkpoint polls (default 15)
    --json out.json       also write the result JSON to a file

EXIT CODES
    0 ok (dry-run completed, or order placed)
    1 stopped on a guard / verification failure
    2 bad usage or no session

OUTPUT
    A single JSON object on stdout after the human-readable log, with:
    status, asin, title, unit_price, qty, subtotal, order_id, order_total, eta.
"""
import argparse
import datetime
import json
import math
import os
import random
import re
import sys
import time
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout, sync_playwright

import amazon_session as S


# --------------------------------------------------------------- utilities
def ts():
    return datetime.datetime.utcnow().isoformat() + "Z"


def money(text):
    """'$39.98' / '39.98' -> 39.98 ; None when nothing parseable."""
    if not text:
        return None
    m = re.search(r"(\d[\d,]*\.\d{2})", str(text).replace(",", ""))
    if not m:
        m = re.search(r"(\d[\d,]*)", str(text).replace(",", ""))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def say(msg):
    print("   %s %s" % (ts(), msg), flush=True)


# ------------------------------------------------------- human checkpoint
# Only return a reason and mark a specific safe control. Never return page text,
# URLs, form values or challenge parameters. A checkout Continue is not a gate.
_GATE_JS = r"""() => {
    const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
    const clean = s => (s || '').replace(/\s+/g,' ').trim();
    const body = clean(document.body?.innerText);
    const path = location.pathname;
    const gatePath = /\/(?:checkpoint|validateCaptcha|captcha|robot-check)(?:\/|$)/i.test(path);
    const root = [...document.querySelectorAll('#checkpointForm,form[action*="checkpoint" i], [role=dialog],dialog')]
        .find(e => visible(e) && (e.matches('form') || /i am (?:a )?human|robot check|continue to (?:the )?site/i.test(e.innerText)));
    const text = clean(root?.innerText || body);
    const challenge = /robot check|enter the characters (?:you see|shown|below)|unusual traffic|automated access|automated requests|verify (?:that )?you(?:'re| are) (?:a )?human|not a robot|captcha/i;
    const hard = challenge.test(text) || challenge.test(document.title) ||
        [...document.querySelectorAll('#captchacharacters, img[src*="captcha" i], input[name="captcha"]')].some(visible);
    const human = /^i(?: am|'m) (?:a )?human[.!]?$/i;
    const interstitial = /(?:button below|click below) to continue|(?:click|press|select|tap) (?:the )?["\u201c\u201d]?continue(?: shopping)?["\u201c\u201d]? (?:button |below |to )|continue to (?:the )?(?:amazon|site)/i.test(text);
    const simple = text.length < 1200 &&
        !/sign in|payment method|gift options|shipping address|place (?:your )?order|added to (?:your )?cart|cart subtotal/i.test(text) && !document.querySelector(
        'input[type=password],input[type=email],#ap_email,#checkout-gift-options-panel,#placeOrder,#placeYourOrder,#sc-active-cart,#productTitle,input[name=placeYourOrder1]');
    if (!gatePath && !root && !hard && !interstitial && !simple && !/i am (?:a )?human/i.test(text)
        && !document.querySelector('[aria-label*="human" i],input[value*="human" i]')) return null;
    const controls = [...(root || document).querySelectorAll(
        'button,input[type=submit],input[type=button],input[type=checkbox],[role=checkbox],[role=button],label,a')].filter(visible);
    const name = e => clean(e.getAttribute('aria-label') ||
        (e.labels?.length && e.labels[0].innerText) || e.innerText || e.value);
    const box = controls.find(e => human.test(name(e)));
    const next = controls.find(e => /^continue(?: shopping| to (?:the )?(?:site|amazon(?:\.com)?))?$/i.test(name(e))
        && !/place.?order|placeYourOrder|submitOrder|buyNow/i.test([e.id,e.name,e.formAction,e.getAttribute('data-csa-c-slot-id')].join(' ')));
    const prompt = box || /\bi am (?:a )?human\b/i.test(text);
    if (!gatePath && !root && !hard && !prompt && !(simple && next &&
        (interstitial || /^continue shopping$/i.test(name(next)) && !/cart|checkout|signin|\/dp\//i.test(path)))) return null;
    let target = null;
    const input = box?.control || box;
    if (box && !input.checked && input.getAttribute('aria-checked') !== 'true') target = box;
    else if (root || gatePath || (simple && (prompt || interstitial || !hard))) target = next;
    if (target && !/place.?order|placeYourOrder|submitOrder|buyNow/i.test([target.id,target.name,target.formAction].join(' ')) &&
        !target.matches(':disabled,[aria-disabled=true]') &&
        !target.closest('#placeYourOrder,#submitOrderButtonId,#placeOrder') &&
        !target.form?.querySelector('input[type=password],#captchacharacters,input[name=placeYourOrder1]')) {
        document.querySelectorAll('[data-ao-clear]').forEach(e => e.removeAttribute('data-ao-clear'));
        target.setAttribute('data-ao-clear','1');
        return target === next ? 'continue' : 'human';
    }
    return 'manual';
}"""


def _gate(page):
    for frame in page.frames:
        if frame != page.main_frame:
            if frame.is_detached() or not frame.frame_element().is_visible():
                continue
        kind = frame.evaluate(_GATE_JS)
        if kind:
            # Detect third-party challenges but never click inside an unrelated frame.
            host = urlsplit(frame.url).hostname
            if host and host != "amazon.com" and not host.endswith(".amazon.com"):
                kind = "manual"
            return frame, kind
    return None


def wait_for_human(page, timeout_s, poll_s, auto_clear=True):
    """Bound automatic actions, never the time available for manual clearance."""
    deadline = time.monotonic() + timeout_s
    attempts = 0
    while True:
        try:
            gate = _gate(page)
            if not gate:
                status = S.classify(page)
                if status not in (S.GATE, S.DEAD):
                    say("checkpoint cleared, resuming the interrupted step")
                    return status
            if gate and auto_clear and attempts < 4 and time.monotonic() < deadline:
                frame, kind = gate
                if kind != "manual":
                    attempts += 1
                    say("WAITING checkpoint: %s attempt %d/4" % (kind, attempts))
                    target = frame.query_selector('[data-ao-clear="1"]')
                    if target:
                        target.hover(timeout=3000)
                        target.click(timeout=3000)
                    time.sleep(min(2, poll_s))
                    continue
        except PlaywrightError:
            if page.is_closed():
                raise
        say("WAITING for Randy to clear Amazon checkpoint, polling in %ss" % poll_s)
        time.sleep(poll_s)


def _checkpoint(page, status=None):
    """Return the new session status if interrupted, otherwise None."""
    try:
        if status != S.GATE and not _gate(page):
            return None
    except PlaywrightError:
        if page.is_closed():
            raise
        # A redirect may destroy the execution context during inspection.
        time.sleep(0.35)
        if not _gate(page):
            return None
    page._order_epoch = getattr(page, "_order_epoch", 0) + 1
    return wait_for_human(page, *getattr(page, "_order_gate", (1800, 15, True)))


def _guard(page):
    status = _checkpoint(page)
    if status == S.REAUTH:
        raise RuntimeError("Amazon requires sign-in")
    return status


def _read(page, probe):
    """Discard stale observations if a challenge replaced the page during a read."""
    for attempt in range(3):
        _guard(page)
        try:
            result = probe()
        except PlaywrightError:
            if not _guard(page):
                raise
        else:
            if not _guard(page):
                return result
    raise RuntimeError("page repeatedly interrupted during verification")


def _navigate(page, url, why, expected, navigate):
    for attempt in range(2):
        _guard(page)
        try:
            status = navigate(page, url, why=why)
        except PlaywrightError:
            status = S.DEAD
        cleared = _checkpoint(page, status)
        if not cleared or cleared == S.REAUTH:
            return cleared or status
        if expected in urlsplit(page.url).path:
            # A small page can still be valid. Require the normal product/cart
            # content checks below before allowing any purchase action.
            return S.OK if cleared == S.BLOCKED else cleared
        if not attempt:
            say("checkpoint redirected away from target, resuming navigation once")
    return S.BLOCKED


class _BeforePress(Exception):
    """Session hook interrupted before mouse down, so no press was sent."""


def _click(page, selector, why):
    def before_press():
        if _guard(page):
            raise _BeforePress

    for attempt in range(3):
        try:
            status = S.click(page, selector, why=why, before_press=before_press)
        except _BeforePress:
            if why == "place order":
                raise
            say("checkpoint cleared before press, locating control again")
            continue
        except Exception:
            _guard(page)
            raise
        cleared = _checkpoint(page, status)
        if cleared == S.BLOCKED and why == "add to cart":
            # Check the actual cart next, never replay an ambiguous add.
            return S.OK
        return cleared or status
    return S.DEAD


# ---------------------------------------------------------- product page
def _product_page(page, url, why):
    # Product images and ads can keep the load event pending after the buy box renders.
    S.pace("before " + why)
    _guard(page)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
    except PlaywrightTimeout:
        if "/checkpoint/" not in page.url:
            return S.BLOCKED
    S.pace("after " + why)
    return S.classify(page)


def read_pdp(page, asin):
    """Read title / price / availability off an open /dp/ page."""
    return page.evaluate(
        """(asin) => {
        const q = s => document.querySelector(s);
        // #availability carries a trailing inline JSON blob on the same line:
        // keep the human text, drop everything from the first '{'.
        const txt = s => { const e = q(s); if (!e) return null;
            let t = (e.textContent || '').split('\\n')[0];
            const b = t.indexOf('{'); if (b >= 0) t = t.slice(0, b);
            t = t.trim(); return t || null; };
        let price = null;
        for (const sel of ['#corePrice_feature_div .a-offscreen',
                           '#corePriceDisplay_desktop_feature_div .a-offscreen',
                           '#price_inside_buybox', '#priceblock_ourprice',
                           '#priceblock_dealprice', '.a-price .a-offscreen']) {
            const e = q(sel);
            if (e && e.textContent.trim()) { price = e.textContent.trim(); break; }
        }
        const body = document.body.innerText || '';
        return {
            title: txt('#productTitle'),
            price_text: price,
            availability: txt('#availability'),
            buybox: !!q('#add-to-cart-button'),
            asin_on_page: body.indexOf(asin) >= 0 ||
                          (document.documentElement.innerHTML.indexOf(asin) >= 0),
            qty_select: !!q('#quantity'),
            body_len: body.length
        };
    }""",
        asin,
    )


CART_URL = "https://www.amazon.com/gp/cart/view.html"
DIAG_DIR = os.environ.get("AMAZON_DIAG_DIR",
                          "D:/zikprocessor/data/amazon_order_diagnostics")

# Amazon's cart page renders TWO [data-asin] lists: the active cart
# (#sc-active-cart / form#activeCartViewForm, data-itemtype="active") and the
# Save for Later shelf (#sc-saved-cart, data-itemtype="saved"). A whole-page
# querySelectorAll('[data-asin]') returns both, which made the "cart
# contaminated" guard fire on 10 Save-for-Later items on 2026-12-17.
ACTIVE_CART_JS = """() => {
    const root = document.querySelector('#sc-active-cart')
              || document.querySelector('form#activeCartViewForm')
              || document.querySelector('#activeCartViewForm');
    const items = [];
    if (root) {
        root.querySelectorAll('[data-asin]').forEach(e => {
            const asin = e.getAttribute('data-asin');
            if (!asin) return;
            const it = e.getAttribute('data-itemtype');
            if (it && it !== 'active') return;
            const qe = e.querySelector('[name="quantity"], .sc-quantity-textfield, select.quantity');
            const n = parseInt(qe ? (qe.value || qe.textContent || '').trim() : '', 10);
            items.push({asin: asin, qty: isNaN(n) ? null : n});
        });
    }
    const body = document.body.innerText || '';
    const m = body.match(/Subtotal[^$]*\\$([\\d,]+\\.\\d{2})/);
    const cc = document.querySelector('#nav-cart-count');
    return {found_root: !!root, items: items, subtotal: m ? m[1] : null,
            nav_cart_count: cc ? cc.textContent.trim() : null};
}"""


def read_active_cart(page):
    """Active cart only. Save-for-Later rows are deliberately excluded."""
    return page.evaluate(ACTIVE_CART_JS)


# Controls that open checkout FROM the cart page. Clicking one of these is the
# supported route: GETting /gp/buy/spc/handlers/display.html directly returns an
# empty shell, because that endpoint expects the cart form's POST.
PTC_SELECTORS = (
    'input[name="proceedToRetailCheckout"]',
    'input[name="proceedToCheckout"]',
    '#sc-buy-box-ptc-button input',
    '[data-feature-id="proceed-to-checkout-action"] input',
    'a[href*="/gp/buy/spc"]',
)

CHECKOUT_STATE_JS = """() => {
    const q = s => document.querySelector(s);
    const body = (document.body.innerText || '');
    return {

        title: document.title,
        body_len: body.length,

        signin: !!q('#ap_password') || !!q('form[name="signIn"]')
                || /sign ?in/i.test(document.title),
        address: !!q('#delivery-addresses-section-header-id') || !!q('#address-book-entry-0') || !!q('#shipToThisAddressButton')
                 || /choose a shipping address|select a shipping address/i.test(body),
        place:   !!q('#placeYourOrder') || !!q('input[name="placeYourOrder1"]')
                 || !!q('#submitOrderButtonId'),
        order_total: /Order total/i.test(body)
    };
}"""


SHIPTO_JS = r"""(w) => {
    // An expanded list can contain hundreds of *unselected* addresses.
    const panel = document.querySelector('#checkout-delivery-address-panel');
    const summary = panel
        ? panel.querySelector('#checkout-deliveryAddressPanel') || panel
        : document.querySelector('#shipping-address, #ship-to-address, [data-testid="shipping-address"]');
    const clean = s => s.toLowerCase().replace(/[.,]/g,' ').replace(/\s+/g,' ').trim();
    const active = summary && summary.getClientRects().length &&
        !panel?.classList.contains('expanded') &&
        !summary.querySelector('input[type=radio], #delivery-addresses-section-header-id');
    const text = active ? ' ' + clean(summary.innerText) + ' ' : '';
    const has = s => text.includes(' ' + clean(s) + ' ');
    const zips = text.match(/\b\d{5}(?:-\d{4})?\b/g) || [];
    return {name:has(w.name), street:has(w.address), city:has(w.city),
            state:has(w.state), zip:zips.some(z => z === w.zip || z.startsWith(w.zip+'-'))};
}"""


def read_shipto(page, a):
    return page.evaluate(SHIPTO_JS, {"name": a.name, "address": a.address,
                                     "city": a.city, "state": a.state, "zip": a.zip})


def shipto_ok(m):
    return all(m.get(k) for k in ("name", "street", "city", "state", "zip"))


ADD_ADDRESS = (
    "#add-new-address-desktop-sasp-tango-link",
    'a[id^="add-new-address-"]', '#add-new-address-popover-link',
    '#add-new-address-button', '[data-testid*="add-address"]', 'a[href*="add-address"]',
    r':is(a,button,[role="button"],[role="link"]):text-matches("^(Add|Enter|Use) (a |an )?(new |different |another )?(delivery |shipping )?address$", "i")',
)
LIST_MARKERS = ('#delivery-addresses-section-header-id', 'input[name="destinationSubmissionUrl"]',
                '[id^="address-book-entry-"]') + ADD_ADDRESS
DELIVER = ('input[data-csa-c-slot-id="checkout-primary-continue-shipaddressselect"]',
           'input[data-csa-c-slot-id="checkout-secondary-continue-shipaddressselect"]',
           '#shipToThisAddressButton input', 'input[name="shipToThisAddress"]',
           'button:text-is("Deliver to this address")',
           'button:text-is("Use this address")', 'input[value="Use this address" i]',
           '[aria-label="Use this address" i]')


def _first(page, selectors):
    _guard(page)
    for sel in selectors:
        if page.query_selector(sel + ":visible"):
            return sel + ":visible"
    return None


def _wait_address(page, probe, seconds=20):
    deadline = time.monotonic() + seconds
    while True:
        if _guard(page):
            deadline = time.monotonic() + seconds
        epoch = getattr(page, "_order_epoch", 0)
        if page.query_selector('#ap_password:visible'):
            raise RuntimeError("address flow stopped at checkpoint or sign-in")
        try:
            result = probe()
        except PlaywrightError:
            if not _guard(page):
                raise
            deadline = time.monotonic() + seconds
            continue
        if _guard(page) or getattr(page, "_order_epoch", 0) != epoch:
            deadline = time.monotonic() + seconds
            continue
        if result:
            return result
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.35)


def _address_click(page, selector, why):
    status = _click(page, selector, why) if selector else S.DEAD
    if status in (S.GATE, S.REAUTH, S.DEAD):
        raise RuntimeError("address flow stopped at " + why)


def _open_address_list(page):
    def ready():
        return _first(page, ADDR_FIELDS["street"] + LIST_MARKERS)

    if not ready():
        change = _first(page, ('#change-delivery-link', '#addressChangeLinkId',
                               '#deliver-to-address-text'))
        if change:
            _address_click(page, change, "change shipping address")
    return _wait_address(page, ready)


def _target_row(page, a):
    _guard(page)
    # Match a single radio label, including collapsed rows behind Show more.
    return page.evaluate(r"""w => {
        const norm = s => ' ' + s.toLowerCase().replace(/[.,]/g,' ').replace(/\s+/g,' ').trim() + ' ';
        document.querySelectorAll('[data-ao-target]').forEach(e=>e.removeAttribute('data-ao-target'));
        for (const radio of document.querySelectorAll(
            'input[name="destinationSubmissionUrl"], [id^="address-book-entry-"] input[type=radio]')) {
            const row = radio.closest('label') || radio.closest('[id^="address-book-entry-"]');
            if (!row) continue;
            const t = norm(row.textContent);
            if (!t.includes(norm(w.address)) || !t.includes(norm(w.name)) ||
                !(t.replace(/-/g,' ').includes(norm(w.zip)) || t.includes(norm(w.zip)))) continue;
            row.setAttribute('data-ao-target','1');
            return {visible:!!row.getClientRects().length, selected:radio.checked};
        }
        return null;
    }""", dict(name=a.name, address=a.address, zip=a.zip))


def _deliver_row(page, a, row):
    if not row["visible"]:
        more = _first(page, ('a:has-text("Show more addresses")',
                             'button:has-text("Show more addresses")',
                             'span:text-is("Show more addresses")'))
        _address_click(page, more, "show saved addresses")
    if not row["selected"]:
        _address_click(page, '[data-ao-target] i.a-icon-radio:visible'
                       if page.query_selector('[data-ao-target] i.a-icon-radio:visible')
                       else '[data-ao-target]:visible', "select target address")
    if not _wait_address(page, lambda: (_target_row(page, a) or {}).get("selected"), 8):
        raise RuntimeError("target radio not selected")
    _address_click(page, _first(page, DELIVER), "deliver to selected address")
    return bool(_wait_address(page, lambda: shipto_ok(read_shipto(page, a))))


def try_select_address(page, a, gate_timeout, gate_poll, auto_clear=True):
    if not _open_address_list(page):
        raise RuntimeError("address list did not render")
    row = _target_row(page, a)
    if not row:
        say("address: no matching saved entry; opening new address form")
        return False
    if not _deliver_row(page, a, row):
        raise RuntimeError("saved address did not appear in checkout")
    return True


ADDR_FIELDS = {
    "name":   ("#address-ui-widgets-enterAddressFullName",
               'input[name="address-ui-widgets-enterAddressFullName"]',
               "#enterAddressFullName"),
    "street": ("#address-ui-widgets-enterAddressLine1",
               'input[name="address-ui-widgets-enterAddressLine1"]',
               "#enterAddressLine1"),
    "city":   ("#address-ui-widgets-enterAddressCity",
               'input[name="address-ui-widgets-enterAddressCity"]',
               "#enterAddressCity"),
    "zip":    ("#address-ui-widgets-enterAddressPostalCode",
               'input[name="address-ui-widgets-enterAddressPostalCode"]',
               "#enterAddressPostalCode"),
}


def _type_field(page, selectors, value, label):
    """Move the mouse to the field, click it, type, then read the value back."""
    sel = _first(page, selectors)
    if not sel:
        say("address form: no field for %s" % label)
        return False
    _address_click(page, sel, "focus %s field" % label)
    try:
        page.fill(sel, "")
        time.sleep(0.3)
        _guard(page)
        page.locator(sel).press_sequentially(str(value), delay=random.randint(40, 90))
        time.sleep(0.6)
        _guard(page)
        got = (page.input_value(sel) or "").strip()
    except Exception as e:
        say("address form: could not type %s :: %s" % (label, type(e).__name__))
        return False
    ok = _field_matches(label, got, value)
    say("address form: %-6s -> %r %s" % (label, "***" if label == "phone" else got, "OK" if ok else "MISMATCH"))
    return ok


def _field_matches(label, got, expected):
    if label == "phone":
        return re.sub(r"\D", "", got) == re.sub(r"\D", "", expected)
    return got.strip().casefold() == expected.strip().casefold()


STATE_SELECTORS = ("#address-ui-widgets-enterAddressStateOrRegion-dropdown-nativeId",
                   'select[name="address-ui-widgets-enterAddressStateOrRegion"]',
                   'select#address-ui-widgets-enterAddressStateOrRegion',
                   'input#address-ui-widgets-enterAddressStateOrRegion',
                   '#enterAddressStateOrRegion',
                   'input[name="address-ui-widgets-enterAddressStateOrRegion"]')
SUBMIT_ADDRESS = ("#address-ui-widgets-form-submit-button input",
                  "#address-ui-widgets-form-submit-button",
                  "#address-ui-widgets-enterAddressFormSubmitButton",
                  'button:text-is("Use this address")', 'input[value="Use this address" i]',
                  'a:text-is("Use this address")',
                  'span.a-button:has(span:text-is("Use this address")) input')
ORIGINAL = ('button:text-matches("Use (the )?(original|entered) address|Use address as entered", "i")',
            'input[type=submit][value*="original address" i]',
            'span.a-button:has(span:text-matches("Use (the )?(original|entered) address|Use address as entered", "i")) input',
            'label:has(input[type=radio]):has-text("original")',
            'label:has(input[type=radio]):has-text("as entered")',
            'label:has(input[type=radio]):has-text("address you entered")',
            'input[type=radio][aria-label*="original" i]',
            'label:has(input[type=radio]):has-text("you provided")',
            'label:has(input[type=radio]):has-text("you entered")')


def _original_choice(page):
    choice = _first(page, ORIGINAL)
    if choice:
        return choice
    # Some prompts have two identically labelled buttons. Use only a
    # single button in a card explicitly identifying the entered address.
    marked = page.evaluate(r"""() => {
        const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
        for (const card of document.querySelectorAll('.a-box,fieldset,[role=group],.a-section')) {
            const text = card.innerText || '';
            if (!visible(card) || !/original address|address (as |you )?(entered|provided)/i.test(text)
                || /suggested|recommended/i.test(text)) continue;
            const controls = [...card.querySelectorAll('button,a,input[type=submit],span.a-button')]
                .filter(e => visible(e) && /^use this address$/i.test((e.innerText || e.value || '').trim()));
            if (controls.length !== 1) continue;
            const el = controls[0].querySelector('input[type=submit]') || controls[0];
            el.setAttribute('data-ao-original','1');
            return true;
        }
        return false;
    }""")
    return '[data-ao-original="1"]:visible' if marked else None


def _state_field(page):
    _guard(page)
    for selector in STATE_SELECTORS:
        field = page.query_selector(selector)
        if field and (field.is_visible() or field.evaluate("e=>e.tagName==='SELECT'")):
            return field
    return None


def _fill_address_fields(page, a):
    fields = dict(ADDR_FIELDS)
    values = dict(name=a.name, street=a.address, zip=a.zip, city=a.city)
    phone = getattr(a, "phone", None) or os.getenv("AMAZON_ADDRESS_PHONE")
    if phone and _first(page, ("#address-ui-widgets-enterAddressPhoneNumber",)):
        fields["phone"] = ("#address-ui-widgets-enterAddressPhoneNumber",)
        values["phone"] = phone
    for key, value in values.items():
        if not _type_field(page, fields[key], value, key):
            return False

    state = _state_field(page)
    if not state:
        return False
    if state.evaluate("e=>e.tagName==='SELECT'"):
        # Amazon hides its native select behind a styled dropdown.
        state.select_option(value=a.state.upper(), force=True, timeout=4000)
    elif not _type_field(page, STATE_SELECTORS, a.state, "state"):
        return False
    page.wait_for_timeout(600)
    _guard(page)
    state = _state_field(page)
    if not state or state.input_value().strip().upper() != a.state.upper():
        say("address form: state read-back mismatch")
        return False
    say("address form: state %s OK" % a.state)
    # ZIP auto-completion may overwrite previously verified values.
    for key, value in values.items():
        sel = _first(page, fields[key])
        if not sel or not _field_matches(key, page.input_value(sel), value):
            say("address form: final %s read-back mismatch" % key)
            return False
    return True


def _after_address_submit(page, a):
    def outcome():
        original = _original_choice(page)
        if original:
            return "validation", original
        if shipto_ok(read_shipto(page, a)):
            return "verified", None
        if not _first(page, ADDR_FIELDS["street"]) and _first(page, DELIVER):
            row = _target_row(page, a)
            if row:
                return "list", row
        return None

    for attempt in range(2):
        kind, control = _wait_address(page, outcome, 25) or ("timeout", None)
        if kind == "verified":
            return True
        if kind == "list":
            return _deliver_row(page, a, control)
        if kind != "validation" or attempt:
            break
        radio = page.query_selector(control).evaluate(
            "e=>e.matches('input[type=radio]') || !!e.querySelector('input[type=radio]')")
        _address_click(page, control, "keep original address")
        say("address validation: chose entered/original address via %s" % control)
        if radio:
            if not page.eval_on_selector(control, "e=>e.checked || !!e.querySelector('input:checked')"):
                return False
            confirm = _first(page, SUBMIT_ADDRESS + ('button:text-is("Use selected address")',
                                                     'input[value="Use selected address" i]'))
            _address_click(page, confirm, "confirm original address")
        if not _wait_address(page, lambda: not page.query_selector(control), 10):
            return False
    say("address: checkout did not confirm the entered address; stopping")
    return False


def fill_address_form(page, a):
    """Open the delivery form, verify all fields, then require a selected ship-to."""
    if not _open_address_list(page):
        return False, "checkout_address_list_not_found"
    if not _first(page, ADDR_FIELDS["street"]):
        add = _wait_address(page, lambda: _first(page, ADD_ADDRESS))
        if not add:
            return False, "checkout_address_form_not_found"
        say("address form: opening via %s" % add)
        _address_click(page, add, "open add-address form")

    if not _wait_address(page, lambda: all(_first(page, group) for group in ADDR_FIELDS.values())
                         and _state_field(page)):
        return False, "checkout_address_form_not_found"
    for attempt in range(2):
        epoch = getattr(page, "_order_epoch", 0)
        if _fill_address_fields(page, a):
            break
        _guard(page)
        if attempt or epoch == getattr(page, "_order_epoch", 0):
            return False, "checkout_address_readback_failed"
        say("checkpoint interrupted address entry, refilling and verifying fields")
    submit = _first(page, SUBMIT_ADDRESS)
    if not submit:
        return False, "checkout_address_submit_not_found"
    _address_click(page, submit, "submit new address")
    if not _after_address_submit(page, a):
        return False, "checkout_address_validation_rejected"
    return True, None


CART_GIFT = ('#sc-buy-box-gift-checkbox', 'input[type=checkbox][name=isToBeGiftWrapped]',
             '#sc-active-cart input[type=checkbox][name*="gift" i]')
GIFT_PANEL = '#checkout-gift-options-panel'
GIFT_ITEM = ('input[id^="toggle-gift-item-checkbox-"], input[name^="includeReceipt."], '
             '#checkout-gift-options-panel input[type=checkbox][aria-label*="this item is a gift" i]')
GIFT_SAVE = re.compile(r"^(?:save (?:my |your )?gift options(?: (?:and|&) continue)?|"
                       r"continue (?:with gift options|to (?:payment|review|checkout)))$", re.I)
PLACE = re.compile(r"^place (?:your |my )?order$", re.I)


def _button(page, label, slot=None):
    """Use accessible names (including Amazon's aria-labelledby) and skip hidden clones."""
    controls = page.get_by_role("button", name=label)
    if slot:
        controls = controls.or_(page.locator(slot))
    for control in controls.all():
        if control.is_visible() and control.is_enabled():
            control.evaluate("e => e.setAttribute('data-ao-action', 'ready')")
            return '[data-ao-action="ready"]:visible'
    return None


def _action(page, label, slot=None):
    _guard(page)
    page.evaluate("""() => document.querySelectorAll('[data-ao-action]')
                  .forEach(e => e.removeAttribute('data-ao-action'))""")
    return _button(page, label, slot)


def _gift_save(page):
    save = _action(page, GIFT_SAVE, 'input[data-csa-c-slot-id$="-continue-giftselect"]')
    if save:
        return save
    # Generic labels are safe only inside the open gift editor.
    panel = page.locator(GIFT_PANEL + ".expanded:visible")
    if panel.count():
        return _button(panel, re.compile(r"^(save|continue|save (and|&) continue)$", re.I))
    return None


def _place_button(page):
    return _action(page, PLACE, 'input[name="placeYourOrder1"], #placeYourOrder input[type=submit], '
                   '#submitOrderButtonId input[type=submit], input#placeOrder, button#placeOrder, '
                   'input[data-csa-c-slot-id="checkout-place-your-order-button"]')


def _check_gift(page, box):
    _guard(page)
    if not box.is_checked():
        box.evaluate("e => e.setAttribute('data-ao-gift','1')")
        target = 'input[data-ao-gift="1"]'
        selector = _first(page, ('label:has(' + target + ') i.a-icon-checkbox',
                                 'label:has(' + target + ')', target))
        _address_click(page, selector, "enable gift receipt / hide prices")
        # Cart updates replace the checkbox node. Re-resolve its original locator.
        if not _wait_address(page, lambda: box.count() and box.is_checked(), 8):
            raise RuntimeError("gift checkbox did not stay checked")
        box.evaluate("e => e.removeAttribute('data-ao-gift')")


def _saved_gift(page):
    _guard(page)
    return page.evaluate(r"""() => {
        const panel = document.querySelector('#checkout-gift-options-panel');
        const text = panel && panel.getClientRects().length && !panel.classList.contains('expanded')
            ? panel.innerText : '';
        return /message:|gift receipt|prices (?:are )?hidden|this item is a gift/i.test(text)
            || [...document.querySelectorAll('a,button')].some(e => e.getClientRects().length &&
                /^change gift options$/i.test(e.innerText.trim()));
    }""")


def _finish_gift(page, requested, step):
    save = _gift_save(page)
    if not save and requested and not _saved_gift(page):
        edit = _first(page, ('a:text-is("Add gift options")', 'button:text-is("Add gift options")',
                             '[aria-label="Add gift options" i]'))
        if edit:
            _address_click(page, edit, "open gift options")
        save = _wait_address(page, lambda: _gift_save(page), 10)
        if not save:
            raise RuntimeError("gift editor unavailable and no saved gift")
    if not save:
        return
    if not requested:
        raise RuntimeError("unexpected gift editor without --gift")
    boxes = page.locator(GIFT_ITEM).or_(page.get_by_role(
        "checkbox", name=re.compile(r"^(?:this (?:item|order) is a gift|hide prices?|include (?:a )?gift receipt)\b", re.I)))
    active = [box for box in boxes.all() if box.is_visible()]
    if not active:
        raise RuntimeError("no gift receipt or hide-price checkbox")
    for box in active:
        _check_gift(page, box)
    if page.query_selector('input[id^="gift-wrap-checkbox-"]:checked, input[name^="wrap."]:checked'):
        raise RuntimeError("paid gift wrapping selected")
    # Keep Amazon's prefilled message and required sender. Never email a receipt.
    if page.get_by_role("checkbox", name=re.compile(r"email.*receipt|send.*email", re.I),
                        checked=True).count():
        raise RuntimeError("email delivery selected")
    if not all(box.is_checked() for box in active):
        raise RuntimeError("gift selection did not persist")
    step("gift_receipt", "checked; wrap off")
    _address_click(page, _gift_save(page), "save gift options")
    if not _wait_address(page, lambda: _saved_gift(page) and not _gift_save(page)):
        raise RuntimeError("gift save did not reach a confirmed summary")
    step("gift_saved")


def dump_diagnostics(page, tag):
    """Capture a screenshot only. Raw checkout HTML can contain hidden credentials."""
    base = os.path.join(DIAG_DIR, "%s_%s" % (tag, time.strftime("%Y%m%d_%H%M%S")))
    shot_path = base + ".png"
    try:
        os.makedirs(DIAG_DIR, exist_ok=True)
        page.screenshot(path=shot_path)
    except Exception as e:
        shot_path = "(failed: %s)" % type(e).__name__
    return {"screenshot": shot_path}


# ------------------------------------------------------------------ flow
def run(a):
    out = {
        "submission_attempted": False,
        "status": "unknown",
        "dry_run": not a.execute,
        "asin": a.asin,
        "qty": a.qty,
        "max_price": a.max_price,
        "gift": bool(a.gift),
        "ship_to": {
            "name": a.name,
            "address": a.address,
            "city": a.city,
            "state": a.state,
            "zip": a.zip,
        },
        "title": None,
        "unit_price": None,
        "subtotal": None,
        "order_id": None,
        "order_total": None,
        "eta": None,
        "started_utc": ts(),
        "steps": [],
    }

    def step(name, detail=""):
        out["steps"].append({"step": name, "utc": ts(), "detail": str(detail)[:200]})
        say("STEP %s %s" % (name, detail))

    def fail(status, why):
        out["status"] = status
        out["error"] = why
        out["finished_utc"] = ts()
        say("STOP (%s): %s" % (status, why))
        return out

    with sync_playwright() as p:
        # 1. attach to the persistent-profile Chrome -------------------------
        # Launches the shared-profile Chrome if it is not already running, and
        # reuses it untouched when it is. Visible window: Randy must be able to
        # press a human checkpoint himself.
        try:
            _br, ctx, page = S.ensure(
                p, a.port, profile_dir=a.profile, launch=not a.no_launch
            )
        except Exception as e:
            return fail("no_session", type(e).__name__)
        page._order_epoch = 0
        page._order_gate = (a.gate_timeout, a.gate_poll, not a.no_auto_clear)
        step("attach")
        st = S.classify(page)
        st = _checkpoint(page, st) or st
        if st == S.REAUTH or page.query_selector("#ap_password:visible"):
            return fail("reauth", "Amazon wants the password; Randy must sign in")

        # 2. product page ----------------------------------------------------
        url = "https://www.amazon.com/dp/%s" % a.asin
        st = _navigate(page, url, "product page", a.asin, _product_page)
        if st == S.REAUTH:
            return fail("reauth", "password prompt on the product page")
        if st != S.OK:
            return fail("blocked", "product page did not render (status %s)" % st)

        pdp = _read(page, lambda: read_pdp(page, a.asin))
        out["title"] = pdp.get("title")
        out["availability"] = (pdp.get("availability") or "").strip() or None
        unit = money(pdp.get("price_text"))
        out["unit_price"] = unit
        step(
            "read_pdp",
            "title=%r price=%s avail=%r"
            % (
                (pdp.get("title") or "")[:48],
                pdp.get("price_text"),
                out["availability"],
            ),
        )

        # 3. verifications ---------------------------------------------------
        if not pdp.get("asin_on_page"):
            return fail("wrong_item", "ASIN %s not present on the page" % a.asin)
        if not pdp.get("title"):
            return fail("blocked", "no product title -- page did not fully render")
        if unit is None:
            return fail("no_price", "could not read a price (item may be unavailable)")
        if not pdp.get("buybox"):
            return fail("no_buybox", "no Add to Cart button (no buyable offer)")
        avail = (out["availability"] or "").lower()
        if avail and ("unavailable" in avail or "out of stock" in avail):
            return fail("out_of_stock", "availability reads %r" % out["availability"])

        subtotal = round(unit * a.qty, 2)
        out["subtotal"] = subtotal
        step(
            "verify",
            "unit $%.2f x %d = $%.2f vs guard $%.2f"
            % (unit, a.qty, subtotal, a.max_price),
        )
        if subtotal > a.max_price:
            return fail(
                "over_max_price",
                "subtotal $%.2f exceeds --max-price $%.2f" % (subtotal, a.max_price),
            )

        # 4. dry run stops here ----------------------------------------------
        if not a.execute and not getattr(a, "review", False):
            out["status"] = "dry_run_ok"
            out["finished_utc"] = ts()
            say(
                "DRY RUN -- cart untouched, nothing ordered. "
                "Re-run with --execute to buy."
            )
            return out

        # 5. review or execute: cart ----------------------------------------------------
        # Look BEFORE adding: a previous run may already have put the item in
        # the cart, and adding again would buy two.
        st = _navigate(page, CART_URL, "cart (pre-add check)", "cart", S.goto)
        if st != S.OK:
            return fail("cart_unreadable", "status %s before add" % st)
        pre = _read(page, lambda: read_active_cart(page))
        if not pre["found_root"]:
            return fail("cart_unreadable", "no active cart before add")
        if any(i["asin"] != a.asin for i in pre["items"]):
            return fail("cart_contaminated", "other active items before add")
        step("cart_pre_add", "active=%s subtotal=%s" % (pre.get("items"), pre.get("subtotal")))
        have = next((i for i in pre.get("items", []) if i.get("asin") == a.asin), None)

        if have and have.get("qty") == a.qty:
            step("add_skipped", "target already in the active cart at qty %d" % a.qty)
        elif have:
            return fail(
                "cart_qty_mismatch",
                "active cart already holds %s at qty %s but --qty is %d. Fix the "
                "quantity in that tab (or empty the cart) and re-run; this script "
                "will not silently change an existing cart line."
                % (a.asin, have.get("qty"), a.qty))
        else:
            st = _navigate(page, url, "product page (to add)", a.asin, _product_page)
            if st != S.OK:
                return fail("blocked", "could not return to the product page")
            current = _read(page, lambda: read_pdp(page, a.asin))
            if not current["asin_on_page"] or not current["buybox"]:
                return fail("wrong_item", "could not verify item before add")
            price = money(current["price_text"])
            if price is None or round(price * a.qty, 2) > a.max_price:
                return fail("price_changed", "price missing or over guard before add")
            if current.get("qty_select") and a.qty > 1:
                try:
                    _guard(page)
                    page.select_option("#quantity", str(a.qty))
                    S.pace("after setting quantity")
                    _guard(page)
                except Exception as e:
                    _guard(page)
                    return fail("qty_failed", type(e).__name__)
            st = _click(page, "#add-to-cart-button", "add to cart")
            if st != S.OK:
                return fail("add_to_cart_failed", "status %s" % st)
            step("add_to_cart")
            st = _navigate(page, CART_URL, "cart (post-add)", "cart", S.goto)
            if st != S.OK:
                return fail("cart_unreadable", "status %s after add" % st)

        cart = _read(page, lambda: read_active_cart(page))
        step("cart_read", "active=%s subtotal=%s nav=%s"
             % (cart.get("items"), cart.get("subtotal"), cart.get("nav_cart_count")))
        if not cart.get("found_root"):
            return fail("cart_unreadable", "could not find the active-cart container")
        asins = [i.get("asin") for i in cart.get("items", [])]
        if a.asin not in asins:
            return fail("cart_missing_item", "ASIN not in the ACTIVE cart")
        others = [x for x in asins if x != a.asin]
        if others:
            return fail(
                "cart_contaminated",
                "ACTIVE cart holds other items too: %s -- refusing to check out "
                "(Save-for-Later items are ignored and are not counted here)" % others)
        tq = next((i.get("qty") for i in cart.get("items", []) if i.get("asin") == a.asin), None)
        if len(asins) != 1 or tq != a.qty:
            return fail("cart_qty_mismatch",
                        "active cart has qty %s, expected %d" % (tq, a.qty))
        cart_total = money(cart.get("subtotal"))
        if cart_total is not None and cart_total > a.max_price:
            return fail(
                "over_max_price",
                "cart subtotal $%.2f exceeds guard $%.2f" % (cart_total, a.max_price),
            )

        # 6. checkout ---------------------------------------------------------
        # Click "Proceed to checkout" on the cart (mouse-to-target, per the UI
        # rule). The old code GET-ed /gp/buy/spc/handlers/display.html directly;
        # that endpoint expects the cart form's POST, so a bare GET returned an
        # empty shell which classify() reported as BLOCKED.
        if a.gift:
            gift = _first(page, CART_GIFT)
            if gift:
                _check_gift(page, page.locator(gift).first)
                step("cart_gift", "checked")
        ptc = _first(page, PTC_SELECTORS)
        if not ptc:
            diag = dump_diagnostics(page, "no_ptc_button")
            out["diagnostics"] = diag
            return fail("no_checkout_button",
                        "no Proceed-to-checkout control on the cart page; diag %s"
                        % diag.get("screenshot"))
        step("proceed_to_checkout", ptc)
        st = _click(page, ptc, "proceed to checkout")
        if st == S.REAUTH:
            return fail("checkout_reauth", "Amazon asked for the password at checkout")

        if "/checkout/byg" in page.url:
            more = _first(page, ('[name="checkout-byg-ptc-button"]',
                                 'button:text-is("Continue to checkout")'))
            _address_click(page, more, "continue to checkout")
            step("continue_to_checkout")

        # Bounded settle: the checkout app renders client-side, so an empty
        # shell on the first read is often just "not painted yet". Re-read a
        # few times before calling it a block. Never reloads, never retries
        # the navigation (repeat attempts deepen a real soft block).
        cs = None
        for attempt in range(1, 5):
            time.sleep(4)
            _guard(page)
            try:
                cs = _read(page, lambda: page.evaluate(CHECKOUT_STATE_JS))
            except Exception as e:
                say("checkout read failed (%s); retrying" % type(e).__name__)
                continue
            say("checkout settle %d/4: len=%s signin=%s address=%s place=%s"
                % (attempt, cs.get("body_len"), cs.get("signin"), cs.get("address"),
                   cs.get("place")))
            if cs.get("signin") or cs.get("address") or cs.get("place") \
                    or (cs.get("body_len") or 0) > 2000:
                break

        cs = cs or {}
        out["checkout_state"] = cs
        step("checkout_open")

        # Classify distinctly instead of lumping everything into BLOCKED.
        if cs.get("signin"):
            diag = dump_diagnostics(page, "checkout_reauth")
            out["diagnostics"] = diag
            return fail("checkout_reauth",
                        "Amazon is asking for the password; Randy must sign in. diag %s"
                        % diag.get("screenshot"))
        if (cs.get("body_len") or 0) < 2000 and not cs.get("place") and not cs.get("address"):
            diag = dump_diagnostics(page, "checkout_empty_shell")
            out["diagnostics"] = diag
            return fail("checkout_blocked",
                        "checkout rendered an empty shell after 4 settles "
                        "(len=%s, title=%r) -- treating as a soft block, NOT retrying. "
                        "diag %s" % (cs.get("body_len"), cs.get("title"),
                                     diag.get("screenshot")))

        addr_ok = _read(page, lambda: read_shipto(page, a))
        step("address_check", addr_ok)

        if not shipto_ok(addr_ok):
            try:
                if try_select_address(page, a, a.gate_timeout, a.gate_poll,
                                      auto_clear=not a.no_auto_clear):
                    step("address_selected", "chosen from the address book")
                else:
                    filled, status = fill_address_form(page, a)
                    if not filled:
                        out["diagnostics"] = dump_diagnostics(page, status)
                        return fail(status, "address could not be confirmed; order stopped")
                    step("address_filled", "entered and accepted at checkout")
            except Exception as exc:
                out["diagnostics"] = dump_diagnostics(page, "checkout_address_error")
                return fail("checkout_address_error", type(exc).__name__)
            addr_ok = _read(page, lambda: read_shipto(page, a))
            step("address_verified", addr_ok)
            if not shipto_ok(addr_ok):
                return fail("address_not_selected", "ship-to verification failed after selection")

        try:
            _finish_gift(page, a.gift, step)
            if not _wait_address(page, lambda: _place_button(page)):
                return fail("no_place_button", "no visible, enabled Place Order control")
        except Exception as exc:
            return fail("gift_options_error", type(exc).__name__)

        # If a checkpoint invalidates review, repeat every read-only guard.
        for review_attempt in range(4):
            epoch = page._order_epoch
            out["gift_verified"] = _read(page, lambda: _saved_gift(page))
            if a.gift and not out["gift_verified"]:
                return fail("gift_not_saved", "no confirmed gift on review")
            out["ship_to_verified"] = shipto_ok(_read(page, lambda: read_shipto(page, a)))
            if not out["ship_to_verified"]:
                return fail("address_not_selected", "ship-to changed on review")
            totals = _read(page, lambda: page.evaluate(
                """() => {
                const body = (document.body.innerText || '').replace(/\\s+/g,' ');
                const g = re => { const m = body.match(re); return m ? m[1] : null; };
                return {order_total: g(/Order total:?\\s*\\$([\\d,]+\\.\\d{2})/i),
                        eta: g(/(?:arriving|delivery|get it)[^.]{0,60}?([A-Z][a-z]{2,8},?\\s+\\w+\\s+\\d{1,2})/i)};
            }"""
            ))
            grand = money(totals.get("order_total"))
            out["order_total"] = grand
            # Delivery countdowns such as "the next 1" are not delivery dates.
            eta = totals.get("eta")
            out["eta"] = eta if eta and re.search(
                r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}\b",
                eta, re.I) else None
            step(
                "totals", "order_total=%s eta=%s" % (totals.get("order_total"), out["eta"])
            )
            if grand is None:
                return fail("no_total", "could not read an order total -- not placing")
            if grand > a.max_price:
                return fail(
                    "over_max_price",
                    "order total $%.2f exceeds guard $%.2f -- not placing"
                    % (grand, a.max_price),
                )

            placed = _read(page, lambda: _place_button(page))
            out["place_button"] = bool(placed)
            if not placed:
                return fail("no_place_button", "Place Order disappeared")
            step("review", "ship-to verified; Place Order visible and enabled")
            if _guard(page) or page._order_epoch != epoch:
                continue
            if not a.execute:
                out.update(status="dry_run_ok", finished_utc=ts())
                return out

            # Only _BeforePress proves no press was dispatched. After that
            # boundary even a transport error must go to confirmation only.
            out["submission_attempted"] = True
            say("PLACING ORDER once")
            try:
                _click(page, placed, "place order")
            except _BeforePress:
                out["submission_attempted"] = False
                continue
            except Exception:
                say("Submission uncertain, checking confirmation only")
            break
        else:
            return fail("review_interrupted", "Review changed repeatedly before submission")

        conf = {}
        try:
            for attempt in range(4):
                S.pace("letting the confirmation render")
                conf = _read(page, lambda: page.evaluate(r"""() => {
                    const body = (document.body.innerText || '').replace(/\s+/g,' ');
                    const m = body.match(/\b(\d{3}-\d{7}-\d{7})\b/);
                    const e = body.match(/(?:arriving|delivery|arrives)[^.]{0,50}?([A-Z][a-z]{2,8},?\s+\w+\s+\d{1,2})/i);
                    return {order_id: m ? m[1] : null, eta: e ? e[1] : null,
                        confirmed: /thank you for (?:your )?(?:order|purchase)|order (?:has been |was )?placed\b/i.test(body)};
                }"""))
                if conf.get("confirmed") and conf.get("order_id"):
                    break
            else:
                return fail("placed_unconfirmed", "Check Your Orders manually before retrying")
        except Exception:
            return fail("placed_unconfirmed", "Confirmation unavailable. Check Your Orders manually")

        out["order_id"] = conf.get("order_id")
        out["eta"] = conf.get("eta") or out["eta"]
        step("confirmation", conf)
        out["status"] = "ordered"
        out["finished_utc"] = ts()
        say(
            "ORDERED %s total $%s eta %s"
            % (out["order_id"], out["order_total"], out["eta"])
        )
        return out


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Order one Amazon item by ASIN to a given address. "
        "Dry-run by default."
    )
    ap.add_argument("--asin", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--address", required=True)
    ap.add_argument("--city", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--zip", required=True)
    ap.add_argument("--qty", type=int, default=1)
    ap.add_argument(
        "--max-price",
        type=float,
        required=True,
        dest="max_price",
        help="hard guard on subtotal AND order total",
    )
    ap.add_argument("--gift", action="store_true")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true",
                      help="dry run through checkout (changes cart and checkout, never submits)")
    mode.add_argument(
        "--execute",
        action="store_true",
        help="actually buy. Default dry run leaves the cart untouched.",
    )
    ap.add_argument(
        "--gate-timeout",
        type=int,
        default=1800,
        dest="gate_timeout",
        help="automatic clearance window in seconds (manual waiting continues)",
    )
    ap.add_argument("--gate-poll", type=int, default=15, dest="gate_poll")
    ap.add_argument("--phone", help="Delivery phone if required (or AMAZON_ADDRESS_PHONE)")
    # Accept legacy flags without pausing for manual address entry.
    ap.add_argument("--address-wait", type=int, help=argparse.SUPPRESS)
    ap.add_argument("--address-poll", type=int, help=argparse.SUPPRESS)
    ap.add_argument(
        "--no-auto-clear",
        action="store_true",
        dest="no_auto_clear",
        help="Do NOT tick the human checkbox; stop and wait for Randy "
        "(the original, documented behaviour).",
    )
    ap.add_argument("--port", type=int, default=None, help="CDP port (default 19222)")
    ap.add_argument(
        "--profile",
        default=None,
        help="persistent profile dir (default: the shared .playwright_profile)",
    )
    ap.add_argument(
        "--no-launch",
        action="store_true",
        dest="no_launch",
        help="fail instead of starting Chrome when it is not running",
    )
    ap.add_argument("--json", dest="json_path", default=None)
    a = ap.parse_args(argv)

    if a.gate_poll <= 0 or a.gate_timeout < 0:
        ap.error("gate-poll must be positive and gate-timeout nonnegative")
    if a.qty < 1:
        ap.error("--qty must be >= 1")
    if not math.isfinite(a.max_price) or a.max_price <= 0:
        ap.error("--max-price must be > 0")

    print("=" * 72)
    print("amazon_order.py  %s  %s" % (ts(), "EXECUTE" if a.execute else "DRY RUN"))
    print(
        "  asin %s qty %d guard $%.2f gift=%s"
        % (a.asin, a.qty, a.max_price, bool(a.gift))
    )
    print("  ship-to %s, %s, %s %s %s" % (a.name, a.address, a.city, a.state, a.zip))
    print("=" * 72)

    try:
        out = run(a)
    except Exception as exc:
        out = dict(status="checkout_error", dry_run=not a.execute, asin=a.asin,
                   error=type(exc).__name__)
    print("")
    print("----- JSON -----")
    print(json.dumps(out, indent=2))
    if a.json_path:
        try:
            d = os.path.dirname(os.path.abspath(a.json_path))
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            with open(a.json_path, "w", encoding="utf-8") as fh:
                json.dump(out, fh, indent=2)
            print("written to %s" % os.path.abspath(a.json_path))
        except Exception as e:
            # never let a bad --json path mask or crash an otherwise good result
            print(
                "WARNING: could not write --json %s :: %s" % (a.json_path, type(e).__name__)
            )
    return 0 if out.get("status") in ("dry_run_ok", "ordered") else 1


if __name__ == "__main__":
    sys.exit(main())

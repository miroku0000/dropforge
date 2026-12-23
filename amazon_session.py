"""Amazon session hygiene for manual order fulfilment.

Randy-approved constraints (2026-12-15). This module deliberately does NOT:
  - click "I am human" / solve or submit any checkpoint
  - inject stealth patches, spoof fingerprints or rotate user agents
  - retry a blocked navigation in a tight loop

What it DOES:
  1. PERSISTENT PROFILE. Attaches over CDP to the already-running real Chrome
     started with --user-data-dir, so Amazon cookies/login survive restarts.
     It never calls new_context(): a fresh context has no profile cookies and
     reads to Amazon as a brand-new unauthenticated client.
  2. SINGLE SESSION / SINGLE TAB. Reuses the one existing Amazon tab for the
     whole flow. Never new_page() -- a fresh tab was observed tripping a gate.
  3. 3-8s HUMAN PACING around every navigation and click.
  4. NO RAPID REFRESH/RETRY. One attempt per navigation. No multi-route URL
     fallback chains (those caused the Dec 14-15 progressive soft-blocks).
  5. STOP-AND-WAIT ON GATE. Returns GATE and leaves the page untouched and
     open so Randy can click it himself, then the caller resumes the SAME
     session with no re-login and no re-navigation.

Why the eBay helper is not reused: playwright_browser.launch_ebay_browser()
runs _warm_up_session(), which navigates to eBay Seller Hub. On 2026-12-14 that
warm-up raced an in-flight Amazon navigation (URL read Amazon while the body was
Seller Hub). Amazon flows must not touch that helper.
"""
import os, time, random, datetime, logging, subprocess, urllib.request

CDP_PORT = int(os.environ.get("AMAZON_CDP_PORT", "19222"))
PACE_MIN = float(os.environ.get("AMAZON_PACE_MIN", "3"))
PACE_MAX = float(os.environ.get("AMAZON_PACE_MAX", "8"))

# The ONE persistent profile every store automation shares. Amazon's cookies
# and sign-in live here; a different dir is a brand-new unauthenticated client.
PROFILE_DIR = os.environ.get("AMAZON_PROFILE_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".playwright_profile")

OK, GATE, REAUTH, BLOCKED, DEAD = "OK", "GATE", "REAUTH", "BLOCKED", "DEAD"
log = logging.getLogger("amazon_session")


def ts():
    return datetime.datetime.utcnow().isoformat() + "Z"


def pace(why=""):
    """3-8s of human-ish think time. Every navigation and click goes through this."""
    d = random.uniform(PACE_MIN, PACE_MAX)
    print("   [pace] %.1fs %s" % (d, why))
    time.sleep(d)


def attach(playwright, port=None):
    """Attach to the running persistent-profile Chrome. Never creates a context."""
    port = port or CDP_PORT
    br = playwright.chromium.connect_over_cdp("http://localhost:%d" % port)
    if not br.contexts:
        raise RuntimeError(
            "No existing browser context on port %d. Refusing to new_context(): "
            "a fresh context has no Amazon cookies. Start Chrome with "
            "--remote-debugging-port=%d --user-data-dir=<persistent profile>." % (port, port))
    return br, br.contexts[0]


def amazon_tab(ctx, required=True):
    """Return THE existing Amazon tab. Never opens a new one."""
    for p in ctx.pages:
        if "amazon.com" in (p.url or ""):
            return p
    if required:
        raise RuntimeError(
            "No Amazon tab open. Refusing to new_page(): a fresh tab has been "
            "observed tripping a checkpoint. Open amazon.com in the existing "
            "Chrome window first.")
    return None


def classify(page):
    """What state is the tab in? Never acts on a gate, only reports it."""
    u = page.url or ""
    if "/checkpoint/" in u:
        return GATE
    if "/ap/signin" in u:
        return REAUTH
    try:
        n = page.evaluate("() => document.body.innerText.length")
    except Exception:
        return DEAD
    if n is None or n < 2000:
        return BLOCKED
    return OK


def gate_report(page):
    """Exactly what Randy must click. Leaves the page open and untouched."""
    try:
        boxes = len(page.query_selector_all("input[type=checkbox]"))
        form = bool(page.query_selector("form#checkpointForm"))
    except Exception:
        boxes, form = "?", "?"
    print("   %s HUMAN GATE -- STOPPING, page left open for Randy" % ts())
    print("     form#checkpointForm: %s | checkboxes: %s" % (form, boxes))
    print("     ACTION: Randy ticks the checkbox in that Chrome tab, then say continue.")
    print("     This module will NOT click it and will NOT re-navigate.")
    return GATE


def goto(page, url, why=""):
    """ONE navigation attempt, paced. No retry, no alternate-route fallback."""
    pace("before " + (why or "navigation"))
    try:
        page.goto(url, wait_until="load", timeout=60000)
    except Exception as e:
        print("   %s BLOCKED on %s :: %s" % (ts(), why, type(e).__name__))
        print("     Not retrying -- repeat attempts deepen the soft block.")
        return BLOCKED
    pace("after navigation, letting page settle")
    st = classify(page)
    if st == GATE:
        return gate_report(page)
    if st == REAUTH:
        print("   %s PASSWORD RE-AUTH -- Randy must type his Amazon password" % ts())
        return REAUTH
    if st == BLOCKED:
        print("   %s empty shell (soft block). Not retrying." % ts())
    return st


def neutral_point(page):
    """A mouse resting spot that is NOT over the product image.

    Amazon's PDP opens an image-zoom panel (#zoomWindow / <img id="detailImg">)
    on hover, and that panel renders to the RIGHT of the image -- directly over
    the buybox and #add-to-cart-button. A "human-like" random mouse move was
    landing on the image and covering the very control we then tried to click.
    """
    try:
        vw = page.evaluate("() => window.innerWidth") or 1200
    except Exception:
        vw = 1200
    # top strip, far right: clear of the gallery and of the zoom panel
    return max(40, int(vw) - 60), 100


def dismiss_overlays(page, tries=3, before_press=None):
    """Close the image-zoom panel. Never clicks anything, never force-clicks."""
    for _ in range(tries):
        if before_press:
            before_press()
        try:
            x, y = neutral_point(page)
            page.mouse.move(x, y)
            time.sleep(0.6)
            page.keyboard.press("Escape")
            time.sleep(0.6)
            gone = page.evaluate("""() => {
                const zw = document.querySelector('#zoomWindow');
                if (!zw) return true;
                const s = getComputedStyle(zw);
                return s.display === 'none' || s.visibility === 'hidden'
                       || zw.getBoundingClientRect().width === 0;
            }""")
            if gone:
                return True
        except Exception:
            return False
    return False


def move_to(page, el):
    """Move to a point near the centre and let hover effects settle."""
    try:
        box = el.bounding_box()
        if not box or box["width"] <= 0 or box["height"] <= 0:
            return None
        x = box["x"] + box["width"] / 2 + random.uniform(-1, 1) * min(3, box["width"] / 8)
        y = box["y"] + box["height"] / 2 + random.uniform(-1, 1) * min(3, box["height"] / 8)
        page.mouse.move(x, y, steps=random.randint(8, 16))
        time.sleep(random.uniform(0.25, 0.55))
        return x, y
    except Exception as exc:
        log.warning("Could not move to control: %s", exc)
        return None


def hit_test(page, target, point=None):
    """Is `target` the top element at the pointer (default centre)?

    `target` may be a CSS selector OR an ElementHandle. Handles are preferred:
    Playwright-only selectors such as :has-text() are NOT valid CSS and make
    document.querySelector throw SyntaxError, which used to surface as a bogus
    "covered by" result and sent click() into needless retries.
    """
    js = """([b, point]) => {
        if (!b) return {ok: false, why: 'missing'};
        const r = b.getBoundingClientRect();
        if (!r.width || !r.height) return {ok: false, why: 'zero-size'};
        const [x, y] = point || [r.left + r.width/2, r.top + r.height/2];
        const t = document.elementFromPoint(x, y);
        const ok = !!(t && (t === b || b.contains(t)));
        return {ok: ok,
                why: ok ? 'clear'
                        : 'covered by ' + (t ? t.tagName + '#' + (t.id || '') : 'nothing')};
    }"""
    try:
        el = target
        if isinstance(target, str):
            el = page.query_selector(target)      # Playwright selectors OK here
            if el is None:
                return {"ok": False, "why": "missing"}
        return page.evaluate(js, [el, point])
    except Exception as e:
        return {"ok": False, "why": "probe unavailable (%s)" % str(e)[:40]}


def click(page, selector, why="", *, before_press=None):
    """One paced click: MOVE the mouse to the control, then press it there.

    Order of operations: scroll into view -> travel the mouse to the control's
    centre (which itself takes the pointer off the product image) -> hit-test
    that the control is really on top -> mouse down/up at that point. If the
    control is still covered, dismiss the zoom panel explicitly and retry, up
    to 3 attempts.
    """
    pace("before click " + (why or selector))
    if before_press:
        before_press()
    el = page.query_selector(selector)
    if not el:
        print("   %s control not found: %s" % (ts(), selector))
        return DEAD

    for attempt in range(1, 4):
        try:
            el.scroll_into_view_if_needed(timeout=15000)
        except Exception:
            pass
        time.sleep(random.uniform(0.8, 1.6))

        # 1. travel to the target. This is the primary overlay fix.
        pt = move_to(page, el)

        # 2. only if something still covers it, dismiss explicitly (backstop)
        probe = hit_test(page, el, pt) if pt else {"ok": False, "why": "unreachable"}
        if not probe.get("ok"):
            print("   %s attempt %d: %s is %s -- dismissing overlay"
                  % (ts(), attempt, selector, probe.get("why")))
            dismiss_overlays(page, before_press=before_press)
            pt = move_to(page, el)
            probe = hit_test(page, el, pt) if pt else {"ok": False, "why": "unreachable"}
            if not probe.get("ok"):
                if attempt == 3:
                    print("   Cannot click %s: %s" % (selector, probe.get("why")))
                    return DEAD
                print("   %s still %s; retrying" % (ts(), probe.get("why")))
                time.sleep(random.uniform(1.5, 3.0))
                continue

        if before_press:
            before_press()
            # Inspection may take time. Confirm the pointer is still on the
            # same element before dispatching any mouse event.
            if not hit_test(page, el, pt).get("ok"):
                continue
        try:
            page.mouse.down()
            time.sleep(random.uniform(0.05, 0.14))
            page.mouse.up()
            break
        except Exception as exc:
            # A press may already have been delivered. Never replay it.
            print("   %s click failed :: %s" % (ts(), type(exc).__name__))
            return DEAD

    else:
        return DEAD

    pace("after click, letting page settle")
    st = classify(page)
    if st == GATE:
        return st if before_press else gate_report(page)
    if st == REAUTH:
        print("   %s PASSWORD RE-AUTH needed" % ts())
        return REAUTH
    return st


def state(page):
    """Paced read-only snapshot of the current tab. No navigation."""
    pace("before read")
    st = classify(page)
    out = {"status": st, "url": (page.url or "")[:120], "read_utc": ts()}
    if st == OK:
        try:
            out.update(page.evaluate("""() => {
                const g = s => { const e = document.querySelector(s); return e ? e.textContent.trim() : null };
                return {cart: (document.querySelector('#nav-cart-count')||{}).textContent,
                        signed_in: !!document.querySelector('#nav-link-accountList'),
                        title: g('#productTitle'), len: document.body.innerText.length};
            }"""))
        except Exception:
            pass
    return out


# ------------------------------------------------------------ browser boot
def cdp_up(port=None, timeout=3):
    """True when a CDP endpoint is already listening on the port."""
    port = port or CDP_PORT
    try:
        urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port,
                               timeout=timeout).read()
        return True
    except Exception:
        return False


def launch_chrome(port=None, profile_dir=None, start_url="https://www.amazon.com/",
                  wait_s=60):
    """Start the REAL Chrome on the shared persistent profile, visibly.

    Deliberately NOT headless and NOT a playwright-managed browser: Randy has
    to be able to see the window and press a human checkpoint himself. Uses the
    same profile dir as every other store automation, so the existing Amazon
    sign-in carries over and no fresh login is needed.
    """
    port = port or CDP_PORT
    profile_dir = profile_dir or PROFILE_DIR
    if cdp_up(port):
        print("   %s chrome already listening on %d -- not launching" % (ts(), port))
        return True
    try:
        import playwright_browser as pb
        chrome = pb._find_chrome()
    except Exception as e:
        print("   %s could not locate chrome.exe :: %s" % (ts(), str(e)[:90]))
        return False
    if not chrome or not os.path.exists(chrome):
        print("   %s chrome.exe not found (%r)" % (ts(), chrome))
        return False
    print("   %s launching chrome" % ts())
    print("     exe     : %s" % chrome)
    print("     profile : %s (exists=%s)" % (profile_dir, os.path.isdir(profile_dir)))
    print("     port    : %d   visible window, no stealth flags" % port)
    subprocess.Popen(
        [chrome,
         "--remote-debugging-port=%d" % port,
         "--user-data-dir=%s" % profile_dir,
         "--window-size=1400,1000",
         "--no-first-run", "--no-default-browser-check",
         "--disable-infobars", "--disable-component-update",
         start_url],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(2)
        if cdp_up(port):
            print("   %s chrome is up on %d" % (ts(), port))
            time.sleep(6)   # let the start page settle before anyone reads it
            return True
    print("   %s chrome did not expose CDP within %ds" % (ts(), wait_s))
    return False


def ensure(playwright, port=None, profile_dir=None, launch=True,
           start_url="https://www.amazon.com/"):
    """Attach to the shared Chrome, starting it first when it is not running.

    Returns (browser, context, page). Raises RuntimeError only when it truly
    cannot get a usable Amazon tab. Tab policy, in order of preference:
      1. the existing Amazon tab            (normal case, nothing disturbed)
      2. an existing blank/new-tab page     (navigated to Amazon)
      3. a new tab, as a last resort        (logged, since a fresh tab has
                                             been seen tripping a checkpoint)
    """
    port = port or CDP_PORT
    if not cdp_up(port):
        if not launch:
            raise RuntimeError("No CDP on port %d and launch=False." % port)
        if not launch_chrome(port, profile_dir, start_url=start_url):
            raise RuntimeError(
                "Could not start Chrome on port %d with profile %s."
                % (port, profile_dir or PROFILE_DIR))
    br, ctx = attach(playwright, port)
    page = amazon_tab(ctx, required=False)
    if page is not None:
        return br, ctx, page
    blank = None
    for p in ctx.pages:
        u = (p.url or "")
        if u in ("", "about:blank") or u.startswith("chrome://new-tab-page"):
            blank = p
            break
    if blank is not None:
        print("   %s no Amazon tab; reusing the blank tab already open" % ts())
        page = blank
    else:
        print("   %s no Amazon tab and no blank tab; opening ONE new tab" % ts())
        page = ctx.new_page()
    st = goto(page, start_url, why="opening Amazon")
    if st == DEAD:
        raise RuntimeError("Could not open Amazon in the shared browser.")
    return br, ctx, page

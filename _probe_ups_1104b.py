"""Read the UPS Track GetStatus payload for a tracking number. READ-ONLY.

Runs in its OWN Chrome profile on its own CDP port, deliberately NOT the shared
profile on 19222. On 2026-11-08 airotate's Step 14 (send offers -- the one step
that directly drives revenue) died with "Could not attach to the Chrome already
on port 19222 ... its profile is locked", and this 3-hourly watch was attaching
to that same browser. UPS public tracking needs no eBay session, so there is no
reason for the two to share anything.
"""
import json, os, sys, datetime
from playwright.sync_api import sync_playwright

TRK = sys.argv[1] if len(sys.argv) > 1 else "1ZY228K59035991199"
OUT = r"D:\zikprocessor\data\return_evidence\ups_GetStatus_%s_1104.json" % TRK
PROFILE = r"D:\zikprocessor\src\.playwright_profile_ups"   # isolated, disposable
cap = []


def on_resp(r):
    try:
        if "GetStatus" in r.url:
            cap.append({"url": r.url, "status": r.status, "json": r.json()})
    except Exception as e:
        cap.append({"url": r.url, "status": r.status, "err": str(e)})


with sync_playwright() as p:
    os.makedirs(PROFILE, exist_ok=True)
    # headless=False deliberately: on a fresh profile the headless UA makes UPS
    # serve the tracking page as a download ("Page.goto: Download is starting")
    # instead of HTML, so the GetStatus XHR never fires.
    b = p.chromium.launch_persistent_context(PROFILE, headless=False, accept_downloads=True,
                                             viewport={"width": 1400, "height": 1000})
    pg = b.pages[0] if b.pages else b.new_page()
    pg.on("response", on_resp)
    print("READ_UTC", datetime.datetime.utcnow().isoformat() + "Z", flush=True)
    pg.goto("https://www.ups.com/track?loc=en_US&tracknum=%s&requester=ST/trackdetails" % TRK,
            wait_until="domcontentloaded", timeout=120000)
    for _ in range(28):
        pg.wait_for_timeout(2500)
        if cap:
            break
    pg.wait_for_timeout(5000)
    if cap:
        json.dump(cap, open(OUT, "w"), indent=1)
        print("captured", len(cap), "GetStatus response(s) ->", OUT, flush=True)
    else:
        # Never overwrite a good payload with nothing -- a failed read must look
        # like a failed read, not like stale data presented as current.
        print("CAPTURE FAILED: no GetStatus response seen; existing payload left untouched",
              flush=True)
    b.close()

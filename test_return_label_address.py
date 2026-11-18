"""Tests for the return-label destination gate (CHANGE ORDER 2026-11-06-ADDRGATE).

Network-free unit tests run always. The two live tests (OCR via Ollama, USPS
via Playwright) run only with --live, so this file is safe in CI.
"""
import sys, json
import return_label_address as G

P = F = 0
def ok(cond, label, extra=""):
    global P, F
    if cond:
        P += 1; print("  PASS  %s %s" % (label, extra))
    else:
        F += 1; print("  FAIL  %s %s" % (label, extra))

# The label that cost $91.07 -- transcribed from the verified copy.
BAD = {"name": "FITZGERALD MATTHIEU CARENAN", "company": "RETURNS DEPARTMENT",
       "street1": "3851 SW 160TH AVE", "street2": "APT 301",
       "city": "MIRAMAR", "state": "FL", "zip": "33027"}
GOOD = {"name": "IND8 E4 AMAZON RETURNS", "company": "Amazon",
        "street1": "710 SOUTH GIRL SCHOOL ROAD", "street2": "",
        "city": "INDIANAPOLIS", "state": "IN", "zip": "46231"}

print("--- destination classification ---")
k, why = G.classify_destination(GOOD)
ok(k == "facility", "good label classifies as facility", "-> %s (%s)" % (k, why))
k, why = G.classify_destination(BAD)
ok(k != "facility", "bad label does NOT classify as facility", "-> %s (%s)" % (k, why))

print("--- oneline ---")
ok(G.oneline(BAD) == "3851 SW 160TH AVE, APT 301, MIRAMAR FL 33027",
   "oneline builds the full address", "-> " + G.oneline(BAD))

print("--- validator response handling (no network) ---")
def verdict(usps, census, addr):
    saved_u, saved_c = G.usps_lookup, G.census_lookup
    G.usps_lookup = lambda *a, **k: usps
    G.census_lookup = lambda *a, **k: census
    try:
        return G.check_address(addr)[0]
    finally:
        G.usps_lookup, G.census_lookup = saved_u, saved_c

NO_NET = {"ok": False, "error": "boom"}
FOUND = {"ok": True, "found": True, "zip4": "46231-1132",
         "standardized": "710 S GIRLS SCHOOL RD", "needs_secondary_unit": False}
NOTFOUND = {"ok": True, "found": False, "raw": "We could not find"}
NEEDUNIT = {"ok": True, "found": True, "zip4": "33027-4690",
            "standardized": "3851 SW 160TH AVE", "needs_secondary_unit": True}
CFOUND = {"ok": True, "found": True, "matched": "x"}

ok(verdict(FOUND, CFOUND, GOOD) == G.VERDICT_VALID, "USPS found + facility -> VALID")
ok(verdict(NOTFOUND, CFOUND, GOOD) == G.VERDICT_INVALID, "USPS not found -> INVALID")
ok(verdict(NEEDUNIT, CFOUND, GOOD) == G.VERDICT_INVALID, "missing required unit -> INVALID")
ok(verdict(NO_NET, CFOUND, GOOD) == G.VERDICT_UNVERIFIABLE, "USPS unreachable -> UNVERIFIABLE")
ok(verdict(FOUND, CFOUND, BAD) == G.VERDICT_RISK, "deliverable but residential -> RISK_REVIEW")
ok(verdict(NO_NET, CFOUND, BAD) == G.VERDICT_UNVERIFIABLE,
   "unverifiable never silently passes")

print("--- a failed check is never a pass ---")
for v in (G.VERDICT_INVALID, G.VERDICT_RISK, G.VERDICT_UNVERIFIABLE):
    ok(v not in G.PASSING, "%s is not in PASSING" % v)

if "--live" in sys.argv:
    print("--- LIVE: USPS lookup ---")
    r = G.usps_lookup(BAD["street1"], BAD["street2"], BAD["city"], BAD["state"])
    print("   BAD  ->", json.dumps(r)[:240])
    ok(r.get("ok"), "USPS reachable")
    r2 = G.usps_lookup(GOOD["street1"], "", GOOD["city"], GOOD["state"])
    print("   GOOD ->", json.dumps(r2)[:240])
    ok(r2.get("ok") and r2.get("found"), "USPS confirms the Amazon facility")

print("\nRESULT: %d passed, %d failed" % (P, F))
sys.exit(1 if F else 0)

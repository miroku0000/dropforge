# -*- coding: utf-8 -*-
"""Regression tests for the off-eBay external-reference guard.

Case of record: listing 227592872100 (CanDo exercise band, ASIN B00KB89G8I) was
hidden by eBay on 2026-11-02 under "Offering to Buy or Sell Outside of eBay".
The only off-eBay content was a PriceYak-injected Google Fonts stylesheet link.
Test (a) below is that listing's ACTUAL description head, byte for byte.

Run:  python test_policy_external_refs.py
"""
from policy_content_filter import (external_refs, strip_external_refs,
                                   sanitize_for_listing, scan)

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  %s" % name)
    else:
        FAIL += 1
        print("  FAIL  %s  %s" % (name, detail))


# (a) the exact pattern from the hidden CanDo listing
CANDO = (
    '<html>\n\n<link rel="stylesheet" '
    'href="https://fonts.googleapis.com/css?family=Open+Sans:300,600">\n'
    '<meta http-equiv="content-type" content="text/html; charset=UTF-8">\n\n'
    '<style>\n\nbody {\n  font-family: "Source Sans Pro", sans-serif;\n}\n</style>\n'
    '<h2>CanDo Sup-R Latex Free Exercise Band</h2>\n'
    '<p>50 yard roll, green, medium resistance.</p>\n'
)

# (b) the old PriceYak tracking beacon
BEACON = (
    '<p>Great product.</p>\n'
    '<img src="https://eb.fixelpixel.net/pte/ebay-227592872100.png" '
    'width="1" height="1">\n'
)

EVASIONS = {
    "protocol-relative link": '<link rel="stylesheet" href="//fonts.googleapis.com/css?family=X">',
    "css @import":            '<style>@import url("https://fonts.googleapis.com/css?family=Y");</style>',
    "css url()":              '<style>body{background:url(https://evil.example.com/bg.png)}</style>',
    "script src":             '<script src="https://cdn.example.com/t.js"></script>',
    "inline script":          '<script>var x=1;</script>',
    "iframe":                 '<iframe src="https://example.com/embed"></iframe>',
    "gstatic font":           '<link rel="stylesheet" href="https://fonts.gstatic.com/s/a.woff2">',
}

print("=== (a) CanDo Google Fonts link -- the actual hidden listing ===")
refs = external_refs(CANDO)
check("detected as external reference", len(refs) >= 1, refs)
check("host identified as fonts.googleapis.com",
      any(h == "fonts.googleapis.com" for _, h, _ in refs), refs)
check("plain scan() still reports no HIGH (proves why it slipped through)",
      scan(CANDO)["high"] == [], scan(CANDO)["high"])
clean, removed, residual = strip_external_refs(CANDO)
check("link tag removed", "fonts.googleapis" not in clean, clean[:120])
check("no residual -> safe to list", residual == [], residual)
check("something was recorded as removed", len(removed) >= 1, removed)
check("product copy preserved", "CanDo Sup-R Latex Free" in clean and "50 yard roll" in clean)
check("clean output re-scans with zero external refs", external_refs(clean) == [], external_refs(clean))

print("=== (b) eb.fixelpixel.net beacon ===")
refs = external_refs(BEACON)
check("beacon detected", any(h == "eb.fixelpixel.net" for _, h, _ in refs), refs)
clean_b, removed_b, residual_b = strip_external_refs(BEACON)
check("beacon is NOT silently deleted (it is an <img>, could be real imagery)",
      "fixelpixel" in clean_b, clean_b[:100])
check("beacon reported as residual -> listing would be BLOCKED/quarantined",
      any(h == "eb.fixelpixel.net" for _, h, _ in residual_b), residual_b)

print("=== (c) evasion variants ===")
for name, html in EVASIONS.items():
    refs = external_refs(html)
    check("detected: %s" % name, len(refs) >= 1, refs)

print("=== (d) allowlisted + relative references must survive ===")
OK_HTML = (
    '<img src="https://i.ebayimg.com/images/g/abc/s-l1600.jpg">'
    '<img src="/images/local.png"><a href="#spec">specs</a>'
    '<img src="data:image/png;base64,iVBORw0KGgo=">'
)
check("no external refs flagged on allowlisted/relative/data", external_refs(OK_HTML) == [],
      external_refs(OK_HTML))
clean_ok, removed_ok, residual_ok = strip_external_refs(OK_HTML)
check("allowlisted markup untouched", "i.ebayimg.com" in clean_ok and removed_ok == [],
      (removed_ok, clean_ok[:80]))

print("=== (e) sanitize_for_listing chokepoint shape ===")
c, r, res = sanitize_for_listing(CANDO)
check("returns (clean, removed, residual)", isinstance(c, str) and isinstance(r, list) and isinstance(res, list))
check("chokepoint strips the CanDo link", "fonts.googleapis" not in c)
check("chokepoint allows publish (no residual)", res == [])

print()
print("RESULT: %d passed, %d failed" % (PASS, FAIL))
raise SystemExit(1 if FAIL else 0)

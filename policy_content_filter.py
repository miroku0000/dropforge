# -*- coding: utf-8 -*-
"""
eBay policy content filter -- detects and strips text that violates eBay's
"Offering to buy or sell outside of eBay" policy (and the related contact-info
and external-link rules) from listing titles and descriptions.

WHERE THE VIOLATING TEXT COMES FROM (traced 2026-10-17)
------------------------------------------------------
NOT from our title optimizer (titles carry none of these patterns), and NOT from
any template of ours. The chain is:

  1. we submit a bare ASIN to PriceYak (`requests/create_batch`)
  2. PriceYak fetches the Amazon page and builds the eBay description from ITS
     OWN template -- the CSS block ("Source Sans Pro", "max-height: 520px"),
     a "Product Details" specifics table, then the Amazon manufacturer bullet
     copy VERBATIM
  3. that Amazon copy is where "contact us directly", "contact us at any time",
     "contact us on our website" etc. live
  4. nothing in airotate ever rewrites a description, so it stays there

Confirmed by grep: none of the template markers exist anywhere in this repo, and
no airotate step calls update_item_description.

CONSEQUENCE FOR THE DESIGN
--------------------------
There is no pre-listing hook on the text, because we never see the text before
the listing exists -- the scrape queue carries ASIN + source URL only. This is
structurally the same problem as the pesticide guard (see pest_filter.py), and
PriceYak's own `keyword` blacklist is known not to fire for explicit-ASIN
create_batch submissions. So the enforceable control is a POST-LISTING scan that
strips the offending sentence and revises the description.

Severity is split deliberately, because most hits are harmless warranty
boilerplate and a blanket strip would mangle 1 in 250 descriptions for nothing:

  HIGH  -- an actual off-eBay transaction/communication invitation, an external
           URL, an email address or a phone number. These are what eBay hides
           listings for. Strip these.
  LOW   -- generic post-purchase support phrasing ("contact us at any time",
           "contact us directly for a replacement"). Technically matches the
           policy's wording but is manufacturer warranty copy, not an off-eBay
           offer. Report, do not auto-strip.

Measured on 5,637 cached listings (2026-10-17): 22 carried any trigger, 13 still
active. ZERO external URLs, ZERO email addresses, ZERO phone numbers store-wide.
Exactly one HIGH hit ("contact us on our website"). So the live exposure is small
and almost entirely LOW -- which is why this filter reports rather than mass-edits.
"""
import html
import re

# ---------------------------------------------------------------- HIGH severity
# An explicit invitation to transact or communicate off-platform, a live external
# link, or direct contact details. eBay hides listings for these.
EXTERNAL_URL = re.compile(
    r"https?://(?!(?:[a-z0-9.\-]*\.)?(?:ebay\.com|ebayimg\.com|ebaystatic\.com))"
    r"[a-z0-9.\-]+\.[a-z]{2,}[^\s\"'<>]*", re.I)
EMAIL = re.compile(r"\b[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}\b", re.I)

# Phone numbers, WITHOUT matching part numbers. The naive pattern flagged MPN
# "600-100-1044-UG" on the URPOWER listing (2026-10-17) -- a false positive that
# would have stripped a legitimate specifics line. So: reject when the digits sit
# inside a longer alphanumeric/hyphenated token, and require either a phone-ish
# cue nearby or classic (xxx) xxx-xxxx punctuation.
PHONE = re.compile(r"""
    (?<![\w\-])                              # not mid-token (kills ...-100-1044-UG)
    (?:
        \(\d{3}\)\s*\d{3}[\s.\-]\d{4}        # (555) 123-4567 -- unambiguous
      | (?:\+?1[\s.\-])?\d{3}[\s.\-]\d{3}[\s.\-]\d{4}
    )
    (?![\w\-])                               # not followed by more token chars
""", re.X)
PHONE_CUE = re.compile(r"\b(call|phone|tel|telephone|text|dial|contact|hotline|"
                       r"customer service|support)\b", re.I)

# Toll-free numbers, separators optional. WHY (2026-11-28): listing 227636561409
# (CanDo Digi-Flex, ASIN B00NBEZWZ0) was hidden under "Offering to Buy or Sell
# Outside of eBay". Its only trigger was the description's last line --
#
#     Manufacturer Contact Information 18004312830
#
# -- eleven digits with NO separators. PHONE above requires a separator between
# every group, so it structurally could not match, scan() returned high: [], and
# the gate let the listing go live. A toll-free prefix counts on its own (no cue
# required): 1-800 numbers are not part numbers.
#
# False positives are held off by token boundaries, not by the prefix: a UPC
# ("018004312830"), an EAN ("6976756941123") or an MPN ("600-100-1044-UG")
# embeds the digits inside a longer run and the lookarounds reject those. A
# capacity ("1800mAh", "18000mAh") has too few digits to complete the pattern.
_TOLL_FREE_EXCHANGE = r"(?:800|833|844|855|866|877|888)"
TOLL_FREE = re.compile(r"""
    (?<![\w\-])                              # not inside a longer token/digit run
    (?:1[\s.\-]?)?                           # optional country-code 1
    \(?""" + _TOLL_FREE_EXCHANGE + r"""\)?   # toll-free exchange, maybe bracketed
    [\s.\-]?\d{3}
    [\s.\-]?\d{4}
    (?![\w\-])                               # nor followed by more token chars
""", re.X)

# "Contact Information"-style phrasing. Weak on its own (Amazon uses "Contact
# Information" as a bare spec label), so it is HIGH only when a number sits next
# to it -- that pairing is what eBay reads as an off-eBay invitation. Alone it
# falls through to LOW.
CONTACT_INFO_PHRASE = re.compile(
    r"(?:manufacturer\s+)?contact\s+information"
    r"|contact\s+us\s+at"
    r"|call\s+us\s+(?:at|for|on|toll)"
    r"|customer\s+service\s+(?:number|line|phone|at)"
    r"|(?:phone|telephone)\s+number", re.I)
_NEAR_NUMBER = re.compile(r"(?:\d[\s.\-()]?){7,}")
CONTACT_NUMBER_WINDOW = 40


# PriceYak injects its own view-tracking beacon into every description it builds
# (eb.fixelpixel.net/pte/ebay-<itemid>.png; the listing record carries
# fixel_view_count). Measured 2026-10-17: present on 5,367 of 5,637 cached
# listings = 95.2%, and it is what got listing 227571690180 hidden under the
# "Offering to Buy or Sell Outside of eBay" policy. Tracked separately from
# seller-authored violations because the remedy is different: this one wants
# fixing upstream at PriceYak, not 3,300 nightly revisions.
INFRA_DOMAINS = re.compile(r"\b(eb\.fixelpixel\.net|fonts\.googleapis\.com)\b", re.I)

OFFSITE_HIGH = re.compile(r"\b("
    r"buy (?:it )?(?:on|from|at) (?:amazon|walmart|aliexpress|our site|our website)|"
    r"buy direct(?:ly)?|order direct(?:ly)?|purchase direct(?:ly)?|"
    r"contact us (?:on|via|through|at) our (?:web)?site|visit our (?:web)?site|"
    r"visit us at|shop our (?:web)?site|see our (?:web)?site|"
    r"off ?ebay|outside of ebay|outside ebay|"
    r"paypal\.me|venmo|cash ?app|zelle|wire transfer|"
    r"whats ?app|telegram|wechat|"
    r"follow us on (?:instagram|facebook|twitter|tiktok)|"
    r"(?:instagram|facebook|twitter|tiktok|youtube)\.com/"
    r")\b", re.I)

# ---------------------------------------------------------------- LOW severity
# Generic support/warranty phrasing. Matches the policy's literal words but is
# manufacturer copy about post-purchase service, not an off-eBay offer.
OFFSITE_LOW = re.compile(r"\b("
    r"contact us (?:directly|at|by|if|for|with|any ?time|first)|"
    r"(?:please |feel free to )?contact us|"
    r"call us|email us|message us|reach out to us|"
    r"our customer service"
    r")\b", re.I)


def _plain(s):
    """Strip tags/entities so phrases split across markup are still detected."""
    s = html.unescape(html.unescape(s or ""))
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.I | re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def scan(text):
    """Return {"high": [...], "low": [...], "infra": [...]} of offending substrings.

    `infra` is PriceYak's own injected beacon/stylesheet -- a real policy trigger
    but not seller-authored, so callers can route it differently.
    """
    raw = unescape_description(text)      # URLs live in href/src ATTRIBUTES...
    t = _plain(text)                      # ...phrases live in visible text
    high, low, infra = [], [], []
    # Scan URLs against the RAW markup: _plain() deletes tags, which silently
    # removed every <img src>/<link href> and made the tracking pixel invisible
    # to an earlier version of this function.
    for m in EXTERNAL_URL.finditer(raw):
        (infra if INFRA_DOMAINS.search(m.group(0)) else high).append(m.group(0))
    high += [m.group(0) for m in EMAIL.finditer(raw)]
    for m in OFFSITE_HIGH.finditer(t):
        high.append(m.group(0))
    # phone numbers only count with a phone-ish cue within 60 chars either side,
    # so SKUs/model numbers that merely look like one are not treated as contact info
    for m in PHONE.finditer(t):
        window = t[max(0, m.start() - 60):m.end() + 60]
        if PHONE_CUE.search(window):
            high.append(m.group(0))
    # Toll-free numbers need no cue -- see TOLL_FREE above.
    high += [m.group(0) for m in TOLL_FREE.finditer(t)]
    # "Contact Information" + an adjacent number = an off-eBay invitation.
    for m in CONTACT_INFO_PHRASE.finditer(t):
        near = (t[m.end():m.end() + CONTACT_NUMBER_WINDOW]
                + " " + t[max(0, m.start() - CONTACT_NUMBER_WINDOW):m.start()])
        (high if _NEAR_NUMBER.search(near) else low).append(m.group(0))
    low += [m.group(0) for m in OFFSITE_LOW.finditer(t)]
    low = [l for l in low if not any(l.lower() in h.lower() for h in high)]
    return {"high": sorted(set(high)), "low": sorted(set(low)), "infra": sorted(set(infra))}


def is_violation(text, include_low=False):
    r = scan(text)
    return bool(r["high"] or (include_low and r["low"]))


def strip_violations(description, include_low=False):
    """Remove offending SENTENCES from an HTML description, preserving markup.

    Sentence-level rather than phrase-level on purpose: deleting just the phrase
    leaves "For any inquiries, feel free to ." which reads broken and still looks
    like an off-eBay gesture. Returns (new_description, removed_sentences).
    """
    if not description:
        return description, []
    pats = ([EXTERNAL_URL, EMAIL, PHONE, TOLL_FREE, CONTACT_INFO_PHRASE, OFFSITE_HIGH]
            + ([OFFSITE_LOW] if include_low else []))

    removed = []

    def clean_text_node(node):
        # split into sentences, drop any containing a violation
        parts = re.split(r"(?<=[.!?])\s+", node)
        keep = []
        for p in parts:
            if any(rx.search(p) for rx in pats):
                if p.strip():
                    removed.append(p.strip())
            else:
                keep.append(p)
        return " ".join(keep)

    # walk only the text between tags so we never corrupt the markup
    out, last = [], 0
    for m in re.finditer(r"<[^>]+>", description):
        out.append(clean_text_node(description[last:m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(clean_text_node(description[last:]))
    new = "".join(out)
    new = re.sub(r"[ \t]{2,}", " ", new)
    return new, removed


def _specifics_text(specifics):
    """Flatten an item-specifics mapping to one scannable string."""
    if not specifics:
        return ""
    if isinstance(specifics, str):
        return specifics
    parts = []
    if isinstance(specifics, dict):
        for k, v in specifics.items():
            parts.append(str(k))
            if isinstance(v, (list, tuple, set)):
                parts += [str(x) for x in v]
            else:
                parts.append(str(v))
    else:
        parts = [str(x) for x in specifics]
    return " | ".join(parts)


def classify(title, description, specifics=None):
    """Convenience: one verdict for a listing. Returns (severity, detail).

    Severity order: HIGH (seller-authored off-eBay content) > INFRA (PriceYak's
    injected beacon) > LOW (warranty boilerplate) > CLEAN.
    """
    t, d = scan(title), scan(description)
    # specifics added 2026-11-28: a toll-free number can arrive as an item
    # specific ("Manufacturer Contact Information"), not only in the description.
    sp = scan(_specifics_text(specifics)) if specifics else {"high": [], "low": [], "infra": []}
    high = sorted(set(t["high"] + d["high"] + sp["high"]))
    low = sorted(set(t["low"] + d["low"] + sp["low"]))
    infra = sorted(set(t["infra"] + d["infra"] + sp["infra"]))
    detail = {"high": high, "low": low, "infra": infra}
    if high:
        return "HIGH", detail
    if infra:
        return "INFRA", detail
    if low:
        return "LOW", detail
    return "CLEAN", detail


def unescape_description(desc):
    """eBay returns the Description field HTML-ESCAPED, sometimes doubly or triply
    (the URPOWER listing needed 3 passes). Unescape until stable before scanning,
    or every pattern hides behind &lt;...&gt; and nothing matches."""
    prev, cur, n = None, desc or "", 0
    while cur != prev and n < 5:
        prev, cur, n = cur, html.unescape(cur), n + 1
    return cur


# ---------------------------------------------------------------- EXTERNAL REFS
# WHY THIS SECTION EXISTS (2026-11-02)
# ------------------------------------
# Listing 227592872100 (CanDo exercise band, ASIN B00KB89G8I) was hidden by eBay
# under "Offering to Buy or Sell Outside of eBay". The ONLY off-eBay content in
# its 2,088-char description was a stylesheet link injected by PriceYak's own
# template:
#
#     <link rel="stylesheet" href="https://fonts.googleapis.com/css?family=Open+Sans:300,600">
#
# No beacon, no contact details, no invitation phrases -- `scan()` returned
# high: [] and low: []. So a single third-party stylesheet reference is on its
# own sufficient to trip eBay's automated detector.
#
# Two separate failures let it through:
#   1. classify() labelled it INFRA, and the gate treats INFRA as count-and-log
#      only -- it was never stripped and never quarantined.
#   2. strip_violations() walks the TEXT between tags, so it structurally cannot
#      remove a <link> element even if asked to.
#
# This section fixes both: detect every external reference (not just bare URLs
# in visible text), strip the ones that are safe to remove outright, and report
# a residual so the caller can quarantine instead of listing.

# Hosts a listing description may legitimately reference. Deliberately narrow --
# anything not on this list is treated as external and removed.
EXTERNAL_HOST_ALLOWLIST = (
    "ebay.com", "ebayimg.com", "ebaystatic.com", "ebaydesc.com", "ebayrtm.com",
)

# Whole elements that can pull a third-party resource. Matched as ELEMENTS so the
# tag itself can be deleted -- unlike strip_violations(), which only sees text.
_LINK_TAG = re.compile(r"<link\b[^>]*>", re.I)
_SCRIPT_EL = re.compile(r"<script\b[^>]*>.*?</script\s*>|<script\b[^>]*/?>", re.I | re.S)
_IFRAME_EL = re.compile(r"<iframe\b[^>]*>.*?</iframe\s*>|<iframe\b[^>]*/?>", re.I | re.S)
# CSS-level references.
_CSS_IMPORT = re.compile(r"@import\s+(?:url\(\s*)?['\"]?([^'\")\s;]+)['\"]?\s*\)?\s*;?", re.I)
_CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+?)['\"]?\s*\)", re.I)
# src/href on any remaining element.
_ATTR_REF = re.compile(r"\b(?:src|href)\s*=\s*['\"]([^'\"]+)['\"]", re.I)


def _ref_host(ref):
    """Host for a URL-ish attribute value, or None when it is not external.

    Handles absolute (https://h/..), protocol-relative (//h/..) and scheme-less
    (data:, mailto:, #frag, /path, path) forms. Protocol-relative matters: the
    bare-URL regex above only matches `https?://`, so `//fonts.googleapis.com`
    would otherwise slip through entirely.
    """
    r = (ref or "").strip()
    if not r:
        return None
    low = r.lower()
    if low.startswith(("data:", "mailto:", "tel:", "javascript:", "cid:", "#")):
        return None
    m = re.match(r"(?:https?:)?//([^/?#\s]+)", r, re.I)
    if not m:
        return None                      # relative path -- no host, not external
    return m.group(1).lower().split("@")[-1].split(":")[0]


def _host_allowed(host):
    if not host:
        return True
    return any(host == a or host.endswith("." + a) for a in EXTERNAL_HOST_ALLOWLIST)


def external_refs(html):
    """Every DISALLOWED external reference in `html`.

    Returns a list of (kind, host, snippet). `kind` is one of
    link / script / iframe / css-import / css-url / attr.
    """
    s = unescape_description(html or "")
    out = []

    def add(kind, ref, snippet):
        h = _ref_host(ref)
        if h and not _host_allowed(h):
            out.append((kind, h, snippet[:160]))

    for rx, kind in ((_LINK_TAG, "link"), (_SCRIPT_EL, "script"), (_IFRAME_EL, "iframe")):
        for m in rx.finditer(s):
            el = m.group(0)
            refs = _ATTR_REF.findall(el)
            if refs:
                for r in refs:
                    add(kind, r, el)
            elif kind in ("script", "iframe"):
                # inline <script> with no src is still disallowed markup
                out.append((kind, None, el[:160]))
    for m in _CSS_IMPORT.finditer(s):
        add("css-import", m.group(1), m.group(0))
    for m in _CSS_URL.finditer(s):
        add("css-url", m.group(1), m.group(0))
    # anything left on a surviving element (img/a/etc.)
    stripped = _IFRAME_EL.sub(" ", _SCRIPT_EL.sub(" ", _LINK_TAG.sub(" ", s)))
    for m in _ATTR_REF.finditer(stripped):
        add("attr", m.group(1), m.group(0))
    return out


def strip_external_refs(html):
    """Remove third-party references. Returns (new_html, removed, residual).

    `removed` is what was deleted; `residual` is any disallowed reference still
    present afterwards. A non-empty residual means DO NOT LIST -- quarantine the
    ASIN instead, because something external could not be removed safely.

    <link>/<script>/<iframe> elements are deleted outright (they carry no buyer-
    visible content). CSS @import and url() are neutralised in place. An external
    src/href on a content element (e.g. <img>) is NOT silently deleted -- that
    would strip real product imagery -- so it is left for the residual to catch.
    """
    if not html:
        return html, [], []
    s = unescape_description(html)
    removed = []

    def drop_el(m):
        el = m.group(0)
        if any(not _host_allowed(_ref_host(r)) for r in _ATTR_REF.findall(el)) or \
           not _ATTR_REF.findall(el):
            removed.append(el[:160])
            return ""
        return el

    s = _LINK_TAG.sub(drop_el, s)
    s = _SCRIPT_EL.sub(drop_el, s)
    s = _IFRAME_EL.sub(drop_el, s)

    def kill_import(m):
        h = _ref_host(m.group(1))
        if h and not _host_allowed(h):
            removed.append(m.group(0)[:160])
            return ""
        return m.group(0)

    s = _CSS_IMPORT.sub(kill_import, s)

    def kill_url(m):
        h = _ref_host(m.group(1))
        if h and not _host_allowed(h):
            removed.append(m.group(0)[:160])
            return "none"
        return m.group(0)

    s = _CSS_URL.sub(kill_url, s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s, removed, external_refs(s)


def sanitize_for_listing(html):
    """Chokepoint helper: (clean_html, removed, residual).

    Safe to call on every description write. Callers that can refuse to publish
    should treat a non-empty residual as a quarantine signal.
    """
    return strip_external_refs(html)

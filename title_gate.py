# -*- coding: utf-8 -*-
"""
Pre-submit title gate: one place that decides, from a product title alone, whether
a product may be submitted to PriceYak.

WHY (2026-12-03)
    Every policy guard we had ran AFTER the listing existed, once a day. eBay hides
    a bad listing within minutes of creation: all 16 listings newly flagged between
    24 Nov and 3 Dec that were created in that window were created during the
    07:00-09:00 listing phase and were already flagged when the next morning's
    sweeps ran. Seven of them matched title rules we already owned. The scrape had
    the title in hand and passed only the bare ASIN to the prefilter.

    A hide counts against the account whether or not we end the listing later, so
    the only useful place for these rules is before create_batch.

WHAT IT BLOCKS, in order (first match wins)
    pest        pest_filter.is_pest_title  -- pest control, pool chemicals
    pest-wide   pest_filter.wide_why       -- anything that could be read as a
                                              pesticide (flea/tick, dewormers,
                                              sanitisers, ozone/UV devices ...)
    radio       radio_filter.is_radio_title -- walkie-talkies, key fobs
    rf          wireless / RF-emitting devices. PriceYak creates the listing with
                no FCC ID specific and eBay hides it before our FCC guard can add
                one, so these are not submitted at all (Randy, 2026-12-03).
    banned      product types eBay has hidden for us under other policies

why(title) returns "<class>: <matched phrase>" or None. It never raises: a rule
module that fails to import is logged once and skipped, so sourcing keeps running
with the remaining rules (and says so).
"""
import logging
import re

log = logging.getLogger(__name__)

# Product types hidden under policies other than pesticides / electronic equipment.
# Each line names the listing(s) that taught us the rule.
BANNED = re.compile(r"(?:"
    # Product safety: "Stopwatt" plug-in power savers (3 hides, 2026-12-03)
    r"\bstop\s?watt\b|\b(power|electricity|energy)\s*sav(er|ers|ing)\s*(device|box|plug|pro)\b|"
    r"\belectricity\s*saving\b|"
    # Electronic equipment: general-service incandescent bulbs (2 hides, 2026-11-30)
    r"\bincandescent\b|"
    # Hormone creams / drugs (estriol cream hide 2026-11-28; no-drugs rule)
    r"\bestriol\b|\bestradiol\b|\bprogesterone\b|\bestrogen\s*cream\b|"
    # Sexual-enhancement pills (VigRX hide)
    r"\bvigrx\b|\bmale\s*enhancement\b|"
    # Skin-lightening soaps (Kojie San hides, 2026-11-23)
    r"\bkojic\b|\bkojie\b|\bhydroquinone\b|\bskin\s*(lighten|whiten|bleach)\w*|"
    # Weapons policy: pepper projectiles (Byrna hide), stun devices
    r"\bpepper\s*(spray|projectiles?|balls?|gel|gun)\b|\bbyrna\b|\bstun\s*gun\b|\btaser\b|"
    r"\bbrass\s*knuckles?\b|"
    # Emissions-control defeat devices (1 hide)
    r"\b(egr|dpf|def|cat|catalytic\s*converter)\s*delete\b|\bo2\s*sensor\s*spacer\b|"
    r"\bdefeat\s*device\b"
    r")", re.I)

# Product safety: child car seats and boosters (Maxi-Cosi, Cosco hides). The
# accessories that share the words are fine.
CAR_SEAT = re.compile(r"\b(booster|infant|baby|toddler|convertible|child|children'?s?|kids?)\b"
                      r"[^.]{0,40}?\bcar\s*seats?\b|\bbooster\s*(car\s*)?seats?\b", re.I)
CAR_SEAT_ACCESSORY = re.compile(r"\b(cover|covers|protector|organizer|cushion|mirror|toy|toys"
                                r"|travel\s*bag|bag|cart|stroller\s*hook|canopy|insert|liner"
                                r"|strap\s*covers?|head\s*support|kick\s*mat)\b", re.I)

# RF devices the FCC guard's title rules do not name. Remote training collars are
# 400-900 MHz transmitters; 36 were live with no FCC ID on 2026-12-03.
RF_EXTRA = re.compile(r"\b(shock|bark|training|e)[\s-]?collars?\b[^.]{0,60}?\bremote\b|"
                      r"\bremote\b[^.]{0,40}?\bcollars?\b|\bshock\s*collars?\b|"
                      r"\bwireless\s*(dog\s*)?fence\b|\binvisible\s*fence\b", re.I)

_warned = set()


def _warn_once(name, err):
    if name not in _warned:
        _warned.add(name)
        log.warning("title gate: %s rules are OFF (%s)", name, str(err).splitlines()[0][:120])


def _rf_scope(title):
    """The FCC guard's own RF title rules, so the two can never disagree."""
    try:
        import ai_ebay_fcc_guard as G
    except Exception as e:                      # heavy imports; never break sourcing
        _warn_once("FCC/RF", e)
        return None
    ok, why_ = G.in_rf_scope(title, "")
    return why_ if ok else None


def why(title, rf=True):
    """'<class>: <phrase>' if the title must not be submitted, else None."""
    t = (title or "").strip()
    if not t:
        return None
    try:
        import pest_filter
        if pest_filter.is_pest_title(t):
            return "pest: %s" % (pest_filter.why(t) or "match")
        w = pest_filter.wide_why(t)
        if w:
            return "pest-wide: %s" % w
    except Exception as e:
        _warn_once("pesticide", e)
    try:
        import radio_filter
        r = radio_filter.why(t) if radio_filter.is_radio_title(t) else None
        if r:
            return "radio: %s" % r
    except Exception as e:
        _warn_once("radio", e)
    m = BANNED.search(t)
    if m:
        return "banned: %s" % m.group(0).lower()
    m = CAR_SEAT.search(t)
    if m and not CAR_SEAT_ACCESSORY.search(t):
        return "banned: child car seat"
    if rf:
        m = RF_EXTRA.search(t)
        if m:
            return "rf: %s" % m.group(0).lower()
        r = _rf_scope(t)
        if r:
            return "rf: %s" % r
    return None


def blocked(title, rf=True):
    return why(title, rf=rf) is not None


def split(titles, rf=True):
    """({asin: title} allowed, {asin: reason} blocked) for a {asin: title} map."""
    ok, bad = {}, {}
    for asin, title in (titles or {}).items():
        r = why(title, rf=rf)
        if r:
            bad[asin] = r
        else:
            ok[asin] = title
    return ok, bad

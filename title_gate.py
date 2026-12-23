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
import fcc_scope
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
    r"\bdefeat\s*device\b|"
    # Cylinder-deactivation disablers. The IRC hide (2026-12-05) was "Range
    # Technology RA007 DFM Module ... GM V8" -- an AFM/DFM disabler. It carries
    # none of the words above, so the rule missed it entirely.
    r"\b(?:afm|dfm|mds)\s*(?:disabler?|delete|eliminat\w*|module|device)\b|"
    r"\brange\s*technology\b|"
    # Police-related items: red/blue strobes read as police impersonation
    # (1 IRC hide, "Magnetic Flashing Strobe Lights/w Controller, R/B").
    r"\b(?:police|law\s*enforcement)\s*(?:strobe|light\s*bar|lightbar|siren)\b|"
    r"\b(?:r/b|red[\s/&+-]*blue|blue[\s/&+-]*red)\b[^.]{0,30}?\b(?:strobe|light\s*bar|lightbar|visor\s*light|dash\s*light|grille\s*light)\b|"
    r"\b(?:strobe|light\s*bar|lightbar|visor\s*light|grille\s*light)\b[^.]{0,30}?\b(?:r/b|red[\s/&+-]*blue|blue[\s/&+-]*red)\b"
    r")", re.I)

# Product safety: child car seats and boosters (Maxi-Cosi, Cosco hides). The
# accessories that share the words are fine.
CAR_SEAT = re.compile(r"\b(booster|infant|baby|toddler|convertible|child|children'?s?|kids?)\b"
                      r"[^.]{0,40}?\bcar\s*seats?\b|\bbooster\s*(car\s*)?seats?\b", re.I)
CAR_SEAT_ACCESSORY = re.compile(r"\b(cover|covers|protector|organizer|cushion|mirror|toy|toys"
                                r"|travel\s*bag|bag|cart|stroller\s*hook|canopy|insert|liner"
                                r"|strap\s*covers?|head\s*support|kick\s*mat)\b", re.I)

# Product safety: plug-in "energy saver" boxes (EU Safety Gate alert 26393).
#
# Brand-agnostic on purpose. FOUR Stopwatt ASINs were hidden across 2026-12-02/03
# (B0H9YFJPFY, B0H856F24P, B0HCPK4JP6, B0HCPL7Z9H) and every one of them was
# caught only by the literal brand name in BANNED -- the same device under a new
# name walks straight through, and this category renames constantly. Two of the
# four, brand-stripped, already slipped the old rules:
#     "...Voltage Protector for Home Appliance, Electric Saver"   -> missed
#     "8 Pack Smart Plug Device, Power Plug Pro for Household"    -> missed
#
# Requires BOTH a saving claim AND a plug/box form factor, within 60 characters
# in either order. That is the line between the recalled device and legitimate
# goods: "Energy Saving LED Bulbs", efficient appliances, plain surge protectors
# and voltage protectors for refrigerators all carry one half and not the other.
# "socket", "outlet", "adapter" are deliberately NOT form words -- they appear in
# ordinary bulb and power-strip titles. Collateral-checked against every live
# listing with "plug" in the title. Caught by test.
_SAVE = (r"(?:electric(?:ity|al)?|power|energy|watt|kilowatt|kw)\s*sav(?:e|es|er|ers|ing|ings)"
         r"|sav(?:e|es|er|ers|ing|ings)\s*(?:on\s+)?(?:electric(?:ity)?|power|energy|watts?)")
_FORM = r"(?:plug|box|device|module|breaker)"
POWER_SAVER = re.compile(
    r"\bstop\s?watt\b|\bwatt\s*stopper\b"
    r"|\b(?:" + _SAVE + r")\b[^.]{0,60}?\b" + _FORM + r"\b"
    r"|\b" + _FORM + r"\b[^.]{0,60}?\b(?:" + _SAVE + r")\b"
    r"|\breduce\s+(?:your\s+)?(?:electric(?:ity)?|power|energy)\s*(?:bill|consumption|usage)\b"
    r"|\blower\s+(?:your\s+)?(?:electric(?:ity)?|energy|power)\s*bills?\b"
    r"|\bpower\s*factor\s*(?:correct\w*|saver|device|box)\b"
    # observed product name on a hidden listing with no saving claim in the title
    r"|\bpower\s*plug\s*pro\b", re.I)
# "Powersaves" on a Nintendo cheat cartridge means game SAVES, not watts:
# "Action Replay Powersaves Cheat Device for 3ds Games" matched power+sav+device
# and would have been blocked. Found in the cache sweep of 7,510 past titles.
# Caught by test.
POWER_SAVER_EXCLUDE = re.compile(
    r"\b(?:cheat|3ds|nintendo|amiibo|cartridge|console|action\s*replay"
    r"|playstation|xbox|wii|switch\s*games?|game\s*saves?|savegames?)\b", re.I)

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
        return "scope unavailable"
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
        return "hold: radio rules unavailable"
    m = BANNED.search(t)
    if m:
        return "banned: %s" % m.group(0).lower()
    m = CAR_SEAT.search(t)
    if m and not CAR_SEAT_ACCESSORY.search(t):
        return "banned: child car seat"
    m = POWER_SAVER.search(t)
    if m and not POWER_SAVER_EXCLUDE.search(t):
        return "banned: power-saver plug (%s)" % " ".join(m.group(0).lower().split())[:40]
    if rf:
        if fcc_scope.nonradio(t):
            return None
        signal = fcc_scope.signal(t)
        if signal:
            return "rf: " + signal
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

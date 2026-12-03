# -*- coding: utf-8 -*-
"""
Pesticide / pest-control intent filter -- the shared rule set behind all three
stages of the pesticide guard.

WHY THIS EXISTS
---------------
eBay issued listing violations for pesticides four times in Sep 2026 (brands API,
Combat, Smart Grower, CLOROX Pool&Spa). The account is on a final warning, so a
repeat is existential.

The mechanism we *thought* protected us -- PriceYak's `keyword` blacklist -- does
not fire for our pipeline. Measured 2026-10-15: "pest control" was in that list
from 2026-09-26, yet a listing titled "Peppermint Oil Spray for Rodents, Insects,
Pest Control" was created 2026-09-28 and went live; 7 other active listings
created on/after 09-26 also carry blacklisted words. Our pipeline lists by
submitting explicit ASINs via create_batch, which appears to bypass PriceYak's
keyword filtering entirely. So the guard has to be ours.

Three stages, cheapest first:
  Stage 1  is_pest_term(search_term)   -- block the intent, pre-scrape.
           Used by normalize_amazon_urls.py + every term generator.
  Stage 2  is_pest_title(title)        -- block the product, pre-list.
           Used by listing_prefilter.py.
  Stage 3  is_pest_type(type_value)    -- catch slip-throughs, post-list.
           Used by ai_ebay_pest_sweep.py (daily, airotate Step 0-PEST).

MEASURED (2026-10-15, against the 4 real violations + 2,927 active listings):
  is_pest_title  4/4 caught, 2/2927 flagged, 0 false positives
  is_pest_type   4/4 caught, 0/34 false positives on a random sample

Deliberately errs wide: per Randy 2026-09-26, "slightly over-banning products we
could have listed is OK -- safe-direction over-blocking is acceptable given the
final-warning stakes."
"""
import html
import re

# --------------------------------------------------------------------------
# EXEMPTIONS -- they veto a WEAK match only; STRONG (below) overrides them.
#
# These carry a pest-ish word but are not pest-control products. Without them
# the term filter deletes real revenue: "bug shield hood deflector" (automotive
# trim), "casio baby g-shock" (watches), "yellow bug light bulbs" (lighting),
# "above ground pool cover" (pool *equipment*, not pool chemicals), and
# "bluetooth mouse". Verified by hand over every loose match in amazon_urls.txt.
#
# Ordering matters: exemptions must NOT be checked first. The CLOROX violation
# title is "Clorox(R) Pool&Spa(TM) Shock Clear, for Crystal Clear Swimming Pool
# Water" -- "swimming pool" is an exempt phrase, so an exemption-first design
# let a real pesticide through. Hence the STRONG tier.
# --------------------------------------------------------------------------
EXEMPT = re.compile(r"(?:"
    r"bug\s*(deflector|shield|guard)|hood\s*(protector|shield|deflector)|wind\s*deflector|"
    r"bug\s*light\s*(bulb|film)|yellow\s*bug\s*light|bug\s*lights?\s*for\s*(outside|inside)|"
    r"\bg[\s\-]?shock\b|baby\s*g\b|"
    r"(above\s*ground|inflatable|kiddie|swimming)\s*pool|"
    r"pool\s*(cover|float|deck|platform|hose|filter|thermometer|ladder|pump|liner|noodle|party|toy)|"
    r"water\s*toys|ground\s*pool|sprinkler\s*pool|floating\s*activity|water\s*temp\w*\s*(for\s*)?pool|"
    r"(bluetooth|wireless|gaming|computer|optical|usb)\s*mouse|mouse\s*(pad|jiggler)|"
    r"weed\s*(bag|grinder)|tumble\s*weed|"
    r"chlorine\s*free|handbook"
    r")", re.I)

_TARGETS = (r"ant|ants|roach|cockroach|wasp|hornet|flea|fleas|tick|ticks|mite|mites|aphid|aphids|"
            r"spider|spiders|grub|grubs|moth|moths|gnat|gnats|vole|voles|mole|moles|rodent|rodents|"
            r"mouse|mice|rat|rats|weed|weeds|moss|mosquito|mosquitos|mosquitoes|bug|bugs|"
            r"insect|insects|fly|flies|silverfish|earwig|centipede|maggot")
_ACTIONS = (r"killer|killing|kill|kills|bait|baits|poison|repellent|repeller|repel|trap|traps|"
            r"trapper|catcher|control|bomb|fogger|zapper|swatter|station|stations|spray|dust|"
            r"granules|strip|strips|paper|tape|sticky|eliminat\w*|exterminat\w*")

# --------------------------------------------------------------------------
# PEST INTENT -- EPA-regulated pest control, plus pool/spa sanitising chemicals
# (eBay classes pool shock and chlorinating agents as pesticides: the API and
# CLOROX Pool&Spa violations were both pool chemicals, not insect products).
# --------------------------------------------------------------------------
PEST = re.compile(r"(?:"
    r"\b(pesticide|insecticide|rodenticide|herbicide|fungicide|miticide|larvicide|acaricide|"
    r"algaecide)s?\b|"
    r"\bpest\b|\bexterminat\w*|\bfumigat\w*|\bbti\b|"
    # target + action, in either order, within a short window
    r"\b(" + _TARGETS + r")\b[\s\w]{0,14}?\b(" + _ACTIONS + r")\b|"
    r"\b(" + _ACTIONS + r")\b[\s\w]{0,14}?\b(" + _TARGETS + r"|nest|pest)\b|"
    # named pest categories that need no action word
    r"\b(roach|cockroach|termite|termites|bed\s*bug|bedbug|mosquito|fruit\s*fly|fruit\s*flies|"
    r"house\s*fly|house\s*flies|fungus\s*gnat\w*|flying\s*insect|crawling\s*insect)\b|"
    r"\b(bait|sticky)\s*(station|stations|system|systems|trap|traps|strip|strips)\b|"
    r"\brepellent\b|\brepeller\b|\bzapper\b|\bswatter\b|"
    # pool / spa sanitising chemicals
    r"\bpool\b[\s\w]{0,14}?\b(shock|chlorin\w*|chemical|chemicals|clarifier|sanitiz\w*|"
    r"algaecid\w*|water\s*treatment|care|tablet|tablets|granul\w*)\b|"
    r"\b(shock|chlorin\w*|trichlor|dichlor|cyanuric|bromine)\b[\s\w]{0,14}?\b(pool|spa)\b|"
    r"\bchlorinating\b|\bbacteria\s*algae\b|\balgae\s*(and\s*)?bacteria\b|\bscoop\s*pool\b"
    r")", re.I)

# --------------------------------------------------------------------------
# Stage 3: the `Type` item specific. The single strongest signal found -- all
# four real violations declared themselves there even though two had innocuous
# titles: 'Pool Blend', 'Ant Killing Gel', 'Pest Control Spray', 'Pool Shock'.
# Narrow on purpose: it is matched against a short controlled field, not prose.
# --------------------------------------------------------------------------
#
# Bare 'pool', 'spa', 'shock' and 'sanitiz' were tried first and are WRONG here.
# Measured on a 400-listing sweep 2026-10-15: they produced 8 false positives --
# seven Type='Hand Sanitizer'/'Hand Sanitizer Gel' (a cosmetic, not a pesticide)
# and one Type='Pool Lounger' (an inflatable float). An earlier 34-listing sample
# had shown zero false positives, which was simply too small to surface them.
# Pool/spa words now require a chemical word alongside them.
PEST_TYPE = re.compile(r"(?:pest|insectic\w*|rodentic\w*|herbicid\w*|fungicid\w*|larvicid\w*|"
    r"miticid\w*|algaecid\w*|killer|killing|\bbait\b|repellent|repeller|\btrap\b|fogger|"
    r"exterminat\w*|fumigat\w*|chlorinating|"
    r"\b(pool|spa)\b[\s\w]{0,12}?\b(shock|blend|chemical|chemicals|clarifier|sanitiz\w*|"
    r"treatment|chlorin\w*|care|tablet|tablets|granul\w*|algaecid\w*)\b|"
    r"\b(shock|chlorin\w*|trichlor|dichlor|bromine|algaecid\w*)\b[\s\w]{0,12}?\b(pool|spa)\b"
    r")", re.I)

# --------------------------------------------------------------------------
# STRONG -- unambiguous pesticide signals that OVERRIDE every exemption.
# Uses [^.]{0,24} rather than [\s\w]{0,14} so that trademark symbols and
# ampersands ("Pool&Spa(TM) Shock") cannot split a phrase.
# --------------------------------------------------------------------------
STRONG = re.compile(r"(?:"
    r"\b(pesticide|insecticide|rodenticide|herbicide|fungicide|miticide|larvicide|acaricide|"
    r"algaecide)s?\b|"
    r"\bpest\s*(control|defense|killer)\b|\bexterminat\w*|\bfumigat\w*|"
    r"\b(roach|cockroach|termite|termites|bed\s*bug|bedbug)\b|"
    r"\brepellent\b|\brepeller\b|\bzapper\b|\bswatter\b|\bfogger\b|"
    r"\b(ant|ants|mosquito|rodent|rodents|flea|fleas|weed|weeds)\b[^.]{0,20}?"
    r"\b(killer|killing|kill|bait|baits|poison|gel|station|stations|trap|traps)\b|"
    r"\bpool\b[^.]{0,24}?\b(shock|chlorin\w*|clarifier|sanitiz\w*|algaecid\w*|"
    r"water\s*treatment|chemical|chemicals)\b|"
    r"\b(shock|chlorin\w*|trichlor|dichlor|cyanuric)\b[^.]{0,24}?\b(pool|spa)\b|"
    r"\bchlorinating\b"
    r")", re.I)


def _norm(s):
    """Lowercase and strip HTML entities/tags so &#174; etc. cannot split a phrase."""
    s = html.unescape(html.unescape(s or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip().lower()


# --------------------------------------------------------------------------
# STAGE 1 IS DELIBERATELY MORE AGGRESSIVE THAN STAGES 2-3.
#
# The asymmetry is the whole point. Wrongly purging a search term costs us one
# query out of ~16,700 -- invisible. Wrongly purging a *listing* ends live
# inventory, and wrongly keeping a pesticide risks the account. So Stage 1 drops
# anything that even mentions a pest target or a pesticide brand, subject to a
# hand-verified allowlist; Stages 2-3 stay precise (0 false positives measured).
#
# Pesticide brands matter because the term list is full of brand-only queries
# ("terro ant", "zevo flying insect") that carry no action word at all.
# --------------------------------------------------------------------------
PEST_BRANDS = re.compile(r"\b(terro|zevo|dynatrap|wondercide|advion|optigard|sentricon|hth|raid|"
    r"spectracide|tomcat|d-?con|bonide|catchmaster|black\s*flag|hot\s*shot|bengal|enoz|pestie|"
    r"mighty\s*mint|talstar|bifen|temprid|maxforce|demon\s*wp|suspend\s*sc|ortho\s*home|"
    r"bayer\s*advanced|harris\s*(roach|bed\s*bug)|safer\s*brand|thermacell|combat\s*(max|source))\b", re.I)

# Any mention of a pest target is enough at Stage 1.
TERM_TARGET = re.compile(r"\b(" + _TARGETS + r"|pest|pesticide|insecticide|rodenticide|herbicide|"
    r"fungicide|miticide|larvicide|algaecide|termite|termites|bedbug|bed\s*bug|vermin|"
    r"repellent|repeller|zapper|swatter|fogger|exterminat\w*|fumigat\w*)\b", re.I)

# Pool/spa chemistry at Stage 1 (equipment is caught by TERM_ALLOW below).
TERM_POOL = re.compile(r"\b(pool|spa)\b[^.]{0,24}?\b(shock|chlorin\w*|chemical|chemicals|care|"
    r"clarifier|sanitiz\w*|algaecid\w*|treatment|tablet|tablets|granul\w*|scoop)\b|"
    r"\b(shock|chlorin\w*|trichlor|dichlor|cyanuric|chlorinating|algaecid\w*)\b[^.]{0,24}?"
    r"\b(pool|spa)\b|\bbacteria\s*algae\b|\balgae\s*(and\s*)?bacteria\b", re.I)

# Hand-verified allowlist of non-pesticide uses of the words above.
TERM_ALLOW = re.compile(r"(?:"
    r"bug\s*(deflector|shield|guard)|hood\s*(protector|shield|deflector)|wind\s*deflector|"
    r"bug\s*light\s*(bulb|bulbs|film|floodlight)|yellow\s*bug\s*light|led\s*bug\s*bulb|"
    r"bug\s*lights?\s*for\s*(outside|inside)|bug\s*lights?\s*dusk|dusk\s*to\s*dawn\s*yellow\s*bug|"
    r"\bg[\s\-]?shock\b|baby\s*g\b|"
    r"spider[\s\-]?man|spiderman|spider\s*verse|kidsembrace|"
    r"(bluetooth|wireless|gaming|computer|optical|usb)\s*mouse|mouse\s*(pad|jiggler)|"
    r"weed\s*(bag|bags|grinder)|tumble\s*weed|rat\s*rod|"
    r"(above\s*ground|inflatable|kiddie|swimming)\s*pool\s*(set|cover|covers|liner|ladder|pump|"
        r"filter|deck|platform|for|hose|hoses)?\s*$|"
    r"pool\s*(cover|covers|float|floats|deck|platform|hose|hoses|filter|thermometer|ladder|pump|"
        r"liner|noodle|party|toy|toys)|water\s*toys|water\s*temp\w*|floating\s*activity|"
    r"chlorine\s*free|handbook|antenna|antique"
    r")", re.I)


# Bare action nouns, with no pest target named. The term list is full of these
# fragments ("liquid bait", "trap refill cartridges", "bait stations") because the
# autocomplete expander truncates queries. Over-blocks fishing bait and crab
# traps, which we accept.
TERM_ACTION_BARE = re.compile(r"\b(bait|baits|trap|traps|trapper|zapper|swatter|fogger|killer|"
    r"repellent|repeller|rodenticide|insecticide|pesticide)\b", re.I)


def is_pest_term(term):
    """Stage 1 -- aggressive. True if an Amazon *search term* so much as mentions a
    pest target, a pesticide brand, pool/spa chemistry, or a bare pest action."""
    t = _norm(term)
    if not t:
        return False
    # Pool/spa chemistry is checked BEFORE the allowlist: "pool care kit for above
    # ground pool" ends in an allowlisted equipment phrase but is still chemicals.
    if STRONG.search(t) or PEST_BRANDS.search(t) or TERM_POOL.search(t):
        return True
    if TERM_ALLOW.search(t):
        return False
    return bool(TERM_TARGET.search(t) or TERM_ACTION_BARE.search(t) or PEST.search(t))


def _match(text, weak_pattern):
    """Three-tier decision: STRONG wins outright, then exemptions, then the weak rule."""
    t = _norm(text)
    if not t:
        return None
    m = STRONG.search(t)
    if m:
        return m.group(0)
    if EXEMPT.search(t):
        return None
    m = weak_pattern.search(t)
    return m.group(0) if m else None


def is_pest_title(title):
    """Stage 2 -- True if a *product title* is a pest-control or pool-sanitising product."""
    return _match(title, PEST) is not None


def is_pest_type(type_value):
    """Stage 3 -- True if an eBay `Type` item specific indicates a pesticide."""
    return _match(type_value, PEST_TYPE) is not None


def why(text):
    """Return the matching substring (for logging), or None if the text is clean."""
    return _match(text, PEST) or _match(text, PEST_TYPE)


# --------------------------------------------------------------------------
# WIDE TIER (Randy, 2026-12-03: "make sure we have nothing that could possibly
# be interpreted as a pesticide").
#
# is_pest_title above answers "is this a pest-control product?" and is kept
# precise. This tier answers the wider question eBay's classifier may ask:
# anything that kills, repels or controls a living organism, including the
# neighbouring regulated classes that share the vocabulary --
#   * flea & tick treatments          (EPA-registered pesticides; 3 were live)
#   * dewormers / antiparasitic drugs (animal drugs; also the no-drugs rule)
#   * pond and lake water treatments  (same family as the pool-chemical hides)
#   * sanitisers, disinfectants, antibacterial / antifungal products
#   * ozone generators, UV-C sanitisers and sterilisers ("pesticide devices")
#   * animal deterrents, bird spikes, bug screens / nets / bug lights
#   * named disinfectant and flea-treatment brands
# It has NO exemptions and is expected to over-block. On 2026-12-03 it matched
# 70 of 5,322 live listings, all read by hand before they were ended. A title
# that carries a WIDE word harmlessly (a "non-sanitising" claim, say) is simply
# not listed; that is the accepted cost.
# --------------------------------------------------------------------------
WIDE = re.compile(r"(?:"
    r"\bfleas?\b|\bticks?\b(?!\s*tock)|\blice\b|"
    r"\bde-?worm\w*|\bwormers?\b|\bpraziquantel\b|\bpyrantel\b|\bfenbendazole\b|\bivermectin\b|"
    r"\bnitrofurazone\b|\bchlorhexidine\b|\bmiconazole\b|\bmiconahex\b|\bpermethrin\b|"
    r"\bpyrethr\w+|\bfipronil\b|\bimidacloprid\b|\bdeet\b|\bpicaridin\b|"
    r"\b(pond|lake)s?\b[^.]{0,45}?\b(treatment|clarifier|bacteria|enzyme|muck|sludge|algae)\b|"
    r"\b(treatment|clarifier|bacteria|enzyme|muck|sludge)\b[^.]{0,45}?\b(pond|lake)s?\b|"
    r"\bmuck\s*(away|out|reducer|remover|removal)\b|\bbeneficial\s+bacteria\b|"
    r"\bsanitiz\w*|\bsanitis\w*|\bsteriliz\w*|\bsterilis\w*|\bdisinfect\w*|"
    r"\banti[\s-]?bacterial\b|\banti[\s-]?microbial\b|\banti[\s-]?fungal\b|\banti[\s-]?viral\b|"
    r"\bgermicid\w*|\bbactericid\w*|\bvirucid\w*|\bbiocid\w*|"
    r"\bkills?\b[^.]{0,20}?\b(germs?|bacteria|virus\w*|mold|mildew|fungus|odors?)\b|"
    r"\buv[\s-]?c\b|\bozone\b|\bozonator\b|"
    r"\bdeterrent\w*|\brepel\w*|\bbird\s*spikes?\b|\banti[\s-]?bird\b|\bscarecrow\b|"
    r"\b(keeps?|keeping)\s+(bugs?|insects?|mosquito\w*|flies|pests?)\s+(out|away)\b|"
    r"\b(bug|bugs|insect|insects|mosquito)\s*(net\w*|screen\w*|barrier\w*|covers?|lights?|remover)\b|"
    r"\bnetting\b[^.]{0,20}?\b(bug|bugs|insect|insects)\b|"
    r"\b(mold|mildew)\b[^.]{0,20}?\b(remov\w+|kill\w*|cleaner|spray|control|inhibit\w*|prevent\w*)\b|"
    r"\b(algae|moss)\b[^.]{0,20}?\b(control|remov\w+|kill\w*|treatment|destroy\w*|clear)\b|"
    r"\bweeds?\b[^.]{0,20}?\b(barrier|control|prevent\w*|block\w*|stop\w*)\b|"
    r"\b(ozium|pine-?sol|lysol|clorox|microban|odoban|cedarcide|wondercide|seresto|frontline|"
    r"advantix|petarmor|tevrapet|firstact|nexgard|bravecto|capstar|vectra\s*3d)\b|"
    r"\bcoop\s*refresher\b|\bpoultry\s*dust\b|\bdiatomaceous\b|\bboric\s*acid\b|\bborax\b|\bneem\b|"
    r"\bcitronella\b|\bmoth\s*balls?\b|\bnaphthalene\b|"
    r"\bcedar\s*(blocks?|balls?|rings?|sachets?|hangers?\s*for\s*moths?)\b|"
    r"\bhypochlor\w+|\bbleach\b|\bwater\s*purification\s*(tablets?|drops?)\b|\bwater\s*preserv\w+|"
    r"\brooting\s*hormone\b|\bgrowth\s*regulator\b|\broot\s*killer\b|\bcopper\s*sulfate\b|"
    r"\bstump\s*(killer|remover)\b|\bseptic\s*(tank\s*)?treatment\b|\btotal\s*release\b"
    r")", re.I)


def wide_why(title):
    """The WIDE-tier phrase a title matches, or None. Checked AFTER is_pest_title."""
    t = _norm(title)
    if not t:
        return None
    m = WIDE.search(t)
    return m.group(0) if m else None


def is_pest_wide(title):
    """True if a title is a pesticide under the precise rule OR the wide tier."""
    return is_pest_title(title) or wide_why(title) is not None

# -*- coding: utf-8 -*-
"""
Radio-transmitter filter: walkie-talkies / two-way radios and car key fobs.

WHY: of the 107 listings in eBay's Issue Resolution Center on 2026-11-23, 22 were
"Electronic equipment policy" flags, and all but two of those were walkie-talkies /
two-way radios (Retevis, Pxton, kids' sets) or replacement key fobs. They sold twice
in the store's lifetime, so they are nearly pure policy risk. Built like the
pesticide guard (pest_filter.py), in the same three places:

  Stage 1  is_radio_term(search_term)  -- amazon_search_urls.add_search_terms
  Stage 2  is_radio_title(title)       -- listing_prefilter (when titles are known)
  Stage 3  is_radio_title(title)       -- ai_ebay_blacklist_sweep.py ends live ones daily

Wireless microphones are NOT covered: eBay flagged two standalone UHF microphone
sets, but most "wireless microphone" titles are karaoke speakers that have not been
flagged. Revisit if that changes.

Accessories with no transmitter (a silicone key-fob cover, a key-fob pouch) are
exempt.
"""
import re
from fcc_scope import passive

RADIO = re.compile(r"(?:"
    r"\b(?:frs|gmrs)\b(?!\s*(?:car|coupe|scion))|\bpoc\s+(?:handset|transceiver|walkie|push.to.talk)|"
    r"\b(?:replacement |transmitting )?keyless[ -]entry[ -](?:transmitter|remote)|"
    r"walkie[\s\-]*talk\w*|"
    r"\b(?:two|2)[\s\-]*way\s+radios?\b|"
    r"\b(?:frs|gmrs|poc)\b[^.]{0,20}\bradios?\b|\bradios?\b[^.]{0,20}\b(?:frs|gmrs)\b|"
    r"\b(?:ham|cb)\s+radios?\b|"
    r"\bkey[\s\-]*fobs?\b|\bkeyless\s+entry\b|\bremote\s+(?:car\s+)?key\b|"
    r"\bcar\s+key\s+(?:remote|replacement|programmer)\b|\bkey\s+programmer\b"
    r")", re.I)

EXEMPT = re.compile(r"\bkey[\s\-]*fobs?\s+(?:cover|case|holder|pouch|protector|keychain|key\s*chain|wallet|bag)\b|"
                    r"\b(?:cover|case|holder|pouch|protector|keychain)\s+for\s+[^.]{0,30}\bkey[\s\-]*fobs?\b|"
                    r"\bkey[\s\-]*fobs?\s+(?:kit\s+)?(?:hardware|leather|needlepoint|roll|webbing|wristlet)\b", re.I)


def _norm(s):
    return " ".join(str(s or "").replace("+", " ").split())


def why(text):
    """The matched phrase, or None."""
    t = _norm(text)
    m = RADIO.search(t)
    if re.search(r"(?i)\b(?:scion|toyota|subaru)\b.{0,35}\bfr[ -]?s\b", t):
        return None
    if not m or EXEMPT.search(t) or passive(t):
        return None
    return m.group(0).lower()


def is_radio_title(title):
    return why(title) is not None


def is_radio_term(term):
    return why(term) is not None

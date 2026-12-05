"""
Pre-submit ASIN filter -- drop ASINs PriceYak will predictably reject BEFORE
spending a create_batch attempt on them (and before they inflate the failure
rate). This is what turns the 5000-slot plan into actual listings: ~90% of
attempts fail, mostly on PERMANENT reasons that ARE knowable the second time.
Nothing used to remember them, so the same junk got re-submitted every cycle.

Drops an ASIN when it is:
  - blacklisted  : on data/blacklist.txt (VeRO/banned ASINs synced from the
                   PriceYak blacklist by the sweep + unsupported-item pipelines)
  - known_reject : on data/rejected_asins.txt -- an ASIN PriceYak already failed
                   for a PERMANENT reason (veromatic*, banned_*, max_source_price).
                   Populated by harvest_rejected_asins.py from /requests history.
  - duplicate    : already an ACTIVE PriceYak listing (live dedup; needs token).
  - dup_in_batch : repeated within the same submit call.
  - policy_quarantine : on data/policy_quarantine_asins.txt -- listing text carried
                   off-eBay content (external link / contact info) that could not
                   be redacted. See ai_ebay_policy_gate.py.
  - pest_asin    : on data/pest_asins.txt -- a known pesticide / pool-chemical
                   ASIN. Separate from blacklist.txt so the pesticide ledger
                   survives independently of PriceYak blacklist syncs, and so
                   "why was this dropped" stays answerable. See pest_filter.py.
  - pest_title   : the supplied title is a pest-control product (only checked
                   when the caller passes `titles`).
  - overpriced   : on data/overpriced_asins.txt -- the weekly price cull already
                   ended this ASIN's listing for sitting far above the eBay
                   market having never sold. Relisting it just burns another
                   create_batch slot and more $-cap on a known loser.

Fail-closed on the local lists (always applied); fail-open on the live duplicate
dedup (if the active-listing fetch fails, a duplicate just wastes one attempt --
never block real submissions over it). ASINs compare case-insensitively
(PriceYak lowercases product_ids; the scrapers store UPPERCASE).

Used by ai_relist_proven_sellers.submit_to_priceyak and
batch_uploader.upload_batch_to_priceyak.
"""

import os
import logging

import requests
import config

log = logging.getLogger(__name__)

DATA_DIR = os.path.join("..", "data")
BLACKLIST_FILE = os.path.join(DATA_DIR, "blacklist.txt")
REJECTED_FILE = os.path.join(DATA_DIR, "rejected_asins.txt")
# STAGE 2 OF THE PESTICIDE GUARD: every ASIN ever identified as a pesticide or
# pool-sanitising chemical, appended by ai_ebay_pest_sweep.py. Exact match only.
#
# This is deliberately NOT "ASIN pattern matching". ASIN prefixes encode Amazon's
# registration era, not product type -- measured 2026-10-15, the four violation
# ASINs' prefixes (B008/B01L/B0GH/B0CY) are shared by 14/5/41/9 legitimate active
# listings respectively, so any prefix rule would block real inventory and still
# miss most pesticides. An exact-match ledger is the only ASIN signal that works.
PEST_ASIN_FILE = os.path.join(DATA_DIR, "pest_asins.txt")
# ASINs whose listing text carried off-eBay content we could not safely redact
# (external sales link, contact details). Written by ai_ebay_policy_gate.py.
POLICY_QUARANTINE_FILE = os.path.join(DATA_DIR, "policy_quarantine_asins.txt")
# ASINs whose listing was ended by the weekly price cull for sitting far above
# the eBay market while never selling (ai_ebay_price_competitiveness --end-above,
# airotate Step 0-PRICE). Without this the loop never closed: the cull ended the
# listing, the next scrape found the same ASIN on the same Amazon browse page,
# and we paid another create_batch slot and another chunk of the $-cap to relist
# something already proven unsellable at our price.
#
# Kept in its own ledger rather than folded into rejected_asins.txt for the same
# reason pest_asins.txt is separate: that file means "PriceYak rejected this for
# a permanent reason", this one means "we listed it fine, it just cannot
# compete" -- and "why was this dropped" stays answerable.
OVERPRICED_FILE = os.path.join(DATA_DIR, "overpriced_asins.txt")
ACCOUNT_ID = config.PY_ACCOUNT_ID

_active_cache = None  # memoized set of active-listing ASINs (UPPERCASE), per process


class NoopResp:
    """Response-shim returned when a submit is filtered down to nothing, so
    callers' `resp.status_code == 200` / `resp.text` checks keep working."""
    status_code = 200
    text = "prefilter: nothing to submit (all ASINs filtered)"


def _load_set(path):
    s = set()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                a = ln.strip().upper()
                # Skip blank lines and '#' comments -- pest_asins.txt is annotated
                # with the violation dates each ASIN came from, and counting those
                # headers as ASINs made the loaded totals misleading.
                if a and not a.startswith("#"):
                    s.add(a)
    return s


def load_blacklist():
    return _load_set(BLACKLIST_FILE)


def load_rejected():
    return _load_set(REJECTED_FILE)


def load_pest_asins():
    return _load_set(PEST_ASIN_FILE)


def load_policy_quarantine():
    """ASINs quarantined by ai_ebay_policy_gate.py for un-redactable off-eBay
    content (external sales links, contact details, 'visit our website'). The
    file is TAB-annotated (asin<TAB>date<TAB>reason), so take the first field."""
    s = set()
    if os.path.exists(POLICY_QUARANTINE_FILE):
        with open(POLICY_QUARANTINE_FILE, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    s.add(ln.split("\t")[0].strip().upper())
    return s


def load_overpriced():
    return _load_set(OVERPRICED_FILE)


def active_asins(token, force=False):
    """Set of ASINs (UPPERCASE) that are ACTIVE PriceYak listings. Memoized per
    process; fails open (returns empty) so dedup never blocks submits."""
    global _active_cache
    if _active_cache is not None and not force:
        return _active_cache
    out, off = set(), 0
    h = {"Authorization": "Bearer " + token}
    try:
        while True:
            d = requests.get(
                "https://www.priceyak.com/v0/account/{}/listings".format(ACCOUNT_ID),
                headers=h, params={"count": 200, "offset": off}, timeout=120,
            ).json().get("data", [])
            if not d:
                break
            for it in d:
                a = (((it.get("product") or {}).get("product_id")) or it.get("seller_sku") or "").strip().upper()
                if a:
                    out.add(a)
            off += 200
            if off > 20000:
                break
        _active_cache = out
        log.info("prefilter: %d active-listing ASIN(s) loaded for duplicate dedup.", len(out))
    except Exception as e:  # noqa: BLE001 -- fail open, dedup is best-effort
        log.warning("prefilter: active-listing fetch failed (%s); skipping duplicate dedup.", e)
        _active_cache = set()
    return _active_cache


def filter_asins(asins, token=None, use_active=True, titles=None, fcc=True):
    """Return (kept, dropped) where dropped = {reason: [asins]}. Order preserved.

    `titles` is an optional {asin: title} map. Neither production caller has
    titles at submit time (both pass bare ASIN lists), so the pest *title* check
    only fires for callers that can supply them; bare-ASIN submissions are
    covered by the pest-ASIN ledger here and by the daily Stage 3 sweep.
    """
    bl = load_blacklist()
    rej = load_rejected()
    pest = load_pest_asins()
    quarantined = load_policy_quarantine()
    overpriced = load_overpriced()
    titles = titles or {}
    act = active_asins(token) if (use_active and token) else set()
    kept, seen = [], set()
    dropped = {"blacklisted": [], "known_reject": [], "duplicate": [], "dup_in_batch": [],
               "pest_asin": [], "pest_title": [], "policy_title": [], "overpriced": [],
               "policy_quarantine": []}
    gate_reasons = {}
    for a in asins:
        if not a:
            continue
        u = a.strip().upper()
        if u in seen:
            dropped["dup_in_batch"].append(a)
            continue
        seen.add(u)
        if u in bl:
            dropped["blacklisted"].append(a)
        elif u in pest:
            dropped["pest_asin"].append(a)
        elif u in quarantined:
            dropped["policy_quarantine"].append(a)
        elif titles.get(a) and _is_pest_title(titles[a]):
            dropped["pest_title"].append(a)
        elif titles.get(a) and _gate_decision(a, titles[a], fcc=fcc):
            # Everything else the pre-submit title gate refuses: wide pesticide
            # reading, radios, RF devices, banned product types (title_gate.py).
            gate_reasons[a] = _gate_decision(a, titles[a], fcc=fcc)
            key = "pest_title" if gate_reasons[a].startswith("pest") else "policy_title"
            dropped[key].append(a)
        elif u in rej:
            dropped["known_reject"].append(a)
        elif u in overpriced:
            dropped["overpriced"].append(a)
        elif u in act:
            dropped["duplicate"].append(a)
        else:
            kept.append(a)
    if gate_reasons:
        _log_gate(gate_reasons, titles)
    return kept, dropped


_fcc_cache = {}


def _gate_decision(asin, title, fcc=True):
    """Why this title must not be submitted, or None.

    RF is the one class that gets a second question. title_gate refuses EVERY
    RF-scope title because PriceYak creates the listing with no FCC ID and eBay
    hides it within minutes. But a device whose Amazon page publishes an FCC ID
    is perfectly listable -- the FCC guard puts the ID on the listing. So for
    an RF refusal we check the source page (fcc_gate) and let it through when
    an ID is actually published. Verified 2026-12-05: of 9 RF products eBay
    hid, the old radio_filter caught 0 and this scope catches 9; the UNIKOO 4G
    walkie-talkie (FCC ID 2BQXTP150N) is correctly allowed instead of blocked.

    Result is cached per ASIN so a batch never fetches the same page twice.
    """
    why = _gate_why(title)
    if not why or not why.startswith("rf:") or not fcc:
        return why
    if asin in _fcc_cache:
        allow, reason = _fcc_cache[asin]
    else:
        try:
            import fcc_gate
            allow, reason = fcc_gate.check(asin, title)
        except Exception as e:                  # never break sourcing
            log.warning("fcc_gate unavailable (%s); keeping the RF block", str(e)[:90])
            return why
        _fcc_cache[asin] = (allow, reason)
    if allow:
        log.info("  %s: RF but source page publishes %s -- allowed", asin, reason)
        return None
    return "rf: %s" % reason


def _gate_why(title):
    """title_gate.why, never breaking sourcing if the module cannot load."""
    try:
        import title_gate
    except Exception as e:          # pragma: no cover
        log.warning("title_gate unavailable (%s); policy title gate is OFF", e)
        return None
    return title_gate.why(title)


def _log_gate(reasons, titles):
    """Append what the title gate refused to data/title_gate_log.tsv (date, asin, reason, title)."""
    try:
        import datetime
        with open(os.path.join(DATA_DIR, "title_gate_log.tsv"), "a", encoding="utf-8") as f:
            day = datetime.date.today().isoformat()
            for a, r in reasons.items():
                f.write("%s\t%s\t%s\t%s\n" % (day, a, r, (titles.get(a) or "").replace("\t", " ")[:160]))
    except OSError as e:
        log.warning("could not write title gate log: %s", e)


def _is_pest_title(title):
    """Pest-title check that never breaks sourcing if the filter module is absent."""
    try:
        from pest_filter import is_pest_title
    except Exception as e:          # pragma: no cover
        log.warning("pest_filter unavailable (%s); pest title gate is OFF", e)
        return False
    return is_pest_title(title)


def clean(asins, token=None, use_active=True, label="", titles=None):
    """Filter `asins`, log a one-line summary, and return the kept list."""
    kept, dropped = filter_asins(asins, token=token, use_active=use_active, titles=titles)
    n_drop = sum(len(v) for v in dropped.values())
    if n_drop:
        summary = ", ".join("{} {}".format(len(v), k) for k, v in dropped.items() if v)
        log.info("prefilter%s: %d in -> %d kept, %d dropped (%s)",
                 (" " + label) if label else "", len(asins), len(kept), n_drop, summary)
    return kept

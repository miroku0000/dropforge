# -*- coding: utf-8 -*-
"""Scrape-time FCC gate: decide an RF product BEFORE the listing is created.

WHY (proposed 2026-12-02, built 2026-12-05)
    eBay hides an RF listing with no FCC ID within minutes of creation, and a
    hide counts against the account whether or not we end the listing later.
    The response so far was blunt: title_gate refuses EVERY RF-scope title, so
    a perfectly listable device with a published FCC ID never gets sourced.

    This gate replaces that blanket refusal with the actual question: does the
    source Amazon page publish an FCC ID? If yes the product is listable (the
    FCC guard will put the ID on the listing). If no, reject it here -- before
    submission -- and remember the ASIN so we never pay the fetch again.

SCOPE
    Only titles already in ai_ebay_fcc_guard.in_rf_scope() reach the network.
    Everything else returns allow immediately, so the cost is bounded to the
    RF slice of a scrape rather than the whole batch.

FAIL-OPEN vs FAIL-CLOSED
    A fetch that fails (Crawlbase error, bot block, timeout) returns
    allow=False with reason "unverified". For this gate that is the cheap
    direction: skipping one sourcing candidate costs nothing, while listing an
    RF device whose FCC ID we could not confirm risks a policy hide.
"""
import json
import logging
import os

log = logging.getLogger(__name__)

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
GATE_LOG = os.path.join(DATA_DIR, "fcc_gate_log.jsonl")


def _guard():
    import ai_ebay_fcc_guard as G
    return G


def in_scope(title):
    """True when the title is an RF device the gate must verify."""
    try:
        ok, _ = _guard().in_rf_scope(title or "", "")
        return bool(ok)
    except Exception as e:                      # never break sourcing
        log.warning("fcc_gate: RF scope check unavailable (%s)", str(e)[:100])
        return False


def check(asin, title, cb_token=None, fetch=None):
    """(allow, reason) for one sourcing candidate.

    allow=True  -> not RF, or RF with a published FCC ID
    allow=False -> RF with no FCC ID on the source page, or unverifiable
    """
    if not in_scope(title):
        return True, "not RF"
    G = _guard()
    if fetch is None:
        if cb_token is None:
            try:
                import alt_source
                cb_token = alt_source.crawlbase_token()
            except Exception as e:
                return False, "unverified: no crawlbase token (%s)" % str(e)[:60]

        def fetch(a):
            html, err = G.amazon_page(a, cb_token)
            if err or not html:
                raise RuntimeError(err or "empty page")
            return html

    try:
        html = fetch(asin)
    except Exception as e:
        return False, "unverified: source page fetch failed (%s)" % str(e)[:70]

    # find_fcc_id returns (value, where) -- (None, why-not) when absent.
    fcc, where = G.find_fcc_id(html)
    if fcc:
        return True, "FCC ID %s" % fcc
    return False, "RF device, no FCC ID on source page (%s)" % str(where)[:70]


def split(candidates, cb_token=None, fetch=None, log_path=GATE_LOG):
    """({asin: title} allowed, {asin: reason} rejected) for {asin: title}."""
    ok, bad = {}, {}
    for asin, title in (candidates or {}).items():
        allow, reason = check(asin, title, cb_token=cb_token, fetch=fetch)
        if allow:
            ok[asin] = title
        else:
            bad[asin] = reason
        if not allow:
            _log(log_path, {"asin": asin, "title": (title or "")[:120],
                            "allow": allow, "reason": reason})
    return ok, bad


def _log(path, row):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        import datetime
        row = dict(row, ts=datetime.datetime.now().isoformat())
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as e:
        log.warning("fcc_gate: could not append %s: %s", path, e)


def remember_rejects(asins):
    """Add rejected ASINs to the prefilter's known_reject ledger."""
    if not asins:
        return []
    try:
        return _guard().add_known_reject(list(asins))
    except Exception as e:
        log.warning("fcc_gate: known_reject update failed (%s)", str(e)[:100])
        return []

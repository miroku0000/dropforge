"""
Fill the item specifics eBay says are missing, so a rejected revision can go through.

WHY (2026-11-20)
    eBay keeps adding required item specifics to categories. A listing created before
    a requirement existed stays live, but every later revision of it -- new title, new
    description, a video -- is rejected with error 21919303 ("The item specific Model
    is missing ... Add Model to this listing"). The optimisation step retried the same
    request three times and gave up; that listing could then never be improved. The
    local "missing required specifics" check does not catch it (its cached category
    data showed nothing required for these listings).

WHAT IT DOES
    Only acts on a listing eBay has just rejected, and only for the names eBay listed:
      1. read the listing's current specifics (every value) and description (GetItem);
      2. ask the model for each missing value from the title + description -- it must
         answer null rather than guess (reuses ai_ebay_fix_categories.llm_specifics);
      3. revise the listing with the full set plus the new values. ItemSpecifics in a
         revise REPLACES the set, so the existing ones are always sent back.
    Model and MPN fall back to eBay's own "Does Not Apply" when the listing gives no
    value; nothing else is ever filled without evidence.

    recover() returns True when eBay accepted the specifics, and the caller then
    retries its original revision once. Every attempt is appended to
    data/specifics_recovery_log.jsonl.
"""

import os
import re
import json
import html
import time

EBAY_XML_URL = "https://api.ebay.com/ws/api.dll"
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data",
                        "specifics_recovery_log.jsonl")
ERROR_CODE = "21919303"
MISSING_RE = re.compile(r"The item specific\W*(.+?)\W*is missing", re.I)
NOT_APPLICABLE_OK = {"model", "mpn"}        # eBay's standard placeholder is valid here
MAX_SPECIFICS, MAX_VALUE_LEN = 45, 65
JUNK_VALUES = {"n/a", "na", "none", "null", "unknown", "not specified", "various", "00", "000"}


def missing_names(error_text):
    """Names eBay reported missing, in order, de-duplicated."""
    text = re.sub(r"[\xa0  ]|\\xa0", " ", str(error_text))
    out = []
    for n in MISSING_RE.findall(text):
        n = html.unescape(n).strip()
        if n and n not in out:
            out.append(n)
    return out


def _xml(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _call(name, body, token):
    import requests
    r = requests.post(EBAY_XML_URL, data=body.encode("utf-8"), timeout=60, headers={
        "X-EBAY-API-CALL-NAME": name, "X-EBAY-API-SITEID": "0",
        "X-EBAY-API-COMPATIBILITY-LEVEL": "967", "X-EBAY-API-IAF-TOKEN": token,
        "Content-Type": "text/xml"})
    return r.content.decode("utf-8", "ignore")       # r.text mis-decodes eBay's UTF-8


def get_listing(item_id, token):
    """({name: [values]}, title, plain-text description) of a live listing."""
    txt = _call("GetItem", (
        '<?xml version="1.0" encoding="utf-8"?><GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<ItemID>{item_id}</ItemID><DetailLevel>ReturnAll</DetailLevel>"
        "<IncludeItemSpecifics>true</IncludeItemSpecifics></GetItemRequest>"), token)
    specs = {}
    block = re.search(r"<ItemSpecifics>(.*?)</ItemSpecifics>", txt, re.S)
    for name, body in re.findall(r"<NameValueList><Name>(.*?)</Name>(.*?)</NameValueList>",
                                 block.group(1) if block else "", re.S):
        vals = [html.unescape(v) for v in re.findall(r"<Value>(.*?)</Value>", body, re.S)]
        if vals:
            specs[html.unescape(name)] = vals
    m = re.search(r"<Title>(.*?)</Title>", txt, re.S)
    title = html.unescape(m.group(1)) if m else ""
    m = re.search(r"<Description>(.*?)</Description>", txt, re.S)
    desc = ""
    if m:
        desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(m.group(1)))).strip()[:2500]
    return specs, title, desc


def revise_specifics(item_id, specs, token):
    """ReviseFixedPriceItem carrying only ItemSpecifics. Returns (ack, [messages])."""
    nvl = "".join(
        "<NameValueList><Name>%s</Name>%s</NameValueList>" % (
            _xml(n), "".join("<Value>%s</Value>" % _xml(str(v)[:MAX_VALUE_LEN]) for v in vals))
        for n, vals in list(specs.items())[:MAX_SPECIFICS] if vals)
    txt = _call("ReviseFixedPriceItem", (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<ReviseFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<Item><ItemID>{item_id}</ItemID><ItemSpecifics>{nvl}</ItemSpecifics></Item>"
        "</ReviseFixedPriceItemRequest>"), token)
    ack = (re.findall(r"<Ack>(.*?)</Ack>", txt) or ["Unknown"])[0]
    msgs = re.findall(r"<LongMessage>(.*?)</LongMessage>", txt)
    return ack, [re.sub(r"[\xa0  ]", " ", html.unescape(m)) for m in msgs]


def _log(row):
    try:
        row["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def choose_values(missing, inferred):
    """{name: value} to add: the model's answers, plus 'Does Not Apply' for Model/MPN
    it could not find. Names with no acceptable value are left out."""
    out = {}
    for n in missing:
        v = (inferred.get(n) or "").strip()
        if len(v) < 2 or v.lower() in JUNK_VALUES:      # "0", "N/A": not a value
            v = ""
        if v:
            out[n] = v[:MAX_VALUE_LEN]
        elif n.lower() in NOT_APPLICABLE_OK:
            out[n] = "Does Not Apply"
    return out


def recover(item_id, error_text, title=None, token=None, infer=None):
    """Add the specifics named in an eBay 21919303 error. True = eBay accepted them and
    the original revision is worth retrying. Never raises."""
    try:
        missing = missing_names(error_text)
        if not missing:
            return False
        if token is None:
            from ebay_limits import _load_token           # never import ebay_utils here
            token = _load_token()
        if infer is None:
            from ai_ebay_fix_categories import llm_specifics as infer
        added = {}
        for _ in range(2):                                  # eBay may name more on the retry
            specs, live_title, desc = get_listing(item_id, token)
            need = [n for n in missing if n not in specs]
            if not need:
                return bool(added)
            got = choose_values(need, infer(title or live_title, need, desc) or {})
            lacking = [n for n in need if n not in got]
            if lacking:
                print("[SPECIFICS] %s: no value found for %s -- leaving the listing as it is" % (
                    item_id, ", ".join(lacking)))
                _log({"item": item_id, "missing": missing, "ok": False,
                      "reason": "no value for " + ", ".join(lacking)})
                return False
            for n, v in got.items():
                specs[n] = [v]
            ack, msgs = revise_specifics(item_id, specs, token)
            added.update(got)
            if ack in ("Success", "Warning"):
                print("[SPECIFICS] %s: added %s" % (
                    item_id, ", ".join("%s=%s" % kv for kv in added.items())))
                _log({"item": item_id, "missing": missing, "ok": True, "added": added})
                return True
            more = [n for n in missing_names("; ".join(msgs)) if n not in missing]
            if not more:
                print("[SPECIFICS] %s: eBay rejected the specifics: %s" % (
                    item_id, "; ".join(msgs)[:200]))
                _log({"item": item_id, "missing": missing, "ok": False, "added": added,
                      "reason": "; ".join(msgs)[:300]})
                return False
            missing += more
        _log({"item": item_id, "missing": missing, "ok": False, "reason": "still missing after 2 rounds"})
        return False
    except Exception as e:
        print("[SPECIFICS] %s: recovery failed (%s)" % (item_id, str(e)[:120]))
        return False

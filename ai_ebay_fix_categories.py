"""
Recategorize mis-categorized listings using the market as the category oracle.

PROBLEM
  PriceYak's auto-categorizer drops ~30% of the store (935 of 3,122 listings on
  2026-09-21) into eBay "Other ..." catch-alls (Other Tools & Workshop Equipment,
  Other Health & Beauty, Other Baby, ...). An ESP32 dev board sat in "Other Health
  & Beauty". Buyers browsing or filtering by category never see those listings,
  and eBay's search ranks a listing in the wrong leaf below correctly placed ones.

WHY THIS APPROACH
  eBay retired every category-lookup API for this keyset (Taxonomy 403,
  GetCategories / GetSuggestedCategories 410 -- see ai_ebay_fix_antique_categories).
  The Browse API still works and every competing listing it returns carries its
  leaf category id + name. So for each candidate we search the SAME product and
  let the market vote: if >= MIN_VOTES comparable listings agree on one leaf
  category with >= MIN_SHARE of the votes, and it is not itself an "Other"
  catch-all, that is the category. Our own listing is excluded from the vote.

CHANGE
  ReviseFixedPriceItem sets PrimaryCategory + ConditionID=1000 (eBay requires a
  condition when the category changes). Ack Success/Warning = applied. Proven to
  persist through PriceYak's own revises (the Sep-16 antique fixes still hold).
  Failures (e.g. required item specifics for the new leaf) are recorded in the
  state file and not retried for RETRY_DAYS.

Usage:
    python ai_ebay_fix_categories.py                    # dry-run on 'Other ...' listings
    python ai_ebay_fix_categories.py --apply --max 150  # airotate Step 0-CAT2 (daily)
    python ai_ebay_fix_categories.py --all --dry-run    # audit every listing, not just 'Other'
    python ai_ebay_fix_categories.py --item 227314047027 --apply
"""

import os
import re
import io
import csv
import json
import glob
import time
import argparse
import logging
import collections
from datetime import datetime

import requests
import config
from ebay_limits import _load_token as load_ebay_token       # never import ebay_utils (minutes)
from ai_ebay_price_competitiveness import query_terms

try:
    from notify import send as notify_send
except Exception:
    def notify_send(title, message, priority="default", tags=None):
        return False

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

DATA_DIR = os.path.join("d:\\", "zikprocessor", "data")
STATE_FILE = os.path.join(DATA_DIR, "category_fix_state.json")
TRAFFIC_GLOB = os.path.join(os.path.expanduser("~"), "Downloads", "eBay-ListingsTrafficReport-*.csv")
BROWSE_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
EBAY_XML_URL = "https://api.ebay.com/ws/api.dll"

MIN_VOTES = 5        # comparable listings that must share the winning leaf
MIN_SHARE = 0.35     # winner's share of all voting comparables (with the model check; 0.5 without)
MIN_SHARE_NO_LLM = 0.5
BROWSE_LIMIT = 30
RETRY_DAYS = 30      # don't retry a failed revise for this long
MODEL = "gpt-4o"
LLM_CHUNK = 40

# The market vote alone has two failure modes a threshold can't separate: sibling
# leaves splitting the vote (Canteens 40% vs Vacuum Flasks 23% -- either beats
# "Other Fitness"), and search noise (a data-recovery drive "winning" Personal
# Finance software at 45%). A model reading the title resolves both.
LLM_POLICY = """You review proposed eBay category changes for a drop-shipping store's listings.
For each row you get: item_id, title, current_category, proposed_category, votes (how many comparable
eBay listings use the proposed leaf), total (comparables that voted), breakdown (top leaves and counts).
Approve a move only when the proposed leaf is a correct, specific home for the product in the title
(it is what a shopper would browse to find it). Reject when the proposal is a different product type,
an accessory/related category, a media/software/collectibles leaf for a physical good, or when the
title is ambiguous. A sibling leaf that also fits is still an approval (any correct leaf beats "Other").
Return STRICT JSON: {"decisions":[{"item_id":"...","ok":true|false,"reason":"<10 words"}]}"""


# ------------------------------------------------------------------ data
def py_login():
    return requests.post("https://www.priceyak.com/v0/account/{}/api_login".format(config.PY_ACCOUNT_ID),
                         json={"api_key": config.PY_API_KEY}, timeout=30).json()["token"]


def get_active_listings(token):
    h = {"Authorization": "Bearer " + token}
    items, off = [], 0
    while True:
        d = requests.get("https://www.priceyak.com/v0/account/{}/listings".format(config.PY_ACCOUNT_ID),
                         headers=h, params={"count": 200, "offset": off}, timeout=120).json().get("data", [])
        if not d:
            break
        items += d
        off += 200
        if off > 20000:
            break
    return items


def category_names_from_traffic():
    """{ebay_item_id: category_name} from the latest traffic report -- the only bulk
    id->name source left (GetMyeBaySelling returns ids without names)."""
    paths = glob.glob(TRAFFIC_GLOB)
    if not paths:
        return {}
    raw = open(max(paths, key=os.path.getmtime), encoding="utf-8-sig", errors="ignore").read().splitlines()
    hdr = next((i for i, l in enumerate(raw) if "Total impressions" in l), None)
    if hdr is None:
        return {}
    out = {}
    for r in csv.DictReader(io.StringIO("\n".join(raw[hdr:]))):
        iid = re.sub(r"[^0-9]", "", r.get("eBay item ID") or "")
        if iid:
            out[iid] = (r.get("Category") or "").strip()
    return out


def load_state():
    try:
        return json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        return {"fixed": {}, "failed": {}, "skipped": {}}


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    json.dump(state, open(STATE_FILE, "w", encoding="utf-8"), indent=2)


# ------------------------------------------------------------------ the market vote
def market_category(ebay_token, listing, query):
    """Return (winner_id, winner_name, votes, total, breakdown) for a Browse query."""
    h = {"Authorization": "Bearer " + ebay_token, "Accept": "application/json", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
    try:
        r = requests.get(BROWSE_URL, headers=h, timeout=40,
                         params={"q": query, "limit": BROWSE_LIMIT, "filter": "buyingOptions:{FIXED_PRICE}"})
        items = r.json().get("itemSummaries") or [] if r.status_code == 200 else []
    except Exception as e:
        log.warning("browse failed for %r: %s", query, e)
        items = []
    votes = collections.Counter()
    names = {}
    mine = str(listing.get("itemid"))
    for it in items:
        if mine and mine in (it.get("itemId") or ""):      # itemId looks like "v1|2273140...|0"
            continue
        cats = it.get("categories") or []
        if not cats:
            continue
        cid, cname = cats[0].get("categoryId"), cats[0].get("categoryName") or ""
        if not cid:
            continue
        votes[cid] += 1
        names[cid] = cname
    total = sum(votes.values())
    if not total:
        return None, None, 0, 0, {}
    cid, n = votes.most_common(1)[0]
    return cid, names.get(cid, ""), n, total, {names.get(k, k): v for k, v in votes.most_common(4)}


def llm_confirm(rows):
    """rows: list of dicts with item_id/title/current/proposed/votes/total/breakdown.
    Returns {item_id: (ok, reason)}; on any failure returns {} (caller treats as unconfirmed)."""
    out = {}
    try:
        from openai import OpenAI
        client = OpenAI(api_key=config.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY"))
    except Exception as e:
        log.warning("OpenAI unavailable (%s); no moves will be confirmed", e)
        return out
    for i in range(0, len(rows), LLM_CHUNK):
        chunk = rows[i:i + LLM_CHUNK]
        try:
            resp = client.chat.completions.create(
                model=MODEL, temperature=0.0, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": LLM_POLICY},
                          {"role": "user", "content": json.dumps({"rows": chunk})}])
            for d in (json.loads(resp.choices[0].message.content or "{}").get("decisions") or []):
                out[str(d.get("item_id"))] = (bool(d.get("ok")), (d.get("reason") or "")[:80])
        except Exception as e:
            log.warning("model check failed for a chunk: %s", e)
    return out


def decide(ebay_token, listing):
    """Try brand+model first (exact product), then the title. Returns a dict or None."""
    brand = (listing.get("brand") or "").strip()
    title = listing.get("title") or ""
    queries = []
    m = re.search(r"\b([A-Z0-9][A-Z0-9\-]{3,}[0-9][A-Z0-9\-]*)\b", title)   # a model-like token
    if brand and m:
        queries.append(f"{brand} {m.group(1)}")
    queries.append(query_terms(f"{brand} {title}".strip()))
    best = None
    for q in queries:
        cid, cname, n, total, breakdown = market_category(ebay_token, listing, q)
        if not cid:
            continue
        cand = {"query": q, "cat_id": cid, "cat_name": cname, "votes": n, "total": total,
                "share": n / total, "breakdown": breakdown}
        if n >= MIN_VOTES and cand["share"] >= MIN_SHARE:
            return cand
        if best is None or n > best["votes"]:
            best = cand
    return best   # may be a weak result; caller checks thresholds


# ------------------------------------------------------------------ eBay revise
def _xml(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def revise_category(item_id, category_id, ebay_token, specifics=None, site_id="0"):
    """ReviseFixedPriceItem: new PrimaryCategory + ConditionID, optionally adding
    ItemSpecifics the new leaf requires. site_id "100" = eBay Motors (Parts &
    Accessories leaves are rejected as 'not valid' on site 0)."""
    spec_xml = ""
    if specifics:
        spec_xml = "<ItemSpecifics>" + "".join(
            f"<NameValueList><Name>{_xml(n)}</Name><Value>{_xml(v)}</Value></NameValueList>"
            for n, v in specifics.items() if v) + "</ItemSpecifics>"
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<ReviseFixedPriceItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Item><ItemID>{iid}</ItemID>"
        "<PrimaryCategory><CategoryID>{cat}</CategoryID></PrimaryCategory>"
        "<ConditionID>1000</ConditionID>{spec}"
        "</Item></ReviseFixedPriceItemRequest>"
    ).format(iid=item_id, cat=category_id, spec=spec_xml)
    headers = {
        "X-EBAY-API-CALL-NAME": "ReviseFixedPriceItem", "X-EBAY-API-SITEID": site_id,
        "X-EBAY-API-COMPATIBILITY-LEVEL": "967", "X-EBAY-API-IAF-TOKEN": ebay_token,
        "Content-Type": "text/xml",
    }
    r = requests.post(EBAY_XML_URL, data=body.encode("utf-8"), headers=headers, timeout=60)
    txt = r.content.decode("utf-8", "ignore")      # r.text mis-decodes eBay's UTF-8 as latin-1
    ack = (re.findall(r"<Ack>(.*?)</Ack>", txt) or ["Unknown"])[0]
    msgs = re.findall(r"<LongMessage>(.*?)</LongMessage>", txt) or re.findall(r"<ShortMessage>(.*?)</ShortMessage>", txt)
    # eBay pads these messages with non-breaking spaces ("Color\xa0is missing") -- normalise
    msgs = [re.sub(r"[\xa0  ]", " ", m).replace("&apos;", "'") for m in msgs]
    return ack, msgs


MISSING_RE = re.compile(r"The item specific\W*(.+?)\W*is missing", re.I)


def get_item_specifics(item_id, ebay_token):
    """(current ItemSpecifics, plain-text description) of a listing via GetItem. The
    specifics are needed because ItemSpecifics in a Revise REPLACES the whole set --
    sending only the new one wipes Brand/MPN/UPC. The description gives the model
    values the title lacks (Color, dimensions, material)."""
    body = ('<?xml version="1.0" encoding="utf-8"?><GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            f"<ItemID>{item_id}</ItemID><DetailLevel>ReturnAll</DetailLevel>"
            "<IncludeItemSpecifics>true</IncludeItemSpecifics></GetItemRequest>")
    r = requests.post(EBAY_XML_URL, data=body.encode("utf-8"), timeout=60, headers={
        "X-EBAY-API-CALL-NAME": "GetItem", "X-EBAY-API-SITEID": "0", "X-EBAY-API-COMPATIBILITY-LEVEL": "967",
        "X-EBAY-API-IAF-TOKEN": ebay_token, "Content-Type": "text/xml"})
    out = {}
    txt = r.content.decode("utf-8", "ignore")
    for name, block in re.findall(r"<NameValueList><Name>(.*?)</Name>(.*?)</NameValueList>", txt, re.S):
        vals = re.findall(r"<Value>(.*?)</Value>", block)
        if vals:
            out[name.replace("&amp;", "&")] = vals[0].replace("&amp;", "&")
    desc = ""
    m = re.search(r"<Description>(.*?)</Description>", txt, re.S)
    if m:
        import html as _html
        desc = _html.unescape(m.group(1))
        desc = re.sub(r"<[^>]+>", " ", desc)
        desc = re.sub(r"\s+", " ", desc).strip()[:2500]
    return out, desc


def llm_specifics(title, names, description=""):
    """Ask the model for the values of required item specifics from the title (and
    the listing description when available). Returns {name: value} for the values
    it is confident about only."""
    try:
        from openai import OpenAI
        client = OpenAI(api_key=config.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY"))
        resp = client.chat.completions.create(
            model=MODEL, temperature=0.0, response_format={"type": "json_object"},
            messages=[{"role": "system", "content":
                       "Extract eBay item-specific values from a product title and description. For each requested name "
                       "give the value exactly as a seller would enter it (e.g. Volume '32 fl oz', Material 'Microfiber', "
                       "Item Length '12 in', Color 'Black', Handedness 'Right-Handed', Playable Media Format 'DVD', "
                       "Size '70 x 38 in', Golf Club Type 'Complete Set'). If neither the title nor the description states it "
                       "and it cannot be inferred with confidence, use null -- never guess. "
                       'Return STRICT JSON: {"values":{"<name>":"<value>|null"}}'},
                      {"role": "user", "content": json.dumps({"title": title, "description": description[:2500], "names": names})}])
        vals = json.loads(resp.choices[0].message.content or "{}").get("values") or {}
        return {n: str(v).strip() for n, v in vals.items() if v and n in names}
    except Exception as e:
        log.warning("specifics extraction failed: %s", e)
        return {}


def apply_with_recovery(iid, cat_id, title, ebay_token):
    """Revise; on 'category not valid' retry on the eBay Motors site; on 'item specific X is
    missing' extract X from the title and retry (up to 3 rounds). Returns (ack, msgs, note)."""
    site, specifics, notes, added, desc = "0", None, [], {}, ""
    for _ in range(8):
        ack, msgs = revise_category(iid, cat_id, ebay_token, specifics, site)
        if ack in ("Success", "Warning"):
            return ack, msgs, "; ".join(notes)
        text = "; ".join(msgs)
        if "category is not valid" in text.lower():
            if site == "0":
                site = "100"; notes.append("retried on eBay Motors site")
                continue
            return ack, msgs, "eBay Motors leaf: an ebay.com listing cannot be revised into it (needs relist)"
        missing = [m for m in MISSING_RE.findall(text) if m not in added]
        if missing:
            if specifics is None:                       # first time: start from the live set
                specifics, desc = get_item_specifics(iid, ebay_token)
                notes.append(f"kept {len(specifics)} existing specifics")
            got = llm_specifics(title, missing, desc)
            if not got:
                return ack, msgs, "could not infer " + ", ".join(missing) + " from the title"
            specifics.update(got)
            added.update(got)
            notes.append("added " + ", ".join(f"{k}={v}" for k, v in got.items()))
            continue
        return ack, msgs, "; ".join(notes)
    return ack, msgs, "; ".join(notes) + "; gave up after retries"


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description="Recategorize listings by market vote (eBay Browse)")
    ap.add_argument("--apply", action="store_true", help="Revise on eBay (default: dry-run)")
    ap.add_argument("--dry-run", action="store_true", help="Explicit dry-run (same as omitting --apply)")
    ap.add_argument("--all", action="store_true", help="Audit every listing, not only those in 'Other ...'")
    ap.add_argument("--max", type=int, default=150, help="Max listings evaluated per run (Browse calls)")
    ap.add_argument("--item", help="Only this eBay item id")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--no-llm", action="store_true", help="Skip the model check (then a 50%% share is required)")
    ap.add_argument("--retry-failed", action="store_true", help="Re-attempt listings whose last revise failed")
    args = ap.parse_args()
    apply = args.apply and not args.dry_run
    min_share = MIN_SHARE_NO_LLM if args.no_llm else MIN_SHARE
    os.makedirs(DATA_DIR, exist_ok=True)

    state = load_state()
    now = time.time()
    names = category_names_from_traffic()
    listings = [l for l in get_active_listings(py_login()) if (l.get("quantity") or 0) > 0 and l.get("title")]
    log.info("%d active listings; %d with a category name from the traffic report", len(listings), len(names))

    def is_other(iid):
        return names.get(iid, "").lower().startswith("other")

    cands = []
    for l in listings:
        iid = str(l.get("itemid"))
        if args.item and iid != args.item:
            continue
        if iid in state["fixed"]:
            continue
        f = state["failed"].get(iid)
        if args.retry_failed:
            if not f:
                continue
            cands.append(l)
            continue
        if f and now - f.get("t", 0) < RETRY_DAYS * 86400:
            continue
        s = state["skipped"].get(iid)
        if s and now - s.get("t", 0) < RETRY_DAYS * 86400:
            continue
        if not args.all and not args.item and not is_other(iid):
            continue
        cands.append(l)
    n_other = sum(1 for l in listings if is_other(str(l.get("itemid"))))
    log.info("candidates: %d (%d listings in 'Other ...' overall); evaluating up to %d", len(cands), n_other, args.max)
    cands = cands[: args.max]
    if not cands:
        print("nothing to do"); return

    ebay_token = load_ebay_token()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report = os.path.join(DATA_DIR, f"category_fix_{ts}.csv")
    fixed = weak = same = other = failed = rejected = 0
    fh = open(report, "w", newline="", encoding="utf-8")
    w = csv.writer(fh)
    w.writerow(["result", "item_id", "from_category", "to_category_id", "to_category", "votes", "total", "query", "title", "note"])

    # Phase 1: market vote
    proposals = []
    for l in cands:
        iid = str(l.get("itemid"))
        cur_id, cur_name = str(l.get("category") or ""), names.get(iid, "")
        d = decide(ebay_token, l)
        title = (l.get("title") or "")[:70]
        if not d or d["votes"] < MIN_VOTES or d["share"] < min_share:
            weak += 1
            state["skipped"][iid] = {"t": int(now), "why": "weak vote"}
            w.writerow(["WEAK", iid, cur_name, d and d["cat_id"], d and d["cat_name"], d and d["votes"], d and d["total"],
                        d and d["query"], title, json.dumps(d["breakdown"]) if d else ""])
            continue
        if d["cat_id"] == cur_id:
            same += 1
            state["skipped"][iid] = {"t": int(now), "why": "already there"}
            w.writerow(["SAME", iid, cur_name, d["cat_id"], d["cat_name"], d["votes"], d["total"], d["query"], title, ""])
            continue
        if d["cat_name"].lower().startswith("other"):
            other += 1
            state["skipped"][iid] = {"t": int(now), "why": "market also uses Other"}
            w.writerow(["OTHER", iid, cur_name, d["cat_id"], d["cat_name"], d["votes"], d["total"], d["query"], title, ""])
            continue
        proposals.append((l, iid, cur_name, d, title))

    # Phase 2: model sanity check on every proposed move
    verdicts = {}
    if proposals and not args.no_llm:
        verdicts = llm_confirm([{"item_id": iid, "title": title, "current_category": cur_name,
                                 "proposed_category": d["cat_name"], "votes": d["votes"], "total": d["total"],
                                 "breakdown": d["breakdown"]} for _, iid, cur_name, d, title in proposals])
        log.info("model check: %d proposals, %d approved", len(proposals), sum(1 for v in verdicts.values() if v[0]))

    # Phase 3: apply
    for l, iid, cur_name, d, title in proposals:
        if not args.no_llm:
            ok, why = verdicts.get(iid, (False, "no verdict"))
            if not ok:
                rejected += 1
                state["skipped"][iid] = {"t": int(now), "why": "model rejected: " + why}
                w.writerow(["REJECTED", iid, cur_name, d["cat_id"], d["cat_name"], d["votes"], d["total"], d["query"], title, why])
                print(f"  [model no] {iid}: '{cur_name}' -> '{d['cat_name']}' ({d['votes']}/{d['total']})  {title[:45]} :: {why}")
                continue
        line = f"{iid}: '{cur_name}' -> '{d['cat_name']}' ({d['votes']}/{d['total']} votes)  {title[:50]}"
        if not apply:
            fixed += 1
            print("  [DRY] " + line)
            w.writerow(["WOULD_FIX", iid, cur_name, d["cat_id"], d["cat_name"], d["votes"], d["total"], d["query"], title, ""])
            continue
        ack, msgs, note = apply_with_recovery(iid, d["cat_id"], l.get("title") or "", ebay_token)
        if ack in ("Success", "Warning"):
            fixed += 1
            state["fixed"][iid] = {"t": int(now), "from": cur_name, "to": d["cat_name"], "to_id": d["cat_id"], "note": note}
            state["failed"].pop(iid, None)
            print("  FIXED " + line + (f"  [{note}]" if note else ""))
            w.writerow(["FIXED", iid, cur_name, d["cat_id"], d["cat_name"], d["votes"], d["total"], d["query"], title, note[:150]])
        else:
            failed += 1
            state["failed"][iid] = {"t": int(now), "why": "; ".join(msgs)[:200], "to_id": d["cat_id"], "to": d["cat_name"], "note": note}
            print("  FAILED " + line + " :: " + "; ".join(msgs)[:120] + (f"  [{note}]" if note else ""))
            w.writerow(["FAILED", iid, cur_name, d["cat_id"], d["cat_name"], d["votes"], d["total"], d["query"], title, (note + " | " + "; ".join(msgs))[:300]])
        time.sleep(0.3)
    fh.close()
    if apply:
        save_state(state)   # dry runs leave no memory; applied runs remember fixes/failures/skips

    verb = "fixed" if apply else "would fix"
    summary = (f"{verb} {fixed} | model rejected {rejected} | weak vote {weak} | already right {same} | "
               f"market also 'Other' {other} | failed {failed} | {n_other} listings still in 'Other ...'")
    log.info("category fix: " + summary)
    log.info("Report -> %s", report)
    print("=" * 64 + f"\nCATEGORY FIX {'(DRY RUN) ' if not apply else ''}{summary}\n" + "=" * 64)
    if apply and not args.no_push and (fixed or failed):
        notify_send(f"eBay categories: fixed {fixed}",
                    f"Recategorized {fixed} listing(s) by market vote; {failed} failed; "
                    f"{max(0, n_other - fixed)} still in 'Other ...' catch-alls.",
                    priority="default", tags="card_index_dividers")


if __name__ == "__main__":
    main()

"""
AI price optimizer -- daily per-listing margin tuning through PriceYak.

WHY
  PriceYak prices every listing from ONE source-level pricer: cost + margin.
  With "sales-based reprice" on, anything that hasn't sold in 3 days sits at
  the 15% floor, and anything that just sold jumps to 26%. That is blind to
  demand: a listing 40% BELOW the median comparable eBay offer with watchers
  and a high click-through rate is left at 15% (money on the table), while a
  listing with 800 impressions, clicks, zero sales and a price 20% above the
  market never gets a nudge. Per-listing `override_pricer` is the lever.

WHAT IT DOES (once a day, airotate Step 0-AIPRICE)
  1. Pull active listings (PriceYak), the 31-day eBay traffic report
     (impressions / page views / CTR / sold per listing) and, for a bounded set
     of candidates, the median comparable eBay price (Browse API).
  2. Ask GPT-4o for a target margin per candidate, given a written policy.
  3. Enforce hard guardrails in code (floor, ceiling, max step/day, max
     changes/run, never cut a listing that sold in the last 3 days, never touch
     zero-impression listings), then write `override_pricer` = the source pricer
     with the target margin, and `force_revise` so PriceYak reprices now.
  4. Remember every override in data/price_optimizer_state.json, and on the
     NEXT run check that prices actually moved the expected way. If the
     mechanism is not working (>= 10 checked, none moved) it stops applying
     and raises an urgent alert instead of silently doing nothing.

GUARDRAILS (code, not the model)
  floor   = max(MARGIN_FLOOR_ABS, live sales_ranges floor - 3)   (12% today:
            5%-off offers still leave ~7%; the margin guard's ratchet is honoured)
  ceiling = MARGIN_CEIL (45%)
  step    <= MAX_STEP points per listing per run; <= MAX_CHANGES listings per run
  the model only ever sees candidates the code pre-selected.

Usage:
    python ai_priceyak_price_optimizer.py               # dry-run: decisions only
    python ai_priceyak_price_optimizer.py --apply       # write overrides
    python ai_priceyak_price_optimizer.py --probe       # reversible 1-listing test of override_pricer
    python ai_priceyak_price_optimizer.py --revert-all  # clear every override this script set
"""

import os
import re
import io
import csv
import json
import glob
import time
import copy
import argparse
import logging
import statistics
from datetime import datetime

import requests
import config
from ebay_limits import _load_token as load_ebay_token          # never import ebay_utils (minutes)
from ai_ebay_price_competitiveness import query_terms, browse_prices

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

BASE = "https://www.priceyak.com/v0/account/{}".format(config.PY_ACCOUNT_ID)
DATA_DIR = os.path.join("d:\\", "zikprocessor", "data")
STATE_FILE = os.path.join(DATA_DIR, "price_optimizer_state.json")
TRAFFIC_GLOB = os.path.join(os.path.expanduser("~"), "Downloads", "eBay-ListingsTrafficReport-*.csv")

# ---- policy knobs ------------------------------------------------------------
MODEL = "gpt-4o"
MARGIN_FLOOR_ABS = 9.0      # % of sale price (PriceYak floor is 10% since 2026-09-19; realized net runs
                            # ~12 pts above nominal because fees are assumed at 18% vs ~13% actual)
MARGIN_CEIL = 45.0
MAX_STEP = 8.0              # max points moved per listing per run
MAX_CHANGES = 120           # max listings changed per run
MAX_BROWSE = 220            # Browse API lookups per run (~1s each)
RECENT_SALE_DAYS = 14       # PriceYak's sales_days_back: a sale this recent means the base margin applies
BASE_MARGIN = 26.0          # fallback only -- overwritten from the live pricer at run time
FLOOR_MARGIN = 10.0         # fallback only -- overwritten from the live pricer at run time
REVIEW_AFTER_DAYS = 7       # re-examine our own overrides this often
MIN_HEADROOM_FOR_RAISE = 2000.0   # eBay $ headroom below which raises are pointless (upward revise fails)
CHUNK = 60                  # rows per model call
# ------------------------------------------------------------------------------


# ----------------------------------------------------------------- PriceYak IO
def py_login():
    return requests.post(BASE + "/api_login", json={"api_key": config.PY_API_KEY}, timeout=30).json()["token"]


def _h(token):
    return {"Authorization": "Bearer " + token, "Content-Type": "application/json", "Accept": "*/*"}


def get_account(token):
    d = requests.get(BASE, headers=_h(token), timeout=60).json()
    return d.get("data", d)


def get_active_listings(token):
    items, off = [], 0
    while True:
        d = requests.get(BASE + "/listings", headers=_h(token),
                         params={"count": 200, "offset": off}, timeout=120).json().get("data", [])
        if not d:
            break
        items += d
        off += 200
        if off > 20000:
            break
    return items


def get_listing(token, listing_id):
    d = requests.get(BASE + "/listings/" + listing_id, headers=_h(token), timeout=60).json()
    return d.get("data", d)


def put_listing(token, listing_id, body):
    r = requests.put(BASE + "/listings/" + listing_id, headers=_h(token), json=body, timeout=60)
    return r.status_code, r.text[:200]


def override_for(source_pricer, margin_pct):
    """The source pricer with every margin percent replaced by margin_pct."""
    ov = copy.deepcopy(source_pricer)
    for rng in ov.get("margin_ranges") or []:
        rng["margin_percent"] = round(margin_pct / 100.0, 4)
    ov["sales_ranges"] = [{"margin_percent": round(margin_pct / 100.0, 4), "sales_count": 0}]
    ov["enable_sales_ranges"] = True
    return ov


# ----------------------------------------------------------------- traffic report
def load_traffic():
    """Latest eBay traffic report -> {item_id: {impr, views, ctr, sold, conv, window}}."""
    paths = glob.glob(TRAFFIC_GLOB)
    if not paths:
        log.warning("no traffic report in Downloads -- demand signals unavailable")
        return {}
    path = max(paths, key=os.path.getmtime)
    raw = open(path, encoding="utf-8-sig", errors="ignore").read().splitlines()
    window = 31
    for line in raw[:12]:
        m = re.search(r"Report for (\w+ \d+, \d{4}) to (\w+ \d+, \d{4})", line)
        if m:
            a = datetime.strptime(m.group(1), "%b %d, %Y")
            b = datetime.strptime(m.group(2), "%b %d, %Y")
            window = (b - a).days + 1
            break
    hdr = next((i for i, l in enumerate(raw) if "Total impressions" in l), None)
    if hdr is None:
        return {}
    rows = list(csv.DictReader(io.StringIO("\n".join(raw[hdr:]))))
    if not rows:
        return {}
    cols = list(rows[0].keys())

    def col(sub):
        return next((c for c in cols if sub in c.lower()), None)

    c_id, c_impr, c_ctr, c_sold = col("item id"), col("total impressions"), col("click-through"), col("quantity sold")
    c_views = next((c for c in cols if c.lower().strip() == "total page views"), None) or col("total page views")
    c_conv = col("sales conversion")

    def num(x):
        x = str(x or "").strip().replace(",", "").replace("%", "")
        try:
            return float(x)
        except ValueError:
            return 0.0

    out = {}
    for r in rows:
        iid = re.sub(r"[^0-9]", "", r.get(c_id) or "")
        if not iid:
            continue
        out[iid] = {"impr": num(r.get(c_impr)), "views": num(r.get(c_views)) if c_views else 0.0,
                    "ctr": num(r.get(c_ctr)), "sold": num(r.get(c_sold)),
                    "conv": num(r.get(c_conv)) if c_conv else 0.0, "window": window}
    log.info("traffic report %s: %d listings, %d-day window", os.path.basename(path), len(out), window)
    return out


# ----------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"overrides": {}, "checks": []}


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def current_margin(it, state, now):
    """Effective margin % of a listing right now."""
    ov = state["overrides"].get(str(it.get("itemid")))
    if ov:
        return float(ov["margin"])
    lot = it.get("last_order_time") or 0
    if lot and (now - lot) / 86400.0 <= RECENT_SALE_DAYS:
        return BASE_MARGIN
    return FLOOR_MARGIN


# ----------------------------------------------------------------- verification of earlier overrides
def verify_previous(items, state, now, raises_blocked=False):
    """Did yesterday's overrides move prices the way we expected? Returns (checked, moved).
    While eBay headroom blocks upward revises, 'up' overrides are not evidence either way."""
    by_id = {str(i.get("itemid")): i for i in items}
    checked = moved = 0
    for iid, ov in list(state["overrides"].items()):
        if raises_blocked and ov.get("expect") == "up" and not ov.get("verified"):
            continue
        # PriceYak revises on its own cycle: ~60% of the store had repriced 36h after
        # the 2026-09-19 floor cut. Give an override 48h before judging it.
        if ov.get("verified") or (now - ov.get("set_on", now)) < 48 * 3600:
            continue
        it = by_id.get(iid)
        if not it:
            ov["verified"] = "gone"
            continue
        checked += 1
        before, after = ov.get("price_before") or 0, it.get("price") or 0
        ok = (after > before) if ov.get("expect") == "up" else (after < before)
        if before == after and ov.get("expect") == "hold":
            ok = True
        ov["verified"] = "moved" if ok else "unmoved"
        ov["price_after"] = after
        moved += 1 if ok else 0
    if checked:
        log.info("override verification: %d checked, %d moved as expected", checked, moved)
        state["checks"].append({"time": now, "checked": checked, "moved": moved})
        state["checks"] = state["checks"][-30:]
    return checked, moved


# ----------------------------------------------------------------- candidates
def pick_candidates(items, traffic, state, now):
    rows = []
    for it in items:
        if (it.get("quantity") or 0) <= 0 or (it.get("price") or 0) <= 0 or not it.get("title"):
            continue
        src = (it.get("product") or {}).get("source")
        if src != "amazon":
            continue
        iid = str(it.get("itemid"))
        t = traffic.get(iid, {})
        age_d = (now - (it.get("created_time") or now)) / 86400.0
        lot = it.get("last_order_time") or 0
        rows.append({
            "item_id": iid, "listing_id": it["id"], "title": it.get("title") or "",
            "category": it.get("category"),
            "price": round((it.get("price") or 0) / 100.0, 2), "age_d": round(age_d),
            "impr": int(t.get("impr", 0)), "views": int(t.get("views", 0)), "ctr": round(t.get("ctr", 0.0), 2),
            "sold_31d": int(t.get("sold", 0)), "watchers": int(it.get("watch_count") or 0),
            "orders": int(it.get("order_count") or 0),
            "last_sale_d": round((now - lot) / 86400.0) if lot else None,
            "cur_margin": current_margin(it, state, now),
            "ours": iid in state["overrides"],
        })
    raise_pool = [r for r in rows if (r["orders"] > 0 or r["watchers"] > 0 or (r["ctr"] >= 1.5 and r["views"] >= 10))
                  and not r["ours"]]
    raise_pool.sort(key=lambda r: (-r["sold_31d"], -r["views"]))
    lower_pool = [r for r in rows if r["impr"] >= 300 and r["views"] >= 5 and r["sold_31d"] == 0
                  and r["age_d"] > 21 and not r["ours"]]
    lower_pool.sort(key=lambda r: -r["impr"])
    review = [r for r in rows if r["ours"] and (now - state["overrides"][r["item_id"]].get("set_on", now)) > REVIEW_AFTER_DAYS * 86400]
    review.sort(key=lambda r: -r["views"])
    picked, seen = [], set()
    for pool, n in ((raise_pool, 90), (lower_pool, 90), (review, 40)):
        for r in pool:
            if r["item_id"] not in seen and len(picked) < MAX_BROWSE:
                seen.add(r["item_id"])
                picked.append(r)
    log.info("candidates: %d raise-pool, %d lower-pool, %d review -> %d picked",
             len(raise_pool), len(lower_pool), len(review), len(picked))
    return picked


def add_market(rows, ebay_token):
    for r in rows:
        comps = browse_prices(ebay_token, query_terms(r["title"]), category_id=r.get("category"))
        if len(comps) < 5 and r.get("category"):          # category too narrow: fall back to title-only
            comps = browse_prices(ebay_token, query_terms(r["title"]))
        if len(comps) >= 5:
            med = statistics.median(comps)
            r["comp_median"] = round(med, 2)
            r["comp_n"] = len(comps)
            r["undercut"] = round(sum(1 for c in comps if c < r["price"]) / len(comps), 2)
            r["ratio"] = round(r["price"] / med, 2) if med else None
        else:
            r["comp_median"] = None
            r["comp_n"] = len(comps)
            r["undercut"] = None
            r["ratio"] = None


# ----------------------------------------------------------------- the model
POLICY = """You are the pricing analyst for an eBay drop-shipping store (Amazon-sourced, ~3,000 listings).
Each listing's price is cost-plus: PriceYak sets price = cost + fees + MARGIN. You choose a TARGET MARGIN
(percent of the sale price) per listing. Sales are rare (~1/day store-wide), so every sale's margin matters,
but a listing that never converts earns nothing and burns the store's dollar-listing cap.

Signals per listing (31-day eBay traffic window unless noted):
  price, age_d (days listed), impr (impressions), views (page views), ctr (%), sold_31d, watchers,
  orders (lifetime), last_sale_d (days since last sale, null = never), cur_margin (current %),
  comp_median (median price of comparable NEW fixed-price eBay offers, title-matched, approximate),
  comp_n, undercut (share of comparables cheaper than us), ratio (our price / comp_median).

Decide per listing, in this order:
  RAISE when demand is real AND we are not above the market:
    demand = sold_31d > 0, or orders > 0, or watchers > 0, or (ctr >= 2 and views >= 10)
    market = ratio <= 1.05 (comp_n >= 8)
    target = cur_margin + 4  if ratio in (0.95, 1.05]
             cur_margin + 6  if ratio in (0.80, 0.95]
             cur_margin + 8  if ratio <= 0.80          (we are far under the market; take it)
    A never-sold listing still qualifies for RAISE if it has watchers or ctr >= 2 with views >= 10.
  LOWER when the market sees it but does not buy AND a cut can reach the market:
    impr >= 300 and views >= 5 and sold_31d = 0 and last_sale_d is null or > 14
    and 1.05 < ratio < 1.6 (comp_n >= 8)    -> target = cur_margin - 3
    (ratio >= 1.6 means cost-plus can never reach the market: HOLD, another process ends those)
  HOLD otherwise: conflicting signals, comp_n < 8, ratio null, or views < 5.
Hard limits: never below 9 or above 45; never lower a listing that sold in the last 14 days.
Do not invent facts: "recent sale" only if last_sale_d <= 14; "sells" only if sold_31d > 0 or orders > 0.
Return STRICT JSON:
{"decisions":[{"item_id":"...","action":"raise|lower|hold","target_margin_pct":number|null,"reason":"<12 words"}]}
One decision per input row, same item_id; target_margin_pct is null only for hold."""


def ask_model(client, rows):
    payload = [{k: v for k, v in r.items() if k not in ("listing_id", "ours")} for r in rows]
    resp = client.chat.completions.create(
        model=MODEL, temperature=0.0, response_format={"type": "json_object"},
        messages=[{"role": "system", "content": POLICY},
                  {"role": "user", "content": json.dumps({"listings": payload})}],
    )
    txt = resp.choices[0].message.content or "{}"
    try:
        out = json.loads(txt).get("decisions") or []
    except json.JSONDecodeError:
        log.warning("model returned non-JSON; treating chunk as hold")
        return {}
    return {str(d.get("item_id")): d for d in out if d.get("item_id")}


# ----------------------------------------------------------------- guardrails
def guard(row, decision, floor):
    """Return (target, reason) after code-side guardrails, or (None, why_skipped)."""
    t = decision.get("target_margin_pct")
    if t is None:
        return None, "hold"
    try:
        t = float(t)
    except (TypeError, ValueError):
        return None, "bad target"
    cur = row["cur_margin"]
    t = max(floor, min(MARGIN_CEIL, t))
    if t > cur + MAX_STEP:
        t = cur + MAX_STEP
    if t < cur - MAX_STEP:
        t = cur - MAX_STEP
    t = round(t, 1)
    if abs(t - cur) < 1.0:
        return None, "change < 1pt"
    if row["impr"] == 0 and t < cur:
        return None, "no impressions: price is not the problem"
    if t < cur and row["last_sale_d"] is not None and row["last_sale_d"] <= RECENT_SALE_DAYS:
        return None, f"sold in last {RECENT_SALE_DAYS}d: never cut"
    if t < cur and row.get("ratio") is not None and row["ratio"] >= 1.6:
        return None, "ratio >= 1.6: unreachable market"
    if t > cur and row.get("ratio") is not None and row["ratio"] > 1.15:
        return None, "already above market: no raise"
    return t, (decision.get("reason") or "")[:80]


# ----------------------------------------------------------------- probe
def probe(token):
    """Reversible one-listing test of the override_pricer write path."""
    acct = get_account(token)
    pricer = acct["pricer"]["amazon"]
    items = get_active_listings(token)
    cand = [i for i in items if (i.get("order_count") or 0) == 0 and 2000 < (i.get("price") or 0) < 6000
            and (i.get("quantity") or 0) > 0 and (i.get("product") or {}).get("source") == "amazon"]
    if not cand:
        print("no suitable probe listing"); return
    L = cand[0]
    print("probe listing", L["itemid"], L["id"], "price", L["price"], L["title"][:50])
    code, body = put_listing(token, L["id"], {"override_pricer": override_for(pricer, 20.0), "force_revise": True})
    print("PUT", code, body)
    g = get_listing(token, L["id"])
    print("readback: override stored =", bool(g.get("override_pricer")), "price", g.get("price"))
    for i in range(4):
        time.sleep(45)
        g = get_listing(token, L["id"])
        print("t+%ds price %s force_revise %s" % ((i + 1) * 45, g.get("price"), g.get("force_revise")))
        if g.get("price") != L["price"]:
            break
    moved = g.get("price") != L["price"]
    code, body = put_listing(token, L["id"], {"override_pricer": None, "force_revise": True})
    print("REVERT", code, body)
    g = get_listing(token, L["id"])
    print("after revert: override =", g.get("override_pricer"), "price", g.get("price"))
    print("RESULT:", "override_pricer WORKS -- price moved within 3 min" if moved else
          "override stored but price did not move within 3 min -- check again in an hour "
          "(PriceYak revises on its own schedule); if it never moves, the format is wrong")


# ----------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="AI per-listing margin optimizer (PriceYak override_pricer)")
    ap.add_argument("--apply", action="store_true", help="Write overrides (default: dry-run)")
    ap.add_argument("--probe", action="store_true", help="Reversible one-listing override test")
    ap.add_argument("--revert-all", action="store_true", help="Clear every override this script set")
    ap.add_argument("--max-changes", type=int, default=MAX_CHANGES)
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()
    os.makedirs(DATA_DIR, exist_ok=True)

    token = py_login()
    if args.probe:
        probe(token); return

    state = load_state()
    now = time.time()

    if args.revert_all:
        n = 0
        for iid, ov in list(state["overrides"].items()):
            code, _ = put_listing(token, ov["listing_id"], {"override_pricer": None, "force_revise": True})
            log.info("revert %s -> %s", iid, code)
            if code < 300:
                del state["overrides"][iid]; n += 1
        save_state(state)
        print(f"reverted {n} override(s)"); return

    acct = get_account(token)
    pricer = acct["pricer"]
    src_pricer = pricer["amazon"]
    live_floor = float((src_pricer.get("sales_ranges") or [{}])[0].get("margin_percent", 0.15)) * 100
    floor = max(MARGIN_FLOOR_ABS, live_floor - 3.0)
    # A listing's CURRENT margin comes from the live pricer, never from constants:
    # the floor was cut 15% -> 10% on 2026-09-19 and a stale constant made the
    # first run "lower" listings to 12%, i.e. raise them.
    global FLOOR_MARGIN, BASE_MARGIN
    FLOOR_MARGIN = live_floor
    ranges = src_pricer.get("margin_ranges") or []
    if ranges:
        BASE_MARGIN = float(ranges[-1].get("margin_percent", BASE_MARGIN / 100)) * 100
    log.info("live pricer: floor %.0f%% (no sale in %sd), base %.0f%%; optimizer floor %.0f%%",
             FLOOR_MARGIN, src_pricer.get("sales_days_back"), BASE_MARGIN, floor)

    # eBay $ headroom gates RAISES: with no room under the selling limit PriceYak
    # cannot apply an upward revise at all (2026-09-21: $7.93 left, nothing moved).
    headroom = None
    try:
        from ebay_limits import get_limits
        headroom = get_limits()[1]
        log.info("eBay $ headroom: $%.2f", headroom)
    except Exception as e:
        log.warning("eBay headroom unavailable (%s); raises allowed", e)
    raises_blocked = headroom is not None and headroom < MIN_HEADROOM_FOR_RAISE

    items = get_active_listings(token)
    checked, moved = verify_previous(items, state, now, raises_blocked)
    mechanism_dead = checked >= 10 and moved == 0
    if mechanism_dead:
        log.error("override_pricer does not seem to move prices (%d checked, 0 moved). Not applying.", checked)

    traffic = load_traffic()
    rows = pick_candidates(items, traffic, state, now)
    if not rows:
        log.info("no candidates today"); return
    add_market(rows, load_ebay_token())

    from openai import OpenAI
    client = OpenAI(api_key=config.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY"))
    decisions = {}
    for i in range(0, len(rows), CHUNK):
        decisions.update(ask_model(client, rows[i:i + CHUNK]))

    planned, skipped = [], {}
    for r in rows:
        d = decisions.get(r["item_id"], {})
        t, why = guard(r, d, floor)
        if t is not None and t > r["cur_margin"] and raises_blocked:
            t, why = None, f"raise blocked: eBay $ headroom ${headroom:,.0f} < ${MIN_HEADROOM_FOR_RAISE:,}"
        r["model_target"] = d.get("target_margin_pct")
        r["model_reason"] = (d.get("reason") or "")[:80]
        r["outcome"] = "planned" if t is not None else why
        if t is None:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        planned.append((r, t, why))
    planned.sort(key=lambda x: (-x[0]["views"], -abs(x[1] - x[0]["cur_margin"])))
    planned = planned[: args.max_changes]
    ups = sum(1 for r, t, _ in planned if t > r["cur_margin"])
    downs = len(planned) - ups

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report = os.path.join(DATA_DIR, f"price_optimizer_{ts}.csv")
    applied_target = {r["item_id"]: t for r, t, _ in planned}
    with open(report, "w", newline="", encoding="utf-8") as f:   # every candidate, so decisions are auditable
        w = csv.writer(f)
        w.writerow(["item_id", "outcome", "price", "cur_margin", "model_target", "applied_target", "ratio", "undercut",
                    "comp_n", "impr", "views", "ctr", "sold_31d", "watchers", "orders", "last_sale_d", "model_reason", "title"])
        for r in sorted(rows, key=lambda x: (x["outcome"] != "planned", -x["views"])):
            w.writerow([r["item_id"], r["outcome"] if r["item_id"] in applied_target or r["outcome"] != "planned" else "cut by max-changes",
                        r["price"], r["cur_margin"], r.get("model_target"), applied_target.get(r["item_id"]),
                        r.get("ratio"), r.get("undercut"), r.get("comp_n"), r["impr"], r["views"], r["ctr"], r["sold_31d"],
                        r["watchers"], r["orders"], r["last_sale_d"], r.get("model_reason"), r["title"][:60]])
    log.info("Report -> %s", report)

    print("=" * 64)
    print(f"AI PRICE OPTIMIZER  floor {floor:.0f}%  ceiling {MARGIN_CEIL:.0f}%  step <= {MAX_STEP:.0f}pt")
    print(f"  candidates {len(rows)} | planned {len(planned)} ({ups} raise, {downs} lower) | skipped: " +
          ", ".join(f"{k} {v}" for k, v in sorted(skipped.items(), key=lambda x: -x[1])))
    for r, t, why in planned[:15]:
        arrow = "UP  " if t > r["cur_margin"] else "DOWN"
        print(f"  {arrow} {r['cur_margin']:>4.0f}% -> {t:>4.0f}%  ${r['price']:>7.2f}  ratio {r.get('ratio')}  "
              f"views {r['views']}  {r['title'][:42]}  [{why}]")
    print("=" * 64)

    if not args.apply:
        log.info("[DRY] would change %d listing(s). Use --apply.", len(planned))
        return
    if mechanism_dead:
        if not args.no_push:
            notify_send("AI pricing: override_pricer NOT moving prices",
                        f"{checked} overrides checked, none repriced. Applying paused; run --probe.",
                        priority="urgent", tags="rotating_light")
        return

    applied = 0
    for n, (r, t, why) in enumerate(planned):
        body = {"override_pricer": override_for(src_pricer, t), "force_revise": True}
        code, txt = put_listing(token, r["listing_id"], body)
        if code >= 300:
            log.warning("PUT %s -> %s %s", r["item_id"], code, txt)
            continue
        if n == 0:   # first write of the run: confirm the field actually round-trips
            g = get_listing(token, r["listing_id"])
            if not g.get("override_pricer"):
                log.error("override_pricer did not round-trip on %s; aborting run", r["item_id"])
                if not args.no_push:
                    notify_send("AI pricing: override_pricer rejected", "PUT returned OK but the field is empty on read-back.",
                                priority="urgent", tags="rotating_light")
                return
        prev = state["overrides"].get(r["item_id"], {})
        hist = (prev.get("history") or [])[-10:]
        hist.append({"t": int(now), "from": r["cur_margin"], "to": t, "why": why})
        state["overrides"][r["item_id"]] = {
            "listing_id": r["listing_id"], "margin": t, "set_on": int(now),
            "price_before": int(round(r["price"] * 100)), "expect": "up" if t > r["cur_margin"] else "down",
            "verified": None, "history": hist,
        }
        applied += 1
    save_state(state)
    log.info("applied %d override(s)", applied)
    if not args.no_push and applied:
        notify_send(f"AI pricing: {applied} listings re-margined",
                    f"{ups} raised / {downs} lowered (floor {floor:.0f}%, ceiling {MARGIN_CEIL:.0f}%). "
                    f"Yesterday: {moved}/{checked} overrides moved price as expected.",
                    priority="default", tags="chart_with_upwards_trend")


if __name__ == "__main__":
    main()

"""
AI pricing-RULE tuner -- tunes the PriceYak account pricer, not single listings.

Why this exists: ai_priceyak_price_optimizer.py tried to steer price per listing
via the listing field `override_pricer`. That field is accepted and stored by the
API but PriceYak never acts on it -- 17 listings carried an override for up to
79h, `force_revise` stayed pending on every in-stock one, and not a single price
moved (verified 2026-09-23). The ACCOUNT pricer is the write path that demonstrably
works (priceyak_margins.py), so this script steers that instead.

What it tunes, on pricer["amazon"] (and any other source in SOURCES):

  sales_ranges[]    margin by units sold in the look-back window.  THIS IS THE
                    STORE-WIDE PRICE KNOB. enable_sales_ranges is on, so whenever
                    a listing matches a sales tier that tier's margin wins and
                    margin_ranges is never consulted. Before this script ran there
                    was exactly ONE tier -- ">=0 sales -> 10%" -- which every
                    listing matches, so the whole store sat at 10% forever and the
                    25-26% margin_ranges were dead config.
  margin_ranges[]   margin by SOURCE COST band. Only reached for listings that
                    match no sales tier, so it matters only if tier 0 is removed.
  sales_days_back   look-back window for the sales tiers.

How a decision is made: GPT-4o is given the realized outcome data (net per sale
after eBay fees AND promoted-listing ad fees), the demand funnel from the eBay
traffic report, and the current rules; it returns a proposed rule set with a
reason. The model NEVER writes the config -- `guard()` clamps every number it
proposes, and anything that fails a clamp is dropped, not corrected silently.

Safety:
  * every write is preceded by a full pricer backup (priceyak_pricer_backups/)
  * --revert restores the last backup this script made
  * a change is verified after VERIFY_HOURS against net-per-sale and sales rate;
    if the store did WORSE the change is rolled back automatically
  * priceyak_margin_guard.py remains the independent floor: it ratchets the
    slow-mover margin UP if sales actually lose money. This script never
    proposes a floor below what the guard would tolerate.

Usage:
    python ai_priceyak_pricing_rules.py                 # report only (default)
    python ai_priceyak_pricing_rules.py --apply         # apply within guardrails
    python ai_priceyak_pricing_rules.py --apply --restructure   # allow the one-off
                                                        # tier rebuild (first run)
    python ai_priceyak_pricing_rules.py --revert        # undo the last change
    python ai_priceyak_pricing_rules.py --status        # show rules + pending check
"""

import os
import csv
import json
import collections
import argparse
import logging
from datetime import datetime

import config
from pnl_month import py_login
from priceyak_margins import get_account, put_pricer, backup_pricer, BACKUP_DIR
from pricing_floor import floor_margin_pct, describe as describe_floor
from priceyak_margin_guard import (realized_sales, effective_ad_rate, WINDOW_DAYS as GUARD_WINDOW_DAYS,
                                   MIN_NET_PCT as GUARD_MIN_NET_PCT, MIN_SALES_FOR_PCT as GUARD_MIN_SALES)
from ai_priceyak_price_optimizer import load_traffic
import notify

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"),
              logging.StreamHandler()],
)
log = logging.getLogger(__name__)

DATA_DIR = os.path.join("d:", os.sep, "zikprocessor", "data")
STATE_FILE = os.path.join(DATA_DIR, "pricing_rules_state.json")
MODEL = "gpt-4o"
SOURCES = ["amazon"]

# --- guardrails (code, never the prompt) ----------------------------------
# The lower bound is NOT a local constant any more -- pricing_floor.py is the single
# authority, and it is ads-aware. 8.0 was simply wrong: with the fee denominator at
# 0.13 and ads at ~11.7%, a margin of 8% nets -4.7% of cost. Break-even is the ad
# rate itself (11.7%), so every value the two systems fought over (8/9/10%) lost
# money. MIN_MARGIN_PCT is kept only as a floor-of-last-resort if the import fails.
MIN_MARGIN_PCT = 8.0      # SUPERSEDED by pricing_floor.floor_margin_pct(); see below
                          # realized net runs ~12 pts above nominal margin, and
                          # the ad fee alone is ~7.5% of revenue.
MAX_MARGIN_PCT = 35.0     # above this we are far enough over market that the
                          # listing stops converting at all.
MAX_STEP_POINTS = 2.0     # per tier per run, once the tiers exist
MAX_TIERS = 4
COOLDOWN_HOURS = 20       # one change per day
VERIFY_HOURS = 48         # PriceYak's revise cycle is slow; judge no sooner
MIN_SALES_TO_JUDGE = 4    # fewer than this in a window is noise, not signal
# --------------------------------------------------------------------------


def _now():
    return datetime.now().timestamp()


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"changes": [], "pending": None}


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def pct(fraction):
    return round((fraction or 0) * 100.0, 1)


def describe(cfg):
    """Human-readable summary of one source's pricer config."""
    sr = cfg.get("sales_ranges") or []
    mr = cfg.get("margin_ranges") or []
    return {
        "enable_sales_ranges": bool(cfg.get("enable_sales_ranges")),
        "sales_days_back": cfg.get("sales_days_back"),
        "sales_ranges": [{"sales_count": r.get("sales_count"), "margin_pct": pct(r.get("margin_percent"))}
                         for r in sr],
        "margin_ranges": [{"price_point": r.get("price_point"), "margin_pct": pct(r.get("margin_percent")),
                           "margin_fixed": r.get("margin_fixed")} for r in mr],
    }


# ------------------------------------------------------------------ outcomes
def outcome_window(token, days, ad_rate):
    """Realized profit summary for the last `days`, as the model sees it."""
    rows = realized_sales(token, days, ad_rate)
    if not rows:
        return {"days": days, "sales": 0, "revenue": 0.0, "net_after_ads": 0.0,
                "net_pct": 0.0, "net_per_sale": 0.0, "loss_sales": 0}
    rev = sum(r["revenue"] for r in rows)
    net = sum(r["net_ads"] for r in rows)
    return {
        "days": days,
        "sales": len(rows),
        "revenue": round(rev, 2),
        "net_after_ads": round(net, 2),
        "net_pct": round(100.0 * net / rev, 1) if rev else 0.0,
        "net_per_sale": round(net / len(rows), 2),
        "loss_sales": sum(1 for r in rows if r["net_ads"] < 0),
    }


def demand_summary(traffic):
    """Funnel totals from the eBay traffic report -- the volume side of the trade."""
    if not traffic:
        return {"listings": 0, "note": "no traffic report available"}
    impr = sum(t["impr"] for t in traffic.values())
    views = sum(t["views"] for t in traffic.values())
    sold = sum(t["sold"] for t in traffic.values())
    window = next(iter(traffic.values())).get("window", 31)
    # Per-listing distribution, not just the total. Without this the model picks
    # tier thresholds no listing can ever reach (it proposed 5 and 15 units when
    # the busiest listing in the store sold ONE), which quietly turns a tiered
    # schedule back into a single flat margin.
    per_listing = collections.Counter(int(t["sold"]) for t in traffic.values())
    max_units = max(per_listing) if per_listing else 0
    return {
        "window_days": window,
        "listings": len(traffic),
        "impressions": int(impr),
        "views": int(views),
        "units_sold": int(sold),
        "click_rate_pct": round(100.0 * views / impr, 3) if impr else 0.0,
        "view_to_sale_pct": round(100.0 * sold / views, 3) if views else 0.0,
        "listings_with_zero_views": sum(1 for t in traffic.values() if t["views"] <= 0),
        "units_sold_per_listing": {str(k): per_listing[k] for k in sorted(per_listing)},
        "max_units_any_single_listing": max_units,
        "tier_threshold_note": (
            f"No listing sold more than {max_units} unit(s) in {window} days, so a "
            f"sales_count tier above {max_units + 1} can never match anything."),
    }


# --------------------------------------------------------------------- model
def ask_model(client, payload):
    system = (
        "You tune the pricing RULES of an eBay dropshipping store sourced from Amazon. "
        "You do not price individual items; you set the margin schedule that prices all of them.\n\n"
        "How the rules work:\n"
        "- sales_ranges is a list of tiers {sales_count, margin_percent}. A listing uses the tier "
        "with the HIGHEST sales_count it qualifies for, based on units it sold in the last "
        "sales_days_back days. A tier at sales_count 0 therefore applies to EVERY listing that has "
        "not sold, which is most of the store.\n"
        "- margin_percent is the fraction of price taken as margin. Lower margin = lower price = "
        "more competitive = more volume, but less profit per sale.\n"
        "- Realized net profit runs roughly 12 points ABOVE the nominal margin for this store, "
        "because the margin is computed on cost while some fees are fixed.\n\n"
        "Judge the trade between volume and profit per sale. The store is priced above market and "
        "converts poorly, so consider whether a lower entry tier would buy volume -- but a tier "
        "that sold well has proven it can carry a higher margin.\n\n"
        "Return STRICT JSON only:\n"
        '{"sales_days_back": int, "sales_ranges": [{"sales_count": int, "margin_pct": number}], '
        '"reason": "one sentence"}\n'
        "margin_pct is in percentage points (e.g. 12.5). Order tiers by ascending sales_count. "
        "Margin must not decrease as sales_count increases."
    )
    r = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": json.dumps(payload, indent=1)}],
        response_format={"type": "json_object"},
        temperature=0.2,
    )
    return json.loads(r.choices[0].message.content)


# ------------------------------------------------------------------- guard
def below_guard_floor(token, ad_rate):
    """True while priceyak_margin_guard would call the store under its floor:
    net after ads under GUARD_MIN_NET_PCT of revenue over its window. The tuner
    must not cut margins then -- on 2026-10-20 it cut 12%->10% the same evening
    the guard reported 5.0% after ads, the two automations fighting each other."""
    rows = realized_sales(token, GUARD_WINDOW_DAYS, ad_rate)
    rev = sum(r["revenue"] for r in rows)
    net_pct = sum(r["net_ads"] for r in rows) / rev * 100 if rev else 0.0
    return len(rows) >= GUARD_MIN_SALES and net_pct < GUARD_MIN_NET_PCT, net_pct, len(rows)


def guard(proposal, current, restructure, max_units=None, no_cuts=False):
    """Clamp the model's proposal. Returns (tiers, days_back, notes).

    no_cuts: the store is under the margin guard's floor, so no existing tier
    may go down (raises are still allowed).

    `tiers` is a list of {sales_count, margin_pct} or None to make no change.
    Every rejection is recorded in `notes` so the audit trail shows what the
    model wanted, not just what it got.
    """
    notes = []
    raw = proposal.get("sales_ranges") or []
    if not raw:
        return None, None, ["model returned no tiers"]

    cur = {int(r.get("sales_count") or 0): pct(r.get("margin_percent"))
           for r in (current.get("sales_ranges") or [])}

    tiers = []
    for t in raw[:MAX_TIERS]:
        try:
            sc = int(t.get("sales_count"))
            mp = float(t.get("margin_pct"))
        except (TypeError, ValueError):
            notes.append(f"dropped malformed tier {t!r}")
            continue
        if sc < 0:
            notes.append(f"dropped tier with negative sales_count {sc}")
            continue
        # pricing_floor is the single authority on the lower bound and is
        # ads-aware; MIN_MARGIN_PCT only survives as a fallback.
        # floor_margin_pct() with no argument uses the measured default ad rate
        # (11.7%); guard() has no ad_rate in scope, and pricing_floor applies
        # ABSOLUTE_MIN_MARGIN_PCT underneath so a stale ads report cannot unlock
        # a money-losing floor.
        _floor = max(MIN_MARGIN_PCT, floor_margin_pct() * 100.0)
        clamped = max(_floor, min(MAX_MARGIN_PCT, mp))
        if clamped != mp:
            notes.append(f"tier {sc}: {mp:.1f}% clamped to {clamped:.1f}% "
                         f"(bounds {_floor:.1f}-{MAX_MARGIN_PCT:.0f}%)")
        # Step limit applies only to tiers that already exist. A brand-new tier
        # has no previous value to step from, so the bounds above are its guard.
        if sc in cur and not restructure:
            delta = clamped - cur[sc]
            if abs(delta) > MAX_STEP_POINTS:
                stepped = cur[sc] + (MAX_STEP_POINTS if delta > 0 else -MAX_STEP_POINTS)
                notes.append(f"tier {sc}: {clamped:.1f}% limited to {stepped:.1f}% "
                             f"(max {MAX_STEP_POINTS:.0f} pts/run)")
                clamped = stepped
        if no_cuts and sc in cur and clamped < cur[sc]:
            notes.append(f"tier {sc}: cut to {clamped:.1f}% blocked -- store is under the margin "
                         f"guard floor; holding {cur[sc]:.1f}%")
            clamped = cur[sc]
        # A tier nobody can reach is dead config that hides a flat margin behind
        # a tiered-looking schedule. Allow one step above the observed ceiling so
        # the schedule can still reward growth, and drop anything beyond it.
        if max_units is not None and sc > max_units + 1:
            notes.append(f"dropped unreachable tier {sc}+ (best listing sold {max_units} "
                         f"in the traffic window)")
            continue
        if clamped in (_floor, MAX_MARGIN_PCT):
            notes.append(f"tier {sc} sits exactly on the {'floor' if clamped == _floor else 'ceiling'} "
                         f"({clamped:.0f}%) -- the bound is deciding this, not the model")
        tiers.append({"sales_count": sc, "margin_pct": round(clamped, 1)})

    if not tiers:
        return None, None, notes + ["no tier survived the guards"]

    # Collapse duplicates (keep the first) and sort by threshold.
    seen, uniq = set(), []
    for t in sorted(tiers, key=lambda x: x["sales_count"]):
        if t["sales_count"] in seen:
            notes.append(f"dropped duplicate tier at sales_count {t['sales_count']}")
            continue
        seen.add(t["sales_count"])
        uniq.append(t)
    tiers = uniq

    # Margin must be non-decreasing with sales_count: a proven seller should never
    # be priced cheaper than a dead one, or the rules fight themselves.
    for i in range(1, len(tiers)):
        if tiers[i]["margin_pct"] < tiers[i - 1]["margin_pct"]:
            notes.append(f"tier {tiers[i]['sales_count']} raised to "
                         f"{tiers[i - 1]['margin_pct']:.1f}% to keep margins non-decreasing")
            tiers[i]["margin_pct"] = tiers[i - 1]["margin_pct"]

    if not restructure and len(tiers) != len(cur):
        notes.append(f"tier COUNT change {len(cur)}->{len(tiers)} needs --restructure; keeping shape")
        # Keep only thresholds that already exist.
        tiers = [t for t in tiers if t["sales_count"] in cur] or None
        if tiers is None:
            return None, None, notes + ["nothing left after shape lock"]

    days = proposal.get("sales_days_back")
    try:
        days = int(days)
        if not 3 <= days <= 60:
            notes.append(f"sales_days_back {days} out of range 3-60; keeping current")
            days = None
    except (TypeError, ValueError):
        days = None

    return tiers, days, notes


def build_cfg(cfg, tiers, days):
    """Return a copy of `cfg` with the new sales tiers applied."""
    new = json.loads(json.dumps(cfg))
    new["sales_ranges"] = [{"sales_count": t["sales_count"],
                            "margin_percent": round(t["margin_pct"] / 100.0, 4)}
                           for t in tiers]
    new["enable_sales_ranges"] = True
    if days:
        new["sales_days_back"] = days
    return new


# -------------------------------------------------------------- verification
def verify_pending(token, state, ad_rate):
    """Judge the previous change; roll it back if the store did worse.

    Compares net-per-sale and sales-per-day in the window AFTER the change
    against the same figures recorded just BEFORE it.
    """
    p = state.get("pending")
    if not p:
        return
    age_h = (_now() - p["applied_at"]) / 3600.0
    if age_h < VERIFY_HOURS:
        log.info("pending change is %.0fh old; judging at %dh", age_h, VERIFY_HOURS)
        return

    days = max(1, int(age_h / 24) or 1)
    after = outcome_window(token, days, ad_rate)
    before = p["before_outcome"]

    if after["sales"] < MIN_SALES_TO_JUDGE:
        log.info("only %d sale(s) since the change; not enough to judge, leaving it in place",
                 after["sales"])
        p["verdict"] = "inconclusive"
        state["pending"] = None
        state["changes"].append(p)
        save_state(state)
        return

    # Per-day rates make the two windows comparable even when they differ in length.
    before_rate = before["sales"] / max(before["days"], 1)
    after_rate = after["sales"] / max(days, 1)
    before_daily_net = before["net_after_ads"] / max(before["days"], 1)
    after_daily_net = after["net_after_ads"] / max(days, 1)

    worse = after_daily_net < before_daily_net
    p["after_outcome"] = after
    p["verdict"] = "worse -> reverted" if worse else "kept"
    log.info("verify: net/day %.2f -> %.2f, sales/day %.2f -> %.2f  => %s",
             before_daily_net, after_daily_net, before_rate, after_rate, p["verdict"])

    if worse:
        restore_backup(token, p["backup"])
        notify.send("AI pricing rules: change reverted",
                    f"Net/day fell {before_daily_net:.2f} -> {after_daily_net:.2f} after "
                    f"{p['summary']}. Restored the previous pricer.",
                    priority="high", tags="warning")

    state["pending"] = None
    state["changes"].append(p)
    state["changes"] = state["changes"][-40:]
    save_state(state)


def restore_backup(token, path):
    if not path or not os.path.exists(path):
        log.error("backup %s missing; cannot revert", path)
        return False
    with open(path, encoding="utf-8") as f:
        pricer = json.load(f)
    put_pricer(token, pricer)
    log.info("restored pricer from %s", os.path.basename(path))
    return True


# ---------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="AI tuner for PriceYak pricing RULES")
    ap.add_argument("--apply", action="store_true", help="Apply the change (default: report only)")
    ap.add_argument("--restructure", action="store_true",
                    help="Allow adding/removing sales tiers (needed for the first rebuild)")
    ap.add_argument("--revert", action="store_true", help="Restore the last backup this script made")
    ap.add_argument("--status", action="store_true", help="Show current rules and exit")
    ap.add_argument("--days", type=int, default=30, help="Outcome window (default 30)")
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()

    token = py_login()
    account = get_account(token)
    pricer = account.get("pricer") or {}

    if args.status:
        for src in SOURCES:
            print(f"\n--- {src} ---")
            print(json.dumps(describe(pricer.get(src) or {}), indent=2))
        st = load_state()
        print("\npending:", json.dumps(st.get("pending"), indent=2) if st.get("pending") else "none")
        return

    if args.revert:
        st = load_state()
        last = st.get("pending") or (st["changes"][-1] if st["changes"] else None)
        if not last:
            log.info("no change on record to revert")
            return
        if restore_backup(token, last.get("backup")):
            st["pending"] = None
            st["changes"].append({**last, "verdict": "manually reverted", "reverted_at": _now()})
            save_state(st)
        return

    ad_rate, ad_src = effective_ad_rate()
    log.info("ad rate %.1f%% (%s)", ad_rate * 100, ad_src)

    state = load_state()
    verify_pending(token, state, ad_rate)
    state = load_state()

    if state.get("pending"):
        log.info("a change is still awaiting verification; not stacking another")
        return

    last_at = state["changes"][-1].get("applied_at", 0) if state["changes"] else 0
    if args.apply and (_now() - last_at) / 3600.0 < COOLDOWN_HOURS:
        log.info("cooldown: last change %.0fh ago (min %dh)", (_now() - last_at) / 3600.0, COOLDOWN_HOURS)
        return

    demand = demand_summary(load_traffic())

    src = SOURCES[0]
    cfg = pricer.get(src)
    if not cfg:
        log.error("no pricer config for source %s", src)
        return

    payload = {
        "store": "eBay dropship from Amazon, ~3450 active listings, priced above market",
        "current_rules": describe(cfg),
        "realized_profit": {
            "last_30d": outcome_window(token, 30, ad_rate),
            "last_90d": outcome_window(token, 90, ad_rate),
        },
        "demand_funnel": demand,
        "ad_rate_pct": round(ad_rate * 100, 1),
        "hard_bounds": {"min_margin_pct": round(floor_margin_pct() * 100.0, 2),
                        "max_margin_pct": MAX_MARGIN_PCT,
                        "max_tiers": MAX_TIERS},
        "recent_changes": state["changes"][-5:],
    }

    from openai import OpenAI
    client = OpenAI(api_key=config.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY"))
    proposal = ask_model(client, payload)
    log.info("model proposes: %s", json.dumps(proposal))

    losing, net_pct, n_sales = below_guard_floor(token, ad_rate)
    log.info("margin guard view: %.1f%% after ads on %d sales / %dd%s", net_pct, n_sales,
             GUARD_WINDOW_DAYS, " -- UNDER floor, cuts blocked" if losing else "")
    tiers, days, notes = guard(proposal, cfg, args.restructure,
                               max_units=demand.get("max_units_any_single_listing"),
                               no_cuts=losing)
    for n in notes:
        log.info("guard: %s", n)
    if not tiers:
        log.info("no applicable change this run")
        return

    cur_desc = describe(cfg)
    summary = "sales tiers " + ", ".join(f"{t['sales_count']}+ -> {t['margin_pct']:.1f}%" for t in tiers)
    if days and days != cfg.get("sales_days_back"):
        summary += f", look-back {cfg.get('sales_days_back')}d -> {days}d"

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    os.makedirs(DATA_DIR, exist_ok=True)
    report = os.path.join(DATA_DIR, f"pricing_rules_{ts}.csv")
    with open(report, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["field", "before", "after", "note"])
        before_t = {r["sales_count"]: r["margin_pct"] for r in cur_desc["sales_ranges"]}
        for t in tiers:
            w.writerow([f"sales_tier_{t['sales_count']}",
                        before_t.get(t["sales_count"], "(new)"), t["margin_pct"], ""])
        for sc, mp in before_t.items():
            if sc not in {t["sales_count"] for t in tiers}:
                w.writerow([f"sales_tier_{sc}", mp, "(removed)", ""])
        w.writerow(["sales_days_back", cfg.get("sales_days_back"), days or cfg.get("sales_days_back"), ""])
        w.writerow(["model_reason", "", "", (proposal.get("reason") or "")[:200]])
        for n in notes:
            w.writerow(["guard", "", "", n])
    log.info("report -> %s", report)

    print("\n" + "=" * 64)
    print("AI PRICING RULES")
    print("=" * 64)
    print("  before :", json.dumps(cur_desc["sales_ranges"]))
    print("  after  :", json.dumps(tiers))
    print("  reason :", (proposal.get("reason") or "")[:160])
    for n in notes:
        print("  guard  :", n)

    if not args.apply:
        print("\nREPORT ONLY -- rerun with --apply to write these rules")
        return

    before_outcome = payload["realized_profit"]["last_30d"]
    backup = backup_pricer(pricer)
    log.info("pricer backed up -> %s", backup)

    pricer[src] = build_cfg(cfg, tiers, days)
    put_pricer(token, pricer)

    # Read back: a silently-rejected write is exactly how the per-listing
    # override_pricer path failed, so never trust the PUT alone.
    fresh = (get_account(token).get("pricer") or {}).get(src) or {}
    got = [pct(r.get("margin_percent")) for r in (fresh.get("sales_ranges") or [])]
    want = [t["margin_pct"] for t in tiers]
    if got != want:
        log.error("read-back mismatch: wanted %s, got %s -- restoring backup", want, got)
        restore_backup(token, backup)
        if not args.no_push:
            notify.send("AI pricing rules: write rejected",
                        f"PUT returned OK but the pricer read back as {got}, not {want}. Restored.",
                        priority="urgent", tags="rotating_light")
        return

    log.info("applied: %s", summary)
    state["pending"] = {
        "applied_at": _now(), "source": src, "summary": summary,
        "before": cur_desc["sales_ranges"], "after": tiers,
        "reason": (proposal.get("reason") or "")[:200],
        "backup": backup, "report": report,
        "before_outcome": before_outcome,
    }
    save_state(state)

    if not args.no_push:
        notify.send("AI pricing rules updated",
                    f"{summary}\n{(proposal.get('reason') or '')[:160]}\n"
                    f"Verifying in {VERIFY_HOURS}h; auto-reverts if net/day falls.",
                    priority="default", tags="chart_with_upwards_trend")


if __name__ == "__main__":
    main()

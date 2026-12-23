# eBay Dropshipping Automation

An end-to-end automation system for running a high-volume eBay dropshipping
store. It sources products from Amazon and Newegg, lists them on eBay via
[PriceYak](https://www.priceyak.com), keeps prices and inventory in sync,
generates AI-optimized titles and descriptions, handles returns and order
issues, and tracks profit & loss — largely unattended, driven by a single daily
pipeline.

> Built and iterated with heavy use of AI pair-programming (Claude Code). The
> repo is the operations backbone of a live store carrying ~1,300–2,600 active
> listings.

---

## Architecture at a glance

Store operators handling stuck orders on ruby should follow the
[manual Amazon ordering SOP](docs/manual-amazon-ordering-sop.md).

```mermaid
flowchart TB
    subgraph disc["Term discovery"]
        MINE["eBay trending · Terapeak ·<br/>Google Trends · autocomplete ·<br/>converting keywords"] --> URLS[("amazon_urls.txt")]
    end

    subgraph src["Product sources"]
        AMZ["Amazon"]
        NEG["Newegg"]
    end

    CB["Crawlbase<br/>scraping API"]
    URLS --> CB
    AMZ --> CB
    NEG --> CB

    subgraph sys["This system — airotate daily pipeline"]
        SCR["Scrapers<br/>(filter: price · ship · rating)"]
        OAI["OpenAI<br/>titles · descriptions · item specifics"]
        CTRL["check_limits<br/>store-size controller"]
        MON["P&amp;L · monitoring · push alerts"]
    end
    CB --> SCR

    PY["PriceYak<br/>listing + repricing + fulfillment"]
    EBAY[("eBay marketplace")]

    SCR -->|"submit products"| PY
    PY -->|"create · reprice · sync qty"| EBAY
    OAI -->|"optimize live listings"| EBAY
    EBAY -->|"buyer orders"| PY
    PY -->|"auto-purchase / dropship"| AMZ
    EBAY -->|"traffic · selling limits · returns"| CTRL
    CTRL -->|"tune knobs (listing_config.bat)"| SCR
    EBAY -->|"revenue"| MON
    PY -->|"COGS"| MON
    MON -.->|"feeds tomorrow's run"| SCR
```

**The loop:** discover what to sell → scrape & list via PriceYak → AI-optimize on
eBay → buyer orders auto-fulfill from Amazon → eBay signals (traffic, limits,
returns, P&L) tune the next day's run. See [`AIROTATE.md`](AIROTATE.md) for the
step-by-step pipeline diagram.

---

## What it does

- **Sourcing** — scrapes Amazon/Newegg for profitable products (price floor,
  fast-shipping, 4-star filters) and mines new search terms from eBay trending
  categories, converting keywords, Terapeak, Google Trends, and autocomplete.
- **Listing** — submits products to PriceYak, which creates and reprices the
  eBay listings. AI (OpenAI) fills missing item specifics and writes optimized
  titles/descriptions, gated by a quality-rating threshold.
- **Inventory & compliance** — ends out-of-stock listings, sweeps blacklisted
  brands/ASINs ahead of eBay's Issue Resolution Center, and consolidates
  shipping policies.
- **Orders & returns** — monitors PriceYak orders for failures/funding issues,
  auto-starts returns, uploads return labels to eBay, and follows up on
  un-refunded cases.
- **Optimization** — a self-tuning controller sizes the store against eBay's
  selling limits; promoted-listing and keyword-bid tooling manage ad spend;
  offers are sent to eligible buyers.
- **Reporting** — daily and monthly P&L (COGS from PriceYak, revenue from eBay),
  listing-quality reports, and push notifications on run status.

## How it works

The heart of the system is **`airotate.bat`** — a daily pipeline that runs ~30
ordered steps. Roughly:

```
Refresh auth ─▶ Compliance/cleanup (IRC, blacklist sweep, OOS removal,
                shipping policy) ─▶ Returns & order monitoring ─▶ Download
                reports (traffic, ads) ─▶ Mine new search terms ─▶ Delete
                low performers ─▶ Selective quantity (free $ headroom) ─▶
                Relist proven sellers ─▶ Scrape & list new items ─▶ AI
                title/description optimization ─▶ Send offers ─▶ Enforce
                store size ─▶ Daily & monthly P&L
```

Two entry points:
- **`airotate.bat`** — the pipeline itself. Runs the steps; output streams to the
  console only (nothing saved, no notification). Use directly for interactive
  debugging.
- **`run_airotate.bat`** — the wrapper you normally run (scheduled or manual). It
  executes `airotate.bat` but tees the output to a timestamped `logs\` file, then
  runs `airotate_report.py` to push an **OK/WARN/FAIL digest** notification when
  the run finishes. In short: `run_airotate.bat = airotate.bat + saved log + alert`.

`check_limits.py` runs separately to tune the listing knobs (in
`listing_config.bat`) against eBay's item/dollar headroom.

**See [`AIROTATE.md`](AIROTATE.md) for a step-by-step breakdown of every stage
in the pipeline.**

### Notable engineering

- **Self-tuning listing controller** (`check_limits.py`) — scales scrape volume
  and store-size targets up/down based on live eBay headroom and net growth.
- **Selective quantity** (`ai_ebay_selective_quantity.py`) — eBay's dollar
  selling limit counts price × quantity, so it keeps unproven listings at qty 1
  and only bumps proven sellers to qty 2, reclaiming ~half the dollar limit so
  the store can grow.
- **Aggressive caching** — every eBay/LLM call is cached on disk (`.cache_*/`,
  `.ebay_api_cache/`) to minimize cost and rate-limit exposure.
- **Resilient runs** — each pipeline step is independently guarded; a failure
  logs a warning and continues rather than aborting the whole run.

## AI title & description optimization

The listing-quality step (airotate Step 8 → `test_ebay_utils.py` → `ebay_utils.py`)
doesn't blindly rewrite listings. It runs an **LLM-as-judge, generate → rate →
keep-the-better loop**, where the model is used as *both* the copywriter and the
critic:

1. **Score what's there.** The model rates the current title/description **1–10**
   on clarity, completeness, professional presentation, use of item specifics, and
   sales effectiveness (scoring runs at low temperature for consistency).
2. **Generate a candidate — only if it's below threshold.** An SEO-tuned prompt
   produces a new **title** (≤ 80 chars, brand-first, feature-rich, no all-caps or
   promo language) or an **HTML description** (whitelisted `<p>/<ul>/<li>/<strong>`
   tags, < 1000 words) built from the existing text plus the listing's item
   specifics.
3. **Re-score and keep the winner.** A hard **never-worse guarantee** — the
   rewrite ships only if it strictly out-scores the original; otherwise the
   listing is left untouched.

```mermaid
flowchart TD
    A["Existing title / description"] --> B{"Rate 1–10<br/>(model as judge)"}
    B -->|"≥ threshold (8/10)"| K["Keep original — untouched"]
    B -->|"below threshold"| G["Generate candidate<br/>SEO title / HTML description<br/>+ item specifics"]
    G --> R["Re-rate candidate<br/>(model as judge)"]
    R --> C{"candidate score ><br/>original score?"}
    C -->|"yes"| N["Ship the rewrite"]
    C -->|"no (never worse)"| K
```

### Models used (current default)

Every generate/rate call routes to one of two backends — a **frontier** model
(OpenAI) and a **local** model (Ollama). In the default production config
(`USE_OLLAMA=false`, airotate Step 8) the work is split by task:

| Task | Model (default) |
|------|-----------------|
| Score title | OpenAI **`gpt-4o`** |
| Score description | OpenAI **`gpt-4o`** |
| Write description | OpenAI **`gpt-4o`** |
| Write title | local **Ollama `gemma3:4b`** (`balanced` preset) |
| Fill missing item specifics | local **Ollama `gemma3:4b`** (`balanced` preset) |

So the quality-sensitive work (descriptions + all judging) runs on a frontier
model, while the short, cheap tasks (titles, item specifics) run locally.

**All-local mode** — pass `--use-ollama` (airotate's optional Step 9) and *every*
task, including scoring and descriptions, runs on Ollama: zero per-listing API
cost and full data privacy. The local model is chosen by preset:

| Preset | Ollama model |
|--------|--------------|
| `fast` | `gemma3:1b` |
| `balanced` *(default)* | `gemma3:4b` |
| `quality` | `dolphin-mixtral:8x7b-v2.6` |

Change these via the `OPENAI_MODEL` constant (frontier) or the
`OLLAMA_MODEL_PRESET` env var (local).

What makes it robust and cheap to run daily:

- **Missing item specifics are filled the same way** — the model proposes values
  for required-but-absent fields (e.g. `Model`, `Type`) so listings satisfy eBay's
  category requirements.
- **Tolerant rating parser** — turns any model reply (`9`, `9/10`, `"nine"`,
  `"rating: 8"`) into a clean 1–10 integer, so a chatty response never breaks the
  loop.
- **30-day disk cache** on every generate *and* rate call, keyed by input — re-runs
  don't re-pay for unchanged listings, so the daily pass is nearly free after the
  first.
- **Output sanitizing** — strips ```` ```html ```` fences, unwraps stray `<pre>`
  blocks, unescapes entities, and enforces the eBay-safe HTML tag whitelist.
- **Threshold-gated** (default **8/10**) — good listings are left alone, saving API
  spend and avoiding needless churn to search ranking.

## Notifications & monitoring

The pipeline pushes status straight to your phone via **`notify.py`**, so you
don't have to babysit it:

- **Run digest** — after each `run_airotate.bat`, `airotate_report.py` parses the
  log into an **OK / WARN / FAIL** summary and pushes it.
- **Actionable alerts** — failed/underfunded PriceYak orders
  (`ai_priceyak_order_monitor.py`), PriceYak listing-failure spikes / outages
  (`ai_priceyak_listing_failures.py`, sent high-priority), the store-size
  controller digest (`check_limits.py`), and late-shipment warnings.

Two channels, both optional and best-effort — configure in `notify_config.txt`
(see `notify_config.example.txt`):

- **ntfy** *(recommended — no account)* — set `ntfy_topic`, install the ntfy phone
  app, subscribe to that topic → instant push. Uses `https://ntfy.sh` by default.
- **Telegram** — set `telegram_token` + `telegram_chat_id` for a bot.

With neither configured, runs still log locally (`ebay_ads_automation.log`) and
the digest prints to console — you just don't get the phone push.

## Tech stack

Python 3.10 · eBay Trading & REST APIs · PriceYak API · OpenAI (GPT-4o) ·
Crawlbase (scraping) · Playwright & Selenium (browser automation) · Flask
(local OAuth callback) · pandas/openpyxl (data & Excel).

## Repository layout

| Path | What |
|------|------|
| `airotate.bat`, `run_airotate.bat` | The daily automation pipeline |
| `ebay_utils.py` | Core eBay API + OpenAI helpers, caching |
| `config.py` | Central secret/config loader (env / `.env`) |
| `ai_ebay_*.py`, `ai_priceyak_*.py` | Current-generation task scripts |
| `mine_*.py`, `scrape_*.py`, `amazon_*.py` | Sourcing & keyword discovery |
| `check_limits.py`, `listing_config.bat` | Store-size controller + knobs |
| `pnl_month.py`, `ai_daily_pnl.py`, `update_pnl.py` | Profit & loss |
| `test_*.py` | Ad-hoc verification scripts |
| `archive/` | Legacy/experimental scripts (gitignored, kept for reference) |
| `CLAUDE.md` | Detailed operator notes & named task reference |

## Setup

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Configure secrets (never committed — see .gitignore)
cp .env.example .env                              # PriceYak / OpenAI / eBay cert
cp credentials.example.txt credentials.txt        # eBay app keys, OAuth, login
cp crawlbase_creds.example.txt crawlbase_creds.txt

# ...then fill in real values.
```

All secrets are loaded through `config.py`, which reads environment variables,
a local `.env`, and `credentials.txt`. **No secret values live in source code.**

> **⚠️ Before your first run — onboard the store.** Installing deps and filling in
> secrets is not enough. You must (one-time) register an eBay Developer app
> (Production keyset), authorize your store against it via the OAuth consent flow,
> and link the same store in PriceYak. See **[`SETUP.md` §4](SETUP.md)** for the
> full walkthrough.

## Running

```bash
# Full daily pipeline
run_airotate.bat

# Tune store size against eBay limits (scheduled a few hours after airotate)
python check_limits.py

# Monthly cost of goods sold from PriceYak
python pnl_month.py --year 2026 --month 6
```

See **`CLAUDE.md`** for the full catalog of named dispatch tasks (ad reports,
keyword-bid updates, offer campaigns, OAuth refresh, etc.) and operator notes.

## Security

- Real credentials live only in gitignored files (`credentials.txt`,
  `crawlbase_creds.txt`, `.env`) — never in tracked source.
- `.example` templates document the required keys without exposing values.
- If these credentials were ever shared, rotate the eBay password, Gmail app
  password, and PriceYak/Crawlbase API keys.

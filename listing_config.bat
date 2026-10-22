@echo off
REM Tunable listing knobs -- auto-adjusted by check_limits.py based on headroom.
REM Edit MAX_LISTINGS to set your target store size; the rest self-tune.
set PLAN_LIMIT=5000
set MAX_LISTINGS=4980
set MAX_URLS=200
set RELIST_MAX=100
set DELETE_MAX=333
set MIN_PRICE=50
REM Upper price bound for new scraping. Store is bound by eBay's ~$484,882 total-
REM listed-value limit, so cheaper items = more listings under the same cap.
REM $150 keeps new inventory in the cap-efficient band (~$97 avg fills the 5000 plan).
set MAX_PRICE=150
REM 1 = airotate skips relist + scrape (set automatically while eBay $ headroom is
REM inside the reserve; PriceYak cannot raise any price without headroom).
set PAUSE_SCRAPE=1
REM MANUAL HOLD. 1 = keep PAUSE_SCRAPE pinned at 1 regardless of headroom, so the
REM pricing-floor reprice can finish before new inventory competes for the cap.
REM Set 2026-10-21 (Randy): floor margin 20.7% (commit a4dab5c) needs the catalogue
REM to reprice +16.1%; at 3,303 listings that is $416,465 -> $483,678 projected against
REM $483,882 usable, a $204 cushion. ~143 new listings/run would re-breach it and
REM strand part of the catalogue below floor (still losing ~$1.50-3.00 a sale).
REM Honoured BEFORE the headroom auto-resume branch -- a plain PAUSE_SCRAPE=1 does NOT
REM hold, because headroom ($63.8k) is far above RESUME_AMOUNT and would flip it back.
REM Clear to 0 when the reprice completes (see reprice_hold_state.json).
set PAUSE_UNTIL_REPRICE=1

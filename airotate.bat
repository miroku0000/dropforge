@echo off
REM Force UTF-8 for all Python child processes so console prints of Unicode
REM glyphs (checkmarks, arrows, minus signs) don't crash on the cp1252 console.
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
echo ============================================================
echo AIROTATE - EBAY LISTING AUTOMATION (WITH ERROR FIXES)
echo ============================================================
echo Started at: %date% %time%
echo/

REM Load tunable listing knobs (auto-adjusted by check_limits.py based on headroom)
call listing_config.bat
REM Snapshot active-listing count so the mid-day check can measure net growth.
REM Checked because a silent failure here leaves the mid-day run with no
REM baseline to measure growth against.
python check_limits.py --snapshot
if errorlevel 1 (
    echo [WARNING] Listing-count snapshot failed - mid-day growth check has no baseline
)

REM Throttle listing volume to the zero-insertion-fee allowance. Runs AFTER
REM check_limits so the throttle is applied last -- insertion_guard only ever
REM lowers volume, and check_limits (which knows the $ and quantity limits) is
REM the only thing allowed to raise it. The config is re-loaded below because
REM 'call listing_config.bat' above already captured the old values.
python insertion_guard.py --apply
if errorlevel 1 (
    echo [WARNING] Insertion guard failed - listing volume NOT throttled this run
)
call listing_config.bat

REM Step 0-ALERT: Are the alert channels actually alive? Every other step's
REM warning, and every revenue-critical alert (send-offers, order funding,
REM return deadlines), is delivered by notify.py. ntfy is a free tier that
REM 429s once its daily quota is hit, and that failure is invisible until the
REM alert that mattered never arrives. Exits 1 when only one channel works.
echo/
echo [STEP 0-ALERT] Checking notification channel health...
python notify.py --selftest
if errorlevel 1 (
    echo [WARNING] Alerting is degraded - see the channel table above
)

REM Step 0: Refresh eBay OAuth token (no browser needed)
echo [STEP 0] Refreshing eBay OAuth token...
python ai_ebay_refresh_oauth_token.py
if errorlevel 1 (
    echo [WARNING] Token refresh failed - may need to run ai_ebay_get_oauth_token.py manually
)

REM Step 0-IRC: Process eBay Issue Resolution Center
REM Scrape problematic listings, end them via PriceYak, and blacklist their ASINs.
REM Run early (before relist/scrape steps) so blacklisted ASINs are not relisted.
echo/
echo [STEP 0-IRC] Processing eBay Issue Resolution Center (end + blacklist)...
call process_issue_resolution.bat
if errorlevel 1 (
    echo [WARNING] Issue Resolution processing had issues, continuing...
)

REM Step 0-SWEEP: Pre-emptive blacklist sweep -- get ahead of the IRC.
REM End active listings matching a blacklisted ASIN or brand (report keyword
REM matches), blacklist their ASINs, and sync ASINs into the scrape filter.
echo/
echo [STEP 0-SWEEP] Pre-emptive blacklist sweep (end blacklisted-brand/ASIN listings)...
python ai_ebay_blacklist_sweep.py
if errorlevel 1 (
    echo [WARNING] Blacklist sweep had issues, continuing...
)

REM Step 0-PEST: Stage 3 of the pesticide guard -- the safety net.
REM The account is on a FINAL WARNING for pesticide listings, and our pipeline
REM cannot see Amazon product data before listing (the scrape queue carries only
REM ASIN + source URL), so the first chance to inspect what we actually listed is
REM after it is live. Checks each listing created in the last 3 days on title +
REM the `Type` item specific, then ends and blacklists any pesticide found.
REM Runs FIRST among the eBay-API steps so it gets the GetItem quota before the
REM category fixer (Step 0-CAT2) and the video pass can spend it.
echo/
echo [STEP 0-PEST] Pesticide slip-through sweep (last 3 days)...
python ai_ebay_pest_sweep.py --days 3 --apply
if errorlevel 2 (
    echo [WARNING] Pest sweep was quota-truncated and checked NOTHING - not an all-clear.
) else if errorlevel 1 (
    echo [WARNING] Pest sweep had issues, continuing...
)

REM Step 0-TITLE: end + blacklist every LIVE listing the pre-submit title gate
REM (title_gate.py) would refuse: pesticides in the widest reading, radios, banned
REM product types. Titles come from PriceYak, so it costs no eBay quota and covers
REM the whole store. The gate itself runs inside the scrape and the Zik imports;
REM this is the net under it.
echo/
echo [STEP 0-TITLE] Title sweep (live listings the title gate refuses)...
python ai_ebay_title_sweep.py --apply
if errorlevel 1 (
    echo [WARNING] Title sweep had issues, continuing...
)

REM Step 0-FCC: eBay requires an FCC ID item specific on RF emitters and removes
REM listings that lack one under the Electronic equipment policy -- nine hides in
REM four days (Retevis x6, pxton, ATPSTOGO, talomen), the last one gone 22 minutes
REM after creation. Runs BEFORE the scrape so a listing created yesterday is fixed
REM or ended before eBay gets to it. Fix from the Amazon source when it carries an
REM FCC ID; end only when it does not. Never touches a compliant listing.
echo/
echo [STEP 0-FCC] RF listings missing an FCC ID (fix from Amazon, else end)...
python ai_ebay_fcc_guard.py
if errorlevel 1 (
    echo [WARNING] FCC guard had issues, continuing...
)

REM Step 0-ALT: Rescue the PAID eBay orders behind "item_not_supported" failures.
REM Step 0-UNSUP (next) blacklists the ASIN and ends the listing, which stops the
REM bleeding but does nothing for the order already paid for -- today that ends in
REM a seller cancellation (the 2026-09-06 B0BYYQNFZ9 case sat 9 days, then was
REM cancelled OUT_OF_STOCK_OR_CANNOT_FULFIL). This finds the same item at another
REM retailer, computes landed cost vs eBay net proceeds and delivery vs the date
REM promised to the buyer, and writes an order ticket to data\alt_orders\.
REM DRY RUN ONLY -- it buys nothing and refuses --live. Runs before 0-UNSUP so the
REM case is worked while the listing is still live.
echo/
echo [STEP 0-ALT] Sourcing alternates for item_not_supported orders (dry run)...
python ai_alt_source_fulfillment.py --scan 300 --max-age-days 7 --max-cases 5
if errorlevel 1 (
    echo [WARNING] Alt-source pass had issues, continuing...
)

REM Step 0-ALT-B: For alt-source orders YOU placed and marked PLACED in
REM data\alt_orders\, find the retailer's shipment email over Gmail IMAP and push
REM the tracking into eBay (Sell Fulfillment) + a cost note onto the PriceYak
REM order. Dry run until --live is added -- prints the exact calls it would make.
echo/
echo [STEP 0-ALT-B] Syncing alt-source order tracking (dry run)...
python ai_alt_order_tracking_sync.py
if errorlevel 1 (
    echo [WARNING] Alt-source tracking sync had issues, continuing...
)

REM Step 0-ALT-S: Delivery-speed recovery for "max_delivery_days_exceeded".
REM PriceYak refused because the source's quoted ETA blew this order's
REM retry_settings.sscf.handling_days_max. The item IS buyable, just slow, so the
REM ASIN is NEVER blacklisted (0-UNSUP filters on item_not_supported alone).
REM Measured over 1200 orders: 11 cases, 8 self-healed on PriceYak's own retry.
REM So the ladder is re-quote -> wait -> source for SPEED (delivery first, cost
REM second, expedited shipping costed in) -> auto-ship a <=3d / >=$15 overrun
REM rather than cancel -> escalate the rest to Randy.
REM
REM Substitute orders are DRY RUN (the script refuses --live). ONE action is
REM LIVE: --retrigger re-places the ORIGINAL order at the ORIGINAL source and
REM price when the re-quote shows the ETA back inside that order's own window.
REM Randy approved that 2026-09-23 and it is ON by default; --max-retrigger caps
REM it and every decision is logged. Pass --no-retrigger to go back to reporting.
echo/
echo [STEP 0-ALT-S] Delivery-speed recovery for blown delivery windows...
python ai_alt_speed_recovery.py --scan 300 --max-age-days 7 --max-cases 5 --max-retrigger 5
if errorlevel 1 (
    echo [WARNING] Alt-speed recovery had issues, continuing...
)

REM Step 0-UNSUP: Blacklist ASINs behind "item_not_supported" order failures.
REM Amazon will never fulfill these, so retrying is useless -- add the ASIN to
REM the blacklist, sync the scrape filter, and end the live listing so it stops
REM taking unfulfillable orders. (The order monitor no longer retries these.)
echo/
echo [STEP 0-UNSUP] Blacklisting item_not_supported failures...
python ai_priceyak_blacklist_unsupported.py --scan 500
if errorlevel 1 (
    echo [WARNING] Unsupported-item blacklister had issues, continuing...
)

REM Step 0-CAT: Fix listings PriceYak miscategorized into PRE-1900 ANTIQUE bottle
REM categories (we sell no antiques). Recategorizes each to a modern leaf chosen by
REM title keyword (candle->Candles, water bottle->Vacuum Flasks & Mugs, jar->Jars).
echo/
echo [STEP 0-CAT] Fixing antique-bottle miscategorizations...
python ai_ebay_fix_antique_categories.py
if errorlevel 1 (
    echo [WARNING] Antique-category fix had issues, continuing...
)

REM Step 0-CAT2: Recategorize listings sitting in eBay "Other ..." catch-alls
REM (~30%% of the store) using the market as the oracle: the leaf category that
REM >=5 comparable Browse results agree on (>=50%% share). ReviseFixedPriceItem
REM + ConditionID. 150/day -> the backlog clears in about a week.
echo/
echo [STEP 0-CAT2] Recategorizing 'Other ...' listings by market vote...
python ai_ebay_fix_categories.py --apply --max 150
if errorlevel 1 (
    echo [WARNING] Category fix had issues, continuing...
)

REM Step 0-CAP: Reclaim eBay $-limit headroom by ending high-value SLOW-MOVERS.
REM Store is bound by the ~$484,882 total-listed-value cap; expensive items that
REM don't sell are dead weight. Frees cap so the day's scrape (bounded by MAX_PRICE)
REM can refill it with cheaper, faster items. Runs before Step 4 scraping.
echo/
echo [STEP 0-CAP] Reclaiming $-limit cap (end high-value slow-movers)...
python ai_ebay_cap_reclaim.py
if errorlevel 1 (
    echo [WARNING] Cap reclaim had issues, continuing...
)

REM Step 0-PRICE (Sundays only): sample listings vs the eBay market. REPORT ONLY.
REM It used to end never-sold listings priced >=1.5x the median comparable
REM (--end-above 1.5). A full-store scan on 2026-11-17 (2,245 listings) showed that
REM ratio predicts neither sales nor page views -- title-keyword comparables match
REM the product type, not the product -- so the cull was ending listings at random
REM and banning their ASINs. Re-add --end-above only after the match is tightened
REM and re-validated (see market_gate.py).
echo/
echo [STEP 0-PRICE] Weekly price-competitiveness check (report only)...
python ai_ebay_price_competitiveness.py --weekly --sample 300
if errorlevel 1 (
    echo [WARNING] Price competitiveness check had issues, continuing...
)

REM Step 0-OOS: Remove listings that have been out of stock (Amazon source)
REM for too long. PriceYak reports quantity==0 + oos_time; end anything OOS for
REM >= 14 days via the same bulk_delist endpoint priceyakbulkdelete.py uses.
REM OOS is not a policy violation, so these ASINs are NOT blacklisted.
echo/
echo [STEP 0-OOS] Removing long-out-of-stock listings (^>= 14 days)...
python ai_ebay_remove_oos_listings.py --days 14
if errorlevel 1 (
    echo [WARNING] OOS removal had issues, continuing...
)

REM Step 0-SHIP: Consolidate all active listings onto the domestic-only
REM PRICEYAK_SHIPPING_PROFILE policy (skips any already on it). Keeps new
REM listings off the auto-created "Flat:..." policies that pick up international.
echo/
echo [STEP 0-SHIP] Migrating listings to domestic shipping policy...
python ai_ebay_migrate_shipping_policy.py
if errorlevel 1 (
    echo [WARNING] Shipping policy migration had issues, continuing...
)

REM Step 0-RET-A: For each new eBay return needing a label, try a PriceYak
REM gift-return; if it fails, open a "Returns -> Request a return label" case.
echo/
echo [STEP 0-RET-A] Starting PriceYak returns for new eBay return requests...
python ai_priceyak_start_returns.py
if errorlevel 1 (
    echo [WARNING] Start-returns had issues, continuing...
)

REM Step 0-RET-B: For returns whose PriceYak case got a support reply with a
REM return-label link, download the PDF and upload it to the matching eBay
REM return case as a UPS return shipping label.
echo/
echo [STEP 0-RET-B] Uploading PriceYak return labels to eBay...
python ai_ebay_upload_return_labels.py
if errorlevel 1 (
    echo [WARNING] Upload-return-labels had issues, continuing...
)

REM Step 0-RET-C: For orders with NO comment whose return was never refunded,
REM if the case has a return-label link >30 days old, ask support if it was
REM refunded on Amazon. Open case -> reply; closed case (PriceYak won't reopen
REM if est. delivery >30d ago) -> email support@priceyak.com. Stamps
REM "asked/emailed refund M/D/YYYY" so it never asks twice.
echo/
echo [STEP 0-RET-C] Following up on un-refunded PriceYak return cases...
python ai_priceyak_return_case_followup.py --scan 1500 --live
if errorlevel 1 (
    echo [WARNING] Return-case follow-up had issues, continuing...
)

REM Step 0-RET-D: Close the loop on 0-RET-C. Re-check orders stamped "asked/
REM emailed refund": if now actually refunded (returnStatus flips to WithRefund,
REM works for both case + email channels) -> comment "refunded"; if support now
REM says it won't be refunded -> "no refund: <reason>"; else leave pending.
echo/
echo [STEP 0-RET-D] Resolving PriceYak return-case follow-ups (refunded / no refund)...
python ai_priceyak_resolution_check.py --scan 1500 --live
if errorlevel 1 (
    echo [WARNING] Return-case resolution check had issues, continuing...
)

REM Step 0-RET-E: Repeat-return kill signal. A listing returned >=2 times AND
REM at a rate >=34%% of units sold is a defect generator -- end it and blacklist
REM the ASIN so the lister never picks it back up. Rate-based on purpose: at
REM ~10 sales/month, 2 returns on 2 sold is fatal, 2 on 40 is normal. The
REM blacklist write happens before the delist, and a failed blacklist aborts
REM the run -- a delisted-but-unbanned ASIN would just get relisted.
echo/
echo [STEP 0-RET-E] Killing repeat-return listings (end + blacklist ASIN)...
python ai_ebay_return_offenders.py --live
if errorlevel 1 (
    echo [WARNING] Return-offender kill had issues, continuing...
)

REM Step 0-ORD: Monitor PriceYak orders. Failed orders -> if insufficient funds,
REM alert to ADD MONEY; if another reason, flag for RETRY (cancelled/locked are
REM skipped). Also flags stuck orders with no tracking >24h. Alert-only here;
REM add --retry to auto-retry non-funding failures once you've validated it.
echo/
echo [STEP 0-ORD] Monitoring PriceYak orders (failures / untracked)...
python ai_priceyak_order_monitor.py --scan 300 --untracked-hours 24
if errorlevel 1 (
    echo [WARNING] PriceYak order monitor had issues, continuing...
)

REM Step 0-DEF: Defect guard. 4 defects / 241 transactions on 2026-11-20; a 5th
REM is Below Standard. Pages on any open item-not-received inquiry, escalated
REM case or buyer cancel request (returns are covered by 0-RET-*) while there is
REM still time to resolve it, and when the projected defect count rises. Read-only.
echo/
echo [STEP 0-DEF] Checking open eBay disputes and defect count...
python ai_ebay_defect_guard.py
if errorlevel 1 (
    echo [WARNING] Defect guard had issues, continuing...
)

REM Step 0-CMT: Auto-set PriceYak order comments -- "delivered" for delivered
REM (non-returned, non-external) orders, "ETA M/D/YYYY" for in-transit ones.
REM Only touches empty/own comments; never clobbers manual notes.
echo/
echo [STEP 0-CMT] Updating PriceYak order comments (delivered / ETA)...
python ai_priceyak_update_comments.py --scan 400
if errorlevel 1 (
    echo [WARNING] Order-comment update had issues, continuing...
)

REM Step 0a: Download Listings Traffic Report
echo [STEP 0a] Downloading Listings Traffic Report...
python ai_ebay_downlaod_listings_traffic_report.py
if errorlevel 1 (
    echo [WARNING] Listings traffic report download had issues, continuing...
)

REM Step 0a2: Shopper views with the new-listing burst removed (traffic_clean.py).
REM The raw report total is mostly a 4-6 view burst every new listing gets on day
REM one (not shoppers; eBay sometimes deletes it later), so it cannot show whether a
REM price or ad-cap change worked. This compares consecutive daily reports for
REM listings 3-30 days old, writes data\clean_views_history.csv and the per-category
REM table Step 3w/4 use, and its one-line summary goes in the run digest.
echo/
echo [STEP 0a2] Shopper views (burst excluded)...
python traffic_clean.py --days 10
if errorlevel 1 (
    echo [WARNING] Clean views metric had issues, continuing...
)

REM Step 0-AIPRICE: AI pricing-RULE tuning. Uses the traffic report just
REM downloaded + realized net profit per sale (after eBay fees AND ad fees);
REM GPT-4o proposes the account-level margin schedule (pricer.sales_ranges) and
REM code-side guardrails clamp every number before it is written. Backs up the
REM pricer first, reads it back to confirm the write landed, and judges the
REM change after 48h -- auto-reverting if net/day fell.
REM
REM This REPLACED ai_priceyak_price_optimizer.py on 2026-09-23. That script
REM steered per-listing `override_pricer`, which PriceYak accepts and stores but
REM never acts on: 17 listings held an override for up to 79h, force_revise
REM stayed pending on every in-stock one, and no price ever moved. The account
REM pricer is the write path that actually works.
echo/
echo [STEP 0-AIPRICE] AI pricing rules (account margin schedule)...
REM TEST HOLD (test_hold.py / test_plan.json): one store-wide change is measured at
REM a time, so while a test is running this step only reports.
set PRICING_RULES_MODE=--apply
python test_hold.py pricing_rules
if errorlevel 1 set PRICING_RULES_MODE=
python ai_priceyak_pricing_rules.py %PRICING_RULES_MODE%
if errorlevel 1 (
    echo [WARNING] AI pricing rules had issues, continuing...
)

REM Step 0c: Download eBay Ads Report (Automagical)
echo [STEP 0c] Downloading eBay Ads Report (Past 14 days)...
python ai_ebay_download_automagical.py ebay_ads_report
if errorlevel 1 (
    echo [WARNING] Ads report download had issues, continuing...
)

REM Step 0c2: Auto-manage the Promoted Listings ad-rate cap on the automagical
REM campaign (cost-per-sale, DYNAMIC). Reads the report just downloaded, and
REM raises the cap while ROAS stays healthy / lowers it if ads eat margin. Moves
REM at most one step per run and only with enough promoted-sales signal.
echo/
echo [STEP 0c2] Auto-managing Promoted Listings ad rate...
REM TEST HOLD: promoted views follow the cap almost one for one, so the cap must not
REM move while another change is being measured -- dry run until the test is read.
set ADRATE_MODE=
python test_hold.py ad_cap
if errorlevel 1 set ADRATE_MODE=--dry-run
python ai_ebay_adrate_controller.py %ADRATE_MODE%
if errorlevel 1 (
    echo [WARNING] Ad-rate controller had issues, continuing...
)

REM === DISABLED: Top Converters Test no longer checked/managed ===
REM REM Step 0d: Download Top Converters Keyword Report
REM echo [STEP 0d] Downloading Top Converters Keyword Report...
REM python ai_ebay_download_top_converters_keyword_report.py
REM if errorlevel 1 (
REM     echo [WARNING] Top Converters keyword report download had issues, continuing...
REM )

REM === REMOVED 2026-11-20: Steps 0e / 0e2 (Suggested Priority report) ===
REM That cost-per-click campaign has ended (it cost 29%% of the sales it produced);
REM the run was still opening a browser every morning to download its empty report
REM and "deactivate underperformers" in it. Nothing else reads that report. To bring
REM it back: ai_ebay_download_suggested_priority_report.py, then
REM ai_ebay_process_suggested_priority_report.py.

REM Step 0f: Add eBay trending categories to Amazon search URLs
echo [STEP 0f] Adding eBay trending categories to Amazon searches...
python ai_ebay_trending_to_amazon.py --min-price %MIN_PRICE%
if errorlevel 1 (
    echo [WARNING] Trending keywords had issues, continuing...
)

REM Step 0g: Mine converting eBay keywords into Amazon searches.
REM Reads the latest Top Converters keyword report and adds buyer search phrases
REM that drove impressions/clicks/sales to amazon_urls.txt. Bounded (--max 150)
REM and self-activating: adds nothing until the campaign accrues traffic data.
echo [STEP 0g] Mining converting keywords into Amazon searches...
python mine_converting_keywords.py --min-price %MIN_PRICE%
if errorlevel 1 (
    echo [WARNING] Keyword mining had issues, continuing...
)

REM Step 0h: Mine product-type terms from your winning listings' titles.
echo [STEP 0h] Mining winner-title product terms into Amazon searches...
python mine_winner_titles.py --min-price %MIN_PRICE% --max 40
if errorlevel 1 (
    echo [WARNING] Winner-title mining had issues, continuing...
)

REM Step 0i: Expand a random slice of existing search terms via autocomplete.
REM No output cap on purpose -- amazon_urls.txt is allowed to grow; scrape cost
REM is bounded instead by the --max-urls random subset at Step 4. Seeding from a
REM different 40 random terms each run keeps discovering new related queries.
echo [STEP 0i] Expanding random existing terms via autocomplete...
python amazon_keyword_expander.py --from-urls 40 --engine amazon --min-price %MIN_PRICE%
if errorlevel 1 (
    echo [WARNING] Keyword expansion had issues, continuing...
)

REM Step 0j: Mine rising/steady-demand terms from Amazon Best Sellers &
REM Movers & Shakers (a few random category pages via Crawlbase per run).
echo [STEP 0j] Mining Amazon Best Sellers / Movers ^& Shakers terms...
python mine_amazon_movers.py --max-pages 5 --max 50 --min-price %MIN_PRICE%
if errorlevel 1 (
    echo [WARNING] Amazon movers mining had issues, continuing...
)

REM Step 0k: Discover rising-demand terms via Google Trends (best-effort).
REM Google rate-limits this IP intermittently (HTTP 429); the script degrades
REM gracefully and just adds nothing on a blocked run. Kept small on purpose.
echo [STEP 0k] Discovering rising terms via Google Trends (best-effort)...
python mine_google_trends.py --from-urls 8 --rising-only --top-n 8 --sleep 4 --min-price %MIN_PRICE%
if errorlevel 1 (
    echo [WARNING] Google Trends step had issues, continuing...
)

REM Step 0l: Mine "what's selling across eBay" terms from Terapeak Product
REM Research (uses the warm logged-in eBay browser session). For a few random
REM existing terms, reads the sold-listing titles and adds product-type phrases.
echo [STEP 0l] Mining Terapeak sold-listing terms...
python ai_ebay_terapeak_terms.py --from-urls 6 --min-count 3 --max 40 --min-price %MIN_PRICE%
if errorlevel 1 (
    echo [WARNING] Terapeak mining had issues, continuing...
)

REM Step 1: Analyze ROI and generate Amazon searches
echo [STEP 1] Analyzing ROI and generating Amazon searches...
python analyze_roi_and_generate_amazon_searches.py --min-price %MIN_PRICE%
if errorlevel 1 (
    echo [WARNING] ROI analysis had issues, continuing...
)

REM Step 2: Process listings and delete low performers
echo/
echo [STEP 2] Processing all listings and deleting low performers...
REM this will process the most recent download of "all listings" and delete
REM up to 333 of them
call ai_process_all_listings_and_delete.bat
if errorlevel 1 (
    echo [WARNING] Listing processing had issues, continuing...
)

REM Step 3: Clear old cache
echo/
echo [STEP 3] Clearing old item cache...
python ebay_clear_old_item_cache.py
if errorlevel 1 (
    echo [WARNING] Cache clearing failed, continuing...
)

REM Step 4: Optional - Uncomment if you want to use magicrotate
rem echo.
rem echo [STEP 4] Running magicrotate to delete unviewed old listings...
rem python magicrotate.py
rem Deletes unviewed old listings with no sales

REM Step 3a: Selective listing quantity -- set unproven listings to qty 1 and
REM proven sellers (order_count>=1) to qty 2. eBay's DOLLAR selling limit counts
REM price*quantity, so qty-2-on-everything wastes ~half the limit on second units
REM that never sell -> pins the store below the plan size. Runs BEFORE relist +
REM scrape so the reclaimed dollar headroom is available for new listings.
echo/
echo [STEP 3a] Setting selective listing quantity (free eBay $ headroom)...
python ai_ebay_selective_quantity.py --apply
if errorlevel 1 (
    echo [WARNING] Selective quantity had issues, continuing...
)

REM PAUSE_SCRAPE=1 (set by check_limits.py when eBay $ headroom is inside the
REM reserve) skips every step that ADDS listings. With ~$0 of headroom PriceYak
REM cannot raise ANY price -- not even to pass through an Amazon cost increase --
REM so new listings must wait until the culls have freed real room.
if "%PAUSE_SCRAPE%"=="1" (
    echo/
    echo [STEP 3b] SKIPPED: PAUSE_SCRAPE=1 -- eBay $ headroom is inside the reserve
    echo [STEP 4] SKIPPED: PAUSE_SCRAPE=1 -- eBay $ headroom is inside the reserve
    goto after_listing
)

REM Step 3b: Relist proven sellers (ASINs that sold before but aren't listed)
echo/
echo [STEP 3b] Relisting proven sellers...
python ai_relist_proven_sellers.py --max %RELIST_MAX% --min-sales 2
if errorlevel 1 (
    echo [WARNING] Relist proven sellers had issues, continuing...
)

REM Step 3z: Zik Analytics sourcing (2026-11-22). Our own scrape picks from Amazon with
REM no evidence a product sells on eBay; Zik's Autopilot starts from the eBay side
REM (Amazon-sourced items a competitor sold in the last 30 days). The scan runs in the
REM automation browser, where Randy signed in to Zik by hand -- if that session is gone
REM the script signs back in through Google, or pushes a notification. The best 150
REM new products a day go to PriceYak as a tagged group (data\zik_cohort.jsonl) so
REM they can be read apart from normally sourced listings (zik_import.py --report).
echo/
echo [STEP 3z] Zik Autopilot scan and import...
REM Two slices a day, each tagged in its file name so zik_import.py --report can
REM compare them: the base scan (eBay price $35-225) and a small "high" scan
REM ($225-400, 60 products, so it cannot eat the dollar cap). A 10+ sales slice was
REM tried and is pointless: Zik does not return a product twice, so the report
REM splits the group by competitor sales instead.
python ai_zik_autopilot_scan.py --min-sales 2 --min-price 225 --max-price 400 --products 60 --tag high
if errorlevel 1 (
    echo [WARNING] Zik Autopilot high-price scan had issues, continuing...
)
python ai_zik_autopilot_scan.py --min-sales 2 --max-price 225
if errorlevel 1 (
    echo [WARNING] Zik Autopilot scan had issues, continuing...
)
REM Import from every saved scan, not just today's: Zik does not repeat a product.
python zik_import.py --backlog --max 150
if errorlevel 1 (
    echo [WARNING] Zik import had issues, continuing...
)
REM Turbo Scanner: one Amazon category a day (rotating), ranked by eBay sales. Its own
REM daily cap, because its eBay-wide sales counts would crowd out the Autopilot rows.
python ai_zik_turbo_scan.py
if errorlevel 1 (
    echo [WARNING] Zik Turbo scan had issues, continuing...
)
python zik_import.py --turbo --max 40
if errorlevel 1 (
    echo [WARNING] Zik Turbo import had issues, continuing...
)
REM Zik's trending eBay niches become Amazon searches the scrape runs first, and its
REM trending dropshippers go on the followed-seller list (zik_follow.py).
python ai_zik_trending.py --min-price %MIN_PRICE%
if errorlevel 1 (
    echo [WARNING] Zik trending had issues, continuing...
)
REM Product Explorer: hot dropshipped products (VeRO and risky items excluded). Their
REM sellers join the followed list; the best product titles join today's priority searches.
python ai_zik_explorer.py --min-price %MIN_PRICE%
if errorlevel 1 (
    echo [WARNING] Zik Product Explorer had issues, continuing...
)

REM Step 3z2 (Sundays): which dropshippers make sales on products we have sold?
REM They join the followed list too. About 15 minutes, so weekly.
for /f %%D in ('powershell -NoProfile -Command "(Get-Date).DayOfWeek"') do set ZIK_DOW=%%D
if /I not "%ZIK_DOW%"=="Sunday" goto after_zik_weekly
echo/
echo [STEP 3z2] Zik competitor search (weekly)...
python ai_zik_competitors.py --limit 50
if errorlevel 1 (
    echo [WARNING] Zik competitor search had issues, continuing...
)
:after_zik_weekly

REM Followed sellers: queue a few new stores in Zik's Bulk Scanner and read the
REM Amazon-matched items of stores queued on an earlier day. Each store is scored and
REM dropped if it yields nothing usable. Rows are checked against our brand blacklist
REM and restricted product types; the best 60 go in as the "bulk" slice.
python ai_zik_follow_scan.py --queue 8 --read 10
if errorlevel 1 (
    echo [WARNING] Zik followed-seller scan had issues, continuing...
)
python zik_import.py --bulk --max 60
if errorlevel 1 (
    echo [WARNING] Zik followed-seller import had issues, continuing...
)
python zik_import.py --report


REM Step 3w: Map search keywords to eBay categories so Step 4 can lean its URL draw
REM toward categories shoppers actually open (sourcing_weights.py, 2026-11-20).
REM 3,000 Taxonomy calls a run (5,000/day quota); the ~23,000-keyword list was
REM 20%% mapped on day one and fills in over about a week, after which this only
REM maps the day's new terms. Unmapped keywords are drawn at the old uniform rate.
echo/
echo [STEP 3w] Mapping search keywords to eBay categories...
python sourcing_weights.py --refresh 3000
if errorlevel 1 (
    echo [WARNING] Keyword-to-category mapping had issues, continuing...
)

REM Step 4: Scrape and list new items
echo/
echo [STEP 4] Scraping and listing new items...
REM --max-urls scrapes a random subset so the (growing) term list does not
REM blow up Crawlbase cost; the whole list is covered over several runs. Tune
REM the number to your daily scrape budget.
REM TEST HOLD: the category-weighted draw changes what gets listed, so it stays off
REM (--uniform = the old random draw) until it is its own test.
set DRAW_MODE=
python test_hold.py sourcing_weights
if errorlevel 1 set DRAW_MODE=--uniform
call scrapeandlist_batch.bat --min-price %MIN_PRICE% --max-price %MAX_PRICE% --max-urls %MAX_URLS% %DRAW_MODE%
if errorlevel 1 (
    echo [WARNING] Scraping had issues, continuing...
)

:after_listing

REM Step 5: Let the background batch uploader drain the scrape queue BEFORE
REM Step 6 kills it. scrapeandlist_batch.bat returns when the SCRAPER exits,
REM not the uploader, and the uploader only polls the queue every 30s -- so a
REM hard kill here discards whatever was queued inside that last poll window.
REM On 2026-10-16 that was the whole run: 41 items left `queued` and then
REM thrown away by the next scrape. The old fixed 20s sleep could never cover
REM a long drain; this waits on the actual queue and alerts if work is lost.
echo/
echo [STEP 5] Waiting for batch uploader to drain the scrape queue...
python wait_for_uploader.py --timeout 600 --grace 45
if errorlevel 1 (
    echo [WARNING] Scrape queue did not fully drain - some scraped ASINs were lost
)

REM Step 6: Kill batch uploader
echo/
echo [STEP 6] Killing batch uploader...
python kill_batch_uploader.py
if errorlevel 1 (
    echo [WARNING] Could not kill batch uploader
)

REM Step 6b: Monitor PriceYak listing failures + re-submit TRANSIENT (fetcher)
REM failures once PriceYak recovers. A high fetcher-error rate = PriceYak outage
REM (high-priority alert). The retry self-skips while the fetcher is still down.
echo/
echo [STEP 6b] Checking PriceYak listing failures (retry transient)...
python ai_priceyak_listing_failures.py --hours 24 --retry --max 300
if errorlevel 1 (
    echo [WARNING] Listing-failure monitor had issues, continuing...
)

REM Step 6c: Harvest PERMANENTLY-rejected ASINs (veromatic/banned/max_price) from
REM PriceYak's failure history into data/rejected_asins.txt, so listing_prefilter
REM stops re-submitting the same junk every cycle. This is what keeps the 5000-slot
REM plan filling with LISTABLE items instead of burning attempts on known rejects.
echo/
echo [STEP 6c] Harvesting permanently-rejected ASINs (pre-filter list)...
python harvest_rejected_asins.py --scan 3000
if errorlevel 1 (
    echo [WARNING] Rejected-ASIN harvester had issues, continuing...
)


REM Step 6d: OFF-EBAY CONTENT GATE -- standing policy enforcement.
REM We never call AddItem (PriceYak creates the listing and writes the
REM description, including its own eb.fixelpixel.net tracking beacon), so there
REM is no pre-AddItem hook on our side. This is the earliest point we control:
REM straight after Step 4 lists and Step 6 stops the uploader, in the same cycle.
REM Strips seller-authored off-eBay content (external sales links, contact info,
REM "visit our website") and quarantines ASINs whose text cannot be redacted.
REM The PriceYak beacon is COUNTED, not stripped -- it is on 95 percent of listings and
REM needs the upstream fix; see ai_ebay_policy_gate.py.
echo/
echo [STEP 6d] Off-eBay content gate on newly-created listings...
python ai_ebay_policy_gate.py --hours 36 --apply
if errorlevel 2 (
    echo [WARNING] Policy gate was quota-truncated and inspected NOTHING - not an all-clear.
) else if errorlevel 1 (
    echo [WARNING] Policy gate had issues, continuing...
)

REM Step 6e: the same-cycle pass over what was just listed. eBay hides a bad listing
REM within minutes, so waiting for tomorrow's Step 0 sweeps is too late. The scheduled
REM task "Airotate Policy Midday" (run_policy_midday.bat) repeats these later in the
REM day for listings PriceYak creates after this point.
echo/
echo [STEP 6e] Title sweep + FCC guard on newly-created listings...
python ai_ebay_title_sweep.py --apply
if errorlevel 1 (
    echo [WARNING] Title sweep had issues, continuing...
)
python ai_ebay_fcc_guard.py
if errorlevel 1 (
    echo [WARNING] FCC guard had issues, continuing...
)

REM Step 7 (REMOVED 2026-10-19): it never did anything. The three
REM `python -c "try: ..."` one-liners were a SyntaxError (a bare `try:` with no
REM except/finally), hidden by `2>nul`, so the fallback chain always printed
REM "Running without error patches" as if the modules were missing -- they are
REM not. Even with valid syntax it was meaningless: `python -c` is a separate
REM process, so monkey-patching there cannot affect any later step. The patches
REM that matter are applied in-process by test_ebay_utils.py in Step 8.

REM Step 8: rate + improve listing titles/descriptions.
REM Backend chain is subscription-first (claude -p) then Ollama -- see
REM llm_backend.py. The metered OpenAI API is OFF by default since
REM 2026-12-06, when its balance hit zero and 814 calls 429'd in one run
REM with no alert at all. Preflight first so a dead backend is LOUD.
echo/
echo [STEP 8] Optimizing listings (subscription-first LLM, min ratings: 8)...
python llm_preflight.py
if errorlevel 1 (
    echo [ERROR] AI BACKENDS DOWN - Step 8 will not improve anything this run.
)
rem python test_ebay_utils.py --min-description-rating 1 --min-title-rating 1
rem echo "test_ebay_utils Round 1 is complete"
python test_ebay_utils.py --min-description-rating 8 --min-title-rating 8

  rem python test_ebay_utils_batch.py --batch --min-description-rating 9 --min-title-rating 9 --two-phase

if errorlevel 2 (
    echo [ERROR] QUOTA: Step 8 stopped on eBay ErrorCode 518 - nothing was optimized.
    echo [ERROR] This is NOT an all-clear. Later eBay steps this run may also be starved.
) else if errorlevel 1 (
    echo [WARNING] OpenAI optimization had issues
)
echo "test_ebay_utils using openai is complete"

REM (was Step 8b) Attach Amazon product video to listings, 500/day.
REM The queue is rebuilt from the LIVE store every run (2026-11-20): it used to be a
REM 2026-09-22 snapshot that ran dry on 11-09, leaving 58 of 3,755 listings with video.
REM 500/day: ~3,800 listings were waiting and 250-450 new ones arrive on a listing
REM day, so 300 only kept pace. ~55%% end in an attach (~275 ReviseFixedPriceItem calls
REM of the 5,000/day pool; ~1,200 were left after a full run on 2026-11-20). About
REM 12s a listing, so ~100 minutes. Drop toward 300 once the backlog is cleared.
REM Extract the PDP video (raw HTML -- Crawlbase's structured scraper misses it),
REM remux HLS->MP4, upload via the Media API on apim.ebay.com, then attach with an
REM in-place ReviseFixedPriceItem (no end/relist, so it costs no listing cap).
REM Priority: clicks-but-no-sales first, then high-impression no-click, then the rest.
REM ~70%% of ASINs have a usable video; the rest are logged skipped and never retried.
REM A random 20%% of video-eligible listings are held back as a no-video CONTROL arm so
REM impression lift is measurable against the baseline in data/video_experiment_baseline.json.
REM Runs AFTER Step 8 so the category fixer and item-specifics work get first call on the
REM shared daily ReviseFixedPriceItem quota; aborts cleanly if that quota runs out.
REM
REM MOVED OUT 2026-11-20: at 500/day this takes ~100 minutes, and the morning run was
REM already 4h23m on a listing day -- everything after it (offers, P&L, the digest)
REM waited behind it. It now runs by itself from run_video_rollout.bat, scheduled
REM daily at 14:00 ("Airotate Video Rollout"), after the morning run has had first
REM call on the revise quota. Run that .bat by hand to catch up.

REM Step 9: Test and optimize listings with Ollama
rem echo/
rem echo [STEP 9] Optimizing listings with Ollama (min ratings: 9)...
rem python test_ebay_utils.py --min-description-rating 9 --min-title-rating 9 --use-ollama
rem if errorlevel 1 (
rem     echo [WARNING] Ollama optimization had issues
rem )
rem echo "test_ebay_utils using ollama is complete"

REM Step 10: Generate report
echo/
echo [STEP 10] Generating listing ratings report...
python generate_listing_ratings_report.py
if errorlevel 2 (
    echo [ERROR] QUOTA: Step 10 stopped on eBay ErrorCode 518 - no ratings report produced.
) else if errorlevel 1 (
    echo [WARNING] Report generation failed
)
echo "Listing ratings report complete"

REM === DISABLED: Top Converters Test campaign no longer checked/managed ===
REM REM Step 11: Comprehensive Campaign Optimization
REM echo/
REM echo ===============================================================================
REM echo [STEP 11] TOP CONVERTERS CAMPAIGN OPTIMIZATION
REM echo ===============================================================================
REM
REM REM Step 11.1: Analyze current keyword performance
REM echo/
REM echo [11.1] Analyzing current keyword performance and generating bid changes...
REM python generate_bid_changes_csv.py
REM if errorlevel 1 (
REM     echo [WARNING] Bid analysis had issues - check keyword report
REM     goto skip_optimization
REM )
REM
REM REM Step 11.2: Find new keyword opportunities
REM echo/
REM echo [11.2] Finding new keyword opportunities from listings...
REM python find_campaign_opportunities.py
REM if errorlevel 1 (
REM     echo [WARNING] Could not find new opportunities - continuing
REM )
REM
REM REM Step 11.3: Generate combined HTML report
REM echo/
REM echo [11.3] Generating combined optimization report...
REM python generate_combined_optimization_report.py
REM if errorlevel 1 (
REM     echo [WARNING] Could not generate HTML report
REM     goto skip_html
REM )
REM
REM REM Open the HTML report
REM for /f "tokens=*" %%i in ('dir /b /od campaign_optimization_report_*.html 2^>nul') do set LATEST_REPORT=%%i
REM if exist "%LATEST_REPORT%" (
REM     start "" "%LATEST_REPORT%"
REM     echo [SUCCESS] Optimization report opened: %LATEST_REPORT%
REM )
REM
REM :skip_html
REM REM Step 11.4: Apply bid changes (original method)
REM echo/
REM echo [11.4] Attempting to apply bid changes...
REM if errorlevel 1 (
REM     echo [INFO] API updates not available - use manual upload from CSV files
REM ) else (
REM     echo [SUCCESS] Top Converters bid updates applied
REM )
REM
REM :skip_optimization
REM echo "Top Converters campaign optimization complete"
REM echo ===============================================================================

REM Step 13: Generate unified HTML report and open in browser
echo/
echo [STEP 13] Generating unified campaign report...
python generate_daily_campaign_report.py
if errorlevel 1 (
    echo [WARNING] Report generation had issues
)
echo "Daily campaign report generated and opened in browser"

REM Step 13b: Profitability guard -- measure realized net profit of recent
REM sales and auto-raise the PriceYak slow-mover margin floor if sales are
REM losing money. Runs BEFORE send_offers so prices are corrected before more
REM 5%%-off offers go out. Notifies on any loss / raise.
echo/
echo [STEP 13b] Running profitability guard...
REM TEST HOLD: report-only while a test is running (it still alerts on losses); a
REM raise triggered by two or three sales would end the test it interrupts.
set MARGIN_GUARD_MODE=--apply
python test_hold.py margin_guard
if errorlevel 1 set MARGIN_GUARD_MODE=
python priceyak_margin_guard.py %MARGIN_GUARD_MODE%
if errorlevel 1 (
    echo [WARNING] Margin guard had issues
)
echo "Margin guard complete"

REM Step 14: Send offers to eligible buyers (5% off)
echo/
echo [STEP 14] Sending offers to eligible buyers (5%% off)...
python ai_ebay_send_offers.py
if errorlevel 1 (
    echo [WARNING] Send offers had issues
)
echo "Send offers complete"

REM Step 15: Enforce max listings (delete zero-view if over limit)
echo/
echo [STEP 15] Enforcing max listings (%MAX_LISTINGS%)...
python ai_ebay_enforce_max_listings.py %MAX_LISTINGS%
if errorlevel 1 (
    echo [WARNING] Max listings enforcement had issues
)
echo "Max listings enforcement complete"

REM Step 16: Daily P&L Report
echo/
echo [STEP 16] Generating daily P^&L report...
python ai_daily_pnl.py
if errorlevel 1 (
    echo [WARNING] P&L report had issues
)
echo "Daily P&L report complete"

REM Step 16b: Update the monthly P&L workbook for every COMPLETE month through
REM last month (auto-derived from today's date). Scrapes eBay revenue/net,
REM refreshes the transactions tab so COGS auto-computes, computes crawlbase from
REM Account-API usage x $/1000 rate, writes priceyak + formulas. Re-upload the
REM xlsx (or keep it in a Drive-synced folder) to sync the online sheet.
echo/
echo [STEP 16b] Updating monthly P^&L workbook (complete months through last month)...
python update_pnl.py
if errorlevel 1 (
    echo [WARNING] Monthly P&L update had issues
)
echo "Monthly P&L update complete"

echo/
echo ============================================================
echo AIROTATE COMPLETED
echo Finished at: %date% %time%
echo ============================================================
echo/
echo To monitor errors, run: python monitor_airotate.py
echo To diagnose issues, run: python diagnose_airotate_errors.py
echo ============================================================
@echo off
REM ===========================================================================
REM  run_alt_source.bat -- alternate-source rescue for item_not_supported orders.
REM
REM  PriceYak fails an order with failure_reason "item_not_supported" when the
REM  ZMA managed account will not buy that ASIN. Step 0-UNSUP then blacklists
REM  the ASIN and ends the listing -- correct, but it leaves a PAID eBay order
REM  with nowhere to go, and today that ends in a seller cancellation. On the
REM  2026-09-06 case (B0BYYQNFZ9 / eBay 18-15117-86411, $283.26) the order sat
REM  NINE DAYS before being cancelled OUT_OF_STOCK_OR_CANNOT_FULFIL.
REM
REM  Two scripts, both DRY RUN ONLY today:
REM     ai_alt_source_fulfillment.py  find + cost an alternate source, write an
REM                                   order ticket to data\alt_orders\
REM     ai_alt_order_tracking_sync.py once YOU place the order and mark the
REM                                   ticket PLACED, push the tracking into
REM                                   eBay + PriceYak
REM
REM  NOTHING HERE BUYS ANYTHING. ai_alt_source_fulfillment.py refuses --live
REM  outright (no source has a checkout driver), and the tracking sync needs an
REM  explicit --live that is deliberately NOT passed below.
REM
REM  Cost note: each case costs a few Crawlbase credits (Newegg + Home Depot +
REM  Amazon aod fetches), so --max-cases is kept small.
REM
REM  Run ad hoc, or schedule hourly alongside run_order_nudge.bat once Randy
REM  has approved which sources may be used.
REM ===========================================================================
setlocal
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist logs mkdir logs

for /f %%I in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set TS=%%I
set RUNLOG=logs\alt_source_%TS%.log

echo Alternate-source rescue (DRY RUN) -- logging to %RUNLOG%
python ai_alt_source_fulfillment.py --scan 300 --max-age-days 7 --max-cases 5 >> "%RUNLOG%" 2>&1
if errorlevel 1 echo [WARNING] alt-source pass had issues

REM Delivery-window failures take the OTHER ladder: re-quote the original
REM source, wait for PriceYak's own retry (8 of 11 self-heal), then source for
REM speed, auto-ship-late, then escalate. Substitute orders stay dry-run; the
REM re-trigger of the ORIGINAL order is LIVE by default (Randy approved).
python ai_alt_speed_recovery.py --scan 300 --max-age-days 7 --max-cases 5 >> "%RUNLOG%" 2>&1
if errorlevel 1 echo [WARNING] alt-speed recovery had issues

REM Delivery-window failures take the OTHER recovery ladder: re-quote the
REM original source, wait for PriceYak's own retry (8 of 11 self-heal), then
REM source for speed, then escalate. --retrigger is NOT passed, so even the
REM safe action (re-placing the original order) only gets printed.
python ai_alt_speed_recovery.py --scan 300 --max-age-days 7 --max-cases 5 >> "%RUNLOG%" 2>&1
if errorlevel 1 echo [WARNING] alt-speed recovery had issues

REM Dry run: prints the eBay + PriceYak calls it WOULD make. Add --live only
REM after the first one has been eyeballed.
python ai_alt_order_tracking_sync.py >> "%RUNLOG%" 2>&1
if errorlevel 1 echo [WARNING] tracking sync had issues

echo Done. Review %RUNLOG% and data\alt_orders\*.json
endlocal

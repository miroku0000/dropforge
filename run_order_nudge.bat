@echo off
REM ===========================================================================
REM  run_order_nudge.bat -- hourly PriceYak stalled-order nudge.
REM
REM  PriceYak frequently parks a paid order in failure_reason "delayed" with no
REM  zinc_order_id, sliding auto_place_time forward ~1h at a time, and never
REM  places it until somebody presses the button by hand. Measured over 180 days
REM  (2026-09-23): 40 of 102 orders passed through "delayed"; most cleared in
REM  minutes, but 6 sat 14-125 HOURS. Those blow the 2-day handling window on
REM  their own and are the single largest controllable source of late tracking,
REM  which is the only metric blocking Top Rated Seller.
REM
REM  --retry force-places those orders (json {"force": true}). Guards that make
REM  that safe are in ai_priceyak_order_monitor.py:
REM     * --max-age-days 30  never touches an order older than 30 days
REM     * cancelled / locked orders are skipped
REM     * funding failures are never retried (they need money, not a retry)
REM     * item_not_supported / order_probably_placed are never retried
REM       (the latter may already be live on Amazon -- double-order risk)
REM     * --max-retry caps actions per run
REM
REM  item_not_supported is never retried but IS now reported, in its own
REM  "unsupported" bucket: Amazon will never buy that ASIN, so the paid eBay
REM  order needs an alternate source or it ends in a seller cancellation. This
REM  hourly task is what makes that alert land within the hour instead of at the
REM  next airotate -- the 2026-09-06 B0BYYQNFZ9 case sat NINE DAYS. Work the
REM  case with ai_alt_source_fulfillment.py (airotate Step 0-ALT).
REM
REM  Airotate's own Step 0-ORD stays alert-only; this task does the acting.
REM  Scheduled via Windows Task Scheduler ("PriceYak Order Nudge", hourly).
REM ===========================================================================
setlocal
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist logs mkdir logs

for /f %%I in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set TS=%%I
set RUNLOG=logs\order_nudge_%TS%.log

echo Running PriceYak order nudge -- logging to %RUNLOG%
REM Plain cmd redirection (headless task) -- avoids PowerShell wrapping Python's
REM stderr logging as NativeCommandError noise.
python ai_priceyak_order_monitor.py --scan 100 --retry --max-retry 5 --waiting-hours 2 >> "%RUNLOG%" 2>&1

endlocal

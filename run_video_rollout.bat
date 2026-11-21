@echo off
REM ===========================================================================
REM  run_video_rollout.bat -- daily Amazon-video-to-eBay rollout, by itself.
REM
REM  Was airotate Step 8b. At 500 listings a day it takes about 100 minutes, and
REM  the morning run was already 4h23m on a listing day, so offers, the P&L and
REM  the run digest all waited behind it. Moved here 2026-11-20.
REM
REM  Runs in the afternoon so the morning run's category / title / description
REM  revisions get first call on the shared ReviseFixedPriceItem quota; the
REM  rollout stops cleanly if that quota runs out and resumes the next day.
REM
REM  Pushes a notification only if the run fails or attaches nothing.
REM  Scheduled via Windows Task Scheduler ("Airotate Video Rollout", daily 14:00).
REM ===========================================================================
setlocal
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist logs mkdir logs

for /f %%I in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set TS=%%I
set RUNLOG=logs\video_rollout_%TS%.log

echo Running video rollout -- logging to %RUNLOG%
REM The OAuth token lasts 2 hours and the morning run's has expired by now.
python ai_ebay_refresh_oauth_token.py >> "%RUNLOG%" 2>&1
python ai_video_rollout.py --run --limit 500 >> "%RUNLOG%" 2>&1
set RC=%ERRORLEVEL%
python video_rollout_check.py "%RUNLOG%" %RC%

endlocal

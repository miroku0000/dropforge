@echo off
REM Policy guards, run again later in the day (scheduled task "Airotate Policy Midday").
REM
REM PriceYak goes on creating listings for hours after the morning run's guard steps,
REM and eBay hides a bad listing within minutes. The pre-submit title gate
REM (title_gate.py) stops most of them before they exist; these three passes catch
REM what a title cannot show, the same day instead of the next morning:
REM   1. title sweep  -- live listings the title gate would refuse (no eBay calls)
REM   2. FCC guard    -- RF listings with no FCC ID: fix from Amazon, else end
REM   3. content gate -- off-eBay contact details in new descriptions; it skips
REM                      listings it has already inspected, so this costs only the
REM                      new ones
cd /d D:\zikprocessor\src
set PYTHONIOENCODING=utf-8
if not exist logs mkdir logs
for /f %%T in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set PM_TS=%%T
set PM_LOG=logs\policy_midday_%PM_TS%.log

echo [%date% %time%] policy midday pass > "%PM_LOG%"
echo [1/3] title sweep >> "%PM_LOG%"
python ai_ebay_title_sweep.py --apply >> "%PM_LOG%" 2>&1
echo [2/3] FCC guard >> "%PM_LOG%"
python ai_ebay_fcc_guard.py >> "%PM_LOG%" 2>&1
echo [3/3] off-eBay content gate >> "%PM_LOG%"
python ai_ebay_policy_gate.py --hours 36 --max 300 --apply >> "%PM_LOG%" 2>&1
echo [%date% %time%] done >> "%PM_LOG%"

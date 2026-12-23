@echo off
REM ===========================================================================
REM  run_airotate.bat -- run airotate with a run-summary digest + push alert.
REM
REM  Runs airotate.bat exactly as before (live output preserved), tees the
REM  console output to logs\airotate_<timestamp>.log, then airotate_report.py
REM  parses it into an OK/WARN/FAIL digest and pushes it (see notify.py).
REM
REM  Use this as the entry point (scheduler / manual) instead of airotate.bat
REM  when you want the end-of-run notification.
REM
REM  2026-12-20: airotate_guard.py now wraps the run. The scheduled task was
REM  MultipleInstances=IgnoreNew, which silently dropped four 06:00 starts in
REM  ten days (Dec 11, 12, 18, 20) after runs that went past 24h -- and did not
REM  even deliver mutual exclusion (two chains overlapped on Dec 16). The guard
REM  owns the lock, records any refused start, alerts on an overrun, and starts
REM  one catch-up chain when the overrunning run finishes.
REM ===========================================================================
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs

REM Single-instance guard. A refusal is recorded + alerted, never silent.
python airotate_guard.py acquire
if errorlevel 1 (
    echo [GUARD] Start refused: another airotate chain is live. The missed run is
    echo [GUARD] recorded and will be caught up when that chain finishes.
    endlocal
    exit /b 0
)

for /f %%I in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set TS=%%I
set RUNLOG=logs\airotate_%TS%.log

echo Running airotate -- logging to %RUNLOG%
echo/

REM Roll the shared application log monthly BEFORE any python opens it.
python rotate_logs.py

REM Tee airotate's combined output to console AND the run log, as UTF-8.
REM (Tee-Object in Windows PowerShell 5.1 writes UTF-16 with no encoding option,
REM  which made the run logs un-greppable without decoding.)
powershell -NoProfile -ExecutionPolicy Bypass -Command "cmd /c '.\airotate.bat' 2>&1 | ForEach-Object { $_; Add-Content -LiteralPath '%RUNLOG%' -Value $_ -Encoding UTF8 }"

echo/
echo [REPORT] Summarizing run and sending digest...
python airotate_report.py "%RUNLOG%"

REM Release the lock, record the duration, alert on an overrun, and find out
REM whether a start was refused while this chain was running.
set CATCHUP=
for /f "delims=" %%L in ('python airotate_guard.py release') do (
    echo %%L
    if "%%L"=="CATCHUP" set CATCHUP=1
)

if not defined CATCHUP goto :done
if defined AIROTATE_CATCHUP (
    echo [GUARD] A catch-up chain already ran this cycle -- not chaining another.
    goto :done
)
echo [GUARD] Starting the catch-up chain for the start that was refused.
set AIROTATE_CATCHUP=1
call "%~f0"

:done
endlocal

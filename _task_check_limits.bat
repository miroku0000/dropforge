@echo off
REM Scheduled-task wrapper: mid-day listing limit check + knob auto-tune.
cd /d "%~dp0"
python check_limits.py
REM ...then re-apply the insertion throttle. check_limits raises MAX_URLS when
REM dollar headroom is large, which would otherwise undo the morning throttle
REM and put the month back over the free-insertion allowance.
python insertion_guard.py --apply

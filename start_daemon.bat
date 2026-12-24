@echo off
REM ===========================================================================
REM MiraiHub watchdog launcher
REM ---------------------------------------------------------------------------
REM Why this script exists: hanging "python main.py" on some terminal/tool
REM background job means the session end reaps the process too (the last log
REM line still says 200 OK, but the process is gone). This script uses
REM PowerShell Start-Process to detach the service from the current session and
REM adds a watchdog loop: when the process dies it is started again.
REM
REM Usage:
REM   start_daemon.bat          start; the service keeps running after the
REM                             window is closed
REM   start_daemon.bat stop     stop the service
REM ===========================================================================
setlocal
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\daemon.ps1" %*
endlocal

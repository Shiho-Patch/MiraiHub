@echo off
setlocal
title MiraiHub - Start
cd /d "%~dp0"

echo ========================================
echo   MiraiHub Start Service
echo ========================================
echo.

REM Idempotent start: an already running service is never interrupted.
REM Configuration (.env) changes need restart-service.bat, which waits for the
REM old instance to really exit before starting the new one.
set "PORTARG="
if not "%~1"=="" set "PORTARG=-Port %~1"
if "%PORTARG%"=="" if not "%WB_PORT%"=="" set "PORTARG=-Port %WB_PORT%"

REM -Detach: Start-Process -WindowStyle Hidden detaches the supervisor from this
REM window/session. Do NOT use "start /B": that keeps the service attached to
REM this console and closing the window takes the service with it.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\daemon.ps1" -Detach %PORTARG%

REM Poll without opening a window: ask every owner for its status (the real
REM result of "python main.py --status"). Only "ready" counts as started;
REM "starting" is a slow boot, keep waiting; draining/stopping is an active
REM switch.
set "TRIES=0"
:waitready
set /a TRIES+=1
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\daemon.ps1" -Status %PORTARG% >nul 2>&1
if not errorlevel 1 goto :started
if %TRIES% GEQ 20 goto :failed
timeout /t 3 /nobreak >nul
goto :waitready

:started
echo Service started OK!
set "RC=0"
goto :report

:failed
echo Start did not become ready. Check logs\daemon.log and logs\admin.log
set "RC=1"
goto :report

:report
echo.
echo ========================================
echo   Admin UI : http://127.0.0.1:8790/admin
echo ========================================
echo.
echo Service runs detached (watchdog restarts it only when the owner is really gone).
echo To watch the log in a window: python main.py --logs
echo To stop: double-click stop-service.bat
echo.
pause
exit /b %RC%

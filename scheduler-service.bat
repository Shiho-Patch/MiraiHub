@echo off
setlocal
title MiraiHub - Scheduler Service
cd /d "%~dp0"

set "ACTION=%~1"
if "%ACTION%"=="" set "ACTION=start"

set "PS=powershell -NoProfile -ExecutionPolicy Bypass -File ""%~dp0scripts\scheduler_service.ps1"""

if /i "%ACTION%"=="stop"   goto :stop
if /i "%ACTION%"=="status" goto :status
if /i "%ACTION%"=="once"   goto :once

echo ========================================
echo   MiraiHub Scheduler Service - Start
echo ========================================
echo.
echo Scheduled jobs (daily check-in, growth tasks, keep-alive) run in their own
echo process so they no longer share the database pool and event loop with chat
echo requests.
echo.
%PS% -Start
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
    echo Scheduler service is running. Main process will step aside automatically.
) else (
    echo Start failed with code %RC%. See logs\scheduler-service.out.log
)
echo.
pause
exit /b %RC%

:stop
echo ========================================
echo   MiraiHub Scheduler Service - Stop
echo ========================================
echo.
%PS% -Stop
set "RC=%ERRORLEVEL%"
echo.
echo Main process will take over scheduling on next start.
echo.
pause
exit /b %RC%

:status
%PS% -Status
exit /b %ERRORLEVEL%

:once
echo Running one scheduler round (debug)...
%PS% -Once
exit /b %ERRORLEVEL%

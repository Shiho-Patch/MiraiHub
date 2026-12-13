@echo off
setlocal
title MiraiHub - Restart
cd /d "%~dp0"

echo ========================================
echo   MiraiHub Restart Service
echo ========================================
echo.
echo Restart the worker and wait for the replacement to be ready.
echo If the service is stopped, start it in the background and wait for ready.
echo Requests arriving during the drain get 503 by design.
echo.

set "PORTARG="
if not "%~1"=="" set "PORTARG=-Port %~1"
if "%PORTARG%"=="" if not "%WB_PORT%"=="" set "PORTARG=-Port %WB_PORT%"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\restart.ps1" %PORTARG%
set "RC=%ERRORLEVEL%"

if "%RC%"=="0" (
    echo Restart OK.
) else if "%RC%"=="4" (
    echo Restart did not reach ready. Old instance may still be draining.
    echo   See logs\restart-run.log and logs\admin.log
) else (
    echo Restart failed with code %RC%.
)
echo.
pause
exit /b %RC%

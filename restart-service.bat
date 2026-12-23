@echo off
setlocal
title MiraiHub - Restart / Reload
cd /d "%~dp0"

REM ===========================================================================
REM No argument = restart (same as the old behaviour). Port is optional:
REM it falls back to .env / WB_PORT / 8790, so the command stays short.
REM
REM   restart-service.bat                 request a normal restart, wait for ready
REM   restart-service.bat full            full reload (main.py / scripts included)
REM   restart-service.bat status          show status only
REM   restart-service.bat stop            drain and stop (never force-kill)
REM   restart-service.bat prune           report stray processes of this deployment
REM   restart-service.bat prune -Force    reap them (only this deployment + port)
REM   restart-service.bat -Port 8800       only for multi-instance setups
REM   restart-service.bat nopause          never pause (scripts / task scheduler)
REM
REM Default (restart) replaces the worker only: .env, admin/*.py, templates and
REM static files take effect, the supervisor (main.py + scripts) keeps running.
REM Use "full" after editing main.py, scripts/*.ps1 or the launch parameters:
REM it stops the whole owner cleanly and starts again with the new code.
REM "reload" is still accepted as an alias of restart for old scripts.
REM
REM NOTE: keep this file free of non-ASCII text. cmd.exe decodes .bat files with
REM the active code page (936 here), and UTF-8 Chinese comments can shift the
REM parser far enough to swallow a quote or a percent sign.
REM ===========================================================================

set "NOPAUSE="
set "PORT="
set "MODE=restart"
set "REAPFORCE="

if /i "%~1"=="nopause" set "NOPAUSE=1"
if /i "%~2"=="nopause" set "NOPAUSE=1"
if /i "%~3"=="nopause" set "NOPAUSE=1"
if /i "%~1"=="-q" set "NOPAUSE=1"

if /i "%~1"=="reload" set "MODE=reload"
if /i "%~1"=="full" set "MODE=full"
if /i "%~1"=="status" set "MODE=status"
if /i "%~1"=="stop" set "MODE=stop"
if /i "%~1"=="prune" set "MODE=prune"

if /i "%~2"=="-force" set "REAPFORCE=-Force"
if /i "%~2"=="--force" set "REAPFORCE=-Force"
if /i "%~3"=="-force" set "REAPFORCE=-Force"
if /i "%~3"=="--force" set "REAPFORCE=-Force"

REM Port is read only when given explicitly. Everything else uses the default.
if /i "%~2"=="-port" set "PORT=%~3"
if /i "%~2"=="--port" set "PORT=%~3"
if /i "%~3"=="-port" set "PORT=%~4"
if /i "%~3"=="--port" set "PORT=%~4"

set "PORTARG="
if defined PORT set "PORTARG=-Port %PORT%"
if not defined PORT if not "%WB_PORT%"=="" set "PORTARG=-Port %WB_PORT%"

echo ========================================
echo   MiraiHub - %MODE%
echo ========================================
echo.

if /i "%MODE%"=="status" goto :do_status
if /i "%MODE%"=="stop" goto :do_stop
if /i "%MODE%"=="full" goto :do_full
if /i "%MODE%"=="reload" goto :do_reload
if /i "%MODE%"=="prune" goto :do_prune
if /i "%MODE%"=="restart" goto :do_restart
echo Unknown mode: %MODE%
echo   Use: restart / reload / full / status / stop / prune
set "RC=8"
goto :report

:do_status
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\reload.ps1" -Mode status %PORTARG%
set "RC=%ERRORLEVEL%"
goto :report

:do_prune
echo Report python processes of this deployment.
echo Add -Force to end the stray ones. Nothing else on the machine is touched.
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\reload.ps1" -Mode reap %REAPFORCE% %PORTARG%
set "RC=%ERRORLEVEL%"
goto :report

:do_reload
echo Replace the worker only: .env and admin\*.py changes take effect.
echo No running instance? It starts one in the background instead.
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\reload.ps1" -Mode reload %PORTARG%
set "RC=%ERRORLEVEL%"
goto :report

:do_full
echo Full reload: drain and stop cleanly, then start again with the new main.py.
echo In-flight requests finish first. Nothing is force-killed.
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\reload.ps1" -Mode full %PORTARG%
set "RC=%ERRORLEVEL%"
goto :report

:do_stop
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\daemon.ps1" -Stop %PORTARG%
set "RC=%ERRORLEVEL%"
goto :report

:do_restart
echo Restart the worker and wait for the replacement to be ready.
echo No running instance? It starts one in the background and waits for ready.
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\restart.ps1" %PORTARG%
set "RC=%ERRORLEVEL%"
goto :report

:report
echo.
if "%RC%"=="0" goto :rc_ok
if "%RC%"=="4" goto :rc_busy
if "%RC%"=="5" goto :rc_none
if "%RC%"=="6" goto :rc_unknown
echo Failed with code %RC%.
echo   Check: logs\reload-run.log / logs\admin.log / logs\service.err.log
goto :report_end

:rc_ok
echo OK.
goto :report_end

:rc_busy
echo Did not reach ready in time. Nothing was force-killed.
echo   Check: logs\reload-run.log / logs\restart-run.log / logs\admin.log
goto :report_end

:rc_none
echo No running owner on this port.
goto :report_end

:rc_unknown
echo Status unavailable. Nothing was touched.
goto :report_end

:report_end
echo.
if defined NOPAUSE exit /b %RC%
pause
exit /b %RC%

@echo off
REM ===========================================================================
REM MiraiHub - start in THIS window (foreground, live logs).
REM ---------------------------------------------------------------------------
REM Why this exists: "python main.py" in a terminal now runs the supervisor in
REM the foreground and streams the worker log into this window, so startup
REM problems (platform loading, scheduler seeding, account pool) are visible
REM immediately instead of only landing in logs\admin.log.
REM
REM Use start-service.bat instead when you want a detached background service.
REM
REM NOTE: keep this file free of non-ASCII text. cmd.exe decodes .bat files with
REM the active code page (936 here), and UTF-8 Chinese comments can shift the
REM parser far enough to swallow a quote or a percent sign.
REM ===========================================================================
setlocal
title MiraiHub - Console (foreground, live logs)
cd /d "%~dp0"

echo ========================================
echo   MiraiHub - foreground start
echo ========================================
echo.
echo   Admin UI : http://127.0.0.1:8790/admin
echo   Gateway  : http://127.0.0.1:8790/v1/chat/completions
echo.
echo   Worker logs are streamed below. Ctrl+C stops the service
echo   (in-flight requests are drained first, nothing is force-killed).
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo Python not found in PATH.
    pause
    exit /b 2
)

python main.py %*
set "RC=%ERRORLEVEL%"

echo.
echo main.py exited with code %RC%.
if not "%RC%"=="0" (
    echo   Check: logs\admin.log and logs\service.err.log
)
pause
exit /b %RC%

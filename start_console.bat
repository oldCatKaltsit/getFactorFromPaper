@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title getFactorFromPaper Console (127.0.0.1:8765)

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)

python -B scripts\launcher.py start %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [ERROR] Console exited with code %RC%.
    pause
)
exit /b %RC%

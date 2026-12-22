@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title Stop getFactorFromPaper Console

python -B scripts\launcher.py stop
timeout /t 2 >nul
exit /b 0

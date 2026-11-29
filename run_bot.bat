@echo off
title Mutah LMS Monitor Bot
echo ====================================================
echo Starting Mutah LMS Monitor Bot locally (Jordan IP)...
echo ====================================================
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" (
    call .venv\Scripts\activate.bat
)
python bot.py
pause

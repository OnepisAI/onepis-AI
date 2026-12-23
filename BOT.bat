@echo off
setlocal
cd /d "%~dp0"
title onepis-AI Telegram bot

if exist ".venv\installed.ok" goto run
echo First start: installing. This takes a few minutes...
py -3.15 --version >nul 2>&1
if errorlevel 1 (
  echo Python 3.15 not found. Install it from https://www.python.org/downloads/windows/
  pause
  exit /b 1
)
py -3.15 -m venv .venv
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
echo ok> ".venv\installed.ok"

:run
".venv\Scripts\python.exe" bot.py
pause
exit /b 0

:failed
echo Installation failed. Check your internet connection and the error above.
pause
exit /b 1

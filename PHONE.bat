@echo off
setlocal
cd /d "%~dp0"
title onepis-AI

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
if not exist ".secret_key" ".venv\Scripts\python.exe" -c "import secrets; print(secrets.token_urlsafe(48))" > ".secret_key"
set /p SECRET_KEY=<.secret_key
set COOKIE_SECURE=0
echo.
echo Open this address on your phone (same Wi-Fi):
".venv\Scripts\python.exe" -c "import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(('10.255.255.255', 1)); print('    http://' + s.getsockname()[0] + ':8000')"
echo Home network only. Do not close this window.
".venv\Scripts\python.exe" -m uvicorn main:app --host 0.0.0.0 --port 8000
pause
exit /b 0

:failed
echo Installation failed. Check your internet connection and the error above.
pause
exit /b 1

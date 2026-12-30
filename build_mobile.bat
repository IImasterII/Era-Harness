@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
title Era - Android
if not exist ".venv\Scripts\python.exe" goto setup
".venv\Scripts\python.exe" -c "import aiohttp,cryptography,tkinter,win32crypt" 2>nul
if not errorlevel 1 goto build
:setup
where uv >nul 2>nul
if errorlevel 1 goto error
uv sync --locked --inexact
if errorlevel 1 goto error
:build
set "mode="
if /i "%~1"=="--tailscale" set "mode=--tailscale"
if /i "%~1"=="--wifi-only" set "mode=--wifi-only"
".venv\Scripts\python.exe" -B mobile\build_android.py %mode%
if errorlevel 1 goto error
exit /b 0
:error
echo Check your private Wi-Fi or Tailscale, uv and the Internet connection for build tools.
pause
exit /b 1

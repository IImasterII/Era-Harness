@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
if not exist ".venv\Scripts\pythonw.exe" goto setup
".venv\Scripts\python.exe" -c "import aiohttp,cryptography,tkinter,win32crypt" 2>nul
if errorlevel 1 goto setup
if not defined ERA_DATA_DIR if not exist "data\phone\Era-Android.apk" goto setup
if defined ERA_DATA_DIR if not exist "%ERA_DATA_DIR%\phone\Era-Android.apk" goto setup
:ready
start "" ".venv\Scripts\pythonw.exe" -B -m era.mobile
exit /b 0
:setup
call "%~dp0build_mobile.bat"
if errorlevel 1 exit /b 1
goto ready

@echo off
rem Эра — голосовой помощник. Двойной клик = запуск.
setlocal
set "PYTHONUTF8=1"
chcp 65001 >nul
title Эра Harness
cd /d "%~dp0"

if not defined ERA_CONFIG if not exist "config.yaml" (
    copy /-Y "config.example.yaml" "config.yaml" >nul
    if errorlevel 1 (
        echo [ошибка] Не удалось создать config.yaml из config.example.yaml.
        pause
        exit /b 1
    )
)

if not exist ".venv\Scripts\era.exe" (
    where uv >nul 2>nul
    if errorlevel 1 (
        echo [ошибка] uv не найден. Установи его: https://docs.astral.sh/uv/getting-started/installation/
        pause
        exit /b 1
    )
    uv sync --locked --inexact
    if errorlevel 1 (
        echo [сбой] Не удалось установить зависимости.
        pause
        exit /b 1
    )
)

echo ==============================================
echo   Эра Harness запускается. Это окно можно свернуть.
echo   Панель появится справа снизу.
echo   Выход: крестик на панели (здесь всё само
echo   закроется) или Ctrl+C в этом окне.
echo   При сбое Эра перезапустится сама через 5 с.
echo ==============================================
echo.

set /a fails=0
:run
".venv\Scripts\era.exe" --voice
set rc=%errorlevel%
if %rc%==0 exit /b 0
rem отрицательный код = Ctrl+C или закрытие окна — не перезапускаем
if %rc% LSS 0 exit /b 0
set /a fails+=1
if %fails% GEQ 3 (
    echo.
    echo [сбой] Эра упала %fails% раза подряд — перезапуски остановлены.
    echo Запусти вручную: этот же файл или ".venv\Scripts\era.exe --voice".
    pause
    exit /b 1
)
echo.
echo [сбой] Эра завершилась с кодом %rc%. Перезапуск через 5 секунд (Ctrl+C — остановить).
"%SystemRoot%\System32\timeout.exe" /t 5 /nobreak >nul
goto run

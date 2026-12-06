@echo off
chcp 65001 >nul
title Musicabbona - Sincronizzazione Spotify -> Qobuz

cd /d "%~dp0"

if not exist "qobuz_transfer_spotify.py" (
    echo ERRORE: File qobuz_transfer_spotify.py non trovato in %~dp0.
    pause
    exit /b 1
)

set "PY_CMD=py"
if exist "..\..\.venv\Scripts\python.exe" set "PY_CMD=..\..\.venv\Scripts\python.exe"

"%PY_CMD%" "qobuz_transfer_spotify.py"

echo.
pause
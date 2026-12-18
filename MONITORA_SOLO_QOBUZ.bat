@echo off
chcp 65001 >nul
title Musicabbona - Monitoraggio Continuo SOLO Qobuz

cd /d "%~dp0"

set "PY_CMD=py"
if exist ".venv\Scripts\python.exe" set "PY_CMD=.venv\Scripts\python.exe"

"%PY_CMD%" "orchestratore_sync.py" --solo qobuz --loop --intervallo 15

echo.
pause
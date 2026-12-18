@echo off
title Musicabbona - Solo TIDAL
cd /d "%~dp0"
py orchestratore_sync.py --solo tidal
pause
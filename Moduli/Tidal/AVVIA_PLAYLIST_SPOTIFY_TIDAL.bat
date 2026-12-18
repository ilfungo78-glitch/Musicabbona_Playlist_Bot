@echo off
title Musicabbona - Spotify verso TIDAL
cd /d "%~dp0"
echo.
echo MUSICABBONA - TRASFERIMENTO SPOTIFY VERSO TIDAL
echo.
".venv\Scripts\python.exe" "tidal_transfer_spotify.py"
echo.
pause

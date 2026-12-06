@echo off
title Musicabbona - Gestore automatico con ripresa quota
cd /d "%~dp0"
py musicabbona_playlist_youtube.py
if errorlevel 1 echo.
echo.
pause

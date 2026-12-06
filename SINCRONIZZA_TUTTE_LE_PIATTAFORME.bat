@echo off
title Musicabbona - Sincronizzazione Automatica 3 Piattaforme e Web
cd /d "%~dp0"

echo [1/3] Sincronizzazione piattaforme (YouTube, Amazon Music, TIDAL)...
py orchestratore_sync.py

echo.
echo [2/3] Controllo playlist Spotify e generi artisti nuovi...
py -3 musicabbona_bot.py controlla

echo.
echo [3/3] Aggiornamento archivio.json per Musicabbona Web...
py -3 aggiorna_archivio_web.py

echo.
echo Operazione completata!
pause
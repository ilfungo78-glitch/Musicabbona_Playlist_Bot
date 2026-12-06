
import os
import json
import glob

files = (
    glob.glob("dati/youtube_playlist_*.json")
    + glob.glob("Moduli/Tidal/Dati/tidal_playlist_*.json")
)

print("FILE DI COLLEGAMENTO:", len(files))

for f in sorted(files):
    try:
        with open(f, encoding="utf-8") as file:
            d = json.load(file)

        piattaforma_id = (
            d.get("youtube_playlist_id")
            or d.get("tidal_playlist_id")
            or ""
        )

        nome = (
            d.get("source_playlist_name")
            or d.get("tidal_playlist_name")
            or ""
        )

        stato = (
            d.get("status")
            or d.get("privacy_status")
            or ""
        )

        print(
            os.path.basename(f),
            "|", d.get("source_spotify_id", ""),
            "|", piattaforma_id,
            "|", nome,
            "|", stato
        )

    except Exception as e:
        print("ERRORE:", os.path.basename(f), str(e))


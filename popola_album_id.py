#!/usr/bin/env python3
"""Popola album_id su tutte le playlist in dati/playlist/*.json usando /playlists/{id}/items."""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.parse

import musicabbona_bot as bot


def main() -> int:
    dbdir = bot.data_folder()
    pl_dir = dbdir / "playlist"
    files = sorted(pl_dir.glob("*.json"))
    if not files:
        print("Nessun file playlist trovato.")
        return 1

    to_update = []
    for fpath in files:
        data = json.loads(fpath.read_text(encoding="utf-8"))
        tracks = data.get("tracks") or []
        if tracks and any(not tr.get("album_id") for tr in tracks):
            to_update.append((fpath, data))

    if not to_update:
        print("Tutte le playlist hanno già gli album_id!")
        return 0

    print(f"Playlist da aggiornare con gli album_id: {len(to_update)}...")
    token = bot.access_token()
    con = bot.connect_db(dbdir / "playlist_bot.sqlite3")
    updated = 0

    for idx, (fpath, data) in enumerate(to_update, 1):
        pid = data.get("spotify_id")
        if not pid:
            continue
        try:
            url = f"{bot.API}/playlists/{urllib.parse.quote(pid)}/items?limit=50"
            raw = list(bot.pages(url, token))
            tracks = [bot.simplify_track(t, i + 1) for i, t in enumerate(raw)]
            data["tracks"] = tracks
            bot.export_json(fpath, data)

            tracks_json = json.dumps(tracks, sort_keys=True, ensure_ascii=False)
            con.execute(
                "UPDATE playlists SET tracks_json=?, updated_at=? WHERE spotify_id=?",
                (tracks_json, bot.now(), pid),
            )
            updated += 1
            print(f"[{idx}/{len(to_update)}] {data.get('name')} ({len(tracks)} brani)")
            time.sleep(0.15)
        except Exception as exc:
            print(f"[{idx}/{len(to_update)}] Errore su {data.get('name')}: {exc}")

    con.commit()
    con.close()
    print(f"\nCompletato! Aggiornate {updated}/{len(to_update)} playlist.")

    subprocess.run([sys.executable, str(bot.ROOT / "aggiorna_archivio_web.py")], check=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
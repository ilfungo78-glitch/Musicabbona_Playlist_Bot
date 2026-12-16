#!/usr/bin/env python3
"""Musicabbona Orchestratore — Rileva nuove playlist o modifiche su Spotify
e sincronizza automaticamente TIDAL, YouTube, Amazon Music e Qobuz (o una sola piattaforma).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "dati"
SPOTIFY_PLAYLISTS_DIR = DATA_DIR / "playlist"
ORCHESTRATOR_STATE = DATA_DIR / "stato_orchestratore.json"

SPOTIFY_WATCHER = ROOT / "musicabbona_bot.py"

TIDAL_DIR = ROOT / "Moduli" / "Tidal"
TIDAL_PYTHON = TIDAL_DIR / ".venv" / "Scripts" / "python.exe"
TIDAL_SCRIPT = TIDAL_DIR / "tidal_transfer_spotify.py"

YOUTUBE_DIR = ROOT
YOUTUBE_SCRIPT = YOUTUBE_DIR / "musicabbona_playlist_youtube.py"

AMAZON_DIR = ROOT / "Moduli" / "Amazon"
AMAZON_SCRIPT = AMAZON_DIR / "amazon_transfer_spotify_aggiornato.py"

QOBUZ_DIR = ROOT / "Moduli" / "Qobuz"
QOBUZ_SCRIPT = QOBUZ_DIR / "qobuz_transfer_spotify.py"


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_state():
    if not ORCHESTRATOR_STATE.exists():
        return None
    try:
        return json.loads(ORCHESTRATOR_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Impossibile leggere {ORCHESTRATOR_STATE.name}: {exc}") from exc


def save_state(state):
    ORCHESTRATOR_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ORCHESTRATOR_STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ORCHESTRATOR_STATE)


def verify_paths(enabled_platforms):
    required = [("Spotify watcher", SPOTIFY_WATCHER)]
    if "tidal" in enabled_platforms:
        required.extend([
            ("Ambiente Python TIDAL", TIDAL_PYTHON),
            ("Script TIDAL", TIDAL_SCRIPT),
        ])
    if "youtube" in enabled_platforms:
        required.append(("Script YouTube", YOUTUBE_SCRIPT))
    if "amazon" in enabled_platforms:
        required.append(("Script Amazon", AMAZON_SCRIPT))
    if "qobuz" in enabled_platforms:
        required.append(("Script Qobuz", QOBUZ_SCRIPT))

    missing = [f"- {label}: {path}" for label, path in required if not path.is_file()]
    if missing:
        raise RuntimeError(
            "File non trovati. Controlla i percorsi in orchestratore_sync.py:\n"
            + "\n".join(missing)
        )


def run_spotify_check():
    print("\n" + "=" * 70)
    print("CONTROLLO SPOTIFY IN CORSO...")
    print("=" * 70)
    res = subprocess.run(
        [sys.executable, "-u", str(SPOTIFY_WATCHER), "controlla"],
        cwd=str(ROOT),
    )
    if res.returncode != 0:
        raise RuntimeError("Controllo Spotify fallito. Interrompo il ciclo.")


def read_spotify_playlists():
    playlists = []
    if not SPOTIFY_PLAYLISTS_DIR.is_dir():
        return playlists
    for path in sorted(SPOTIFY_PLAYLISTS_DIR.glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(row, dict)
            and row.get("spotify_id")
            and row.get("name")
            and isinstance(row.get("tracks"), list)
        ):
            playlists.append(row)
    return playlists


def bootstrap_if_needed(playlists):
    state = load_state()
    if state is not None:
        return state

    print("\n" + "=" * 70)
    print("PRIMO AVVIO DELL'ORCHESTRATORE")
    print("=" * 70)
    print(f"Trovate {len(playlists)} playlist Musicabbona già presenti su Spotify:")
    for p in playlists:
        print(f"  - {p['name']} ({len(p['tracks'])} brani)")

    print("\nCome vuoi comportarti con queste playlist già esistenti?")
    print("1 - Segnale come già allineate: sincronizza SOLO le nuove playlist o")
    print("    quelle che verranno modificate su Spotify da questo momento in poi.")
    print("2 - Sincronizza SUBITO tutte le playlist sopra.")

    env_choice = os.getenv("MUSICABBONA_BOOTSTRAP_CHOICE", "").strip()
    if env_choice in ("1", "2"):
        choice = env_choice
        print(f"\nScelta automatica da ambiente (1/2): {choice}")
    elif os.getenv("GITHUB_ACTIONS") == "true":
        choice = "1"
        print("\nAmbiente GitHub Actions rilevato: scelta automatica = 1 (segna esistenti come allineate).")
    else:
        while True:
            try:
                choice = input("\nScelta (1/2): ").strip()
            except EOFError:
                choice = "1"
                print("\nInput non disponibile (EOF): scelta automatica = 1.")
                break
            if choice in ("1", "2"):
                break
            print("Scelta non valida. Digita 1 oppure 2.")

    state = {"version": 1, "playlists": {}}
    if choice == "1":
        for p in playlists:
            sid = p["spotify_id"]
            snap = str(p.get("snapshot_id") or "")
            state["playlists"][sid] = {
                "name": p["name"],
                "snapshot_id": snap,
                "tidal_snapshot": snap,
                "youtube_snapshot": snap,
                "amazon_snapshot": snap,
                "qobuz_snapshot": snap,
                "updated_at": now_iso(),
            }
        save_state(state)
        print("\nBase iniziale registrata. Da ora ogni nuova playlist o modifica partirà in automatico.")
    else:
        save_state(state)
    return state


def run_platform(label, cmd, cwd):
    print("\n" + "-" * 70)
    print(f">>> AVVIO SINCRONIZZAZIONE {label}...")
    print("-" * 70)
    res = subprocess.run(cmd, cwd=str(cwd))
    if res.returncode == 0:
        print(f">>> {label}: COMPLETATO CON SUCCESSO.")
        return True
    print(f">>> {label}: ERRORE (codice {res.returncode}). Verrà ritentato al prossimo ciclo.")
    return False


def sync_all_pending(state, playlists, enabled_platforms):
    pending_count = 0

    for p in playlists:
        sid = p["spotify_id"]
        name = p["name"]
        snap = str(p.get("snapshot_id") or "")
        tracks = p.get("tracks") or []

        if not tracks:
            continue

        entry = state["playlists"].setdefault(sid, {
            "name": name,
            "snapshot_id": snap,
            "tidal_snapshot": None,
            "youtube_snapshot": None,
            "amazon_snapshot": None,
            "qobuz_snapshot": None,
        })
        entry["name"] = name
        entry["snapshot_id"] = snap

        need_tidal = ("tidal" in enabled_platforms) and (entry.get("tidal_snapshot") != snap)
        need_youtube = ("youtube" in enabled_platforms) and (entry.get("youtube_snapshot") != snap)
        need_amazon = ("amazon" in enabled_platforms) and (entry.get("amazon_snapshot") != snap)
        need_qobuz = ("qobuz" in enabled_platforms) and (entry.get("qobuz_snapshot") != snap)

        if not (need_tidal or need_youtube or need_amazon or need_qobuz):
            continue

        pending_count += 1
        targets = [
            label for label, needed in (
                ("TIDAL", need_tidal),
                ("YouTube", need_youtube),
                ("Amazon Music", need_amazon),
                ("Qobuz", need_qobuz),
            ) if needed
        ]

        print("\n" + "=" * 70)
        print(f"NOVITÀ RILEVATA SU SPOTIFY: {name} ({len(tracks)} brani)")
        print("Piattaforme da aggiornare:", ", ".join(targets))
        print("=" * 70)

        if need_tidal:
            ok = run_platform(
                "TIDAL",
                [str(TIDAL_PYTHON), str(TIDAL_SCRIPT), "--spotify-id", sid],
                TIDAL_DIR,
            )
            if ok:
                entry["tidal_snapshot"] = snap
                entry["updated_at"] = now_iso()
                save_state(state)

        if need_youtube:
            ok = run_platform(
                "YouTube",
                [sys.executable, str(YOUTUBE_SCRIPT), name, "--singola"],
                YOUTUBE_DIR,
            )
            if ok:
                entry["youtube_snapshot"] = snap
                entry["updated_at"] = now_iso()
                save_state(state)

        if need_amazon:
            ok = run_platform(
                "Amazon Music",
                [sys.executable, str(AMAZON_SCRIPT), "--playlist", name, "--auto-close"],
                AMAZON_DIR,
            )
            if ok:
                entry["amazon_snapshot"] = snap
                entry["updated_at"] = now_iso()
                save_state(state)

        if need_qobuz:
            ok = run_platform(
                "Qobuz",
                [sys.executable, str(QOBUZ_SCRIPT), "--spotify-id", sid],
                QOBUZ_DIR,
            )
            if ok:
                entry["qobuz_snapshot"] = snap
                entry["updated_at"] = now_iso()
                save_state(state)

    if pending_count == 0:
        nomi = ", ".join(p.upper() for p in enabled_platforms)
        print(f"\nTutte le playlist Spotify sono già sincronizzate su: {nomi}.")
    else:
        print(f"\nCiclo completato. Playlist elaborate: {pending_count}.")


def main():
    enabled_platforms = ["tidal", "youtube", "amazon", "qobuz"]
    if "--solo" in sys.argv:
        idx = sys.argv.index("--solo")
        if idx + 1 >= len(sys.argv):
            raise RuntimeError("Specifica una piattaforma dopo --solo (es. --solo qobuz).")
        scelta = sys.argv[idx + 1].strip().lower()
        if scelta not in ("tidal", "youtube", "amazon", "qobuz"):
            raise RuntimeError(f"Piattaforma non valida '{scelta}'. Usa: tidal, youtube, amazon oppure qobuz.")
        enabled_platforms = [scelta]

    verify_paths(enabled_platforms)
    loop_mode = "--loop" in sys.argv
    interval_minutes = 15

    if "--intervallo" in sys.argv:
        idx = sys.argv.index("--intervallo")
        if idx + 1 < len(sys.argv) and sys.argv[idx + 1].isdigit():
            interval_minutes = max(1, int(sys.argv[idx + 1]))

    while True:
        try:
            run_spotify_check()
            playlists = read_spotify_playlists()
            state = bootstrap_if_needed(playlists)
            sync_all_pending(state, playlists, enabled_platforms)
        except Exception as exc:
            print(f"\nERRORE CICLO ORCHESTRATORE: {exc}")
            if not loop_mode:
                return 1

        if not loop_mode:
            return 0

        print(f"\nProssimo controllo automatico tra {interval_minutes} minuti (premi CTRL+C per fermare)...")
        try:
            time.sleep(interval_minutes * 60)
        except KeyboardInterrupt:
            print("\nMonitoraggio interrotto dall'utente.")
            return 0


if __name__ == "__main__":
    sys.exit(main())
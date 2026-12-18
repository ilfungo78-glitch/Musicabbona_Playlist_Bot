#!/usr/bin/env python3
"""Musicabbona — sincronizzazione Spotify -> Qobuz (via API web interna)."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent.parent
DATA = BASE / "Dati"
CONFIG_FILE = BASE / "config.json"
TOKEN_FILE = DATA / "qobuz_session.json"
SPOTIFY_PLAYLISTS = ROOT / "dati" / "playlist"
API = "https://www.qobuz.com/api.json/0.2"

PLAYLIST_NAME = ""
SPOTIFY_ID = ""
STATE_FILE = DATA / "qobuz_playlist_playlist.json"
PREVIEW_FILE = DATA / "qobuz_anteprima_playlist.json"
SELECTION_FILE = DATA / "qobuz_selezione_playlist.json"


class TransferError(RuntimeError):
    pass


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise TransferError(f"File {path.name} non leggibile o JSON non valido.") from exc


def write_json_atomic(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def normalize(value):
    value = unicodedata.normalize("NFKD", str(value or "").casefold())
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def playlist_slug(name):
    return re.sub(r"\s+", "_", normalize(name)).strip("_")[:80] or "playlist"


def configure_playlist(name, spotify_id):
    global PLAYLIST_NAME, SPOTIFY_ID, STATE_FILE, PREVIEW_FILE, SELECTION_FILE
    PLAYLIST_NAME = str(name or "").strip()
    SPOTIFY_ID = str(spotify_id or "").strip()
    if not PLAYLIST_NAME or not SPOTIFY_ID:
        raise TransferError("Nome o ID Spotify della playlist non valido.")
    DATA.mkdir(parents=True, exist_ok=True)
    slug = playlist_slug(PLAYLIST_NAME)
    linked = [
        p for p in DATA.glob("qobuz_playlist_*.json")
        if (read_json(p, {}) or {}).get("source_spotify_id") == SPOTIFY_ID
        and (read_json(p, {}) or {}).get("qobuz_playlist_id")
    ]
    if len(linked) > 1:
        raise TransferError("Più file di stato Qobuz collegati a questa playlist Spotify.")
    STATE_FILE = linked[0] if linked else DATA / f"qobuz_playlist_{slug}.json"
    PREVIEW_FILE = DATA / f"qobuz_anteprima_{slug}.json"
    SELECTION_FILE = DATA / f"qobuz_selezione_{slug}.json"


def extract_qobuz_app_id():
    """Estrae dinamicamente l'app_id dal bundle JS pubblico del web player Qobuz."""
    req = urllib.request.Request(
        "https://play.qobuz.com/login",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", errors="ignore")
    bundle_match = re.search(r'<script src="(/resources/[^"]+/bundle\.js)"', html)
    if not bundle_match:
        raise TransferError("Impossibile individuare il bundle JS di Qobuz per estrarre app_id.")
    js_url = "https://play.qobuz.com" + bundle_match.group(1)
    js_code = urllib.request.urlopen(js_url, timeout=25).read().decode("utf-8", errors="ignore")
    app_id_match = re.search(r'production:\{api:\{appId:"(\d+)"', js_code)
    if not app_id_match:
        raise TransferError("Impossibile estrarre app_id dal bundle JS di Qobuz.")
    return app_id_match.group(1)


def get_session():
    session = read_json(TOKEN_FILE, {}) or {}
    if session.get("app_id") and session.get("user_auth_token"):
        return session["app_id"], session["user_auth_token"]

    from playwright.sync_api import sync_playwright

    captured = {"app_id": None, "user_auth_token": None}
    qobuz_profile = BASE / "qobuz_profile"

    def on_request(request):
        if "qobuz.com/api.json" in request.url:
            headers = request.headers
            token = headers.get("x-user-auth-token")
            app_id = headers.get("x-app-id")
            if not app_id:
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(request.url).query)
                if "app_id" in qs:
                    app_id = qs["app_id"][0]
            if app_id:
                captured["app_id"] = str(app_id).strip()
            if token and len(token) > 20:
                captured["user_auth_token"] = str(token).strip()

    print("\nApertura browser per acquisire la sessione Qobuz...")
    print("Se non sei già loggato, effettua il login su play.qobuz.com nella finestra che si apre.")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(qobuz_profile),
            headless=False,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.on("request", on_request)

        try:
            page.goto("https://play.qobuz.com/user/library/playlists", wait_until="domcontentloaded")
            deadline = time.time() + 180
            while time.time() < deadline:
                if captured["app_id"] and captured["user_auth_token"]:
                    break
                page.wait_for_timeout(1000)
        finally:
            context.close()

    if not captured["app_id"] or not captured["user_auth_token"]:
        raise TransferError(
            "Impossibile catturare app_id o X-User-Auth-Token da Qobuz. "
            "Assicurati di completare il login su play.qobuz.com."
        )

    write_json_atomic(TOKEN_FILE, {
        "app_id": captured["app_id"],
        "user_auth_token": captured["user_auth_token"],
        "updated_at": now_iso(),
    })
    print("Sessione Qobuz acquisita e salvata in Dati/qobuz_session.json.")
    return captured["app_id"], captured["user_auth_token"]

def qobuz_api(endpoint, app_id, auth_token, params=None, method="GET"):
    query_params = dict(params or {})
    query_params["app_id"] = app_id
    encoded = urllib.parse.urlencode(query_params)
    headers = {
        "X-User-Auth-Token": auth_token,
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
    }
    if method == "GET":
        url = f"{API}{endpoint}?{encoded}"
        req = urllib.request.Request(url, headers=headers, method="GET")
    else:
        url = f"{API}{endpoint}"
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=encoded.encode("utf-8"), headers=headers, method="POST")

    try:
        time.sleep(0.35)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 401 and TOKEN_FILE.exists():
            TOKEN_FILE.unlink()
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise TransferError(f"Qobuz HTTP {exc.code} su {endpoint}: {detail}") from exc


def choose_spotify_playlist():
    files = sorted(SPOTIFY_PLAYLISTS.glob("*.json"))
    found = []
    for path in files:
        row = read_json(path, None)
        if isinstance(row, dict) and isinstance(row.get("tracks"), list) and row.get("spotify_id"):
            found.append((path, row))
    if not found:
        raise TransferError(
            f"Nessun JSON playlist trovato in {SPOTIFY_PLAYLISTS}. Esegui prima CONTROLLA_PLAYLIST.bat."
        )
    print("\nPLAYLIST SPOTIFY DISPONIBILI")
    for _, row in found:
        print(f"- {row.get('name', '(senza nome)')} — {len(row['tracks'])} brani")
    while True:
        raw = input("\nScrivi il nome ESATTO della playlist Spotify da sincronizzare (INVIO per uscire): ").strip()
        if not raw:
            return None
        matches = [(p, r) for p, r in found if str(r.get("name", "")).strip() == raw]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            print("Esistono più playlist con questo nome. Rinomina/esporta in modo univoco e riprova.")
        else:
            print("Nome non trovato. Controlla maiuscole, spazi e caratteri.")


def load_source_playlist():
    matches = [
        (p, read_json(p, None))
        for p in sorted(SPOTIFY_PLAYLISTS.glob("*.json"))
    ]
    valid = [
        (p, r) for p, r in matches
        if isinstance(r, dict) and str(r.get("spotify_id") or "") == SPOTIFY_ID
    ]
    if len(valid) != 1:
        raise TransferError("JSON Spotify non trovato o ambiguo per l'ID selezionato.")
    path, playlist = valid[0]
    tracks = sorted(playlist.get("tracks") or [], key=lambda x: x.get("position", 0))
    if not tracks:
        raise TransferError("La playlist Spotify è vuota.")
    playlist["tracks"] = tracks
    return path, playlist


def track_signature(track):
    return "|".join((
        normalize(track.get("title")),
        normalize(", ".join(track.get("artists") or [])),
        str(track.get("isrc") or "").upper(),
    ))


def score_qobuz_track(source_track, item, isrc_match=False):
    title = str(item.get("title") or "")
    if item.get("version"):
        title = f"{title} ({item['version']})"
    performer = (
        (item.get("performer") or {}).get("name")
        or ((item.get("album") or {}).get("artist") or {}).get("name")
        or ""
    )

    title_score = SequenceMatcher(None, normalize(source_track.get("title")), normalize(title)).ratio()
    src_artists = normalize(", ".join(source_track.get("artists") or []))
    artist_score = SequenceMatcher(None, src_artists, normalize(performer)).ratio() if src_artists and performer else 0.0

    src_dur = float(source_track.get("duration_ms") or 0) / 1000.0
    tgt_dur = float(item.get("duration") or 0)
    diff = abs(src_dur - tgt_dur) if src_dur and tgt_dur else None

    score = title_score * 0.58 + artist_score * 0.42
    if isrc_match:
        score = max(score, 0.96)
    if diff is not None:
        score = min(1.0, score + (0.04 if diff <= 3 else 0.02 if diff <= 8 else 0.0))

    return {
        "id": str(item["id"]),
        "title": title,
        "artists": performer,
        "isrc": str(item.get("isrc") or ""),
        "score": round(score, 4),
    }


def search_qobuz(track, app_id, auth_token):
    title = str(track.get("title") or "").strip()
    artists = ", ".join(track.get("artists") or [])
    target_isrc = str(track.get("isrc") or "").strip().upper()
    query = f"{title} {artists}".strip()
    res = qobuz_api("/track/search", app_id, auth_token, {"query": query, "limit": 10})
    items = ((res.get("tracks") or {}).get("items")) or []

    candidates = []
    for item in items:
        if not item.get("id") or not item.get("streamable", True):
            continue
        item_isrc = str(item.get("isrc") or "").strip().upper()
        isrc_ok = bool(target_isrc and item_isrc and target_isrc == item_isrc)
        candidates.append(score_qobuz_track(track, item, isrc_match=isrc_ok))

    candidates.sort(key=lambda x: (-x["score"], x["id"]))
    return candidates[:6]


def resolve_tracks(playlist, app_id, auth_token):
    preview = read_json(PREVIEW_FILE, {}) or {}
    if preview.get("source_spotify_id") != SPOTIFY_ID:
        preview = {"version": 1, "source_spotify_id": SPOTIFY_ID, "tracks": {}}
    choices = read_json(SELECTION_FILE, {}) or {}
    if choices.get("source_spotify_id") != SPOTIFY_ID:
        choices = {"version": 1, "source_spotify_id": SPOTIFY_ID, "choices": {}}

    rows = {}
    for idx, track in enumerate(playlist["tracks"], 1):
        sid = str(track["spotify_id"])
        sig = track_signature(track)
        old = preview["tracks"].get(sid, {})
        saved = choices["choices"].get(sid, {})

        if saved.get("signature") == sig and saved.get("skipped"):
            rows[sid] = {"selected": None, "skipped": True}
            continue
        if saved.get("signature") == sig and saved.get("qobuz_track_id"):
            rows[sid] = {
                "selected": str(saved["qobuz_track_id"]),
                "title": saved.get("title", ""),
                "artists": saved.get("artists", ""),
            }
            continue
        if old.get("signature") == sig and old.get("selected"):
            rows[sid] = old
            continue

        candidates = search_qobuz(track, app_id, auth_token)
        best = candidates[0] if candidates else None
        if best and best["score"] > 0.80:
            rows[sid] = {
                "signature": sig,
                "selected": best["id"],
                "title": best["title"],
                "artists": best["artists"],
                "score": best["score"],
            }
            print(f"[{idx}/{len(playlist['tracks'])}] Abbinato ({int(best['score']*100)}%): {track['title']} -> {best['title']}")
        else:
            rows[sid] = {"signature": sig, "selected": None, "skipped": True, "candidates": candidates}
            choices["choices"][sid] = {"signature": sig, "skipped": True, "updated_at": now_iso()}
            print(f"[{idx}/{len(playlist['tracks'])}] Saltato (affidabilità <=80%): {track['title']}")

        preview["tracks"][sid] = rows[sid]
        write_json_atomic(PREVIEW_FILE, preview)
        write_json_atomic(SELECTION_FILE, choices)

    return rows


def get_qobuz_playlist_tracks(app_id, auth_token, qobuz_playlist_id):
    res = qobuz_api(
        "/playlist/get",
        app_id,
        auth_token,
        {"playlist_id": qobuz_playlist_id, "extra": "tracks", "limit": 500},
    )
    items = ((res.get("tracks") or {}).get("items")) or []
    return [
        {
            "track_id": str(item["id"]),
            "playlist_track_id": str(item.get("playlist_track_id") or ""),
            "title": str(item.get("title") or ""),
        }
        for item in items if item.get("id")
    ]


def sync_qobuz(app_id, auth_token, playlist, desired_ids, display):
    state = read_json(STATE_FILE, None)
    if state and state.get("source_spotify_id") != SPOTIFY_ID:
        raise TransferError("File di stato Qobuz appartenente a un'altra playlist.")

    if not state or not state.get("qobuz_playlist_id"):
        created = qobuz_api(
            "/playlist/create",
            app_id,
            auth_token,
            {
                "name": PLAYLIST_NAME,
                "description": str(playlist.get("description") or ""),
                "is_public": "true",
                "is_collaborative": "false",
            },
            method="POST",
        )
        qid = str(created.get("id") or "")
        if not qid:
            raise TransferError("Qobuz non ha restituito l'ID della nuova playlist.")
        state = {
            "source_spotify_id": SPOTIFY_ID,
            "source_playlist_name": PLAYLIST_NAME,
            "qobuz_playlist_id": qid,
            "created_at": now_iso(),
        }
        write_json_atomic(STATE_FILE, state)
        print(f"Creata nuova playlist Qobuz: {PLAYLIST_NAME} (ID {qid})")
    else:
        qid = str(state["qobuz_playlist_id"])
        qobuz_api(
            "/playlist/update",
            app_id,
            auth_token,
            {
                "playlist_id": qid,
                "name": PLAYLIST_NAME,
                "description": str(playlist.get("description") or ""),
            },
            method="POST",
        )

    actual = get_qobuz_playlist_tracks(app_id, auth_token, qid)
    actual_ids = [x["track_id"] for x in actual]

    if actual_ids == desired_ids:
        print("Playlist Qobuz già perfettamente allineata.")
    else:
        remaining = Counter(desired_ids)
        to_delete = []
        for item in actual:
            if remaining[item["track_id"]] > 0:
                remaining[item["track_id"]] -= 1
            elif item["playlist_track_id"]:
                to_delete.append(item["playlist_track_id"])

        if to_delete:
            qobuz_api(
                "/playlist/deleteTracks",
                app_id,
                auth_token,
                {"playlist_id": qid, "playlist_track_ids": ",".join(to_delete)},
                method="POST",
            )
            print(f"Rimossi {len(to_delete)} brani da Qobuz.")

        actual_after_del = get_qobuz_playlist_tracks(app_id, auth_token, qid)
        to_add = list((Counter(desired_ids) - Counter(x["track_id"] for x in actual_after_del)).elements())
        for start in range(0, len(to_add), 50):
            batch = to_add[start:start + 50]
            qobuz_api(
                "/playlist/addTracks",
                app_id,
                auth_token,
                {"playlist_id": qid, "track_ids": ",".join(batch), "no_duplicate": "false"},
                method="POST",
            )
            print(f"Aggiunti {len(batch)} brani a Qobuz.")

        current = get_qobuz_playlist_tracks(app_id, auth_token, qid)
        if [x["track_id"] for x in current] != desired_ids and len(current) == len(desired_ids):
            ordered_ptids = []
            pool = list(current)
            for target_tid in desired_ids:
                idx = next(i for i, x in enumerate(pool) if x["track_id"] == target_tid)
                ordered_ptids.append(pool.pop(idx)["playlist_track_id"])
            if all(ordered_ptids):
                qobuz_api(
                    "/playlist/updateTracksPosition",
                    app_id,
                    auth_token,
                    {
                        "playlist_id": qid,
                        "playlist_track_ids": ",".join(ordered_ptids),
                        "insert_before": 0,
                    },
                    method="POST",
                )
                print("Ordine tracce Qobuz allineato a Spotify.")

    state.update({
        "last_synced_at": now_iso(),
        "last_synced_snapshot_id": playlist.get("snapshot_id"),
        "last_synced_track_ids": desired_ids,
        "status": "complete",
    })
    write_json_atomic(STATE_FILE, state)
    print(f"\nSINCRONIZZAZIONE QOBUZ COMPLETATA: https://play.qobuz.com/playlist/{qid}")


def main():
    print("=" * 66)
    print("MUSICABBONA — SINCRONIZZAZIONE SPOTIFY → QOBUZ")
    print("=" * 66)

    auto_spotify_id = None
    if "--spotify-id" in sys.argv:
        idx = sys.argv.index("--spotify-id")
        if idx + 1 < len(sys.argv):
            auto_spotify_id = sys.argv[idx + 1].strip()

    app_id, auth_token = get_session()

    while True:
        if auto_spotify_id:
            selected_id = auto_spotify_id
        else:
            selected = choose_spotify_playlist()
            if selected is None:
                print("Operazione annullata.")
                return 0
            _, chosen_row = selected
            selected_id = str(chosen_row["spotify_id"])

        global SPOTIFY_ID
        SPOTIFY_ID = selected_id
        _, playlist = load_source_playlist()
        configure_playlist(playlist.get("name"), selected_id)

        print(f"\nAvvio sincronizzazione Qobuz per: {PLAYLIST_NAME} ({len(playlist['tracks'])} brani)")
        rows = resolve_tracks(playlist, app_id, auth_token)

        desired_ids = []
        display = {}
        for t in playlist["tracks"]:
            sid = str(t["spotify_id"])
            tid = rows.get(sid, {}).get("selected")
            if tid:
                desired_ids.append(str(tid))
                display[str(tid)] = t.get("title", "")

        if not desired_ids:
            raise TransferError("Nessun brano abbinato su Qobuz.")

        sync_qobuz(app_id, auth_token, playlist, desired_ids, display)

        if auto_spotify_id:
            return 0

        while True:
            answer = input("\nVuoi trasferire un'altra playlist su Qobuz? (S/N): ").strip().lower()
            if answer in ("s", "si", "sì"):
                print("\n" + "=" * 66)
                print("SELEZIONE DELLA PROSSIMA PLAYLIST")
                print("=" * 66)
                break
            if answer in ("n", "no"):
                print("\nChiusura del programma. A presto!")
                return 0
            print("Risposta non valida. Digita S per continuare oppure N per uscire.")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\nERRORE QOBUZ: {exc}")
        sys.exit(1)
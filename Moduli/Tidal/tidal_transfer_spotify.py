#!/usr/bin/env python3
"""Musicabbona — sincronizzazione Spotify -> TIDAL.

Spotify resta la fonte principale. Il programma conserva le scelte, riprende
le ricerche interrotte e sincronizza la playlist TIDAL collegata senza
cancellarla/ricrearla. Dopo le eventuali scelte manuali, le modifiche vengono applicate automaticamente.
"""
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
import uuid

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent.parent
DATA = BASE / "Dati"
TOKEN_FILE = DATA / "tokens.json"
REGISTRY_FILE = DATA / "playlist_trasferimenti.json"
SPOTIFY_PLAYLISTS = ROOT / "dati" / "playlist"
API = "https://openapi.tidal.com/v2"
COUNTRY = "IT"

PLAYLIST_NAME = ""
SPOTIFY_ID = ""
STATE_FILE = DATA / "tidal_playlist_playlist.json"
PREVIEW_FILE = DATA / "tidal_anteprima_playlist.json"
SELECTION_FILE = DATA / "tidal_selezione_playlist.json"

class TransferError(RuntimeError):
    pass

class TidalRateLimitError(TransferError):
    pass


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise TransferError(f"Il file {path.name} non è leggibile o contiene JSON non valido.") from exc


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
    # Se esiste già uno stato collegato allo stesso ID Spotify, lo riutilizziamo.
    linked = []
    for path in DATA.glob("tidal_playlist_*.json"):
        row = read_json(path, {})
        if isinstance(row, dict) and row.get("source_spotify_id") == SPOTIFY_ID and row.get("tidal_playlist_id"):
            linked.append(path)
    if len(linked) > 1:
        raise TransferError("Ci sono più file di stato TIDAL collegati a questa playlist Spotify. Controllali prima di procedere.")
    STATE_FILE = linked[0] if linked else DATA / f"tidal_playlist_{slug}.json"
    PREVIEW_FILE = DATA / f"tidal_anteprima_{slug}.json"
    SELECTION_FILE = DATA / f"tidal_selezione_{slug}.json"


def token():
    obj = read_json(TOKEN_FILE, {})
    if not isinstance(obj, dict) or not obj.get("access_token"):
        raise TransferError("Token TIDAL mancante. Esegui tidal_auth.py.")
    scopes = obj.get("scope", obj.get("scopes", ""))
    if isinstance(scopes, list):
        scopes = " ".join(scopes)
    scope_set = set(str(scopes).split())
    missing_scopes = {"playlists.read", "playlists.write"} - scope_set
    if missing_scopes:
        raise TransferError("Il token TIDAL non contiene gli scope necessari: " + ", ".join(sorted(missing_scopes)) + ". Ripeti tidal_auth.py.")

    expires_at = int(obj.get("expires_at", 0) or 0)
    if expires_at <= int(time.time()) + 120:
        refresh = obj.get("refresh_token")
        if not refresh:
            raise TransferError("Token in scadenza e refresh_token mancante. Esegui tidal_auth.py.")
        config = read_json(BASE / "config.json", {}) or {}
        form_data = {"grant_type": "refresh_token", "refresh_token": refresh}
        if config.get("client_id"):
            form_data["client_id"] = config["client_id"]
        req = urllib.request.Request(
            "https://auth.tidal.com/v1/oauth2/token",
            data=urllib.parse.urlencode(form_data).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                refreshed = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise TransferError(f"Rinnovo automatico TIDAL rifiutato (HTTP {exc.code}). Esegui tidal_auth.py e riprova.") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise TransferError("Impossibile rinnovare il token TIDAL. Controlla la connessione e riprova.") from exc
        if not refreshed.get("access_token"):
            raise TransferError("TIDAL non ha restituito un nuovo access token. Esegui tidal_auth.py.")
        obj.update(refreshed)
        obj["scope"] = refreshed.get("scope", scopes)
        obj["refresh_token"] = refreshed.get("refresh_token", refresh)
        obj["expires_at"] = int(time.time()) + int(refreshed.get("expires_in", 14400)) - 120
        write_json_atomic(TOKEN_FILE, obj)
        print("Token TIDAL rinnovato automaticamente.")
    return obj["access_token"]


def api(method, path, access_token, payload=None, idempotency_key=None):
    """Le GET ritentano sui 429; le scritture no, per evitare duplicazioni."""
    url = path if path.startswith("https://") else API + path
    headers = {
        "Authorization": "Bearer " + access_token,
        "Accept": "application/vnd.api+json",
        "Content-Type": "application/vnd.api+json",
        "User-Agent": "Musicabbona-Playlist-Bot/2.0",
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    attempts = 6 if method.upper() == "GET" else 1
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
        try:
            if method.upper() == "GET":
                time.sleep(0.45)
            with urllib.request.urlopen(req, timeout=40) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and method.upper() == "GET":
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    requested = float(retry_after) if retry_after else 0
                except (TypeError, ValueError):
                    requested = 0
                wait = min(max(requested, min(5 * (2 ** (attempt - 1)), 60)), 120)
                if attempt < attempts:
                    print(f"  TIDAL limita temporaneamente le richieste (429). Attendo {int(wait)} secondi ({attempt}/{attempts - 1})...")
                    time.sleep(wait)
                    continue
                raise TidalRateLimitError("TIDAL continua a limitare le richieste (HTTP 429). Le ricerche salvate restano disponibili: attendi e rilancia.") from exc
            detail = exc.read().decode("utf-8", errors="replace")[:1200]
            print(f"\nDEBUG TIDAL: {method.upper()} {url}")
            print(f"DEBUG TIDAL: HTTP {exc.code}")
            print(f"DEBUG TIDAL: {detail}")
            raise TransferError(f"TIDAL HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise TransferError("Connessione interrotta durante una richiesta TIDAL. L'esito della scrittura potrebbe essere incerto: controlla TIDAL prima di rilanciare.") from exc


def choose_spotify_playlist():
    files = sorted(SPOTIFY_PLAYLISTS.glob("*.json"))
    found = []
    for path in files:
        row = read_json(path, None)
        if isinstance(row, dict) and isinstance(row.get("tracks"), list) and row.get("spotify_id"):
            found.append((path, row))
    if not found:
        raise TransferError(f"Nessun JSON playlist trovato in {SPOTIFY_PLAYLISTS}. Esegui prima CONTROLLA_PLAYLIST.bat.")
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
            print("Esistono più playlist con questo nome. Non scelgo un ID Spotify a caso: rinomina/esporta in modo univoco e riprova.")
        else:
            print("Nome non trovato. Controlla maiuscole, spazi e caratteri.")


def load_source_playlist():
    matches = []
    for path in sorted(SPOTIFY_PLAYLISTS.glob("*.json")):
        row = read_json(path, None)
        if isinstance(row, dict) and str(row.get("spotify_id") or "") == SPOTIFY_ID:
            matches.append((path, row))
    if len(matches) != 1:
        raise TransferError("Non trovo un unico JSON Spotify associato all'ID selezionato. Esegui CONTROLLA_PLAYLIST.bat.")
    path, playlist = matches[0]
    tracks = playlist.get("tracks") or []
    if not tracks:
        raise TransferError("La playlist Spotify è vuota: non modifico TIDAL.")
    ordered = sorted(tracks, key=lambda x: x.get("position", 0))
    seen_ids = set()
    for track in ordered:
        if not isinstance(track, dict):
            raise TransferError("Il JSON Spotify contiene una voce non valida.")
        if track.get("local") or track.get("type", "track") != "track":
            raise TransferError(f"Elemento locale/non musicale non gestito: {track.get('title', '(senza titolo)')}. Nessuna modifica effettuata.")
        sid = str(track.get("spotify_id") or "")
        if not sid or sid in seen_ids:
            raise TransferError("ID Spotify mancante o duplicato. Nessuna modifica effettuata.")
        seen_ids.add(sid)
    playlist["tracks"] = ordered
    return path, playlist


def track_signature(track):
    return "|".join((normalize(track.get("title")), normalize(", ".join(track.get("artists") or [])), str(track.get("isrc") or "").upper()))


def track_summary(track):
    return f"{track.get('title', '(titolo ignoto)')} — {', '.join(track.get('artists') or [])}"


def duration_seconds(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", str(value))
    if not match:
        return None
    h, m, s = match.groups()
    return int(h or 0) * 3600 + int(m or 0) * 60 + float(s or 0)


def spotify_duration(track):
    try:
        return float(track.get("duration_ms") or 0) / 1000
    except (TypeError, ValueError):
        return 0


def artist_names_from_relationship(item, included):
    names = []
    rel = (item.get("relationships") or {}).get("artists", {}).get("data", [])
    for artist in rel:
        row = included.get((artist.get("type"), str(artist.get("id")))) or included.get(("artists", str(artist.get("id"))))
        if row:
            name = (row.get("attributes") or {}).get("name")
            if name:
                names.append(str(name))
    return names


def score_candidate(track, candidate):
    title_score = SequenceMatcher(None, normalize(track.get("title")), normalize(candidate.get("title"))).ratio()
    source_artists = normalize(", ".join(track.get("artists") or []))
    target_artists = normalize(candidate.get("artists"))
    artist_score = SequenceMatcher(None, source_artists, target_artists).ratio() if source_artists and target_artists else 0.0
    source_duration = spotify_duration(track)
    target_duration = duration_seconds(candidate.get("duration"))
    diff = abs(source_duration - target_duration) if source_duration and target_duration else None
    score = title_score * 0.58 + artist_score * 0.42
    if diff is not None:
        score = min(1.0, score + (0.04 if diff <= 3 else 0.02 if diff <= 8 else 0.0))
    candidate.update({"title_score": round(title_score, 4), "artist_score": round(artist_score, 4), "duration_diff": round(diff, 1) if diff is not None else None, "score": round(score, 4)})
    return score


def search_tidal_tracks(track, access_token):
    title = str(track.get("title") or "").strip()
    artists = ", ".join(str(x) for x in (track.get("artists") or []) if x)
    query_text = " ".join(x for x in (title, artists) if x).strip()
    if not query_text:
        return []
    query = urllib.parse.urlencode({"filter[query]": query_text, "countryCode": COUNTRY, "include": "tracks.artists"})
    result = api("GET", "/searchResults?" + query, access_token)
    data = result.get("data") or []
    if isinstance(data, dict):
        data = [data]
    included_rows = result.get("included") or []
    included = {(x.get("type"), str(x.get("id"))): x for x in included_rows if x.get("id")}
    refs = []
    for search_row in data:
        refs.extend(((search_row.get("relationships") or {}).get("tracks") or {}).get("data") or [])
    tracks = [x for x in included_rows if x.get("type") == "tracks"]
    if not tracks and refs:
        ids = list(dict.fromkeys(str(x["id"]) for x in refs if x.get("id")))[:20]
        q = urllib.parse.urlencode({"filter[id]": ",".join(ids), "countryCode": COUNTRY, "include": "artists"})
        details = api("GET", "/tracks?" + q, access_token)
        tracks = details.get("data") or []
        extra = details.get("included") or []
        included.update({(x.get("type"), str(x.get("id"))): x for x in extra if x.get("id")})
    unique = {}
    for item in tracks:
        if item.get("id"):
            unique[str(item["id"])] = item
    candidates = []
    for item in unique.values():
        attrs = item.get("attributes") or {}
        names = artist_names_from_relationship(item, included)
        candidate = {
            "id": str(item["id"]),
            "type": str(item.get("type") or "tracks"),
            "title": str(attrs.get("title") or attrs.get("name") or "(titolo non disponibile)"),
            "duration": attrs.get("duration") or "",
            "artists": ", ".join(names),
            "album": str(attrs.get("albumTitle") or ""),
        }
        score_candidate(track, candidate)
        candidates.append(candidate)
    candidates.sort(key=lambda x: (-x["score"], x["duration_diff"] if x["duration_diff"] is not None else 99999, x["id"]))
    return candidates[:8]


def search_by_isrc(track, access_token):
    isrc = str(track.get("isrc") or "").strip().upper()
    if not isrc:
        return []
    query = urllib.parse.urlencode({"filter[isrc]": isrc, "countryCode": COUNTRY, "include": "artists"})
    result = api("GET", "/tracks?" + query, access_token)
    included = {(x.get("type"), str(x.get("id"))): x for x in (result.get("included") or []) if x.get("id")}
    candidates = []
    for item in result.get("data") or []:
        attrs = item.get("attributes") or {}
        candidate = {
            "id": str(item.get("id")), "type": str(item.get("type") or "tracks"),
            "title": str(attrs.get("title") or ""), "duration": attrs.get("duration") or "",
            "artists": ", ".join(artist_names_from_relationship(item, included)),
            "album": str(attrs.get("albumTitle") or ""), "isrc_exact": True,
        }
        score_candidate(track, candidate)
        candidates.append(candidate)
    candidates.sort(key=lambda x: (-x["score"], x["duration_diff"] if x["duration_diff"] is not None else 99999))
    return candidates[:8]


def automatic_candidate(track, candidates, isrc_exact=False):
    if not candidates:
        return None
    best = candidates[0]
    # Se la prima scelta supera l'80% di affidabilità, prendila sempre per buona.
    if float(best.get("score", 0)) > 0.80:
        return best
    return None

def load_preview():
    obj = read_json(PREVIEW_FILE, {}) or {}
    if not isinstance(obj, dict) or obj.get("source_spotify_id") != SPOTIFY_ID:
        return {"version": 2, "source_spotify_id": SPOTIFY_ID, "tracks": {}}
    if not isinstance(obj.get("tracks"), dict):
        obj["tracks"] = {}
    return obj


def load_selections():
    obj = read_json(SELECTION_FILE, {}) or {}
    if not isinstance(obj, dict) or obj.get("source_spotify_id") != SPOTIFY_ID:
        return {"version": 1, "source_spotify_id": SPOTIFY_ID, "choices": {}}
    if not isinstance(obj.get("choices"), dict):
        obj["choices"] = {}
    return obj


def resolve_all_tracks(playlist, access_token):
    preview = load_preview()
    choices = load_selections()
    old_rows = preview["tracks"]
    new_rows = {}
    ordered = playlist["tracks"]
    print("\nRICERCA E RISOLUZIONE BRANI — Spotify resta invariato")
    for index, track in enumerate(ordered, 1):
        sid = str(track["spotify_id"])
        signature = track_signature(track)
        old = old_rows.get(sid, {})
        saved_choice = choices["choices"].get(sid, {})
        row = {
            "spotify_id": sid, "signature": signature,
            "position": index, "title": track.get("title", ""),
            "artists": track.get("artists") or [], "album": track.get("album", ""),
            "isrc": track.get("isrc", ""), "duration_ms": track.get("duration_ms", 0),
        }
        if saved_choice.get("signature") == signature and saved_choice.get("skipped"):
            row["skipped"] = True
            print(f"[{index}/{len(ordered)}] Brano già segnato come da saltare: {track_summary(track)}")
        elif saved_choice.get("signature") == signature and saved_choice.get("tidal_track_id"):
            row["selected"] = saved_choice["tidal_track_id"]
            row["selected_title"] = saved_choice.get("title", "")
            row["selected_artists"] = saved_choice.get("artists", "")
            row["choice_type"] = saved_choice.get("choice_type", "manual")
            print(f"[{index}/{len(ordered)}] Scelta già salvata: {track_summary(track)}")
        elif old.get("signature") == signature and old.get("auto_choice"):
            row["selected"] = old["auto_choice"].get("id")
            row["selected_title"] = old["auto_choice"].get("title", "")
            row["selected_artists"] = old["auto_choice"].get("artists", "")
            row["choice_type"] = "automatic"
            row["auto_choice"] = old["auto_choice"]
            print(f"[{index}/{len(ordered)}] Corrispondenza sicura già verificata: {track_summary(track)}")
        else:
            candidates = old.get("candidates", []) if old.get("signature") == signature else []
            search_done = bool(old.get("search_done")) if old.get("signature") == signature else False
            isrc_exact = bool(old.get("isrc_exact")) if old.get("signature") == signature else False
            if not search_done:
                try:
                    candidates = search_by_isrc(track, access_token)
                    isrc_exact = bool(candidates)
                    if not candidates:
                        candidates = search_tidal_tracks(track, access_token)
                except TidalRateLimitError:
                    preview["tracks"] = {**old_rows, **new_rows, sid: {**row, "candidates": candidates, "search_done": False}}
                    preview["updated_at"] = now_iso()
                    write_json_atomic(PREVIEW_FILE, preview)
                    raise
                row["search_done"] = True
                row["isrc_exact"] = isrc_exact
                row["candidates"] = candidates
            else:
                row["search_done"] = True
                row["isrc_exact"] = isrc_exact
                row["candidates"] = candidates
            auto = automatic_candidate(track, candidates, isrc_exact)
            if auto:
                row["selected"] = auto["id"]
                row["selected_title"] = auto.get("title", "")
                row["selected_artists"] = auto.get("artists", "")
                row["choice_type"] = "automatic"
                row["auto_choice"] = auto
                print(f"[{index}/{len(ordered)}] Abbinamento automatico: {track_summary(track)}")
            else:
                print(f"[{index}/{len(ordered)}] Da verificare: {track_summary(track)} — {len(candidates)} alternative")
        new_rows[sid] = row
        preview["tracks"] = {**old_rows, **new_rows}
        preview["updated_at"] = now_iso()
        preview["source_snapshot_id"] = playlist.get("snapshot_id")
        write_json_atomic(PREVIEW_FILE, preview)
    preview["tracks"] = new_rows
    preview["search_complete"] = True
    preview["source_snapshot_id"] = playlist.get("snapshot_id")
    preview["updated_at"] = now_iso()
    write_json_atomic(PREVIEW_FILE, preview)
    return new_rows, choices


def review_uncertain(playlist, rows, choices):
    tracks_by_id = {str(t["spotify_id"]): t for t in playlist["tracks"]}
    uncertain = [rows[str(t["spotify_id"])] for t in playlist["tracks"]
                 if not rows[str(t["spotify_id"])].get("selected") and not rows[str(t["spotify_id"])].get("skipped")]
    if not uncertain:
        return
    print("\nBRANI CON AFFIDABILITÀ <= 80% — salto automatico attivo")
    for row in uncertain:
        track = tracks_by_id[row["spotify_id"]]
        candidates = row.get("candidates") or []
        best = candidates[0] if candidates else None
        if best and float(best.get("score", 0)) > 0.80:
            row["selected"] = best["id"]
            row["selected_title"] = best.get("title", "")
            row["selected_artists"] = best.get("artists", "")
            row["choice_type"] = "automatic"
            choices["choices"][row["spotify_id"]] = {
                "signature": row["signature"],
                "tidal_track_id": best["id"],
                "title": best.get("title", ""),
                "artists": best.get("artists", ""),
                "choice_type": "automatic",
                "updated_at": now_iso(),
            }
            print(f"  [AUTO >80%] {track_summary(track)} -> {best.get('title')} ({round(best.get('score', 0)*100)}%)")
        else:
            score_txt = f"{round(best.get('score', 0)*100)}%" if best else "nessun candidato"
            choices["choices"][row["spotify_id"]] = {
                "signature": row["signature"],
                "skipped": True,
                "updated_at": now_iso(),
            }
            row["skipped"] = True
            print(f"  [SALTATO <=80%] {track_summary(track)} ({score_txt})")

        write_json_atomic(SELECTION_FILE, choices)
        write_json_atomic(PREVIEW_FILE, {
            "version": 2,
            "source_spotify_id": SPOTIFY_ID,
            "tracks": rows,
            "updated_at": now_iso(),
            "search_complete": True,
        })

def build_desired(playlist, rows):
    desired = []
    display = {}
    skipped = []
    for track in playlist["tracks"]:
        sid = str(track["spotify_id"])
        row = rows[sid]
        tid = row.get("selected")
        if not tid:
            skipped.append(track)
            continue
        desired.append(str(tid))
        display.setdefault(str(tid), {"title": track.get("title", ""), "artists": ", ".join(track.get("artists") or [])})
    if not desired:
        raise TransferError("Nessun brano è stato associato a TIDAL. Non modifico la playlist.")
    return desired, display, skipped


def load_registry():
    obj = read_json(REGISTRY_FILE, {"version": 2, "transfers": {}}) or {}
    if not isinstance(obj, dict):
        obj = {"version": 2, "transfers": {}}
    if not isinstance(obj.get("transfers"), dict):
        obj["transfers"] = {}
    obj.setdefault("version", 2)
    return obj


def load_state(registry):
    state = read_json(STATE_FILE, None)
    old = registry["transfers"].get(SPOTIFY_ID, {})
    if state is None and old.get("tidal_playlist_id"):
        state = {
            "source_spotify_id": SPOTIFY_ID,
            "source_playlist_name": PLAYLIST_NAME,
            "tidal_playlist_id": str(old["tidal_playlist_id"]),
            "tidal_playlist_name": old.get("tidal_playlist_name") or PLAYLIST_NAME,
            "created_at": old.get("created_at") or old.get("started_at"),
            "last_synced_track_ids": old.get("expected_track_ids", []),
        }
        write_json_atomic(STATE_FILE, state)
    if state and state.get("source_spotify_id") != SPOTIFY_ID:
        raise TransferError(f"Il file {STATE_FILE.name} appartiene a un'altra playlist Spotify. Non sovrascrivo nulla.")
    if old.get("status") in ("creation_pending", "creation_uncertain", "adding_pending", "adding_uncertain") and not old.get("tidal_playlist_id"):
        raise TransferError("Esiste un trasferimento TIDAL con esito incerto senza ID playlist. Controlla TIDAL e playlist_trasferimenti.json prima di riprovare.")
    return state


def tidal_playlist(access_token, playlist_id):
    path = f"/playlists/{urllib.parse.quote(str(playlist_id), safe='')}?countryCode={COUNTRY}"
    result = api("GET", path, access_token)
    data = result.get("data") or {}
    if not data.get("id"):
        raise TransferError("TIDAL non ha restituito i dati della playlist collegata.")
    return data


def get_playlist_items(access_token, playlist_id):
    """Legge tutti gli elementi, conservando itemId necessario per rimuovere/spostare."""
    next_url = f"{API}/playlists/{urllib.parse.quote(str(playlist_id), safe='')}/relationships/items?countryCode={COUNTRY}&include=items.artists"
    output = []
    while next_url:
        result = api("GET", next_url, access_token)
        print("DEBUG PAGINA LETTA:", next_url)
        data = result.get("data") or []
        if isinstance(data, dict):
            data = [data]
        included_rows = result.get("included") or []
        included = {(x.get("type"), str(x.get("id"))): x for x in included_rows if x.get("id")}
        for link in data:
            item_type = str(link.get("type") or "tracks")
            item_id = str(link.get("id") or "")
            meta = link.get("meta") or {}
            playlist_item_id = meta.get("itemId") or meta.get("item_id") or meta.get("id")
            detail = included.get((item_type, item_id), link)
            attrs = detail.get("attributes") or {}
            artists = artist_names_from_relationship(detail, included)
            output.append({
                "track_id": item_id,
                "type": item_type,
                "item_id": str(playlist_item_id) if playlist_item_id else "",
                "title": str(attrs.get("title") or attrs.get("name") or item_id),
                "artists": ", ".join(artists),
            })
        next_url = (result.get("links") or {}).get("next")
        print("DEBUG PAGINA SUCCESSIVA:", repr(next_url))
        if next_url and not str(next_url).startswith("https://"):
            next_url = urllib.parse.urljoin(
                API.rstrip("/") + "/",
                str(next_url).lstrip("/")
            )
    if any(not row["item_id"] for row in output):
        raise TransferError("TIDAL non ha fornito l'ID interno di uno o più elementi (meta.itemId). Per sicurezza non rimuovo né riordino nulla.")
    return output


def plan_sync(actual, desired):
    remaining = Counter(desired)
    removals = []
    kept = []
    for item in actual:
        tid = item["track_id"] if item["type"] == "tracks" else None
        if tid and remaining[tid] > 0:
            remaining[tid] -= 1
            kept.append(item)
        else:
            removals.append(item)
    actual_counts = Counter(item["track_id"] for item in actual if item["type"] == "tracks")
    desired_counts = Counter(desired)
    additions = []
    for tid, count in (desired_counts - actual_counts).items():
        additions.extend([tid] * count)
    return removals, additions


def print_plan(playlist, desired, display, skipped, removals, additions, actual):
    description = str(playlist.get("description") or "")
    print("\n" + "=" * 66)
    print("ANTEPRIMA SINCRONIZZAZIONE TIDAL")
    print("Playlist Spotify:", PLAYLIST_NAME)
    print("Brani previsti su TIDAL:", len(desired))
    print("Brani attualmente su TIDAL:", len(actual))
    print("Da aggiungere:", len(additions))
    print("Da rimuovere:", len(removals))
    print("Brani Spotify saltati/non disponibili:", len(skipped))
    print("Descrizione Spotify:", description if description else "(vuota)")
    print("Ordine finale: quello di Spotify")
    if additions:
        print("\nAGGIUNTE:")
        for tid in additions:
            row = display.get(tid, {})
            print("  +", row.get("title", tid), "—", row.get("artists", ""))
    if removals:
        print("\nRIMOZIONI da TIDAL:")
        for item in removals:
            print("  -", item.get("title", item["track_id"]), "—", item.get("artists", ""), f"[ID {item['track_id']}]")
    if skipped:
        print("\nBRANI SPOTIFY NON INSERITI:")
        for track in skipped:
            print("  !", track_summary(track))
    print("\nLa playlist TIDAL mantiene il suo ID e il suo link.")
    print("=" * 66)


def mutate(access_token, method, path, payload):
    return api(method, path, access_token, payload, str(uuid.uuid4()))


def update_playlist_metadata(access_token, playlist_id, playlist, current_data):
    attrs = current_data.get("attributes") or {}
    new_name = str(playlist.get("name") or PLAYLIST_NAME).strip()
    new_description = str(playlist.get("description") or "")
    if attrs.get("name") == new_name and (attrs.get("description") or "") == new_description:
        return False
    payload = {"data": {"type": "playlists", "id": str(playlist_id), "attributes": {"name": new_name, "description": new_description}}}
    mutate(access_token, "PATCH", f"/playlists/{urllib.parse.quote(str(playlist_id), safe='')}", payload)
    print("Nome/descrizione TIDAL aggiornati da Spotify.")
    return True


def apply_sync(access_token, playlist, state, desired, display, skipped, actual, removals, additions, current_data):
    playlist_id = str(state["tidal_playlist_id"])
    registry = load_registry()
    entry = registry["transfers"].setdefault(SPOTIFY_ID, {})
    entry.update({"spotify_playlist_id": SPOTIFY_ID, "spotify_playlist_name": PLAYLIST_NAME,
                  "tidal_playlist_id": playlist_id, "tidal_playlist_name": PLAYLIST_NAME,
                  "status": "sync_pending", "sync_started_at": now_iso(),
                  "expected_track_ids": desired})
    write_json_atomic(REGISTRY_FILE, registry)
    state["status"] = "sync_pending"
    state["sync_started_at"] = now_iso()
    write_json_atomic(STATE_FILE, state)

    update_playlist_metadata(access_token, playlist_id, playlist, current_data)

    if removals:
        delete_data = [{"id": item["track_id"], "type": item["type"], "meta": {"itemId": item["item_id"]}} for item in removals]
        mutate(access_token, "DELETE", f"/playlists/{urllib.parse.quote(playlist_id, safe='')}/relationships/items", {"data": delete_data})
        print(f"Rimossi {len(removals)} elementi da TIDAL.")

    if additions:
        add_tracks_in_batches(access_token, playlist_id, additions)
        print(f"Aggiunti {len(additions)} brani a TIDAL.")

    # Dopo aggiunte/rimozioni recuperiamo gli itemId aggiornati prima di riordinare.
    working = get_playlist_items(access_token, playlist_id)
    working_track_ids = [x["track_id"] for x in working if x["type"] == "tracks"]
    if Counter(working_track_ids) != Counter(desired):
        raise TransferError("Dopo aggiunte/rimozioni il contenuto TIDAL non coincide con quello previsto. Stato salvato come sync_pending: controlla la playlist prima di rilanciare.")

    # Riordino incrementale: sposta ogni elemento nella posizione Spotify prevista.
    for target_index, target_id in enumerate(desired):
        if target_index >= len(working):
            raise TransferError("Numero di elementi TIDAL inatteso durante il riordino.")
        if working[target_index]["track_id"] == target_id and working[target_index]["type"] == "tracks":
            continue
        found = next((i for i in range(target_index + 1, len(working))
                      if working[i]["type"] == "tracks" and working[i]["track_id"] == target_id), None)
        if found is None:
            raise TransferError(f"Non trovo il brano TIDAL da riordinare (ID {target_id}).")
        moving = working[found]
        anchor = working[target_index]
        payload = {
            "data": [{"id": moving["track_id"], "type": "tracks", "meta": {"itemId": moving["item_id"]}}],
            "positionBefore": anchor["item_id"],
        }
        mutate(access_token, "PATCH", f"/playlists/{urllib.parse.quote(playlist_id, safe='')}/relationships/items", payload)
        working.insert(target_index, working.pop(found))
        row = display.get(target_id, {})
        print(f"Riordinato: {row.get('title', target_id)} → posizione {target_index + 1}")

    final_items = get_playlist_items(access_token, playlist_id)
    final_ids = [x["track_id"] for x in final_items if x["type"] == "tracks"]
    if final_ids != desired or len(final_items) != len(desired):
        raise TransferError("Verifica finale non riuscita: l'ordine o il numero dei brani TIDAL non coincide. Controlla la playlist prima di riprovare.")

    state.update({"source_spotify_id": SPOTIFY_ID, "source_playlist_name": PLAYLIST_NAME,
                  "tidal_playlist_id": playlist_id, "tidal_playlist_name": PLAYLIST_NAME,
                  "last_synced_at": now_iso(), "last_synced_snapshot_id": playlist.get("snapshot_id"),
                  "last_synced_track_ids": desired, "status": "complete"})
    write_json_atomic(STATE_FILE, state)
    entry.update({"status": "complete", "completed_at": now_iso(), "track_count": len(desired),
                  "expected_track_ids": desired, "excluded_tracks": [track_summary(x) for x in skipped],
                  "tidal_url": f"https://tidal.com/playlist/{playlist_id}"})
    registry["transfers"][SPOTIFY_ID] = entry
    write_json_atomic(REGISTRY_FILE, registry)
    print("\nSINCRONIZZAZIONE TIDAL COMPLETATA.")
    print("Playlist:", PLAYLIST_NAME)
    print("Brani:", len(desired))
    print("Link: https://tidal.com/playlist/" + playlist_id)
    print("Spotify non è stato modificato. Nessun'altra playlist TIDAL è stata toccata.")

def add_tracks_in_batches(access_token, playlist_id, track_ids):
    for start in range(0, len(track_ids), 50):
        batch = track_ids[start:start + 50]

        print(
            f"Inserimento brani TIDAL: "
            f"{start + 1}-{start + len(batch)} "
            f"di {len(track_ids)}"
        )

        mutate(
            access_token,
            "POST",
            f"/playlists/{urllib.parse.quote(str(playlist_id), safe='')}/relationships/items",
            {"data": [{"id": tid, "type": "tracks"} for tid in batch]}
        )

def create_playlist(access_token, playlist, desired, display, skipped):
    registry = load_registry()
    entry = registry["transfers"].setdefault(SPOTIFY_ID, {})
    entry.update({"spotify_playlist_id": SPOTIFY_ID, "spotify_playlist_name": PLAYLIST_NAME,
                  "tidal_playlist_id": None, "tidal_playlist_name": PLAYLIST_NAME,
                  "status": "creation_pending", "expected_track_ids": desired,
                  "started_at": now_iso(), "excluded_tracks": [track_summary(x) for x in skipped]})
    write_json_atomic(REGISTRY_FILE, registry)
    payload = {"data": {"type": "playlists", "attributes": {
        "name": str(playlist.get("name") or PLAYLIST_NAME),
        "description": str(playlist.get("description") or ""),
        "accessType": "PUBLIC",
    }}}
    created = mutate(access_token, "POST", "/playlists", payload)
    data = created.get("data") or {}
    playlist_id = data.get("id")
    if not playlist_id:
        entry["status"] = "creation_uncertain"
        write_json_atomic(REGISTRY_FILE, registry)
        raise TransferError("TIDAL non ha restituito l'ID della playlist. Controlla l'account prima di riprovare.")
    state = {"source_spotify_id": SPOTIFY_ID, "source_playlist_name": PLAYLIST_NAME,
             "tidal_playlist_id": str(playlist_id), "tidal_playlist_name": PLAYLIST_NAME,
             "created_at": now_iso(), "status": "adding_pending", "last_synced_track_ids": []}
    write_json_atomic(STATE_FILE, state)
    entry["tidal_playlist_id"] = str(playlist_id)
    entry["status"] = "adding_pending"
    entry["created_at"] = now_iso()
    write_json_atomic(REGISTRY_FILE, registry)
    if desired:
        add_tracks_in_batches(access_token, playlist_id, desired)
    # La verifica passa attraverso la stessa routine di sincronizzazione: se necessario riordina.
    actual = get_playlist_items(access_token, playlist_id)
    if [x["track_id"] for x in actual if x["type"] == "tracks"] != desired:
        raise TransferError("Playlist creata ma verifica iniziale non riuscita. Il suo ID è stato salvato: non crearne un'altra; controlla TIDAL e rilancia per recuperare.")
    state.update({"status": "complete", "last_synced_at": now_iso(),
                  "last_synced_snapshot_id": playlist.get("snapshot_id"), "last_synced_track_ids": desired})
    write_json_atomic(STATE_FILE, state)
    entry.update({"status": "complete", "completed_at": now_iso(), "track_count": len(desired),
                  "expected_track_ids": desired, "tidal_url": f"https://tidal.com/playlist/{playlist_id}"})
    write_json_atomic(REGISTRY_FILE, registry)
    print("\nCREAZIONE COMPLETATA.")
    print("Playlist TIDAL:", PLAYLIST_NAME)
    print("Brani inseriti:", len(desired))
    print("Link: https://tidal.com/playlist/" + str(playlist_id))


def main():
    print("=" * 66)
    print("MUSICABBONA — SINCRONIZZAZIONE SPOTIFY → TIDAL")
    print("Spotify è la fonte principale. Dopo le eventuali scelte manuali, TIDAL viene aggiornato automaticamente.")
    print("=" * 66)

    auto_spotify_id = None
    if "--spotify-id" in sys.argv:
        idx = sys.argv.index("--spotify-id")
        if idx + 1 < len(sys.argv):
            auto_spotify_id = sys.argv[idx + 1].strip()

    while True:
        if auto_spotify_id:
            matches = [
                (p, read_json(p, None))
                for p in sorted(SPOTIFY_PLAYLISTS.glob("*.json"))
            ]
            valid = [
                (p, r) for p, r in matches
                if isinstance(r, dict) and str(r.get("spotify_id") or "") == auto_spotify_id
            ]
            if len(valid) != 1:
                raise TransferError(f"Playlist Spotify con ID {auto_spotify_id} non trovata in {SPOTIFY_PLAYLISTS}.")
            selected = valid[0]
        else:
            selected = choose_spotify_playlist()
            if selected is None:
                print("Operazione annullata.")
                return 0

        _, playlist = selected
        configure_playlist(playlist.get("name"), playlist.get("spotify_id"))
        source_path, playlist = load_source_playlist()
        access_token = token()

        rows, choices = resolve_all_tracks(playlist, access_token)
        review_uncertain(playlist, rows, choices)
        desired, display, skipped = build_desired(playlist, rows)

        registry = load_registry()
        state = load_state(registry)
        print("\nPlaylist Spotify:", PLAYLIST_NAME)
        print("Brani Spotify:", len(playlist["tracks"]))
        print("Brani selezionati per TIDAL:", len(desired))
        print("Brani saltati:", len(skipped))

        if state and state.get("tidal_playlist_id"):
            playlist_id = str(state["tidal_playlist_id"])
            current_data = tidal_playlist(access_token, playlist_id)
            actual = get_playlist_items(access_token, playlist_id)
            removals, additions = plan_sync(actual, desired)
            current_attrs = current_data.get("attributes") or {}
            metadata_changed = (
                current_attrs.get("name") != PLAYLIST_NAME or
                (current_attrs.get("description") or "") != str(playlist.get("description") or "")
            )
            print_plan(playlist, desired, display, skipped, removals, additions, actual)
            print("Metadati da aggiornare:", "sì" if metadata_changed else "no")

            if not removals and not additions and not metadata_changed:
                actual_ids = [x["track_id"] for x in actual if x["type"] == "tracks"]
                if actual_ids == desired:
                    print("\nLa playlist TIDAL è già sincronizzata. Nessuna modifica necessaria.")
                else:
                    print("\nApplicazione automatica delle modifiche.")
                    print("La playlist esistente conserverà il suo ID e il suo link.")
                    apply_sync(access_token, playlist, state, desired, display, skipped, actual, removals, additions, current_data)
            else:
                print("\nApplicazione automatica delle modifiche.")
                if removals:
                    print(f"Saranno rimossi {len(removals)} elementi TIDAL non più presenti su Spotify.")
                print("La playlist esistente conserverà il suo ID e il suo link.")
                apply_sync(access_token, playlist, state, desired, display, skipped, actual, removals, additions, current_data)
        else:
            print("\nNon risulta ancora una playlist TIDAL collegata a questa playlist Spotify.")
            print("Verrà creata una nuova playlist PUBBLICA, con nome e descrizione di Spotify.")
            print("Brani previsti:")
            for i, tid in enumerate(desired, 1):
                row = display.get(tid, {})
                print(f"  {i}. {row.get('title', tid)} — {row.get('artists', '')}")
            print("\nNessuna ulteriore conferma necessaria: avvio la creazione automatica.")
            create_playlist(access_token, playlist, desired, display, skipped)

        if auto_spotify_id:
            return 0

        while True:
            answer = input("\nVuoi trasferire un'altra playlist? (S/N): ").strip().lower()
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
    except (TransferError, OSError, ValueError, KeyError, TypeError) as exc:
        print("\nERRORE:", exc)
        sys.exit(1)
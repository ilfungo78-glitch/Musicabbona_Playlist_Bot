#!/usr/bin/env python3
"""Musicabbona Playlist Bot v0.1 — Spotify reader and change watcher (read-only).

No third-party Python packages. Account tokens stay on user's own machine.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'config.json'
REDIRECT = 'http://127.0.0.1:8766/callback'
API = 'https://api.spotify.com/v1'
AUTH = 'https://accounts.spotify.com/authorize'
TOKEN = 'https://accounts.spotify.com/api/token'
SCOPES = 'playlist-read-private playlist-read-collaborative'


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def data_folder():
    p = Path(os.getenv('MUSICABBONA_DATA_DIR') or (ROOT / 'dati')).expanduser().resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_settings():
    if not CONFIG.is_file():
        raise RuntimeError('Manca config.json. Usa prima CONFIGURA.bat.')
    return json.loads(CONFIG.read_text(encoding='utf-8'))


def configure():
    print('\nCONFIGURAZIONE MUSICABBONA - solo Client ID Spotify (NON il Client Secret)')
    print('Crea una app in https://developer.spotify.com/dashboard')
    print('Redirect URI: ' + REDIRECT)
    old = json.loads(CONFIG.read_text(encoding='utf-8')) if CONFIG.is_file() else {}
    client = input('Incolla il Client ID Spotify (pubblico): ').strip()
    if not re.fullmatch('[0-9a-fA-F]{32}', client):
        print('Client ID non valido: deve contenere 32 caratteri esadecimali.')
        return 1
    old.update({'spotify_client_id': client, 'name_contains': old.get('name_contains', ['7x7','7×7','7 x 7','deriva','maledetta domenica']),
                'only_owned': True})
    CONFIG.write_text(json.dumps(old, indent=2, ensure_ascii=False), encoding='utf-8')
    print('Configurazione salvata in config.json. Ora esegui AUTORIZZA_SPOTIFY.bat.')
    return 0


def request_json(url, token=None, method='GET', form=None):
    payload = urllib.parse.urlencode(form).encode('utf-8') if form is not None else None
    req = urllib.request.Request(url, data=payload, method=method)
    req.add_header('Accept', 'application/json')
    if form is not None:
        req.add_header('Content-Type', 'application/x-www-form-urlencoded')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                try:
                    pause = min(60, max(1, int(exc.headers.get('Retry-After', '2'))))
                except ValueError:
                    pause = 2
                print(f'Limite Spotify raggiunto; riprovo tra {pause} secondi...')
                time.sleep(pause)
                continue
            detail = exc.read().decode('utf-8', errors='replace')[:300]
            raise RuntimeError(f'Spotify/API HTTP {exc.code}: {detail}') from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f'Connessione non riuscita: {exc.reason}') from None
    raise RuntimeError('Spotify ha richiesto troppi tentativi. Riprova più tardi.')


def save_token(obj):
    dest = data_folder() / 'spotify_token.json'
    dest.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass


def read_token():
    f = data_folder() / 'spotify_token.json'
    if not f.is_file():
        raise RuntimeError('Spotify non autorizzato. Prima esegui AUTORIZZA_SPOTIFY.bat.')
    return json.loads(f.read_text(encoding='utf-8'))


def authenticate():
    s = load_settings()
    cid = s.get('spotify_client_id', '').strip()
    if not re.fullmatch('[0-9a-fA-F]{32}', cid):
        raise RuntimeError('Client ID mancante o non valido. Esegui CONFIGURA.bat.')
    verifier = secrets.token_urlsafe(70)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).decode('ascii').rstrip('=')
    state = secrets.token_urlsafe(20)
    params = {'response_type':'code', 'client_id': cid, 'scope': SCOPES, 'redirect_uri': REDIRECT,
              'state': state, 'code_challenge_method':'S256', 'code_challenge':challenge}
    url = AUTH + '?' + urllib.parse.urlencode(params)
    received = {}

    class Callback(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            p = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(p.query)
            if p.path != '/callback':
                self.send_error(404)
                return
            if q.get('state', [''])[0] != state:
                received['error'] = 'Stato OAuth non corrispondente: operazione annullata.'
            elif 'error' in q:
                received['error'] = q['error'][0]
            elif 'code' in q:
                received['code'] = q['code'][0]
            else:
                received['error'] = 'Nessun codice di autorizzazione ricevuto.'
            body = b'<html><meta charset="utf-8"><body><h2>Musicabbona: autorizzazione ricevuta</h2><p>Ora puoi tornare al Prompt dei comandi.</p></body></html>'
            self.send_response(200)
            self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            return

    with http.server.HTTPServer(('127.0.0.1', 8766), Callback) as server:
        server.timeout = 300
        print('Si aprira Spotify per chiederti il permesso di leggere le playlist.')
        print('Se il browser non si apre, copia questo URL nel browser:\n' + url)
        webbrowser.open(url)
        server.handle_request()
    if 'code' not in received:
        raise RuntimeError(received.get('error', 'Autorizzazione non ricevuta in 5 minuti. Riprova.'))
    tok = request_json(TOKEN, method='POST', form={'grant_type':'authorization_code','code':received['code'],
                        'redirect_uri':REDIRECT,'client_id':cid, 'code_verifier':verifier})
    if 'access_token' not in tok:
        raise RuntimeError('Spotify non ha restituito un access token.')
    tok['expires_at'] = int(time.time()) + int(tok.get('expires_in', 3600)) - 90
    save_token(tok)
    who = request_json(API + '/me', tok['access_token'])
    print('Collegamento riuscito. Account Spotify: ' + str(who.get('display_name') or who.get('id')))
    print('Nessuna playlist e stata modificata.')
    return 0


def access_token():
    obj = read_token()
    if time.time() < int(obj.get('expires_at', 0)):
        return obj['access_token']
    cid = load_settings().get('spotify_client_id')
    if not obj.get('refresh_token'):
        raise RuntimeError('Refresh token mancante. Esegui AUTORIZZA_SPOTIFY.bat.')
    new = request_json(TOKEN, method='POST', form={'grant_type':'refresh_token',
                       'refresh_token':obj['refresh_token'], 'client_id':cid})
    obj.update(new)
    obj['expires_at'] = int(time.time()) + int(obj.get('expires_in', 3600)) - 90
    save_token(obj)
    return obj['access_token']


def pages(url, token):
    while url:
        obj = request_json(url, token)
        yield from obj.get('items', [])
        # Restrict next links to Spotify API to avoid misdirected bearer tokens.
        url = obj.get('next')
        if url and not url.startswith(API + '/'):
            raise RuntimeError('Spotify ha restituito un URL di paginazione non atteso.')


def normalized_name(name):
    return str(name or '').lower().replace('×', 'x').replace(' ', '')


def matches(name, phrases):
    haystack = normalized_name(name)
    return any(normalized_name(p) in haystack for p in phrases if p)


MB_API = 'https://musicbrainz.org/ws/2'
MB_USER_AGENT = 'MusicabbonaArchiveBot/0.2 (https://musicabbona.it)'


def norm_artist_key(name):
    return re.sub(r'\s+', ' ', str(name or '').strip().casefold())


def mb_request_json(url):
    req = urllib.request.Request(url, method='GET')
    req.add_header('Accept', 'application/json')
    req.add_header('User-Agent', MB_USER_AGENT)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503) and attempt < 2:
                time.sleep(2.5 * (attempt + 1))
                continue
            return None
        except (urllib.error.URLError, TimeoutError, ValueError):
            if attempt < 2:
                time.sleep(1.5)
                continue
            return None
    return None


def load_artist_cache():
    path = data_folder() / 'artisti_cache.json'
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
    return {}


def save_artist_cache(cache):
    path = data_folder() / 'artisti_cache.json'
    path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding='utf-8')


def fetch_musicbrainz_artist(artist_name):
    q = urllib.parse.quote(f'artist:"{artist_name}"')
    url = f'{MB_API}/artist/?query={q}&limit=3&fmt=json'
    data = mb_request_json(url)
    time.sleep(1.05)  # Rispetta il rate-limit ufficiale MusicBrainz (1 req/sec)
    if not data or not data.get('artists'):
        return None

    target_norm = norm_artist_key(artist_name)
    best = None
    for cand in data['artists']:
        if norm_artist_key(cand.get('name')) == target_norm:
            best = cand
            break
    if best is None:
        top = data['artists'][0]
        if int(top.get('score') or 0) >= 85:
            best = top
    if best is None:
        return None

    raw_tags = best.get('tags') or []
    sorted_tags = sorted(raw_tags, key=lambda t: int(t.get('count') or 0), reverse=True)
    genres = []
    for t in sorted_tags:
        g = str(t.get('name') or '').strip().lower()
        if g and g not in ('seen live', 'favorites', 'favourite') and g not in genres:
            genres.append(g)
        if len(genres) >= 6:
            break

    life = best.get('life-span') or {}
    area = best.get('area') or best.get('begin-area') or {}
    mbid = best.get('id') or ''

    return {
        'name': best.get('name') or artist_name,
        'mbid': mbid,
        'type': best.get('type') or '',
        'country': best.get('country') or area.get('name') or '',
        'begin': life.get('begin') or '',
        'end': life.get('end') or '',
        'ended': bool(life.get('ended')),
        'disambiguation': best.get('disambiguation') or '',
        'genres': genres,
        'musicbrainz_url': f'https://musicbrainz.org/artist/{mbid}' if mbid else '',
    }


def fetch_missing_artists_by_name(artist_names, cache, save_every=15):
    unique_names = []
    seen = set()
    for name in artist_names:
        k = norm_artist_key(name)
        if k and k not in cache and k not in seen:
            seen.add(k)
            unique_names.append(str(name).strip())

    if not unique_names:
        return False

    print(f'Artisti nuovi da interrogare su MusicBrainz: {len(unique_names)} (~1 sec/artista)...')
    updated = False
    for idx, name in enumerate(unique_names, 1):
        k = norm_artist_key(name)
        info = fetch_musicbrainz_artist(name)
        if info:
            cache[k] = info
        else:
            cache[k] = {'name': name, 'genres': [], 'not_found': True}
        updated = True
        if idx % save_every == 0 or idx == len(unique_names):
            save_artist_cache(cache)
            print(f'  [{idx}/{len(unique_names)}] Cache artisti salvata (ultimo: {name})')
    return updated


def compute_playlist_genres(tracks, cache, top_n=6):
    counts = {}
    for tr in tracks:
        seen_in_track = set()
        for aname in (tr.get('artists') or []):
            info = cache.get(norm_artist_key(aname)) or {}
            for g in (info.get('genres') or []):
                g_clean = str(g).strip().lower()
                if g_clean and g_clean not in seen_in_track:
                    seen_in_track.add(g_clean)
                    counts[g_clean] = counts.get(g_clean, 0) + 1
    ranked = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
    return [g for g, _ in ranked[:top_n]]


def simplify_track(entry, order):
    item = entry.get('item') or entry.get('track') or {}
    album = item.get('album') or {}
    arts = item.get('artists') or []
    return {
        'position': order,
        'spotify_id': item.get('id'),
        'type': item.get('type'),
        'title': item.get('name') or '(brano non disponibile)',
        'artists': [a.get('name', '') for a in arts],
        'artist_ids': [a.get('id', '') for a in arts if a.get('id')],
        'album': album.get('name'),
        'album_id': album.get('id'),
        'album_release_date': album.get('release_date'),
        'duration_ms': item.get('duration_ms'),
        'isrc': (item.get('external_ids') or {}).get('isrc'),
        'spotify_url': (item.get('external_urls') or {}).get('spotify'),
        'album_images_urls': [im.get('url') for im in (album.get('images') or []) if im.get('url')],
        'local': bool(entry.get('is_local')),
    }


def connect_db(path):
    con = sqlite3.connect(path)
    con.execute('''CREATE TABLE IF NOT EXISTS playlists (
        spotify_id TEXT PRIMARY KEY, name TEXT, snapshot_id TEXT,
        tracks_json TEXT NOT NULL, updated_at TEXT NOT NULL)''')
    con.execute('''CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, spotify_id TEXT NOT NULL,
        kind TEXT NOT NULL, detected_at TEXT NOT NULL, payload_json TEXT NOT NULL)''')
    con.commit()
    return con


def record_playlist(con, playlist, tracks, genres=None):
    ident = playlist['id']
    snap = playlist.get('snapshot_id')
    old = con.execute('SELECT name,snapshot_id,tracks_json FROM playlists WHERE spotify_id=?', (ident,)).fetchone()
    data = json.dumps(tracks, sort_keys=True, ensure_ascii=False)
    if old is None:
        kind = 'inizializzata'
    elif json.loads(old[2]) != tracks or old[0] != playlist.get('name'):
        kind = 'modificata'
    else:
        kind = 'invariata'
    payload = {
        'spotify_id': ident,
        'name': playlist.get('name'),
        'description': str(playlist.get('description') or ''),
        'spotify_url': (playlist.get('external_urls') or {}).get('spotify'),
        'snapshot_id': snap,
        'detected_at': now(),
        'type': kind,
        'genres': genres or [],
        'tracks': tracks,
    }
    con.execute(
        '''INSERT INTO playlists(spotify_id,name,snapshot_id,tracks_json,updated_at) VALUES(?,?,?,?,?)
           ON CONFLICT(spotify_id) DO UPDATE SET name=excluded.name,snapshot_id=excluded.snapshot_id,
           tracks_json=excluded.tracks_json, updated_at=excluded.updated_at''',
        (ident, playlist.get('name'), snap, data, now()),
    )
    if kind != 'invariata':
        con.execute(
            'INSERT INTO events(spotify_id,kind,detected_at,payload_json) VALUES(?,?,?,?)',
            (ident, kind, now(), json.dumps(payload, ensure_ascii=False)),
        )
    con.commit()
    return kind, payload


def export_json(dst, payload):
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')


def scan():
    s = load_settings()
    token = access_token()
    me = request_json(API + '/me', token).get('id')
    if not me:
        raise RuntimeError('Impossibile identificare account Spotify.')
    dbdir = data_folder()
    artist_cache = load_artist_cache()
    cache_dirty = False
    con = connect_db(dbdir / 'playlist_bot.sqlite3')
    selected = []
    for p in pages(API + '/me/playlists?limit=50', token):
        if not p.get('public'):
            continue
        if s.get('only_owned', True) and (p.get('owner') or {}).get('id') != me:
            continue
        if not matches(p.get('name', ''), s.get('name_contains', [])):
            continue
        selected.append(p)
    print(f'Account Spotify verificato. Playlist Musicabbona rilevate: {len(selected)}')
    if not selected:
        print('Nessuna corrispondenza. Controlla i nomi in config.json e che le playlist appartengano a questo account.')
    for idx, p in enumerate(selected, 1):
        pid = p.get('id')
        if not pid:
            continue
        token = access_token()
        old = con.execute('SELECT name,snapshot_id FROM playlists WHERE spotify_id=?', (pid,)).fetchone()
        if old and old[1] == p.get('snapshot_id') and old[0] == p.get('name'):
            snapshot_path = dbdir / 'playlist' / (pid + '.json')
            existing_payload = None
            try:
                existing_payload = json.loads(snapshot_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                pass
            if isinstance(existing_payload, dict) and isinstance(existing_payload.get('tracks'), list):
                source_description = str(p.get('description') or '')
                if ('description' not in existing_payload or
                        str(existing_payload.get('description') or '') != source_description):
                    existing_payload['description'] = source_description
                    existing_payload['spotify_url'] = (p.get('external_urls') or {}).get('spotify')
                    existing_payload['snapshot_id'] = p.get('snapshot_id')
                    existing_payload['detected_at'] = now()
                    export_json(snapshot_path, existing_payload)
                    print(f'[{idx}/{len(selected)}] {p.get("name")}: descrizione aggiornata da Spotify')
                else:
                    print(f'[{idx}/{len(selected)}] {p.get("name")}: invariata')
                continue
        try:
            raw = list(pages(API + '/playlists/' + urllib.parse.quote(pid) + '/items?limit=50', token))
            tracks = [simplify_track(t, i + 1) for i, t in enumerate(raw)]
            all_anames = [aname for tr in tracks for aname in (tr.get('artists') or [])]
            if fetch_missing_artists_by_name(all_anames, artist_cache):
                cache_dirty = True
            genres = compute_playlist_genres(tracks, artist_cache)
            kind, payload = record_playlist(con, p, tracks, genres=genres)
            export_json(dbdir / 'playlist' / (pid + '.json'), payload)
            if kind == 'modificata':
                export_json(dbdir / 'da_elaborare' / (pid + '.json'), payload)
            print(f'[{idx}/{len(selected)}] {p.get("name")}: {kind} ({len(tracks)} brani)')
        except RuntimeError as e:
            print(f'[{idx}/{len(selected)}] Errore per {p.get("name")}: {e}')
    if cache_dirty:
        save_artist_cache(artist_cache)
    con.close()
    print('Stato salvato in: ' + str(dbdir))
    return 0


def enrich_existing():
    """Arricchisce i JSON locali in dati/playlist/ con generi e bio MusicBrainz senza chiamare Spotify."""
    dbdir = data_folder()
    pl_dir = dbdir / 'playlist'
    if not pl_dir.is_dir():
        raise RuntimeError(f'Cartella {pl_dir} non trovata.')
    artist_cache = load_artist_cache()
    files = sorted(pl_dir.glob('*.json'))
    print(f'Lettura di {len(files)} playlist locali...')

    all_artists = []
    loaded_payloads = []
    for fpath in files:
        payload = json.loads(fpath.read_text(encoding='utf-8'))
        loaded_payloads.append((fpath, payload))
        for tr in (payload.get('tracks') or []):
            for aname in (tr.get('artists') or []):
                if aname:
                    all_artists.append(aname)

    fetch_missing_artists_by_name(all_artists, artist_cache)

    for fpath, payload in loaded_payloads:
        tracks = payload.get('tracks') or []
        payload['genres'] = compute_playlist_genres(tracks, artist_cache)
        export_json(fpath, payload)

    print('Arricchimento MusicBrainz completato! Ora esegui aggiorna_archivio_web.py.')
    return 0


def demo():
    path = data_folder() / 'demo_playlist.sqlite3'
    con = connect_db(path)
    p = {'id': 'DEMO_7X7', 'name': '7x7 - prova', 'snapshot_id': 'a',
         'external_urls': {'spotify': 'https://open.spotify.com/playlist/demo'}}
    a = [{'position': 1, 'title': 'Traccia demo A', 'artists': ['Artista demo']},
         {'position': 2, 'title': 'Traccia demo B', 'artists': ['Artista demo']}]
    k, _ = record_playlist(con, p, a)
    print('Prima rilevazione (esempio inventato):', k)
    k, _ = record_playlist(con, p, a)
    print('Seconda rilevazione senza modifiche:', k)
    b = a + [{'position': 3, 'title': 'Traccia demo C', 'artists': ['Artista demo']}]
    p['snapshot_id'] = 'b'
    k, payload = record_playlist(con, p, b)
    print('Terza rilevazione con un brano aggiunto:', k)
    export_json(data_folder() / 'demo_risultato.json', payload)
    print('Esempio salvato in dati/demo_risultato.json')
    con.close()
    return 0


def main():
    print('Musicabbona Playlist Bot v0.2 - lettura Spotify, generi e rilevamento modifiche')
    cmd = sys.argv[1].strip().lower() if len(sys.argv) > 1 else ''
    funcs = {
        'configura': configure,
        'autorizza': authenticate,
        'controlla': scan,
        'arricchisci': enrich_existing,
        'demo': demo,
    }
    if cmd not in funcs:
        print('Uso: python musicabbona_bot.py configura|autorizza|controlla|arricchisci|demo')
        return 1
    try:
        return funcs[cmd]()
    except (RuntimeError, OSError, ValueError, sqlite3.Error) as e:
        print('ERRORE: ' + str(e))
        return 1


if __name__ == '__main__':
    sys.exit(main())
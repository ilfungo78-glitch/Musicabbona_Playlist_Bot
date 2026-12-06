#!/usr/bin/env python3
"""Musicabbona YouTube module 0.2: Google OAuth read-only and search preview.

Keeps all Google credentials and tokens on user's PC.
Never creates, modifies, deletes or publishes a YouTube playlist.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, parse_qs, quote
from urllib.request import Request, urlopen
import webbrowser

ROOT = Path(__file__).resolve().parent
CRED_FILE = ROOT / 'google_oauth_client.json'
DATA_DIR = Path(os.getenv('MUSICABBONA_DATA_DIR') or (ROOT / 'dati')).expanduser().resolve()
TOKEN_FILE = DATA_DIR / 'youtube_token.json'
CHANNEL_FILE = DATA_DIR / 'youtube_canale.json'
API_ROOT = 'https://www.googleapis.com/youtube/v3'
SCOPE = 'https://www.googleapis.com/auth/youtube.readonly'
AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'


def read_credentials():
    if not CRED_FILE.exists():
        raise RuntimeError('Manca google_oauth_client.json nella cartella del bot. Copia e rinomina il JSON scaricato da Google Cloud.')
    try:
        content = json.loads(CRED_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise RuntimeError('Il JSON delle credenziali Google non e leggibile.') from exc
    if 'installed' not in content:
        raise RuntimeError('Il client OAuth non e di tipo Desktop app. Ricrealo in Google Auth Platform.')
    c = content['installed']
    if not re.fullmatch(r'\d+-[a-zA-Z0-9_-]+\.apps\.googleusercontent\.com', c.get('client_id', '')):
        raise RuntimeError('Il Client ID nel JSON non sembra valido.')
    return c


def save_private(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic overwrite: no partial token file if the process is interrupted.
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def api_request(url: str, token: str, method='GET', form=None):
    if urlsplit(url).scheme != 'https' or urlsplit(url).netloc != 'www.googleapis.com':
        raise RuntimeError('URL Google API inatteso; richiesta rifiutata.')
    req = Request(url, method=method)
    req.add_header('Accept', 'application/json')
    req.add_header('Authorization', 'Bearer ' + token)
    if form is not None:
        req.data = json.dumps(form).encode('utf-8')
        req.add_header('Content-Type', 'application/json; charset=utf-8')
    return open_json(req)



def open_json(req: Request):
    try:
        with urlopen(req, timeout=35) as resp:
            raw = resp.read().decode('utf-8', errors='replace').strip()

            # Alcune risposte API possono essere vuote (es. HTTP 204).
            if not raw:
                return {}

            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                raise RuntimeError(
                    'Google API ha restituito una risposta non JSON: '
                    + raw[:300]
                ) from None

    except HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')[:600]
        raise RuntimeError(
            f'Google API HTTP {exc.code}: {body}'
        ) from None

    except URLError as exc:
        raise RuntimeError(
            f'Problema di connessione: {exc.reason}'
        ) from None


def token_exchange(credentials, params):
    data = {'client_id': credentials['client_id'], **params}
    # Desktop OAuth clients may use their Google-issued client_secret in the token exchange.
    if credentials.get('client_secret'):
        data['client_secret'] = credentials['client_secret']
    req = Request(TOKEN_URL, data=urlencode(data).encode('utf-8'))
    req.add_header('Content-Type', 'application/x-www-form-urlencoded')
    return open_json(req)


def channel_details(access_token: str):
    params = urlencode({'part': 'snippet', 'mine': 'true', 'maxResults': '50'})
    result = api_request(f'{API_ROOT}/channels?{params}', access_token)
    found = result.get('items') or []
    if not found:
        raise RuntimeError('Non e stato trovato alcun canale YouTube per questo accesso. Se gestisci un Brand Account, verifica quale account/canale hai selezionato nel browser.')
    return [{'id': item['id'], 'title': item.get('snippet', {}).get('title', ''),
             'url': 'https://www.youtube.com/channel/' + item['id']} for item in found]


def oauth_authorize():
    c = read_credentials()
    state = secrets.token_urlsafe(30)
    verifier = secrets.token_urlsafe(72)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).decode('ascii').rstrip('=')
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path != '/callback':
                self.send_error(404)
                return
            query = parse_qs(parsed.query)
            if query.get('state', [''])[0] != state:
                received['error'] = 'Stato OAuth errato: rifiutato per sicurezza.'
            elif 'error' in query:
                received['error'] = query['error'][0]
            elif 'code' in query:
                received['code'] = query['code'][0]
            else:
                received['error'] = 'Nessun codice OAuth ricevuto.'
            body = b'<html><meta charset="utf-8"><body><h2>Autorizzazione Google ricevuta</h2><p>Ora torna alla finestra di Musicabbona per verificare il canale YouTube.</p></body></html>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_):
            return

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        redirect = f'http://127.0.0.1:{server.server_port}/callback'
        params = {
            'client_id': c['client_id'], 'redirect_uri': redirect,
            'response_type': 'code', 'scope': SCOPE,
            'state': state, 'access_type': 'offline', 'prompt': 'consent',
            'code_challenge': challenge, 'code_challenge_method': 'S256'
        }
        url = AUTH_URL + '?' + urlencode(params)
        print('\nGoogle chiedera SOLO la lettura dei dati YouTube.')
        print('Seleziona il canale Musicabbona se hai piu canali, poi torna qui.')
        print('Se il browser non si apre, copia nel browser questo indirizzo:\n' + url)
        webbrowser.open(url)
        deadline = time.monotonic() + 300
        server.timeout = 3
        while not received and time.monotonic() < deadline:
            server.handle_request()

    if 'code' not in received:
        raise RuntimeError(received.get('error') or 'Nessuna autorizzazione ricevuta entro 5 minuti.')
    tok = token_exchange(c, {
        'grant_type': 'authorization_code', 'code': received['code'],
        'code_verifier': verifier, 'redirect_uri': redirect
    })
    if 'access_token' not in tok:
        raise RuntimeError('Google non ha restituito il token di accesso.')
    granted = tok.get('scope', SCOPE).split()
    if SCOPE not in granted:
        raise RuntimeError('Non e stato concesso il permesso YouTube in sola lettura.')
    channels = channel_details(tok['access_token'])
    print('\nCANALI restituiti da Google:')
    for ch in channels:
        print(f'- {ch["title"]} - {ch["url"]}')
    print('\nATTENZIONE: verifica di essere sul canale Musicabbona, non su quello personale.')
    print('Non verra creata o modificata alcuna playlist.')
    answer = input('Se il canale e quello corretto, scrivi CONFERMO: ').strip()
    if answer != 'CONFERMO':
        print('Collegamento annullato. Nessun nuovo token salvato.')
        return 1
    tok['expires_at'] = int(time.time()) + int(tok.get('expires_in', 3600)) - 90
    save_private(TOKEN_FILE, tok)
    save_private(CHANNEL_FILE, {'channels': channels, 'verified_at': datetime.now(timezone.utc).isoformat()})
    print('Collegamento YouTube verificato e salvato localmente.')
    print('Nessuna playlist YouTube modificata.')
    return 0


def access_token():
    c = read_credentials()
    if not TOKEN_FILE.exists():
        raise RuntimeError('YouTube non e autorizzato. Esegui AUTORIZZA_YOUTUBE.bat.')
    tok = json.loads(TOKEN_FILE.read_text(encoding='utf-8'))
    if time.time() < int(tok.get('expires_at', 0)):
        return tok['access_token']
    if not tok.get('refresh_token'):
        raise RuntimeError('Il token Google e scaduto e manca il refresh token. Riesegui AUTORIZZA_YOUTUBE.bat.')
    refreshed = token_exchange(c, {'grant_type':'refresh_token', 'refresh_token':tok['refresh_token']})
    tok.update(refreshed)
    tok['expires_at'] = int(time.time()) + int(tok.get('expires_in', 3600)) - 90
    save_private(TOKEN_FILE, tok)
    return tok['access_token']


def find_test_playlist():
    matches = []
    for folder in [DATA_DIR / 'playlist', DATA_DIR / 'da_elaborare']:
        if not folder.is_dir():
            continue
        for path in folder.glob('*.json'):
            try:
                row = json.loads(path.read_text(encoding='utf-8'))
            except (ValueError, OSError):
                continue
            if row.get('name','').strip().casefold() == 'musicabbona test' and row.get('tracks'):
                matches.append((path.stat().st_mtime, row))
    if not matches:
        raise RuntimeError('Playlist "Musicabbona test" non trovata nella cartella dati. Esegui CONTROLLA_PLAYLIST.bat.')
    return sorted(matches, reverse=True, key=lambda x:x[0])[0][1]


def candidates_for_track(token, track):
    artist = (track.get('artists') or [''])[0]
    query = ' '.join([artist, track.get('title') or '', 'official audio']).strip()
    params = urlencode({'part':'snippet', 'q':query, 'type':'video', 'maxResults': 5})
    result = api_request(f'{API_ROOT}/search?{params}', token)
    out = []
    for row in result.get('items', []):
        video_id = (row.get('id') or {}).get('videoId')
        if video_id:
            out.append({'video_id':video_id, 'title': (row.get('snippet') or {}).get('title',''),
                        'channel':(row.get('snippet') or {}).get('channelTitle',''),
                        'url':'https://www.youtube.com/watch?v=' + quote(video_id, safe='')})
    return out


def make_html(payload):
    lines = ['<!doctype html><html lang="it"><meta charset="utf-8">',
             '<title>Musicabbona - anteprima YouTube</title>',
             '<style>body{font:16px system-ui;max-width:920px;margin:40px auto;padding:0 18px;line-height:1.5}li{margin:8px 0}section{border:1px solid #ddd;padding:15px;margin:18px 0;border-radius:12px}small{color:#666}</style>',
             '<h1>Musicabbona - Anteprima YouTube</h1>',
             '<p>Solo risultati di ricerca. <strong>Nessuna playlist viene creata.</strong> Controlla versioni, artista, durata e video ufficiali prima di scegliere.</p>']
    for t in payload['tracks']:
        a = ', '.join(t['artists'])
        lines.append(f'<section><h2>{int(t["position"])}. {escape(t["title"])} — {escape(a)}</h2>')
        lines.append(f'<small>Album Spotify: {escape(t.get("album") or "-")}; ISRC: {escape(t.get("isrc") or "non presente")}</small><ol>')
        for c in t['candidates']:
            lines.append(f'<li><a href="{escape(c["url"],quote=True)}" target="_blank" rel="noopener noreferrer">{escape(c["title"])}</a> — {escape(c["channel"])}</li>')
        if not t['candidates']:
            lines.append('<li>Nessun risultato trovato</li>')
        lines.append('</ol></section>')
    return '\n'.join(lines + ['</html>'])


def preview():
    pl = find_test_playlist()
    tracks = pl.get('tracks') or []
    if len(tracks) > 7:
        raise RuntimeError('Anteprima limitata a 7 brani. Non e la piccola playlist di prova prevista.')
    token = access_token()
    result = {'source_spotify_id':pl['spotify_id'],'playlist_name':pl['name'],
              'created_at':datetime.now(timezone.utc).isoformat(), 'tracks':[]}
    print(f'Cerco su YouTube {len(tracks)} tracce dalla playlist: {pl["name"]}')
    for track in tracks:
        if track.get('local') or track.get('type') != 'track':
            print(f'  Salto elemento non musicale o locale: {track.get("title")}')
            continue
        candidates = candidates_for_track(token, track)
        row = {key:track.get(key) for key in ['position','spotify_id','title','artists','album','isrc','duration_ms']}
        row['candidates'] = candidates
        result['tracks'].append(row)
        print(f'  {track.get("title")}: {len(candidates)} risultati (da verificare manualmente)')
    save_private(DATA_DIR / 'youtube_anteprima_test.json', result)
    output = DATA_DIR / 'youtube_anteprima_test.html'
    output.write_text(make_html(result), encoding='utf-8')
    print('Anteprima HTML: ' + str(output))
    print('Nessuna playlist YouTube e stata creata o modificata.')
    webbrowser.open(output.resolve().as_uri())
    return 0


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else ''
    try:
        if command == 'autorizza':
            return oauth_authorize()
        if command == 'anteprima':
            return preview()
        print('Uso: python youtube_musicabbona.py autorizza|anteprima')
        return 1
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        print('ERRORE: ' + str(exc))
        return 1


if __name__ == '__main__':
    sys.exit(main())

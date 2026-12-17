#!/usr/bin/env python3
"""Musicabbona: selezione manuale e test YouTube PRIVATO.

Separato dal modulo di lettura. Non tocca Spotify. Pubblica soltanto dopo
conferma esplicita dell'utente, su un canale verificato.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
from html import unescape
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.parse import urlencode, parse_qs, urlsplit
import webbrowser

import youtube_musicabbona as yt

DATA = yt.DATA_DIR
PREVIEW = DATA / 'youtube_anteprima_test.json'
SELECTION = DATA / 'youtube_selezione_test.json'
WRITE_TOKEN = DATA / 'youtube_token_scrittura.json'
WRITE_CHANNEL = DATA / 'youtube_canale_scrittura.json'
PUBLISHED = DATA / 'youtube_playlist_privata_test.json'
WRITE_SCOPE = 'https://www.googleapis.com/auth/youtube.force-ssl'
VIDEO_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')


def expected_channel():
    if not yt.CHANNEL_FILE.exists():
        raise RuntimeError('Canale non verificato: esegui prima AUTORIZZA_YOUTUBE.bat e conferma Musicabbona.')
    data = json.loads(yt.CHANNEL_FILE.read_text(encoding='utf-8'))
    channels = data.get('channels', [])
    if len(channels) != 1 or not channels[0].get('id'):
        raise RuntimeError('Identita del canale ambiguo. Ri-autorizza in sola lettura il canale Musicabbona.')
    if 'musicabbona' not in channels[0].get('title', '').casefold():
        raise RuntimeError('Il canale verificato non si chiama Musicabbona. Non proseguire.')
    return channels[0]


def load_preview():
    if not PREVIEW.exists():
        raise RuntimeError('Manca dati\\youtube_anteprima_test.json: esegui ANTEPRIMA_YOUTUBE_TEST.bat.')
    data = json.loads(PREVIEW.read_text(encoding='utf-8'))
    if data.get('playlist_name', '').strip().casefold() != 'musicabbona test':
        raise RuntimeError('Per sicurezza questa versione accetta solo la playlist Musicabbona test.')
    tracks = data.get('tracks', [])
    if not 1 <= len(tracks) <= 7 or len({t.get('position') for t in tracks}) != len(tracks):
        raise RuntimeError('Il file anteprima non ha tra 1 e 7 tracce in posizioni distinte.')
    return data


def get_video_id(raw):
    raw = raw.strip()
    if VIDEO_RE.fullmatch(raw):
        return raw
    p = urlsplit(raw)
    if p.scheme != 'https':
        return None
    host = (p.hostname or '').casefold()
    value = None
    if host in ('youtube.com','www.youtube.com','m.youtube.com'):
        if p.path == '/watch':
            value = parse_qs(p.query).get('v', [''])[0]
        elif p.path.startswith(('/shorts/','/live/')):
            value = p.path.strip('/').split('/')[-1]
    elif host in ('youtu.be','www.youtu.be'):
        value = p.path.strip('/').split('/')[0]
    return value if value and VIDEO_RE.fullmatch(value) else None


def select():
    src = load_preview()
    print('\nSELEZIONE VIDEO: solo per la playlist Musicabbona test.\n')
    print('Scegli il numero del video, 0 per saltare oppure incolla un URL YouTube.')
    print('Apri e ascolta il candidato prima di confermare: il titolo NON garantisce la stessa registrazione.\n')
    result = {'source_spotify_id':src['source_spotify_id'], 'playlist_name':src['playlist_name'],
              'created_at':datetime.now(timezone.utc).isoformat(), 'tracks':[]}
    for t in sorted(src['tracks'], key=lambda row:row['position']):
        print('\n'+'-'*55)
        print(f"{t['position']}. {t['title']} — {', '.join(t['artists'])}")
        print(f"Spotify: {t.get('album','')} / {int(t.get('duration_ms',0)/1000)} secondi")
        for i, c in enumerate(t.get('candidates',[]),1):
            print(f"  {i}: {unescape(c['title'])} [{unescape(c['channel'])}]")
            print(f"     {c['url']}")
        while True:
            answer = input('Scelta [numero / 0 / URL]: ').strip()
            if answer == '0':
                chosen = {'video_id': None, 'video_title': '', 'video_channel': '', 'status':'saltata'}
                break
            if answer.isdecimal() and 1 <= int(answer) <= len(t.get('candidates',[])):
                c = t['candidates'][int(answer)-1]
                chosen = {'video_id':c['video_id'],'video_title':unescape(c['title']),
                          'video_channel':unescape(c['channel']), 'status':'selezionata'}
                break
            vid = get_video_id(answer)
            if vid:
                print('Link personalizzato registrato. Verifica di aver ascoltato la versione corretta.')
                chosen = {'video_id':vid,'video_title':'Video scelto manualmente',
                          'video_channel':'Da verificare','status':'selezionata'}
                break
            print('Valore non riconosciuto. Usa il numero, 0 o URL YouTube valido.')
        result['tracks'].append({
            'position':t['position'], 'spotify_id':t.get('spotify_id'), 'title':t['title'],
            'artists':t.get('artists',[]), 'duration_ms':t.get('duration_ms'), **chosen})
    selected = [t for t in result['tracks'] if t['video_id']]
    if not selected:
        print('Non hai selezionato alcun video. Nessun file salvato.')
        return 1
    yt.save_private(SELECTION, result)
    print('\nSelezione salvata in: ' + str(SELECTION))
    print(f'Video scelti: {len(selected)} / {len(result["tracks"])}')
    print('Non e stata creata alcuna playlist YouTube.')
    return 0


def save_write_token(t, channels):
    t['expires_at'] = int(time.time()) + int(t.get('expires_in', 3600)) - 90
    yt.save_private(WRITE_TOKEN, t)
    yt.save_private(WRITE_CHANNEL, {'channels':channels, 'verified_at':datetime.now(timezone.utc).isoformat()})


def authorize_write():
    exp = expected_channel()
    c = yt.read_credentials()
    state = secrets.token_urlsafe(30)
    verifier = secrets.token_urlsafe(72)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).decode('ascii').rstrip('=')
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            p = urlsplit(self.path)
            if p.path != '/callback':
                self.send_error(404); return
            q = parse_qs(p.query)
            if q.get('state',[''])[0] != state:
                received['error'] = 'Stato OAuth non valido'
            elif 'error' in q:
                received['error'] = q['error'][0]
            elif 'code' in q:
                received['code'] = q['code'][0]
            else:
                received['error'] = 'Codice OAuth mancante'
            body = '<html><meta charset="utf-8"><body><h2>Permesso Google ricevuto</h2><p>Torna alla finestra Musicabbona e verifica il canale prima di confermare.</p></body></html>'.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers(); self.wfile.write(body)
        def log_message(self, *_): pass

    print('\nATTENZIONE: Google chiedera un permesso piu ampio della sola lettura,')
    print('per gestire contenuti YouTube. Lo script crea solo una playlist PRIVATA e')
    print('aggiunge video, ma il permesso OAuth puo consentire anche altre operazioni.')
    print(f"Canale atteso: {exp['title']} ({exp['url']})")
    print('Se non vuoi concedere il permesso, interrompi ora con Ctrl+C.')
    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        redir = f'http://127.0.0.1:{server.server_port}/callback'
        params = {'client_id':c['client_id'], 'redirect_uri':redir,
                  'response_type':'code','scope':WRITE_SCOPE,'state':state,
                  'access_type':'offline','prompt':'consent', 'code_challenge':challenge,
                  'code_challenge_method':'S256'}
        url = yt.AUTH_URL + '?' + urlencode(params)
        print('Seleziona esplicitamente il canale Musicabbona.')
        print('Se il browser non si apre, copia questo link nel browser:\n'+url)
        webbrowser.open(url)
        limit = time.monotonic()+300
        server.timeout = 3
        while not received and time.monotonic()<limit:
            server.handle_request()
    if 'code' not in received:
        raise RuntimeError(received.get('error') or 'Autorizzazione non ricevuta.')
    tok = yt.token_exchange(c, {'grant_type':'authorization_code','code':received['code'],
                                'code_verifier':verifier,'redirect_uri':redir})
    scopes = tok.get('scope',WRITE_SCOPE).split()
    if WRITE_SCOPE not in scopes:
        raise RuntimeError('Permesso di scrittura YouTube non concesso.')
    channels = yt.channel_details(tok['access_token'])
    print('\nCanali autorizzati:')
    for ch in channels:
        print(f" - {ch['title']}: {ch['url']}")
    if len(channels) != 1 or channels[0]['id'] != exp['id']:
        raise RuntimeError('Canale diverso da Musicabbona. Token NON salvato; ri-autorizza scegliendo il canale corretto.')
    answer = input('Per confermare il canale atteso, scrivi CONFERMO MUSICABBONA: ').strip()
    if answer != 'CONFERMO MUSICABBONA':
        print('Operazione annullata. Nessun token di scrittura salvato.'); return 1
    save_write_token(tok, channels)
    print('Accesso YouTube verificato e salvato sul PC. Nessuna playlist creata.')
    return 0


def write_access_token():
    if not WRITE_TOKEN.exists():
        raise RuntimeError('Manca autorizzazione di scrittura: esegui AUTORIZZA_SCRITTURA_YOUTUBE.bat.')
    tok = json.loads(WRITE_TOKEN.read_text(encoding='utf-8'))
    if time.time() < tok.get('expires_at', 0):
        return tok['access_token']
    if not tok.get('refresh_token'):
        raise RuntimeError('Il permesso e scaduto. Riesegui AUTORIZZA_SCRITTURA_YOUTUBE.bat.')
    new = yt.token_exchange(yt.read_credentials(), {
        'grant_type':'refresh_token','refresh_token':tok['refresh_token']})
    tok.update(new)
    tok['expires_at'] = int(time.time()) + int(tok.get('expires_in',3600)) - 90
    yt.save_private(WRITE_TOKEN, tok)
    return tok['access_token']


def validate_selection():
    src = load_preview()
    if not SELECTION.exists():
        raise RuntimeError('Prima devi scegliere i video con SELEZIONA_VIDEO_YOUTUBE_TEST.bat.')
    sel = json.loads(SELECTION.read_text(encoding='utf-8'))
    if sel.get('source_spotify_id') != src.get('source_spotify_id'):
        raise RuntimeError('Selezione riferita a una playlist Spotify diversa.')
    mapping = {t['position']:t for t in src['tracks']}
    if len(sel.get('tracks',[])) != len(mapping):
        raise RuntimeError('La selezione contiene un numero diverso di tracce.')
    if len(set(t.get('position') for t in sel['tracks'])) != len(mapping):
        raise RuntimeError('Posizioni duplicate o mancanti nella selezione.')
    for t in sel['tracks']:
        orig = mapping.get(t.get('position'))
        if not orig or orig.get('spotify_id') != t.get('spotify_id'):
            raise RuntimeError('La selezione non corrisponde alla playlist corrente.')
        if t.get('video_id') and not VIDEO_RE.fullmatch(t['video_id']):
            raise RuntimeError('ID YouTube non valido nella selezione.')
    return sel


def yt_request(path, token, method='GET', payload=None, params=None):
    url = yt.API_ROOT + path + ('?' + urlencode(params) if params else '')
    return yt.api_request(url, token, method=method, form=payload)


def public_video_details(token, ids):
    return yt_request('/videos', token, params={'part':'snippet,contentDetails', 'id':','.join(ids)})


def known_video_ids(token, playlist_id):
    ids = set()
    page = None
    while True:
        query = {'part':'snippet','playlistId':playlist_id,'maxResults':50}
        if page: query['pageToken']=page
        res = yt_request('/playlistItems', token, params=query)
        for i in res.get('items',[]):
            vid = (i.get('snippet') or {}).get('resourceId',{}).get('videoId')
            if vid: ids.add(vid)
        page = res.get('nextPageToken')
        if not page: break
    return ids


def publish_private():
    exp = expected_channel()
    sel = validate_selection()
    to_add = [t for t in sorted(sel['tracks'],key=lambda t:t['position']) if t.get('video_id')]
    skipped = [t for t in sel['tracks'] if not t.get('video_id')]
    if not to_add:
        raise RuntimeError('Nessun video selezionato.')
    print('\nANTEPRIMA - Non e ancora stato scritto nulla su YouTube')
    for t in to_add:
        print(f"  {t['position']}. {t['title']} => {t['video_id']} ({t.get('video_title', 'titolo non presente')})")
    if skipped:
        print('\nATTENZIONE: brani che mancheranno dalla playlist YouTube:')
        for t in skipped: print(f"  {t['position']}. {t['title']}")
    if PUBLISHED.exists():
        status = json.loads(PUBLISHED.read_text(encoding='utf-8'))
        if status.get('source_spotify_id') != sel['source_spotify_id']:
            raise RuntimeError('Esiste gia una pubblicazione test per una playlist diversa.')
        print('\nTrovata playlist YouTube gia creata: '+status['youtube_playlist_id'])
        print('Il bot controllera i video gia presenti per evitare doppioni.')
    else:
        print('\nUna nuova playlist PRIVATA verra creata solo sul canale: '+exp['title'])
    print('Selezione finale sotto il tuo controllo. L\'app richiede permesso di gestione YouTube.')
    if input('Scrivi CREA PRIVATA per procedere: ').strip() != 'CREA PRIVATA':
        print('Annullato: nessuna modifica.'); return 1
    token = write_access_token()
    channels = yt.channel_details(token)
    if len(channels)!=1 or channels[0]['id'] != exp['id']:
        raise RuntimeError('Il token di scrittura non e collegato al canale Musicabbona verificato. Stop.')
    videos = public_video_details(token, list(dict.fromkeys(t['video_id'] for t in to_add)))
    found = {v['id'] for v in videos.get('items',[])}
    missing = [t['video_id'] for t in to_add if t['video_id'] not in found]
    if missing:
        raise RuntimeError('Uno o piu video non sono accessibili su YouTube: '+', '.join(missing)+'. Nessuna modifica effettuata.')
    if PUBLISHED.exists():
        state = json.loads(PUBLISHED.read_text(encoding='utf-8'))
    else:
        r = yt_request('/playlists',token,method='POST',params={'part':'snippet,status'},payload={
            'snippet':{'title':'Musicabbona test — prova bot Spotify',
                       'description':'Playlist di prova privata creata dal bot Musicabbona. Origine: Spotify.'},
            'status':{'privacyStatus':'private'}})
        if not r.get('id'):
            raise RuntimeError('YouTube non ha restituito un ID playlist. Controlla il tuo canale.')
        state = {'source_spotify_id':sel['source_spotify_id'], 'youtube_playlist_id':r['id'],
                 'youtube_channel_id':exp['id'], 'created_at':datetime.now(timezone.utc).isoformat()}
        yt.save_private(PUBLISHED, state)
        print('Playlist privata creata: https://www.youtube.com/playlist?list='+r['id'])
    current = known_video_ids(token, state['youtube_playlist_id'])
    for t in to_add:
        if t['video_id'] in current:
            print(f"Gia presente: {t['title']}. Salto."); continue
        yt_request('/playlistItems', token, method='POST', params={'part':'snippet'}, payload={
            'snippet':{'playlistId':state['youtube_playlist_id'],
                       'resourceId':{'kind':'youtube#video','videoId':t['video_id']}}})
        current.add(t['video_id'])
        print(f"Aggiunto: {t['title']}")
    print('\nPlaylist YouTube PRIVATA: https://www.youtube.com/playlist?list='+state['youtube_playlist_id'])
    print('Nessuna playlist Spotify e stata modificata.')
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if not argv: raise RuntimeError('Specificare scegli, autorizza-scrittura oppure pubblica-privata.')
        if argv[0]=='scegli': return select()
        if argv[0]=='autorizza-scrittura': return authorize_write()
        if argv[0]=='pubblica-privata': return publish_private()
        raise RuntimeError('Comando sconosciuto: '+argv[0])
    except (RuntimeError, OSError, KeyError, ValueError) as exc:
        print('ERRORE: '+str(exc))
        return 1

if __name__=='__main__':
    sys.exit(main())

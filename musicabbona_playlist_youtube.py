#!/usr/bin/env python3
"""Gestore automatico generico Spotify -> YouTube per le playlist Musicabbona.

Chiede il nome della playlist Spotify, sceglie automaticamente le corrispondenze
affidabili, chiede aiuto solo per i brani incerti e crea/aggiorna la playlist
YouTube sul canale configurato. Usa i moduli e le autorizzazioni già esistenti.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from html import escape
import json
from pathlib import Path
import re
import sys
import webbrowser
import unicodedata
from urllib.parse import urlencode, quote

import youtube_musicabbona as yt
import youtube_crea_test as publisher

PLAYLIST_NAME = ''
DATA = yt.DATA_DIR
PREVIEW = DATA / 'youtube_anteprima_playlist.json'
PREVIEW_HTML = DATA / 'youtube_anteprima_playlist.html'
SELECTION = DATA / 'youtube_selezione_playlist.json'
STATE = DATA / 'youtube_playlist_playlist.json'
AUTO_MODE = False
VIDEO_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')


def playlist_slug(name):
    normalized = normalize_search_text(name)
    return re.sub(r'\s+', '_', normalized).strip('_')[:80] or 'playlist'


def configure_playlist(name, spotify_id=None):
    """Set per-playlist paths; reuse a state file already linked to this Spotify ID."""
    global PLAYLIST_NAME, PREVIEW, PREVIEW_HTML, SELECTION, STATE
    PLAYLIST_NAME = str(name or '').strip()
    if not PLAYLIST_NAME:
        raise RuntimeError('Il nome della playlist non puo essere vuoto.')
    DATA.mkdir(parents=True, exist_ok=True)
    slug = playlist_slug(PLAYLIST_NAME)
    existing_states = []
    if spotify_id:
        for path in DATA.glob('youtube_playlist_*.json'):
            try:
                state_row = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if state_row.get('source_spotify_id') == spotify_id and state_row.get('youtube_playlist_id'):
                existing_states.append(path)
        if len(existing_states) > 1:
            raise RuntimeError('Esistono piu file di stato YouTube collegati a questa playlist Spotify. Non modifico nulla finche non vengono controllati.')
    if existing_states:
        STATE = existing_states[0]
        prefix = 'youtube_playlist_'
        slug = STATE.stem[len(prefix):] if STATE.stem.startswith(prefix) else slug
    else:
        STATE = DATA / f'youtube_playlist_{slug}.json'
    PREVIEW = DATA / f'youtube_anteprima_{slug}.json'
    PREVIEW_HTML = DATA / f'youtube_anteprima_{slug}.html'
    SELECTION = DATA / f'youtube_selezione_{slug}.json'



def read_json(path: Path, purpose: str):
    if not path.exists():
        raise RuntimeError(f'Manca {path.name} ({purpose}).')
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f'Il file {path.name} non e leggibile o contiene JSON non valido.') from exc


def normalize_search_text(value):
    value = unicodedata.normalize('NFKD', str(value or '').casefold())
    value = ''.join(ch for ch in value if not unicodedata.combining(ch))
    return re.sub(r'[^a-z0-9]+', ' ', value).strip()


def youtube_search_url(track):
    artist = ', '.join(track.get('artists') or [])
    title = str(track.get('title') or '').strip().replace('"', ' ')
    query = f'"{title}" {artist}'.strip()
    return 'https://www.youtube.com/results?search_query=' + quote(query, safe='')


AUTO_THRESHOLD = 76
MAX_VISIBLE_CANDIDATES = 3


def contains_phrase(text, phrase):
    text = f' {normalize_search_text(text)} '
    phrase = normalize_search_text(phrase)
    return bool(phrase) and f' {phrase} ' in text


def parse_youtube_duration_ms(value):
    """Convert a YouTube ISO-8601 duration (PT3M42S) to milliseconds."""
    match = re.fullmatch(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', str(value or ''))
    if not match:
        return None
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return ((hours * 3600) + (minutes * 60) + seconds) * 1000


def enrich_candidates_with_details(token, candidates):
    """Fetch durations for the search results in one low-cost videos.list call."""
    ids = [row.get('video_id') for row in candidates if row.get('video_id')]
    if not ids:
        return candidates
    params = urlencode({'part': 'snippet,contentDetails', 'id': ','.join(ids)})
    try:
        result = yt.api_request(f'{yt.API_ROOT}/videos?{params}', token)
    except Exception:
        # Duration improves confidence but is optional; do not discard usable search results.
        return candidates
    details = {row.get('id'): row for row in result.get('items', []) if row.get('id')}
    for candidate in candidates:
        detail = details.get(candidate.get('video_id'))
        if not detail:
            continue
        snippet = detail.get('snippet') or {}
        content = detail.get('contentDetails') or {}
        duration_ms = parse_youtube_duration_ms(content.get('duration'))
        if duration_ms is not None:
            candidate['duration_ms'] = duration_ms
        if snippet.get('description'):
            candidate['description'] = str(snippet.get('description'))[:1200]
        if snippet.get('channelId'):
            candidate['channel_id'] = snippet.get('channelId')
    return candidates


def candidate_relevance(track, candidate):
    """Score candidate title, artist, provenance cues, version and duration."""
    title = normalize_search_text(track.get('title'))
    title_tokens = title.split()
    video_title = normalize_search_text(candidate.get('title'))
    video_channel = normalize_search_text(candidate.get('channel'))
    video_description = normalize_search_text(candidate.get('description'))
    artists = [normalize_search_text(a) for a in (track.get('artists') or []) if normalize_search_text(a)]
    primary_artist = artists[0] if artists else ''

    exact_title = bool(title and contains_phrase(video_title, title))
    video_tokens = set(video_title.split())
    all_title_words = bool(title_tokens) and all(token in video_tokens for token in title_tokens)
    title_match = exact_title or all_title_words

    primary_in_title = contains_phrase(video_title, primary_artist)
    any_artist_in_title = any(contains_phrase(video_title, artist) for artist in artists)
    primary_in_channel = contains_phrase(video_channel, primary_artist)
    any_artist_in_channel = any(contains_phrase(video_channel, artist) for artist in artists)
    primary_in_description = contains_phrase(video_description, primary_artist)
    any_artist_in_description = any(contains_phrase(video_description, artist) for artist in artists)
    artist_match = any((primary_in_title, any_artist_in_title, primary_in_channel,
                        any_artist_in_channel, primary_in_description, any_artist_in_description))

    score = 36 if exact_title else (23 if all_title_words else 0)
    if primary_in_title:
        score += 27
    elif any_artist_in_title:
        score += 21
    elif primary_in_channel:
        score += 18
    elif any_artist_in_channel:
        score += 14
    elif primary_in_description:
        score += 10
    elif any_artist_in_description:
        score += 8
    if exact_title and any_artist_in_title:
        score += 5

    official_title = any(contains_phrase(video_title, phrase) for phrase in (
        'official audio', 'official video', 'official music video', 'lyric video',
        'lyrics video', 'official visualizer', 'visualizer'
    ))
    official_channel = any(word in video_channel.split() for word in ('official', 'vevo', 'topic'))
    credited_upload = ('provided to youtube by' in video_description or
                       'auto generated by youtube' in video_description or
                       'auto-generated by youtube' in str(candidate.get('description') or '').casefold() or
                       '℗' in str(candidate.get('description') or '') or
                       '©' in str(candidate.get('description') or ''))
    official_signal = bool(official_title or official_channel or credited_upload)
    if official_title:
        score += 8
    if official_channel:
        score += 10
    if credited_upload:
        score += 10

    album = normalize_search_text(track.get('album'))
    if len(album.split()) >= 2 and (contains_phrase(video_title, album) or contains_phrase(video_description, album)):
        score += 6

    duration_score = 0
    source_duration = int(track.get('duration_ms') or 0)
    video_duration = int(candidate.get('duration_ms') or 0)
    if source_duration > 0 and video_duration > 0:
        delta = abs(video_duration - source_duration)
        ratio = delta / source_duration
        if delta <= 8000 or ratio <= 0.05:
            duration_score = 18
        elif delta <= 15000 or ratio <= 0.10:
            duration_score = 13
        elif delta <= 30000 or ratio <= 0.18:
            duration_score = 7
        elif ratio >= 0.35:
            duration_score = -10
        score += duration_score

    source_title = normalize_search_text(track.get('title'))
    strong_mismatch_markers = (
        'live', 'remix', 'cover', 'karaoke', 'instrumental', 'acoustic',
        'slowed', 'sped up', 'nightcore', '8d audio', 'bass boosted',
        'tribute', 'reaction', 'tutorial', 'shorts', 'fan made', 'fanmade'
    )
    moderate_mismatch_markers = ('demo', 'radio edit', 'remaster', 'remastered')
    mismatches = []
    penalty = 0
    for marker in strong_mismatch_markers:
        if contains_phrase(video_title, marker) and not contains_phrase(source_title, marker):
            mismatches.append(marker)
            penalty -= 24
    for marker in moderate_mismatch_markers:
        if contains_phrase(video_title, marker) and not contains_phrase(source_title, marker):
            mismatches.append(marker)
            penalty -= 7 if marker in ('remaster', 'remastered') else 15
    # Multiple version flags should not make the score arbitrarily negative.
    penalty = max(penalty, -36)
    score = max(0, min(100, score + penalty))

    accepted = title_match and (artist_match or len(title_tokens) >= 3)
    if exact_title and any_artist_in_title:
        label = 'titolo esatto e artista nel titolo'
    elif exact_title and artist_match:
        label = 'titolo esatto e artista riscontrato'
    elif exact_title:
        label = 'titolo esatto; artista da verificare'
    elif all_title_words and artist_match:
        label = 'parole del titolo e artista corrispondono'
    else:
        label = 'corrispondenza parziale'
    if mismatches:
        label += '; versione diversa possibile: ' + ', '.join(mismatches)

    trusted_signal = bool(official_signal or primary_in_channel or any_artist_in_channel)
    metadata = {
        'title_match': bool(title_match),
        'artist_match': bool(artist_match),
        'primary_artist_in_title': bool(primary_in_title),
        'version_mismatch': bool(mismatches),
        'version_flags': mismatches,
        'official_signal': official_signal,
        'trusted_signal': trusted_signal,
        'duration_score': duration_score,
    }
    return accepted, score, label, metadata


def automatic_choice(track, candidates):
    """Return a safe high-confidence match, or None for human review."""
    eligible = [row for row in candidates
                if int(row.get('match_score') or 0) >= AUTO_THRESHOLD
                and row.get('title_match') and row.get('artist_match')
                and not row.get('version_mismatch')
                and (row.get('trusted_signal') or int(row.get('duration_score') or 0) >= 7
                     or row.get('primary_artist_in_title'))]
    if not eligible:
        return None
    eligible.sort(key=lambda row: (
        int(row.get('match_score') or 0),
        bool(row.get('official_signal')),
        int(row.get('duration_score') or 0),
    ), reverse=True)
    best = eligible[0]
    return {
        'video_id': best['video_id'],
        'video_title': best.get('title', ''),
        'video_channel': best.get('channel', ''),
        'status': 'selezionata',
        'selection_method': 'automatico',
        'confidence_score': int(best.get('match_score') or 0),
    }


def candidates_for_track(track_token, track):
    """Search once per track, score candidates, and return at most three."""
    artists = track.get('artists') or []
    artist = ', '.join(artists)
    title = str(track.get('title') or '').strip().replace('"', ' ')
    if not title or not artist:
        return []
    query = f'"{title}" {artist}'.strip()
    params = urlencode({'part': 'snippet', 'q': query, 'type': 'video', 'maxResults': 10})
    result = yt.api_request(f'{yt.API_ROOT}/search?{params}', track_token)
    candidates = []
    seen = set()
    for row in result.get('items', []):
        video_id = (row.get('id') or {}).get('videoId')
        if not video_id or video_id in seen:
            continue
        seen.add(video_id)
        snippet = row.get('snippet') or {}
        candidates.append({
            'video_id': video_id,
            'title': snippet.get('title', ''),
            'channel': snippet.get('channelTitle', ''),
            'description': str(snippet.get('description') or '')[:1200],
            'url': 'https://www.youtube.com/watch?v=' + quote(video_id, safe=''),
        })
    enrich_candidates_with_details(track_token, candidates)
    scored = []
    for candidate in candidates:
        accepted, score, label, metadata = candidate_relevance(track, candidate)
        if not accepted:
            continue
        candidate['match_score'] = score
        candidate['match_label'] = label
        candidate.update(metadata)
        candidate['confidence'] = 'alta' if score >= AUTO_THRESHOLD and candidate.get('artist_match') and not candidate.get('version_mismatch') else ('media' if score >= 50 else 'bassa')
        scored.append(candidate)
    scored.sort(key=lambda row: (
        int(row.get('match_score') or 0),
        bool(row.get('official_signal')),
        int(row.get('duration_score') or 0),
    ), reverse=True)
    return scored[:MAX_VISIBLE_CANDIDATES]

def find_source_playlist():
    folder = DATA / 'playlist'
    if not folder.is_dir():
        raise RuntimeError('Non trovo i dati Spotify. Esegui prima CONTROLLA_PLAYLIST.bat.')
    matches = []
    for path in folder.glob('*.json'):
        try:
            row = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if str(row.get('name') or '').strip().casefold() == PLAYLIST_NAME.casefold():
            if row.get('spotify_id') and isinstance(row.get('tracks'), list):
                matches.append(row)
    if not matches:
        raise RuntimeError(f'Playlist Spotify "{PLAYLIST_NAME}" non trovata. Esegui CONTROLLA_PLAYLIST.bat e verifica il nome esatto.')
    ids = {row.get('spotify_id') for row in matches}
    if len(ids) != 1:
        details = ', '.join(str(row.get('spotify_id')) for row in matches)
        raise RuntimeError(f'Esistono piu playlist Spotify chiamate "{PLAYLIST_NAME}" ({details}). Nessuna operazione eseguita: serve scegliere l ID corretto.')
    return matches[0]


def ordered_tracks(playlist):
    tracks = playlist.get('tracks') or []
    if not tracks:
        raise RuntimeError(f'La playlist Spotify "{PLAYLIST_NAME}" risulta vuota.')
    tracks = sorted(tracks, key=lambda row: row.get('position', 0))
    seen = set()
    for row in tracks:
        title = row.get('title') or '(brano senza titolo)'
        if row.get('local') or row.get('type') != 'track':
            raise RuntimeError(f'La playlist contiene un elemento locale/non musicale non gestito: {title}. Nessuna modifica effettuata.')
        sid = row.get('spotify_id')
        if not sid or sid in seen:
            raise RuntimeError(f'ID Spotify mancante o duplicato per "{title}". Nessuna modifica effettuata.')
        seen.add(sid)
    return tracks


def make_html(payload):
    lines = [
        '<!doctype html><html lang="it"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f'<title>{escape(PLAYLIST_NAME)}, anteprima YouTube</title>',
        '<style>body{font:16px system-ui;max-width:960px;margin:36px auto;padding:0 18px;line-height:1.5}li{margin:8px 0}section{border:1px solid #ddd;padding:14px;margin:16px 0;border-radius:10px}.auto{color:#176b35}.review{color:#8a4b00}small{color:#555}</style>',
        f'<h1>{escape(PLAYLIST_NAME)} — anteprima YouTube</h1>',
        '<p>Il programma propone una scelta automatica solo quando il punteggio è sufficientemente alto. Negli altri casi mostra al massimo tre candidati da verificare. Questa pagina non crea e non modifica playlist.</p>',
        f'<p>Brani analizzati: <strong>{len(payload["tracks"])} di {int(payload.get("total_tracks") or len(payload["tracks"]))}</strong></p>'
    ]
    if payload.get('search_complete') is not True:
        lines.append('<p class="review"><strong>RICERCA INCOMPLETA:</strong> la procedura si e interrotta. I risultati gia salvati possono essere riutilizzati al prossimo avvio.</p>')
    auto_count = sum(1 for track in payload['tracks'] if track.get('auto_choice'))
    cached_count = sum(1 for track in payload['tracks'] if track.get('cached_choice'))
    lines.append(f'<p><strong>Scelte automatiche proposte:</strong> {auto_count}; <strong>scelte salvate:</strong> {cached_count}; <strong>da verificare:</strong> {len(payload["tracks"]) - auto_count - cached_count}</p>')
    for track in payload['tracks']:
        artist = ', '.join(track.get('artists') or [])
        lines.append(f'<section><h2>{int(track.get("position", 0))}. {escape(track.get("title") or "(senza titolo)")} — {escape(artist)}</h2>')
        lines.append(f'<small>Album Spotify: {escape(track.get("album") or "-")}; durata: {int(track.get("duration_ms") or 0)//1000} s; ISRC: {escape(track.get("isrc") or "non presente")}</small>')
        auto = track.get('auto_choice')
        cached = track.get('cached_choice')
        if auto or cached:
            choice = auto or cached
            url = 'https://www.youtube.com/watch?v=' + quote(str(choice.get('video_id') or ''), safe='')
            if auto:
                label = f'SCELTA AUTOMATICA — {int(auto.get("confidence_score") or 0)}/100:'
            else:
                label = 'SCELTA SALVATA:'
            lines.append(f'<p class="auto"><strong>{label}</strong> <a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(choice.get("video_title") or "Video YouTube")}</a> — {escape(choice.get("video_channel") or "canale non indicato")}</p>')
        else:
            lines.append('<p class="review"><strong>DA VERIFICARE:</strong> il programma non ha trovato una corrispondenza abbastanza sicura.</p>')
        search_url = track.get('youtube_search_url') or ''
        if search_url:
            lines.append(f'<p><a href="{escape(search_url, quote=True)}" target="_blank" rel="noopener noreferrer">Apri la ricerca completa su YouTube</a></p>')
        lines.append('<ol>')
        for candidate in track.get('candidates', []):
            match_label = candidate.get('match_label') or 'da verificare'
            marker = ' — <strong>SCELTA AUTOMATICA</strong>' if auto and candidate.get('video_id') == auto.get('video_id') else ''
            score = int(candidate.get('match_score') or 0)
            lines.append(f'<li><a href="{escape(candidate["url"], quote=True)}" target="_blank" rel="noopener noreferrer">{escape(candidate.get("title") or "Video YouTube")}</a> — {escape(candidate.get("channel") or "canale non indicato")} <em>({score}/100; {escape(match_label)})</em>{marker}</li>')
        if not track.get('candidates') and not auto and not cached:
            lines.append('<li>Nessun candidato convincente. Nella selezione puoi saltare il brano oppure incollare un URL corretto trovato manualmente.</li>')
        lines.append('</ol></section>')
    return '\n'.join(lines + ['</html>'])

def save_preview_files(payload):
    """Save a checkpoint after every completed track, so quota/network errors are resumable."""
    yt.save_private(PREVIEW, payload)
    PREVIEW_HTML.parent.mkdir(parents=True, exist_ok=True)
    PREVIEW_HTML.write_text(make_html(payload), encoding='utf-8')


def same_track_metadata(saved, track):
    return (
        normalize_search_text(saved.get('title')) == normalize_search_text(track.get('title'))
        and normalize_search_text(', '.join(saved.get('artists') or []))
        == normalize_search_text(', '.join(track.get('artists') or []))
    )


def preview():
    playlist = find_source_playlist()
    tracks = ordered_tracks(playlist)
    print(f'Playlist Spotify riconosciuta: {playlist["name"]}')
    print(f'Brani totali: {len(tracks)}')
    print('Il programma salva ogni risultato completato e riprende da li se la quota giornaliera si esaurisce.')
    print('Una nuova ricerca YouTube e necessaria solo per i brani senza risultati salvati o scelta valida.')
    if not AUTO_MODE:
        if input('Per avviare la ricerca, scrivi CERCA VIDEO MUSICABBONA 01 2018: ').strip() != 'CERCA VIDEO MUSICABBONA 01 2018':
            print('Annullato. Nessuna playlist YouTube creata o modificata.')
            return 1
    token = yt.access_token()
    result = {
        'source_spotify_id': playlist['spotify_id'],
        'playlist_name': playlist['name'],
        'source_snapshot_id': playlist.get('snapshot_id'),
        'spotify_url': playlist.get('spotify_url'),
        'created_at': datetime.now(timezone.utc).isoformat(),
        'total_tracks': len(tracks),
        'completed_count': 0,
        'search_complete': False,
        'tracks': [],
    }

    cached_selection = {}
    if SELECTION.exists():
        try:
            old_selection = json.loads(SELECTION.read_text(encoding='utf-8'))
            if old_selection.get('source_spotify_id') == playlist.get('spotify_id'):
                for saved_row in old_selection.get('tracks', []):
                    sid = saved_row.get('spotify_id')
                    if (sid and saved_row.get('status') == 'selezionata'
                            and VIDEO_RE.fullmatch(str(saved_row.get('video_id') or ''))):
                        cached_selection[sid] = saved_row
        except (OSError, ValueError):
            cached_selection = {}

    # Reuse completed searches from a previous run only if the source playlist snapshot is unchanged.
    cached_preview_rows = {}
    if PREVIEW.exists():
        try:
            old_preview = json.loads(PREVIEW.read_text(encoding='utf-8'))
            if (old_preview.get('source_spotify_id') == playlist.get('spotify_id')
                    and old_preview.get('source_snapshot_id') == playlist.get('snapshot_id')):
                old_rows = old_preview.get('tracks', [])
                current_ids = {row.get('spotify_id') for row in tracks}
                old_ids = {row.get('spotify_id') for row in old_rows}
                old_preview_complete = old_preview.get('search_complete') is True or current_ids.issubset(old_ids)
                for old_row in old_rows:
                    if old_row.get('spotify_id') and (old_row.get('search_completed') is True or old_preview_complete):
                        cached_preview_rows[old_row['spotify_id']] = old_row
        except (OSError, ValueError):
            cached_preview_rows = {}

    searches_needed = 0
    for track in tracks:
        sid = track.get('spotify_id')
        saved = cached_selection.get(sid)
        old_row = cached_preview_rows.get(sid)
        if saved and same_track_metadata(saved, track):
            continue
        if old_row and same_track_metadata(old_row, track):
            continue
        searches_needed += 1
    print(f'Nuove ricerche necessarie: {searches_needed}; risultati/decisioni riutilizzabili: {len(tracks) - searches_needed}.')

    for index, track in enumerate(tracks, 1):
        print(f'[{index}/{len(tracks)}] Controllo: {track.get("title")} — {", ".join(track.get("artists") or [])}')
        sid = track.get('spotify_id')
        saved = cached_selection.get(sid)
        old_row = cached_preview_rows.get(sid)
        if saved and same_track_metadata(saved, track):
            candidates = []
            auto = None
            cached_choice = {key: saved.get(key) for key in ['video_id', 'video_title', 'video_channel', 'status', 'selection_method', 'confidence_score']}
            print(f'    Riutilizzo la scelta gia salvata: {cached_choice.get("video_title") or cached_choice.get("video_id")}')
        elif old_row and same_track_metadata(old_row, track):
            candidates = old_row.get('candidates') or []
            auto = old_row.get('auto_choice')
            cached_choice = old_row.get('cached_choice')
            print('    Riutilizzo i risultati della ricerca gia salvati; nessuna nuova query YouTube.')
        else:
            try:
                candidates = candidates_for_track(token, track)
            except Exception as exc:
                result['completed_count'] = len(result['tracks'])
                save_preview_files(result)
                error_text = str(exc)
                lowered = error_text.casefold()
                print(f'\nRicerca interrotta al brano {index}/{len(tracks)}. Risultati precedenti salvati: {len(result["tracks"])}/{len(tracks)}.')
                if ('http 429' in lowered and ('quota' in lowered or 'resource_exhausted' in lowered)) or 'search queries per day' in lowered:
                    raise RuntimeError('Quota giornaliera di ricerca YouTube esaurita. I risultati gia completati sono stati salvati: non cancellare i file nella cartella dati. Attendi il reset della quota e riavvia lo stesso gestore: riprendera dai brani ancora da cercare.') from exc
                raise
            auto = automatic_choice(track, candidates)
            cached_choice = None
            if auto:
                print(f'    Scelta automatica proposta: {auto.get("video_title")} ({auto.get("confidence_score")}/100)')
            elif candidates:
                print(f'    Da verificare: mostro {len(candidates)} candidati al massimo.')
            else:
                print('    Nessuna corrispondenza convincente; verra richiesta una decisione manuale.')
        row = {key: track.get(key) for key in ['position', 'spotify_id', 'title', 'artists', 'album', 'isrc', 'duration_ms', 'type', 'local']}
        row['youtube_search_url'] = youtube_search_url(track)
        row['candidates'] = candidates
        row['auto_choice'] = auto
        row['cached_choice'] = cached_choice
        row['search_completed'] = True
        result['tracks'].append(row)
        result['completed_count'] = len(result['tracks'])
        # Checkpoint each processed track. If a later API call fails, this progress survives.
        save_preview_files(result)

    result['search_complete'] = True
    result['completed_count'] = len(result['tracks'])
    save_preview_files(result)
    auto_count = sum(1 for row in result['tracks'] if row.get('auto_choice'))
    cached_count = sum(1 for row in result['tracks'] if row.get('cached_choice'))
    print('\nAnteprima salvata: ' + str(PREVIEW_HTML))
    print(f'Scelte automatiche proposte: {auto_count}; scelte salvate riutilizzate: {cached_count}; brani da verificare: {len(tracks) - auto_count - cached_count}.')
    print('Nessuna playlist YouTube e stata creata o modificata.')
    if not AUTO_MODE:
        webbrowser.open(PREVIEW_HTML.resolve().as_uri())
    return 0

def load_current_preview():
    preview = read_json(PREVIEW, 'anteprima della playlist Spotify selezionata')
    playlist = find_source_playlist()
    if preview.get('source_spotify_id') != playlist.get('spotify_id'):
        raise RuntimeError('L anteprima appartiene a una playlist Spotify diversa. Riesegui l anteprima.')
    if preview.get('search_complete') is not True:
        raise RuntimeError('L anteprima e incompleta per una ricerca interrotta. Riavvia lo stesso gestore: riprendera dai risultati salvati e completera la ricerca prima della selezione.')
    if preview.get('source_snapshot_id') != playlist.get('snapshot_id'):
        raise RuntimeError('Spotify e cambiato dopo l anteprima. Riesegui ANTEPRIMA_MUSICABBONA_01_2018_YOUTUBE.bat prima di scegliere i video.')
    return preview, playlist


def select(force_review=False):
    preview, playlist = load_current_preview()
    old_map = {}
    if SELECTION.exists():
        try:
            old = json.loads(SELECTION.read_text(encoding='utf-8'))
            if old.get('source_spotify_id') == playlist.get('spotify_id'):
                old_map = {row.get('spotify_id'): row for row in old.get('tracks', []) if row.get('spotify_id')}
        except (OSError, ValueError):
            old_map = {}

    tracks = sorted(preview.get('tracks', []), key=lambda row: row.get('position', 0))
    auto_count = sum(1 for row in tracks if row.get('auto_choice'))
    print('\nSELEZIONE VIDEO — ' + PLAYLIST_NAME)
    if force_review:
        print('Modalita revisione: il programma chiedera conferma per ogni brano. Invio mantiene la scelta proposta/precedente.')
    else:
        print(f'Automatismi attivi: {auto_count} scelte ad alta confidenza su {len(tracks)} brani.')
        print('Ti chiedero di intervenire soltanto sui brani ambigui, salvo scelte gia salvate.')
    print('Per i brani da verificare: scegli un candidato (massimo 3), 0 per saltare, oppure incolla un URL YouTube.')

    result = {
        'source_spotify_id': playlist['spotify_id'],
        'playlist_name': PLAYLIST_NAME,
        'source_snapshot_id': playlist.get('snapshot_id'),
        'created_at': datetime.now(timezone.utc).isoformat(),
        'tracks': [],
    }
    used_video_ids = set()
    for index, track in enumerate(tracks, 1):
        sid = track.get('spotify_id')
        old = old_map.get(sid)
        auto = track.get('auto_choice') or None
        old_valid = bool(old and (
            (old.get('status') == 'saltata' and not old.get('video_id')) or
            (old.get('status') == 'selezionata' and VIDEO_RE.fullmatch(str(old.get('video_id') or '')))
        ))

        # Existing decisions are stable by default. Use the optional review BAT to change them.
        if not force_review and old_valid and (not old.get('video_id') or old.get('video_id') not in used_video_ids):
            chosen = {key: old.get(key) for key in ['video_id', 'video_title', 'video_channel', 'status', 'selection_method', 'confidence_score']}
            chosen['selection_method'] = chosen.get('selection_method') or 'manuale'
            if chosen.get('status') == 'selezionata' and chosen.get('video_id'):
                used_video_ids.add(chosen['video_id'])
            print(f'[{index}/{len(tracks)}] Mantengo scelta salvata: {track.get("title")}')
            result['tracks'].append({
                'position': track.get('position'), 'spotify_id': sid,
                'title': track.get('title'), 'artists': track.get('artists') or [],
                'duration_ms': track.get('duration_ms'), **chosen,
            })
            continue

        if not force_review and auto and auto.get('video_id') not in used_video_ids:
            chosen = dict(auto)
            used_video_ids.add(chosen['video_id'])
            print(f'[{index}/{len(tracks)}] AUTOMATICO ({chosen.get("confidence_score")}/100): {track.get("title")} — {chosen.get("video_title")}')
            result['tracks'].append({
                'position': track.get('position'), 'spotify_id': sid,
                'title': track.get('title'), 'artists': track.get('artists') or [],
                'duration_ms': track.get('duration_ms'), **chosen,
            })
            continue

        print('\n' + '-' * 58)
        print(f'{track.get("position")}. {track.get("title")} — {", ".join(track.get("artists") or [])}')
        suggested = old if old_valid else auto
        if suggested and suggested.get('video_id'):
            print(f'Scelta proposta/attuale: {suggested.get("video_title") or suggested.get("video_id")} [{suggested.get("video_channel") or "canale non indicato"}]')
        elif suggested and suggested.get('status') == 'saltata':
            print('Scelta attuale: brano saltato')
        for i, candidate in enumerate(track.get('candidates', [])[:MAX_VISIBLE_CANDIDATES], 1):
            print(f'  {i}: {candidate.get("title", "(senza titolo)")} [{candidate.get("channel", "canale non indicato")}] — {candidate.get("match_score", 0)}/100; {candidate.get("match_label", "da verificare")}')
            print(f'     {candidate.get("url")}')
        while True:
            prompt = 'Scelta [numero / 0 / URL' + (' / Invio per mantenere la proposta' if suggested else '') + ']: '
            answer = input(prompt).strip()
            if not answer and suggested:
                chosen = {key: suggested.get(key) for key in ['video_id', 'video_title', 'video_channel', 'status', 'selection_method', 'confidence_score']}
                chosen['selection_method'] = chosen.get('selection_method') or ('automatico' if suggested is auto else 'manuale')
                if chosen.get('status') == 'selezionata' and not VIDEO_RE.fullmatch(str(chosen.get('video_id') or '')):
                    print('La scelta precedente non e valida; scegli un candidato o inserisci un URL.')
                    continue
                if chosen.get('video_id') and chosen.get('video_id') in used_video_ids:
                    print('Questo video e gia assegnato a un altro brano. Scegline uno diverso.')
                    continue
                break
            if answer == '0':
                chosen = {'video_id': None, 'video_title': '', 'video_channel': '', 'status': 'saltata', 'selection_method': 'manuale', 'confidence_score': None}
                break
            if answer.isdecimal() and 1 <= int(answer) <= len(track.get('candidates', [])[:MAX_VISIBLE_CANDIDATES]):
                candidate = track['candidates'][int(answer) - 1]
                if candidate['video_id'] in used_video_ids:
                    print('Questo video e gia assegnato a un altro brano. Scegline uno diverso.')
                    continue
                chosen = {'video_id': candidate['video_id'], 'video_title': candidate.get('title', ''),
                          'video_channel': candidate.get('channel', ''), 'status': 'selezionata',
                          'selection_method': 'manuale', 'confidence_score': candidate.get('match_score')}
                break
            video_id = publisher.get_video_id(answer)
            if video_id:
                if video_id in used_video_ids:
                    print('Questo video e gia assegnato a un altro brano. Scegline uno diverso.')
                    continue
                chosen = {'video_id': video_id, 'video_title': 'Video scelto manualmente',
                          'video_channel': 'Da verificare', 'status': 'selezionata',
                          'selection_method': 'manuale', 'confidence_score': None}
                print('URL registrato: controlla la versione prima di creare la playlist.')
                break
            print('Scelta non riconosciuta. Usa un numero mostrato, 0, oppure un URL YouTube valido.')
        if chosen.get('status') == 'selezionata' and chosen.get('video_id'):
            used_video_ids.add(chosen['video_id'])
        result['tracks'].append({
            'position': track.get('position'), 'spotify_id': sid,
            'title': track.get('title'), 'artists': track.get('artists') or [],
            'duration_ms': track.get('duration_ms'), **chosen,
        })

    selected = [row for row in result['tracks'] if row.get('status') == 'selezionata' and row.get('video_id')]
    if not selected:
        raise RuntimeError('Non hai selezionato alcun video. Nessuna playlist creata.')
    yt.save_private(SELECTION, result)
    automatic = sum(1 for row in selected if row.get('selection_method') == 'automatico')
    manual = sum(1 for row in selected if row.get('selection_method') != 'automatico')
    skipped = len(result['tracks']) - len(selected)
    print(f'\nSelezione salvata: {SELECTION}')
    print(f'Video selezionati: {len(selected)} (automatici: {automatic}; manuali: {manual}); brani saltati: {skipped}.')
    print('Nessuna playlist YouTube e stata creata o modificata.')
    return 0

def load_mapping(playlist):
    selection = read_json(SELECTION, 'selezione della playlist Spotify selezionata')
    if selection.get('source_spotify_id') != playlist.get('spotify_id'):
        raise RuntimeError('Le selezioni appartengono a un altra playlist Spotify.')
    if selection.get('source_snapshot_id') != playlist.get('snapshot_id'):
        raise RuntimeError('La selezione e riferita a una versione precedente di Spotify. Riesegui anteprima e selezione.')
    mapping = {}
    for row in selection.get('tracks', []):
        sid = row.get('spotify_id')
        if not sid or sid in mapping:
            raise RuntimeError('La selezione contiene ID Spotify mancanti o duplicati.')
        mapping[sid] = row
    current_tracks = ordered_tracks(playlist)
    current_ids = {row['spotify_id'] for row in current_tracks}
    missing = [row for row in current_tracks if row['spotify_id'] not in mapping]
    if missing:
        title = missing[0].get('title') or '(brano senza titolo)'
        raise RuntimeError(f'Manca la scelta YouTube per "{title}". Esegui anteprima e selezione; nessuna playlist e stata modificata.')
    if set(mapping) != current_ids:
        raise RuntimeError('La selezione non corrisponde esattamente ai brani attuali. Riesegui anteprima e selezione.')
    desired = []
    display = {}
    skipped = []
    for track in current_tracks:
        row = mapping[track['spotify_id']]
        status = row.get('status')
        video_id = row.get('video_id')
        if status == 'saltata' and not video_id:
            skipped.append(track)
            continue
        if status != 'selezionata' or not video_id or not VIDEO_RE.fullmatch(str(video_id)):
            raise RuntimeError(f'Scelta YouTube non valida per "{track.get("title")}". Riesegui la selezione.')
        if video_id in display:
            raise RuntimeError('Lo stesso video YouTube e associato a piu brani. Correggi la selezione prima di procedere.')
        desired.append(video_id)
        display[video_id] = {
            'title': track.get('title') or '(brano senza titolo)',
            'artists': ', '.join(track.get('artists') or []),
            'video_title': row.get('video_title') or video_id,
        }
    if not desired:
        raise RuntimeError('Non ci sono video selezionati: nessuna modifica effettuata.')
    return desired, display, skipped


def api(token, path, method='GET', payload=None, params=None):
    return publisher.yt_request(path, token, method=method, payload=payload, params=params)


def verified_write_context():
    expected = publisher.expected_channel()
    token = publisher.write_access_token()
    channels = yt.channel_details(token)
    if len(channels) != 1 or channels[0].get('id') != expected.get('id'):
        raise RuntimeError('Il token di scrittura non e collegato al canale Musicabbona verificato. Nessuna modifica effettuata.')
    return expected, token


def check_videos(token, desired):
    found = set()
    # YouTube videos.list accepts at most 50 IDs per request.
    for start in range(0, len(desired), 50):
        chunk = desired[start:start + 50]
        result = publisher.public_video_details(token, chunk)
        found.update(item.get('id') for item in result.get('items', []))
    missing = [video_id for video_id in desired if video_id not in found]
    if missing:
        raise RuntimeError('Uno o piu video selezionati non sono accessibili su YouTube: ' + ', '.join(missing) + '. Nessuna modifica effettuata.')


def list_items(token, playlist_id):
    rows = []
    page = None
    while True:
        params = {'part': 'snippet,contentDetails', 'playlistId': playlist_id, 'maxResults': 50}
        if page:
            params['pageToken'] = page
        result = api(token, '/playlistItems', params=params)
        for row in result.get('items', []):
            snippet = row.get('snippet') or {}
            resource = snippet.get('resourceId') or {}
            details = row.get('contentDetails') or {}
            rows.append({'id': row.get('id'), 'video_id': resource.get('videoId') or details.get('videoId'),
                         'title': snippet.get('title') or '(video non disponibile)',
                         'position': snippet.get('position', len(rows))})
        page = result.get('nextPageToken')
        if not page:
            break
    rows.sort(key=lambda row: row.get('position', 0))
    return rows



def verify_target_playlist(token, state, expected_channel):
    if state.get('youtube_channel_id') != expected_channel.get('id'):
        raise RuntimeError(
            'Il file di stato non indica il canale Musicabbona verificato.'
        )

    playlist_id = state.get('youtube_playlist_id')
    result = api(
        token,
        '/playlists',
        params={'part': 'snippet,status', 'id': playlist_id}
    )
    items = result.get('items') or []

    # Se l'ID salvato non viene trovato, cerca la playlist
    # esistente per titolo esatto e canale, senza crearne una nuova.
    if len(items) == 0:
        print(
            'ID salvato non trovato dall’API. '
            'Cerco la playlist esistente sul canale verificato...'
        )
        recovered = find_owned_playlist_by_title(
            token, expected_channel, PLAYLIST_NAME
        )

        if recovered is None:
            raise RuntimeError(
                'Playlist non trovata né tramite ID né tramite titolo '
                'sul canale Musicabbona. Nessuna modifica effettuata.'
            )

        recovered_id = recovered.get('id')
        if not recovered_id:
            raise RuntimeError(
                'La playlist trovata non contiene un ID valido. '
                'Nessuna modifica effettuata.'
            )

        state['youtube_playlist_id'] = recovered_id
        yt.save_private(STATE, state)
        playlist_id = recovered_id
        items = [recovered]

        print('Playlist esistente recuperata. ID di stato aggiornato.')

    if len(items) != 1:
        raise RuntimeError(
            f'YouTube non restituisce una singola playlist '
            f'{PLAYLIST_NAME} salvata.'
        )

    item = items[0]
    snippet = item.get('snippet') or {}
    status = item.get('status') or {}

    if snippet.get('channelId') != expected_channel.get('id'):
        raise RuntimeError(
            'La playlist appartiene a un canale diverso da Musicabbona. '
            'Nessuna modifica effettuata.'
        )

    if status.get('privacyStatus') != 'public':
        raise RuntimeError(
            'La playlist non risulta pubblica. Nessuna modifica effettuata.'
        )

    if str(snippet.get('title') or '').strip().casefold() != PLAYLIST_NAME.casefold():
        raise RuntimeError(
            f'Il titolo della playlist non coincide con '
            f'{PLAYLIST_NAME}. Nessuna modifica effettuata.'
        )

    return item


def plan_sync(actual, desired):
    wanted_counts = Counter(desired)
    kept, removals = [], []
    for item in actual:
        vid = item.get('video_id')
        if vid and wanted_counts[vid] > 0:
            kept.append(item)
            wanted_counts[vid] -= 1
        else:
            removals.append(item)
    kept_counts = Counter(item.get('video_id') for item in kept)
    need = Counter(desired) - kept_counts
    additions = []
    for vid in desired:
        if need[vid] > 0:
            additions.append(vid)
            need[vid] -= 1
    working = list(kept)
    for vid in additions:
        working.append({'id': None, 'video_id': vid, 'title': vid, 'position': len(working), 'pending_add': True})
    moves = []
    for target, vid in enumerate(desired):
        found = next((idx for idx in range(target, len(working)) if working[idx].get('video_id') == vid), None)
        if found is None:
            raise RuntimeError('Impossibile calcolare il riordino della playlist YouTube.')
        if found != target:
            moves.append({'video_id': vid, 'from': found + 1, 'to': target + 1})
            working.insert(target, working.pop(found))
    return removals, additions, moves


def print_plan(playlist, desired, display, skipped, removals, additions, moves):
    print('\nPLAYLIST SYNC — ' + PLAYLIST_NAME)
    print('Playlist Spotify: ' + str(playlist.get('name')))
    print('Brani Spotify: ' + str(len(playlist.get('tracks') or [])))
    print('Video previsti su YouTube: ' + str(len(desired)))
    print('Brani saltati: ' + str(len(skipped)))
    print('\nOrdine previsto:')
    for index, vid in enumerate(desired, 1):
        row = display.get(vid, {})
        print(f'  {index}. {row.get("title", vid)} — {row.get("artists", "")} [{row.get("video_title", vid)}]')
    print('\nModifiche necessarie:')
    print(f'  Aggiunte: {len(additions)}')
    for vid in additions:
        print(f'    + {display.get(vid, {}).get("title", vid)} — {display.get(vid, {}).get("video_title", vid)}')
    print(f'  Rimozioni: {len(removals)}')
    for item in removals:
        print(f'    - {item.get("title", "(video non disponibile)")} [ID {item.get("video_id") or "non disponibile"}]')
    print(f'  Spostamenti d ordine: {len(moves)}')
    for move in moves:
        print(f'    ↕ {display.get(move["video_id"], {}).get("title", move["video_id"])}: posizione {move["from"]} → {move["to"]}')


def find_owned_playlist_by_title(token, expected_channel, title):
    """Return one exact-title playlist owned by the authenticated channel, or None."""
    matches = []
    page = None
    while True:
        params = {'part': 'snippet,status', 'mine': 'true', 'maxResults': 50}
        if page:
            params['pageToken'] = page
        result = api(token, '/playlists', params=params)
        for item in result.get('items') or []:
            snippet = item.get('snippet') or {}
            if (str(snippet.get('title') or '').strip().casefold() == title.casefold()
                    and snippet.get('channelId') == expected_channel.get('id')):
                matches.append(item)
        page = result.get('nextPageToken')
        if not page:
            break
    if len(matches) > 1:
        raise RuntimeError(f'Sul canale Musicabbona esistono piu playlist chiamate esattamente "{title}". Non creo doppioni: occorre scegliere quale usare.')
    return matches[0] if matches else None


def create_public():
    playlist = find_source_playlist()
    desired, display, skipped = load_mapping(playlist)
    if STATE.exists():
        state = read_json(STATE, f'stato della playlist YouTube {PLAYLIST_NAME}')
        if state.get('source_spotify_id') == playlist.get('spotify_id') and state.get('youtube_playlist_id'):
            link = 'https://www.youtube.com/playlist?list=' + state['youtube_playlist_id']
            raise RuntimeError(f'La playlist YouTube {PLAYLIST_NAME} risulta gia registrata: ' + link + '. Il gestore automatico la sincronizzera usando lo stato salvato.')
        raise RuntimeError(f'Esiste gia un file di stato YouTube per {PLAYLIST_NAME} collegato a un altra playlist Spotify. Non lo sovrascrivo per sicurezza.')
    expected, token = verified_write_context()
    check_videos(token, desired)
    existing = find_owned_playlist_by_title(token, expected, PLAYLIST_NAME)
    if existing:
        existing_status = (existing.get('status') or {}).get('privacyStatus')
        if existing_status != 'public':
            raise RuntimeError(f'Esiste gia una playlist chiamata "{PLAYLIST_NAME}" sul canale, ma non e pubblica. Non creo un doppione e non cambio la visibilita automaticamente.')
        existing_id = existing.get('id')
        if not existing_id:
            raise RuntimeError('YouTube ha trovato una playlist con il titolo esatto ma senza ID. Nessuna modifica effettuata.')
        existing_state = {
            'source_spotify_id': playlist['spotify_id'],
            'source_playlist_name': PLAYLIST_NAME,
            'youtube_playlist_id': existing_id,
            'youtube_channel_id': expected['id'],
            'privacy_status': 'public',
            'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'source_snapshot_id': playlist.get('snapshot_id'),
            'last_synced_video_ids': [],
        }
        yt.save_private(STATE, existing_state)
        print('Trovata una playlist YouTube pubblica con lo stesso titolo: la riutilizzo invece di crearne una doppia.')
        return sync()
    print('\nCREAZIONE PLAYLIST YOUTUBE')
    print('Titolo: ' + PLAYLIST_NAME)
    print('Canale: ' + expected['title'] + ' (' + expected['url'] + ')')
    print('Visibilita: PUBBLICA — chiunque puo trovarla e vederla.')
    description = str(playlist.get('description') or '')
    print('Descrizione copiata da Spotify:')
    print(description if description else '(la playlist Spotify non ha una descrizione)')
    print(f'Video da aggiungere: {len(desired)}; brani saltati: {len(skipped)}.')
    print('\nVideo nell ordine Spotify:')
    for index, vid in enumerate(desired, 1):
        row = display[vid]
        print(f'  {index}. {row["title"]} — {row["artists"]} [{row["video_title"]}]')
    if skipped:
        print('\nBrani che non saranno inseriti:')
        for row in skipped:
            print(f'  - {row.get("title")} — {", ".join(row.get("artists") or [])}')
    if not AUTO_MODE:
        if input('\nPer creare la playlist pubblica e aggiungere questi video, scrivi CREA PUBBLICA MUSICABBONA 01 2018: ').strip() != 'CREA PUBBLICA MUSICABBONA 01 2018':
            print('Annullato. Nessuna playlist creata.')
            return 1
    created = api(token, '/playlists', method='POST', params={'part': 'snippet,status'}, payload={
        'snippet': {
            'title': PLAYLIST_NAME,
            'description': description,
        },
        'status': {'privacyStatus': 'public'},
    })
    youtube_id = created.get('id')
    if not youtube_id:
        raise RuntimeError('YouTube non ha restituito l ID della nuova playlist.')
    state = {
        'source_spotify_id': playlist['spotify_id'],
        'source_playlist_name': PLAYLIST_NAME,
        'youtube_playlist_id': youtube_id,
        'youtube_channel_id': expected['id'],
        'privacy_status': 'public',
        'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'source_snapshot_id': playlist.get('snapshot_id'),
        'last_synced_video_ids': [],
    }
    # Save immediately so a partial API failure can be recovered via the sync command.
    yt.save_private(STATE, state)
    link = 'https://www.youtube.com/playlist?list=' + youtube_id
    try:
        verify_target_playlist(token, state, expected)
        for index, vid in enumerate(desired, 1):
            api(token, '/playlistItems', method='POST', params={'part': 'snippet'}, payload={
                'snippet': {'playlistId': youtube_id,
                            'resourceId': {'kind': 'youtube#video', 'videoId': vid}},
            })
            print(f'[{index}/{len(desired)}] Aggiunto: {display[vid]["title"]}')
        final_items = list_items(token, youtube_id)
        if [row.get('video_id') for row in final_items] != desired:
            raise RuntimeError('La playlist e stata creata ma la verifica finale dell ordine non coincide. Esegui SINCRONIZZA_MUSICABBONA_01_2018_YOUTUBE.bat per correggerla.')
    except Exception:
        print('\nLa playlist potrebbe essere stata creata anche se l inserimento si e interrotto.')
        print('Link della playlist: ' + link)
        print('Lo stato e stato salvato: dopo aver controllato la playlist, puoi eseguire SINCRONIZZA_MUSICABBONA_01_2018_YOUTUBE.bat.')
        raise
    state['last_synced_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    state['last_synced_spotify_snapshot_id'] = playlist.get('snapshot_id')
    state['last_synced_video_ids'] = desired
    yt.save_private(STATE, state)
    print('\nCREAZIONE COMPLETATA.')
    print('Playlist YouTube pubblica: ' + link)
    print('Playlist Spotify non e stata modificata. Nessun altra playlist YouTube e stata toccata.')
    return 0


def sync():
    if not STATE.exists():
        raise RuntimeError(f'La playlist YouTube {PLAYLIST_NAME} non e ancora collegata.')
    state = read_json(STATE, f'stato della playlist YouTube {PLAYLIST_NAME}')
    playlist = find_source_playlist()
    if state.get('source_spotify_id') != playlist.get('spotify_id'):
        raise RuntimeError('La playlist Spotify corrente non coincide con quella salvata nello stato. Nessuna modifica effettuata.')
    desired, display, skipped = load_mapping(playlist)
    expected, token = verified_write_context()
    target_playlist = verify_target_playlist(token, state, expected)
    source_description = str(playlist.get('description') or '')
    target_description = str((target_playlist.get('snippet') or {}).get('description') or '')
    description_changed = source_description != target_description
    check_videos(token, desired)
    actual = list_items(token, state['youtube_playlist_id'])
    removals, additions, moves = plan_sync(actual, desired)
    print_plan(playlist, desired, display, skipped, removals, additions, moves)
    if description_changed:
        print('\nDescrizione YouTube diversa da Spotify: verra copiata quella di Spotify.')
        print(source_description if source_description else '(la descrizione Spotify e vuota: quella YouTube verra svuotata)')
    else:
        print('\nDescrizione YouTube gia corrispondente a Spotify.')
    if not removals and not additions and not moves and not description_changed:
        print('\nLa playlist YouTube e gia sincronizzata. Nessuna modifica effettuata.')
        return 0
    if removals:
        print('\nATTENZIONE: saranno rimossi dalla playlist ' + PLAYLIST_NAME + ' i video non previsti dalla selezione Spotify corrente.')
        print('Anche eventuali video aggiunti manualmente saranno rimossi se non presenti nella selezione prevista.')
    print('\nLa playlist YouTube verificata e PUBBLICA e appartiene al canale Musicabbona.')
    if not AUTO_MODE:
        if input('Per applicare esattamente queste modifiche, scrivi SINCRONIZZA PUBBLICA MUSICABBONA 01 2018: ').strip() != 'SINCRONIZZA PUBBLICA MUSICABBONA 01 2018':
            print('Annullato. Nessuna modifica effettuata.')
            return 1
    playlist_id = state['youtube_playlist_id']
    if description_changed:
        api(token, '/playlists', method='PUT', params={'part': 'snippet'}, payload={
            'id': playlist_id,
            'snippet': {'title': PLAYLIST_NAME, 'description': source_description},
        })
        print('Descrizione YouTube aggiornata copiandola da Spotify.')
    for item in removals:
        if not item.get('id'):
            raise RuntimeError('Elemento da rimuovere senza ID valido. Interrompo per sicurezza.')
        api(token, '/playlistItems', method='DELETE', params={'id': item['id']})
        print('Rimosso da YouTube: ' + str(item.get('title') or item.get('video_id')))
    for vid in additions:
        api(token, '/playlistItems', method='POST', params={'part': 'snippet'}, payload={
            'snippet': {'playlistId': playlist_id,
                        'resourceId': {'kind': 'youtube#video', 'videoId': vid}},
        })
        print('Aggiunto a YouTube: ' + display.get(vid, {}).get('title', vid))
    working = list_items(token, playlist_id)
    if Counter(row.get('video_id') for row in working) != Counter(desired):
        raise RuntimeError('Aggiunte/rimozioni non corrispondono al previsto. Controlla la playlist prima di riprovare.')
    for target, vid in enumerate(desired):
        found = next((idx for idx in range(target, len(working)) if working[idx].get('video_id') == vid), None)
        if found is None:
            raise RuntimeError('Non riesco a trovare un video per il riordino; controlla la playlist.')
        if found == target:
            continue
        item = working[found]
        if not item.get('id'):
            raise RuntimeError('ID elemento YouTube mancante durante il riordino.')
        api(token, '/playlistItems', method='PUT', params={'part': 'snippet'}, payload={
            'id': item['id'],
            'snippet': {'playlistId': playlist_id, 'position': target,
                        'resourceId': {'kind': 'youtube#video', 'videoId': vid}},
        })
        working.insert(target, working.pop(found))
        print(f'Riordinato: {display.get(vid, {}).get("title", vid)} → posizione {target + 1}')
    final_items = list_items(token, playlist_id)
    final_ids = [row.get('video_id') for row in final_items]
    if final_ids != desired:
        raise RuntimeError('YouTube ha accettato alcune operazioni ma la verifica finale dell ordine non coincide. Apri la playlist e controllala manualmente.')
    state['last_synced_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    state['last_synced_spotify_snapshot_id'] = playlist.get('snapshot_id')
    state['last_synced_video_ids'] = desired
    yt.save_private(STATE, state)
    print('\nSINCRONIZZAZIONE COMPLETATA.')
    print('Playlist YouTube pubblica: https://www.youtube.com/playlist?list=' + playlist_id)
    print('Playlist Spotify non e stata modificata. Nessun altra playlist YouTube e stata toccata.')
    return 0


def run_automatic(name):
    global AUTO_MODE
    AUTO_MODE = True
    configure_playlist(name)
    # Read the local Spotify snapshot first, then reuse any prior state/selection
    # associated with this exact Spotify playlist ID.
    playlist = find_source_playlist()
    configure_playlist(name, playlist.get('spotify_id'))
    print('\nMUSICABBONA — SINCRONIZZAZIONE AUTOMATICA')
    print('Playlist Spotify: ' + PLAYLIST_NAME)
    print('La ricerca e la scelta procedono automaticamente; ti chiederò aiuto solo per i brani senza una corrispondenza sufficientemente sicura.')
    if preview() != 0:
        return 1
    if select() != 0:
        return 1
    # A linked YouTube playlist is synchronized; otherwise create or adopt an
    # exact-title playlist on the configured Musicabbona channel.
    if STATE.exists():
        try:
            saved = read_json(STATE, f'stato della playlist YouTube {PLAYLIST_NAME}')
        except RuntimeError:
            raise
        if saved.get('source_spotify_id') != playlist.get('spotify_id'):
            raise RuntimeError(f'Il file di stato {STATE.name} appartiene a un altra playlist Spotify. Non sovrascrivo nulla.')
        if not saved.get('youtube_playlist_id'):
            raise RuntimeError(f'Il file di stato {STATE.name} non contiene un ID YouTube valido. Controllarlo prima di procedere.')
        return sync()
    return create_public()


def main():
    singola = '--singola' in sys.argv
    args = [a for a in sys.argv[1:] if a != '--singola']

    while True:
        try:
            if args and args[0].strip():
                name = ' '.join(args).strip().strip('"')
                args = []
            else:
                name = input('\nScrivi il nome ESATTO della playlist Spotify: ').strip()

            if not name:
                print('Non hai inserito il nome della playlist Spotify.')
                continue

            result = run_automatic(name)

            if result != 0 or singola:
                return result

            while True:
                answer = input("\nVuoi trasferire un'altra playlist? (S/N): ").strip().lower()

                if answer in ('s', 'si', 'sì'):
                    break

                if answer in ('n', 'no'):
                    print('\nChiusura del programma. A presto!')
                    return 0

                print('Risposta non valida. Digita S per continuare oppure N per uscire.')

        except (RuntimeError, OSError, ValueError, KeyError) as exc:
            print('\nERRORE: ' + str(exc))
            print('La procedura si è fermata. Lo stato salvato verrà riutilizzato al prossimo tentativo.')
            return 1


if __name__ == '__main__':
    sys.exit(main())
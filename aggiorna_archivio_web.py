#!/usr/bin/env python3
"""Popola e aggiorna Musicabbona Web/src/data/archivio.json
con tutte le playlist Spotify mancanti e i relativi link sulle piattaforme
(Spotify, YouTube, Amazon Music, TIDAL, Qobuz).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sys
import unicodedata
from urllib.parse import parse_qs, urlparse

BOT_ROOT = Path(__file__).resolve().parent


def _resolve_data_dir() -> Path:
    env_dir = (os.environ.get("MUSICABBONA_DATA_DIR") or "").strip()
    if not env_dir:
        return BOT_ROOT / "dati"
    p = Path(env_dir).expanduser()
    if not p.is_absolute():
        p = BOT_ROOT / p
    return p.resolve()


DATA_DIR = _resolve_data_dir()
SPOTIFY_DIR = DATA_DIR / "playlist"
MANUAL_LINKS_FILE = DATA_DIR / "link_manuali.json"
MANUAL_TAGS_FILE = DATA_DIR / "tag_manuali.json"
ARTISTI_CACHE_FILE = DATA_DIR / "artisti_cache.json"

# Cerca automaticamente la cartella Musicabbona Web / MusicabbonaWeb accanto o sopra il bot
CANDIDATE_WEB_PATHS = [
    BOT_ROOT.parent / "Musicabbona Web" / "src" / "data" / "archivio.json",
    BOT_ROOT.parent.parent / "Musicabbona Web" / "src" / "data" / "archivio.json",
    BOT_ROOT.parent / "MusicabbonaWeb" / "src" / "data" / "archivio.json",
    BOT_ROOT / "MusicabbonaWeb" / "src" / "data" / "archivio.json",
]

TIDAL_DATA = BOT_ROOT / "Moduli" / "Tidal" / "Dati"
QOBUZ_DATA = BOT_ROOT / "Moduli" / "Qobuz" / "Dati"
YOUTUBE_DIR = BOT_ROOT / "Moduli" / "YouTube"
AMAZON_DIR = BOT_ROOT / "Moduli" / "Amazon"
AMAZON_CHECKPOINT = AMAZON_DIR / "amazon_checkpoint.json"


def norm_text(val: str) -> str:
    s = unicodedata.normalize("NFKD", str(val or "").casefold())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("×", "x")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def normalize_youtube_url(raw_url: str) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if "youtube.com" in host or "youtu.be" in host:
            list_id = parse_qs(parsed.query).get("list", [None])[0]
            if list_id:
                return f"https://music.youtube.com/playlist?list={list_id}"
    except Exception:
        pass
    return url


def find_archivio_path(cli_path: str | None = None) -> Path:
    if cli_path:
        p = Path(cli_path).expanduser().resolve()
        if p.is_file():
            return p
        raise RuntimeError(f"File archivio.json non trovato al percorso: {p}")

    env_archivio = (os.environ.get("ARCHIVIO_JSON_PATH") or "").strip()
    if env_archivio:
        p = Path(env_archivio).expanduser()
        if not p.is_absolute():
            p = BOT_ROOT / p
        p = p.resolve()
        if p.is_file():
            return p
        raise RuntimeError(f"File archivio.json non trovato da ARCHIVIO_JSON_PATH: {p}")

    for candidate in CANDIDATE_WEB_PATHS:
        if candidate.is_file():
            return candidate
    raise RuntimeError(
        "Impossibile trovare src/data/archivio.json. "
        "Passa il percorso con --archivio \"C:\\percorso\\archivio.json\" o imposta ARCHIVIO_JSON_PATH"
    )


def read_json(path: Path, default=None):
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def collect_manual_links() -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """Legge dati/link_manuali.json indicizzato per spotify_id o titolo normalizzato."""
    raw = read_json(MANUAL_LINKS_FILE, {}) or {}
    by_sid: dict[str, dict[str, str]] = {}
    by_title: dict[str, dict[str, str]] = {}
    if not isinstance(raw, dict):
        return by_sid, by_title

    for key, val in raw.items():
        if not isinstance(val, dict):
            continue
        cleaned = {str(k).strip(): str(v).strip() for k, v in val.items() if v}
        if not cleaned:
            continue
        k_str = str(key).strip()
        if re.fullmatch(r"[A-Za-z0-9]{22}", k_str):
            by_sid[k_str] = cleaned
        else:
            by_title[norm_text(k_str)] = cleaned
    return by_sid, by_title


def collect_tidal_links() -> dict[str, str]:
    """Mappa spotify_id -> URL TIDAL dai file di stato e registro."""
    links: dict[str, str] = {}
    reg = read_json(TIDAL_DATA / "playlist_trasferimenti.json", {}) or {}
    for sid, entry in (reg.get("transfers") or {}).items():
        if isinstance(entry, dict):
            url = entry.get("tidal_url")
            tid = entry.get("tidal_playlist_id")
            if url:
                links[str(sid)] = str(url)
            elif tid:
                links[str(sid)] = f"https://tidal.com/playlist/{tid}"

    if TIDAL_DATA.is_dir():
        for path in TIDAL_DATA.glob("tidal_playlist_*.json"):
            row = read_json(path, {}) or {}
            sid = row.get("source_spotify_id")
            tid = row.get("tidal_playlist_id")
            if sid and tid:
                links[str(sid)] = f"https://tidal.com/playlist/{tid}"
    return links


def collect_youtube_links() -> dict[str, str]:
    """Mappa spotify_id -> URL YouTube Music dai file di stato YouTube."""
    links: dict[str, str] = {}
    search_dirs = [DATA_DIR, YOUTUBE_DIR, YOUTUBE_DIR / "dati", YOUTUBE_DIR / "Dati"]
    for folder in search_dirs:
        if not folder.is_dir():
            continue
        for path in folder.glob("youtube_playlist_*.json"):
            row = read_json(path, {}) or {}
            sid = row.get("source_spotify_id")
            yid = row.get("youtube_playlist_id")
            yurl = row.get("youtube_playlist_url") or row.get("youtube_url")
            if sid and yid:
                links[str(sid)] = f"https://music.youtube.com/playlist?list={yid}"
            elif sid and yurl:
                links[str(sid)] = normalize_youtube_url(str(yurl))
    return links


def collect_qobuz_links() -> dict[str, str]:
    """Mappa spotify_id -> URL Qobuz dai file qobuz_playlist_*.json."""
    links: dict[str, str] = {}
    if QOBUZ_DATA.is_dir():
        for path in QOBUZ_DATA.glob("qobuz_playlist_*.json"):
            row = read_json(path, {}) or {}
            sid = row.get("source_spotify_id")
            qid = row.get("qobuz_playlist_id")
            if sid and qid:
                links[str(sid)] = f"https://play.qobuz.com/playlist/{qid}"
    return links


def collect_amazon_links(scan_browser: bool = False) -> tuple[dict[str, str], dict[str, str]]:
    """Restituisce (mappa spotify_id -> url, mappa nome_normalizzato -> url)."""
    by_sid: dict[str, str] = {}
    by_name: dict[str, str] = {}

    ckpt = read_json(AMAZON_CHECKPOINT, {}) or {}
    if ckpt.get("amazon_playlist_url"):
        url = str(ckpt["amazon_playlist_url"])
        if ckpt.get("spotify_playlist_id"):
            by_sid[str(ckpt["spotify_playlist_id"])] = url
        if ckpt.get("amazon_playlist_name"):
            by_name[norm_text(ckpt["amazon_playlist_name"])] = url

    if scan_browser:
        sys.path.insert(0, str(AMAZON_DIR))
        try:
            from playwright.sync_api import sync_playwright
            import amazon_transfer_spotify_aggiornato as amz

            print("Apertura Amazon Music per leggere tutte le playlist in libreria...")
            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(amz.PROFILO_AMAZON),
                    headless=False,
                )
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                try:
                    items = amz.elenca_playlist_amazon(page)
                    for item in items:
                        by_name[norm_text(item["nome"])] = item["url"]
                    print(f"Rilevate {len(items)} playlist nella libreria Amazon Music.")
                finally:
                    ctx.close()
        except Exception as exc:
            print(f"Avviso: scansione libreria Amazon non riuscita ({exc}). Uso solo il checkpoint.")

    return by_sid, by_name


def infer_category_and_member(title: str, description: str) -> tuple[str, bool, list[str]]:
    t_norm = norm_text(title)
    d_norm = norm_text(description)
    if "deriva" in t_norm:
        return "deriva", False, ["deriva"]
    if "maledetta domenica" in t_norm:
        return "maledetta-domenica", False, ["maledetta-domenica"]
    if "7x7" in t_norm or "7 x 7" in t_norm:
        if re.search(r"\b7\s*[x×]\s*7\s+(di|dei|by)\b", t_norm) or "membri" in d_norm:
            return "7x7-membri", True, ["7x7-membri"]
        return "7x7", False, ["7x7"]
    return "musicabbona", False, ["musicabbona"]


def infer_date_and_year(title: str, tracks: list[dict], existing_item: dict | None = None) -> tuple[str, int | None]:
    if existing_item and existing_item.get("date") and existing_item.get("year"):
        return str(existing_item["date"]), int(existing_item["year"])

    m_iso = re.search(r"\b(20\d{2})[-/.](\d{2})[-/.](\d{2})\b", title)
    if m_iso:
        y, m, d = m_iso.groups()
        return f"{y}-{m}-{d}", int(y)

    m_it = re.search(r"\b(\d{2})[-/.](\d{2})[-/.](20\d{2})\b", title)
    if m_it:
        d, m, y = m_it.groups()
        return f"{y}-{m}-{d}", int(y)

    m_year = re.search(r"\b(20\d{2})\b", title)
    if m_year:
        y = int(m_year.group(1))
        return f"{y}-01-01", y

    years = []
    for tr in tracks:
        rel = str(tr.get("album_release_date") or "")
        if len(rel) >= 4 and rel[:4].isdigit():
            years.append(int(rel[:4]))
    if years:
        y = max(years)
        return f"{y}-01-01", y

    now_y = datetime.now(timezone.utc).year
    return f"{now_y}-01-01", now_y


def extract_cover(tracks: list[dict], existing_item: dict | None = None) -> str:
    if existing_item and existing_item.get("cover"):
        return str(existing_item["cover"])
    for tr in tracks:
        imgs = tr.get("album_images_urls") or []
        if imgs:
            return str(imgs[0])
    return ""


def build_clean_links(
    existing_links: dict | None,
    spotify_url: str | None,
    youtube_url: str | None,
    amazon_url: str | None,
    tidal_url: str | None,
    qobuz_url: str | None,
    manual_links: dict[str, str] | None = None,
) -> dict[str, str]:
    old = existing_links if isinstance(existing_links, dict) else {}
    merged: dict[str, str] = {}
    key_aliases = {
        "spotify": "Spotify",
        "youtube": "YouTube",
        "youtube music": "YouTube",
        "amazon": "Amazon Music",
        "amazon music": "Amazon Music",
        "amazon_music": "Amazon Music",
        "tidal": "TIDAL",
        "qobuz": "Qobuz",
    }

    def put(raw_key: str, raw_val: str | None):
        if not raw_val:
            return
        kl = str(raw_key).strip().casefold()
        if "apple" in kl:
            return
        canonical = key_aliases.get(kl, str(raw_key).strip())
        val = str(raw_val).strip()
        if canonical == "YouTube":
            val = normalize_youtube_url(val)
        merged[canonical] = val

    for k, v in old.items():
        put(k, v)

    put("Spotify", spotify_url)
    put("YouTube", youtube_url)
    put("Amazon Music", amazon_url)
    put("TIDAL", tidal_url)
    put("Qobuz", qobuz_url)

    # Gli override manuali da dati/link_manuali.json hanno sempre precedenza
    if manual_links:
        for k, v in manual_links.items():
            put(k, v)

    order = ["Spotify", "YouTube", "Amazon Music", "TIDAL", "Qobuz"]
    ordered: dict[str, str] = {}
    for k in order:
        if k in merged:
            ordered[k] = merged.pop(k)
    ordered.update(merged)
    return ordered


def format_tracks_for_archivio(spotify_tracks: list[dict]) -> list[dict]:
    formatted = []
    for idx, tr in enumerate(spotify_tracks, 1):
        formatted.append({
            "position": tr.get("position", idx),
            "spotify_id": tr.get("spotify_id"),
            "title": tr.get("title"),
            "artists": tr.get("artists") or [],
            "artist_ids": tr.get("artist_ids") or [],
            "album": tr.get("album"),
            "album_id": tr.get("album_id"),
            "album_release_date": tr.get("album_release_date"),
            "duration_ms": tr.get("duration_ms"),
            "isrc": tr.get("isrc"),
            "spotify_url": tr.get("spotify_url"),
            "album_images_urls": tr.get("album_images_urls") or [],
        })
    return formatted


def main() -> int:
    cli_archivio = None
    if "--archivio" in sys.argv:
        idx = sys.argv.index("--archivio")
        if idx + 1 < len(sys.argv):
            cli_archivio = sys.argv[idx + 1]

    scan_amazon = "--amazon-scan" in sys.argv
    archivio_path = find_archivio_path(cli_archivio)

    if not SPOTIFY_DIR.is_dir():
        raise RuntimeError(f"Cartella Spotify non trovata: {SPOTIFY_DIR}. Esegui prima CONTROLLA_PLAYLIST.bat.")

    archivio = read_json(archivio_path, {})
    if not isinstance(archivio, dict) or not isinstance(archivio.get("playlists"), list):
        raise RuntimeError(f"Struttura non valida in {archivio_path}.")

    backup_path = archivio_path.with_suffix(".json.bak")
    shutil.copy2(archivio_path, backup_path)

    manual_by_sid, manual_by_title = collect_manual_links()
    tidal_map = collect_tidal_links()
    youtube_map = collect_youtube_links()
    qobuz_map = collect_qobuz_links()
    amazon_by_sid, amazon_by_name = collect_amazon_links(scan_browser=scan_amazon)

    manual_tags = read_json(MANUAL_TAGS_FILE, {}) or {}
    artisti_cache = read_json(ARTISTI_CACHE_FILE, {}) or {}

    existing_by_sid: dict[str, dict] = {}
    existing_by_title: dict[str, dict] = {}
    for item in archivio["playlists"]:
        links = item.get("links") or {}
        sp_url = links.get("Spotify") or links.get("spotify") or ""
        m_id = re.search(r"/playlist/([A-Za-z0-9]+)", str(sp_url))
        if m_id:
            existing_by_sid[m_id.group(1)] = item
        if item.get("spotify_id"):
            existing_by_sid[str(item["spotify_id"])] = item
        if item.get("title"):
            existing_by_title[norm_text(item["title"])] = item

    spotify_files = sorted(SPOTIFY_DIR.glob("*.json"))
    added_count = 0
    updated_count = 0

    for path in spotify_files:
        sp = read_json(path, None)
        if not isinstance(sp, dict) or not sp.get("spotify_id") or not sp.get("name"):
            continue

        sid = str(sp["spotify_id"])
        title = str(sp["name"]).strip()
        description = str(sp.get("description") or "").strip()
        sp_url = sp.get("spotify_url") or f"https://open.spotify.com/playlist/{sid}"
        tracks = sp.get("tracks") or []

        existing = existing_by_sid.get(sid) or existing_by_title.get(norm_text(title))

        yt_url = youtube_map.get(sid)
        td_url = tidal_map.get(sid)
        qb_url = qobuz_map.get(sid)
        amz_url = amazon_by_sid.get(sid) or amazon_by_name.get(norm_text(title))
        manual_for_pl = manual_by_sid.get(sid) or manual_by_title.get(norm_text(title))

        sp_genres = [str(g).strip().lower() for g in (sp.get("genres") or []) if g]
        extra_tags = manual_tags.get(sid) or manual_tags.get(title) or []
        merged_genres = list(dict.fromkeys([*sp_genres, *[str(t).strip().lower() for t in extra_tags if t]]))

        category, is_member, collections = infer_category_and_member(title, description)
        date_str, year_int = infer_date_and_year(title, tracks, existing)
        cover_url = extract_cover(tracks, existing)

        if existing is not None:
            existing["links"] = build_clean_links(
                existing.get("links"),
                spotify_url=sp_url,
                youtube_url=yt_url,
                amazon_url=amz_url,
                tidal_url=td_url,
                qobuz_url=qb_url,
                manual_links=manual_for_pl,
            )
            if not existing.get("category"):
                existing["category"] = category
            if not existing.get("cover") and cover_url:
                existing["cover"] = cover_url
            if description and not existing.get("description"):
                existing["description"] = description
            if tracks:
                existing["tracks"] = format_tracks_for_archivio(tracks)
            existing["genres"] = merged_genres
            updated_count += 1
        else:
            new_entry = {
                "id": sid,
                "title": title,
                "description": description,
                "author": "Musicabbona",
                "isMember": is_member,
                "category": category,
                "cover": cover_url,
                "links": build_clean_links(
                    {},
                    spotify_url=sp_url,
                    youtube_url=yt_url,
                    amazon_url=amz_url,
                    tidal_url=td_url,
                    qobuz_url=qb_url,
                    manual_links=manual_for_pl,
                ),
                "collections": collections,
                "year": year_int,
                "date": date_str,
                "genres": merged_genres,
                "tracks": format_tracks_for_archivio(tracks),
            }
            archivio["playlists"].append(new_entry)
            added_count += 1

    archivio["playlists"].sort(key=lambda x: str(x.get("date") or ""), reverse=True)
    archivio["total_playlists"] = len(archivio["playlists"])
    archivio["artists_meta"] = artisti_cache
    archivio["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    tmp = archivio_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(archivio, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(archivio_path)

    print("=" * 66)
    print("AGGIORNAMENTO ARCHIVIO WEB COMPLETATO")
    print("=" * 66)
    print(f"File aggiornato:      {archivio_path}")
    print(f"Backup creato:        {backup_path.name}")
    print(f"Playlist aggiunte:    {added_count}")
    print(f"Playlist aggiornate:  {updated_count}")
    print(f"Totale in archivio:   {len(archivio['playlists'])}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\nERRORE: {exc}")
        sys.exit(1)

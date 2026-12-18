import sys
import re
import json
import unicodedata
from pathlib import Path

from playwright.sync_api import sync_playwright

# ============================================================
# SPOTIFY
# ============================================================

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import musicabbona_bot as spotify

# ============================================================
# CONFIGURAZIONE
# ============================================================

CARTELLA = Path(__file__).resolve().parent
PROFILO_AMAZON = CARTELLA / "amazon_profile"
URL_AMAZON = "https://music.amazon.it/"
CHECKPOINT_FILE = CARTELLA / "amazon_checkpoint.json"

PLAYLIST_MAP_FILE = CARTELLA / "amazon_playlists_map.json"
ARCHIVIO_WEB_CANDIDATES = [
    ROOT.parent / "Musicabbona Web" / "src" / "data" / "archivio.json",
    ROOT.parent.parent / "Musicabbona Web" / "src" / "data" / "archivio.json",
]


def carica_mappa_playlist_amazon():
    mappa = {}
    # 1. Importa eventuali link Amazon Music già salvati in archivio.json
    for arch_path in ARCHIVIO_WEB_CANDIDATES:
        if arch_path.is_file():
            try:
                dati = json.loads(arch_path.read_text(encoding="utf-8"))
                for pl in dati.get("playlists") or []:
                    links = pl.get("links") or {}
                    amz = str(links.get("Amazon Music") or "").strip()
                    sp = str(links.get("Spotify") or "").strip()
                    m_sp = re.search(r"/playlist/([A-Za-z0-9]+)", sp)
                    sid = str(pl.get("id") or (m_sp.group(1) if m_sp else "")).strip()
                    if sid and "/user-playlists/" in amz:
                        mappa[sid] = {
                            "amazon_playlist_url": amz,
                            "amazon_playlist_name": str(pl.get("title") or "").strip(),
                        }
            except Exception:
                pass
            break

    # 2. Sovrascrive con il registro locale del modulo Amazon
    if PLAYLIST_MAP_FILE.is_file():
        try:
            locale = json.loads(PLAYLIST_MAP_FILE.read_text(encoding="utf-8"))
            if isinstance(locale, dict):
                mappa.update(locale)
        except Exception:
            pass
    return mappa


def salva_mappa_playlist_amazon(spotify_id, nome_amazon, url_amazon):
    if not spotify_id or not url_amazon:
        return
    mappa = carica_mappa_playlist_amazon()
    mappa[str(spotify_id)] = {
        "amazon_playlist_url": str(url_amazon).strip(),
        "amazon_playlist_name": str(nome_amazon or "").strip(),
    }
    tmp = PLAYLIST_MAP_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(mappa, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PLAYLIST_MAP_FILE)


PAROLE_AMMESSE = getattr(
    spotify,
    "PAROLE_AMMESSE",
    ("deriva", "musicabbona", "7 x 7"),
)
NOMI_AMMESSI = getattr(
    spotify,
    "NOMI_AMMESSI",
    ("maledetta domenica", "song of the day"),
)


# ============================================================
# UTILITÀ
# ============================================================


def normalizza(testo):
    testo = str(testo or "").casefold()

    # Gestisce alcune lettere che Unicode non decompone automaticamente.
    testo = testo.replace("ł", "l")

    testo = unicodedata.normalize("NFKD", testo)
    testo = "".join(
        c for c in testo if not unicodedata.combining(c)
    )

    testo = re.sub(r"[^a-z0-9]+", " ", testo)
    return " ".join(testo.split())


def pausa(page, ms=2000):
    page.wait_for_timeout(ms)


def artisti_testo(brano):
    return ", ".join(brano["artists"])


def chiave_brano(brano):
    """ID Spotify stabile; fallback per eventuali tracce senza ID."""
    spotify_id = brano.get("spotify_id")
    if spotify_id:
        return str(spotify_id)
    return "fallback:" + normalizza(brano["title"]) + "|" + normalizza(
        brano["artists"][0] if brano.get("artists") else ""
    )


def salva_checkpoint(checkpoint):
    """Scrittura atomica: un'interruzione non lascia un JSON a metà."""
    temporaneo = CHECKPOINT_FILE.with_suffix(".json.tmp")
    with temporaneo.open("w", encoding="utf-8") as file:
        json.dump(checkpoint, file, ensure_ascii=False, indent=2)
        file.flush()
    temporaneo.replace(CHECKPOINT_FILE)


def crea_checkpoint(
    playlist,
    brani,
    nome_amazon,
    modalita_operazione,
    url_amazon=None
):
    return {
        "version": 2,
        "operation_mode": modalita_operazione,
        "spotify_playlist_id": playlist["id"],
        "spotify_playlist_name": playlist["name"],
        "amazon_playlist_name": nome_amazon,
        "amazon_playlist_url": url_amazon,
        "source_tracks": [
            {
                "key": chiave_brano(b),
                "title": b["title"],
                "artists": b["artists"],
                "spotify_id": b.get("spotify_id"),
            }
            for b in brani
        ],
        "tracks": {},
        "phase": "matching",
        "removed_count": 0,
    }


def carica_o_crea_checkpoint(
    playlist,
    brani,
    nome_amazon,
    modalita_operazione,
    url_amazon=None
):
    nuovo = crea_checkpoint(
        playlist=playlist,
        brani=brani,
        nome_amazon=nome_amazon,
        modalita_operazione=modalita_operazione,
        url_amazon=url_amazon,
    )

    if not CHECKPOINT_FILE.exists():
        salva_checkpoint(nuovo)
        print("\nCreato nuovo checkpoint:", CHECKPOINT_FILE.name)
        return nuovo

    try:
        with CHECKPOINT_FILE.open("r", encoding="utf-8") as file:
            precedente = json.load(file)
    except Exception:
        salva_checkpoint(nuovo)
        print("\nCheckpoint precedente non leggibile: sovrascritto con uno nuovo.")
        return nuovo

    stessa_sorgente = (
        precedente.get("spotify_playlist_id") == playlist["id"]
        and precedente.get("amazon_playlist_name") == nome_amazon
        and precedente.get("source_tracks") == nuovo["source_tracks"]
    )

    if url_amazon and precedente.get("amazon_playlist_url"):
        if precedente.get("amazon_playlist_url") != url_amazon:
            stessa_sorgente = False

    if not stessa_sorgente:
        salva_checkpoint(nuovo)
        print("\nCheckpoint precedente di un'altra playlist sovrascritto automaticamente.")
        return nuovo

    if precedente.get("phase") == "completed":
        salva_checkpoint(nuovo)
        print("\nCheckpoint precedente completato: avviata automaticamente nuova sincronizzazione.")
        return nuovo

    print("\nTrovato checkpoint incompleto della stessa playlist: riprendo automaticamente.")
    if url_amazon and not precedente.get("amazon_playlist_url"):
        precedente["amazon_playlist_url"] = url_amazon
        salva_checkpoint(precedente)
    return precedente


def abbinamenti_da_checkpoint(brani, checkpoint):
    abbinamenti = []
    voci = checkpoint.get("tracks", {})
    for brano in brani:
        voce = voci.get(chiave_brano(brano))
        if not voce or voce.get("status") not in ("matched", "skipped"):
            raise RuntimeError(
                "Checkpoint incompleto per il brano: " + brano["title"]
            )
        if voce["status"] == "skipped":
            abbinamenti.append({
                "spotify": brano,
                "skipped": True,
                "amazon": None,
            })
        else:
            amazon = voce.get("amazon")

            if not isinstance(amazon, dict):
                raise RuntimeError(
                    "Dati Amazon mancanti nel checkpoint per: "
                    + brano["title"]
                )

            abbinamenti.append({
                "spotify": brano,
                "skipped": False,
                "amazon": amazon,
            })
    return abbinamenti


def frase_presente(testo, frase):
    parole = normalizza(testo).split()
    cercate = normalizza(frase).split()
    if not parole or not cercate:
        return False
    return any(
        parole[i:i + len(cercate)] == cercate
        for i in range(len(parole) - len(cercate) + 1)
    )


def filtra_righe_utili(righe):
    """Rimuove badge e etichette di categoria Amazon come Explicit / E / BRANO."""
    etichette_da_scartare = {
        "e", "explicit", "brano", "song", "traccia",
        "album", "artista", "artist", "playlist", "video"
    }
    return [
        r.strip() for r in righe
        if r.strip() and r.strip().casefold() not in etichette_da_scartare
    ]


def pulisci_titolo_amazon(testo, artista_principale=""):
    """Estrae il titolo pulito rimuovendo prefissi artista, virgolette e tag [Explicit]/[Clean]."""
    s = str(testo or "").strip()
    match_virgolette = re.search(r'"([^"]+)"', s)
    if match_virgolette:
        s = match_virgolette.group(1).strip()
    elif artista_principale:
        art_esc = re.escape(artista_principale.strip())
        s = re.sub(rf"^\(?\s*{art_esc}\s*\)?\s*[-–—:]?\s*", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\s*[\[\(]\s*(?:explicit|clean)\s*[\]\)]", "", s, flags=re.IGNORECASE).strip()
    return s.strip(' "\'()')


def titolo_senza_feat(titolo):
    """Rimuove suffissi tipo '(feat. X)', '[feat. X]', '(with X)' dal titolo."""
    s = re.sub(r"\s*[\(\[\{]\s*(?:feat|ft|with)\.?\s+[^\)\]\}]+[\)\]\}]", "", str(titolo or ""), flags=re.IGNORECASE)
    return s.strip()


def titolo_senza_sottotitolo(titolo):
    """Estrae la parte principale del titolo prima di ' - ' o '(' / '[' (utile per remix lunghi)."""
    s = str(titolo or "").strip()
    s = re.split(r"\s+[-–—]\s+|\s*[\(\[]", s, maxsplit=1)[0]
    return s.strip()


def corrisponde(testo, brano, amazon_info=None):
    testo_norm = normalizza(testo)
    parole = testo_norm.split()
    if not parole:
        return False

    def seq_presente(frase_norm):
        seq = frase_norm.split()
        if not seq:
            return False
        return any(
            parole[i:i + len(seq)] == seq
            for i in range(len(parole) - len(seq) + 1)
        )

    titoli_candidati = []
    for raw_t in (
        brano.get("title"),
        titolo_senza_feat(brano.get("title")),
        titolo_senza_sottotitolo(brano.get("title")),
        (amazon_info or {}).get("titolo") if isinstance(amazon_info, dict) else None,
        titolo_senza_feat((amazon_info or {}).get("titolo")) if isinstance(amazon_info, dict) else None,
    ):
        nt = normalizza(raw_t)
        if nt and len(nt) >= 3 and nt not in titoli_candidati:
            titoli_candidati.append(nt)

    if not any(seq_presente(t) for t in titoli_candidati):
        return False

    # Se la riga letta contiene solo il titolo (es. vista playlist Amazon senza artista
    # sullo stesso blocco DOM), il match sul titolo è sufficiente.
    if testo_norm in titoli_candidati:
        return True

    artisti_candidati = []
    for a in (brano.get("artists") or []):
        na = normalizza(a)
        if na and na not in artisti_candidati:
            artisti_candidati.append(na)
    if isinstance(amazon_info, dict):
        for part in re.split(r"[,&/;]+|\bfeat\.?\b|\bft\.?\b", str(amazon_info.get("artista") or ""), flags=re.IGNORECASE):
            na = normalizza(part)
            if na and na not in artisti_candidati:
                artisti_candidati.append(na)

    return any(seq_presente(a) for a in artisti_candidati)


# ============================================================
# SPOTIFY: ELENCO (CONTROLLA_PLAYLIST) E SCELTA PER NOME ESATTO
# ============================================================

def leggi_playlist_spotify():
    print("\nCOLLEGAMENTO A SPOTIFY (RISULTATI CONTROLLA_PLAYLIST)...")
    token = spotify.access_token()

    tutte = spotify.pages(
        spotify.API + "/me/playlists?limit=50",
        token
    )

    selezionate = []

    for p in tutte:
        if not isinstance(p, dict):
            continue

        playlist_id = p.get("id")
        nome = (p.get("name") or "").strip()

        if not playlist_id or not nome:
            continue

        if p.get("public") is not True:
            continue

        nome_norm = nome.casefold()

        ammessa = (
            any(x in nome_norm for x in PAROLE_AMMESSE)
            or nome_norm in NOMI_AMMESSI
        )

        if ammessa:
            info_tracce = p.get("tracks") or p.get("items") or {}
            totale_brani = info_tracce.get("total")
            selezionate.append({
                "id": playlist_id,
                "name": nome,
                "total": totale_brani,
                "public": p.get("public"),
            })

    return token, selezionate


def scegli_playlist_spotify(playlists):
    if not playlists:
        raise RuntimeError(
            "Nessuna playlist valida trovata nei risultati di CONTROLLA_PLAYLIST."
        )

    print("\n" + "=" * 65)
    print("PLAYLIST SPOTIFY RILEVATE (CONTROLLA_PLAYLIST)")
    print("=" * 65)

    for idx, p in enumerate(playlists, 1):
        totale = (
            f" ({p['total']} brani)"
            if isinstance(p.get("total"), int)
            else ""
        )
        print(f"{idx}. {p['name']}{totale}")

    print("=" * 65)

    while True:
        nome_inserito = input(
            "Inserisci il NOME ESATTO della playlist Spotify (oppure Q per uscire): "
        ).strip()

        if nome_inserito.casefold() == "q":
            raise RuntimeError("Operazione annullata dall'utente.")

        if not nome_inserito:
            print("Inserisci un nome valido.")
            continue

        trovate = [
            p for p in playlists
            if p["name"] == nome_inserito
        ]

        if len(trovate) == 1:
            selezionata = trovate[0]
            print(
                f"\nPlaylist Spotify selezionata: {selezionata['name']}"
            )
            return selezionata

        if len(trovate) > 1:
            raise RuntimeError(
                "Esistono più playlist Spotify con lo stesso nome esatto: "
                + nome_inserito
            )

        print(
            "Nessuna playlist corrispondente al nome esatto inserito. "
            "Controlla maiuscole, spazi ed eventuali simboli e riprova."
        )


# ============================================================
# SPOTIFY: BRANI DELLA PLAYLIST SELEZIONATA
# ============================================================

def leggi_brani_spotify(token, playlist_id):
    url = (
        spotify.API
        + f"/playlists/{playlist_id}/items?limit=50"
    )

    elementi = spotify.pages(url, token)
    brani = []

    for posizione, elemento in enumerate(elementi, 1):
        brano = elemento.get("item") or elemento.get("track")

        if not brano:
            continue

        if brano.get("type") != "track":
            continue

        if brano.get("is_local") or brano.get("local"):
            continue

        titolo = brano.get("name")
        artisti = [
            str(a.get("name", "")).strip()
            for a in brano.get("artists", [])
            if a.get("name")
        ]

        if not titolo or not artisti:
            continue

        brani.append({
            "position": posizione,
            "title": titolo,
            "artists": artisti,
            "spotify_id": brano.get("id")
        })

    return brani


# ============================================================
# AMAZON: GESTIONE MODALI E NAVIGAZIONE PLAYLIST
# ============================================================

def chiudi_eventuale_modale(page):
    """Chiude eventuali banner o popup Amazon sovrapposti alla pagina."""
    scrim = page.locator(
        '[data-testid="DynamicMessageModalTemplate__scrim"]'
    )

    for _ in range(3):
        try:
            if scrim.count() == 0 or not scrim.first.is_visible():
                return
        except Exception:
            return

        try:
            page.keyboard.press("Escape")
            scrim.first.wait_for(state="hidden", timeout=2500)
            return
        except Exception:
            try:
                scrim.first.click(force=True, timeout=1500)
                scrim.first.wait_for(state="hidden", timeout=2500)
                return
            except Exception:
                pausa(page, 500)


def attendi_chiusura_modale(page):
    scrim = page.locator(
        '[data-testid="DynamicMessageModalTemplate__scrim"]'
    )

    try:
        scrim.wait_for(state="hidden", timeout=8000)
    except Exception:
        chiudi_eventuale_modale(page)


def elenca_playlist_amazon(page):
    page.goto(URL_AMAZON, wait_until="domcontentloaded")
    pausa(page, 4000)
    chiudi_eventuale_modale(page)

    page.get_by_role("button", name="Libreria").click()
    pausa(page, 4000)
    chiudi_eventuale_modale(page)
    carica_tutta_la_playlist(page)

    collegamenti = page.locator(
        'a[href*="/user-playlists/"]'
    ).evaluate_all("""
        els => els.map(e => ({
            nome: (e.innerText || '').trim(),
            url: e.href
        }))
    """)

    risultati = []
    visti = set()

    for item in collegamenti:
        nome = (item.get("nome") or "").strip()
        url = (item.get("url") or "").strip()
        if not nome or not url or url in visti:
            continue
        visti.add(url)
        risultati.append({
            "nome": nome,
            "url": url,
        })

    return risultati


def cerca_playlist_amazon(page, nome):
    collegamenti = elenca_playlist_amazon(page)

    trovate = [
        x for x in collegamenti
        if x["nome"].strip() == nome.strip()
    ]

    if not trovate:
        nome_norm = normalizza(nome)
        trovate = [
            x for x in collegamenti
            if normalizza(x["nome"]) == nome_norm
        ]

    if len(trovate) > 1:
        raise RuntimeError(
            "Esistono più playlist Amazon con il nome: " + nome
        )

    return trovate[0]["url"] if trovate else None


def risolvi_destinazione_amazon(page, playlist_spotify):
    nome_target = playlist_spotify["name"]
    sid = str(playlist_spotify.get("id") or "").strip()

    print("\n" + "=" * 65)
    print("VERIFICA PLAYLIST SU AMAZON MUSIC")
    print("=" * 65)
    print("Playlist target:", nome_target)

    # 1. Controlla prima il registro storico (amazon_playlists_map.json / archivio.json)
    mappa = carica_mappa_playlist_amazon()
    voce_nota = mappa.get(sid)
    if voce_nota and voce_nota.get("amazon_playlist_url"):
        url_salvato = voce_nota["amazon_playlist_url"]
        page.goto(url_salvato, wait_until="domcontentloaded")
        pausa(page, 3000)
        chiudi_eventuale_modale(page)
        if "/user-playlists/" in page.url:
            print(f"Trovata playlist Amazon già collegata nel registro: {url_salvato}")
            print("Modalità impostata automaticamente: AGGIORNAMENTO.")
            return "update", nome_target, url_salvato

    # 2. Altrimenti cerca nella Libreria Amazon (con match esatto o normalizzato)
    url_esistente = cerca_playlist_amazon(page, nome_target)

    if url_esistente:
        salva_mappa_playlist_amazon(sid, nome_target, url_esistente)
        print(
            f"Trovata playlist Amazon esistente: '{nome_target}'."
        )
        print("Modalità impostata automaticamente: AGGIORNAMENTO.")
        return "update", nome_target, url_esistente

    print(
        f"Nessuna playlist Amazon trovata con nome '{nome_target}'."
    )
    print(
        "Modalità impostata automaticamente: CREAZIONE NUOVA PLAYLIST "
        f"('{nome_target}')."
    )
    return "create", nome_target, None


# ============================================================
# AMAZON: RICERCA BRANI E MATCHING
# ============================================================

def apri_ricerca(page):
    page.goto(
        "https://music.amazon.it/search",
        wait_until="domcontentloaded"
    )
    pausa(page, 3000)
    chiudi_eventuale_modale(page)


def estrai_link_traccia(elemento):
    link = elemento.locator('a[href*="/tracks/"]').first
    url = None
    amazon_id = None

    if link.count() > 0:
        url = link.get_attribute("href")
        if url:
            match = re.search(r"/tracks/([A-Za-z0-9]+)", url)
            if match:
                amazon_id = match.group(1)
            if url.startswith("/"):
                url = "https://music.amazon.it" + url

    return amazon_id, url


def cerca_candidati(page, titolo, artisti):
    chiudi_eventuale_modale(page)
    ricerca = page.locator(
        '[data-testid="SearchBox_TextInput"]'
    )

    if not artisti:
        raise RuntimeError(
            "Artista Spotify mancante nella ricerca Amazon."
        )

    artista_principale = artisti[0].strip()
    query = f"{titolo} {artista_principale}".strip()
    print("RICERCA AMAZON:", query)

    ricerca.fill(query)
    ricerca.press("Enter")
    pausa(page, 4500)
    chiudi_eventuale_modale(page)

    risultati = page.locator(
        '[data-testid="HorizontalItem,SearchResultsWidget_TopResults_TrackItem"]'
    )

    candidati = []
    titolo_norm_atteso = normalizza(titolo)
    titolo_base_atteso = normalizza(titolo_senza_feat(titolo))

    def raccogli_risultati(locator_risultati):
        trovati = []
        for i in range(locator_risultati.count()):
            risultato = locator_risultati.nth(i)
            righe = filtra_righe_utili(risultato.inner_text().splitlines())

            link_traccia = risultato.locator('a[href*="/tracks/"]').first
            testo_link = link_traccia.inner_text().strip() if link_traccia.count() > 0 else ""
            aria_card = (risultato.get_attribute("aria-label") or "").strip()

            fonti_testo = list(righe)
            for extra in (testo_link, aria_card):
                if extra and extra.casefold() not in {"brano", "song", "e", "explicit"}:
                    fonti_testo.append(extra)

            if not fonti_testo:
                continue

            titolo_amazon = None
            for r in fonti_testo:
                r_pulito = pulisci_titolo_amazon(r, artista_principale)
                r_norm = normalizza(r)
                rp_norm = normalizza(r_pulito)
                if (
                    r_norm in (titolo_norm_atteso, titolo_base_atteso)
                    or rp_norm in (titolo_norm_atteso, titolo_base_atteso)
                ):
                    titolo_amazon = r_pulito
                    break

            if not titolo_amazon:
                titolo_amazon = pulisci_titolo_amazon(fonti_testo[0], artista_principale)

            artista_trovato = next(
                (
                    r for r in fonti_testo
                    if frase_presente(r, artista_principale)
                ),
                righe[1] if len(righe) > 1 else ""
            )

            amazon_id, url = estrai_link_traccia(risultato)

            trovati.append({
                "indice": i,
                "titolo": titolo_amazon,
                "artista": artista_trovato,
                "testo": "\n".join(fonti_testo),
                "id": amazon_id,
                "url": url
            })
        return trovati

    candidati = raccogli_risultati(risultati)

    if not candidati:
        titolo_corto = titolo_senza_sottotitolo(titolo)
        if titolo_corto and normalizza(titolo_corto) != normalizza(titolo):
            query_fallback = f"{titolo_corto} {artista_principale}".strip()
            print("RICERCA AMAZON (FALLBACK SENZA PARENTESI):", query_fallback)
            ricerca.fill(query_fallback)
            ricerca.press("Enter")
            pausa(page, 4500)
            chiudi_eventuale_modale(page)

            risultati = page.locator(
                '[data-testid="HorizontalItem,SearchResultsWidget_TopResults_TrackItem"]'
            )
            candidati = raccogli_risultati(risultati)

    return candidati


def leggi_candidati_visibili(page):
    risultati = page.locator(
        '[data-testid="HorizontalItem,SearchResultsWidget_TopResults_TrackItem"]'
    )

    candidati = []

    for i in range(risultati.count()):
        risultato = risultati.nth(i)
        righe_utili = filtra_righe_utili(risultato.inner_text().splitlines())

        if not righe_utili:
            continue

        amazon_id, url = estrai_link_traccia(risultato)

        candidati.append({
            "indice": i,
            "titolo": righe_utili[0] if righe_utili else "",
            "artista": righe_utili[1] if len(righe_utili) > 1 else "",
            "testo": "\n".join(righe_utili),
            "id": amazon_id,
            "url": url
        })

    return candidati


def apri_traccia_amazon(page, candidato):
    track_id = str(candidato.get("id") or "").strip()

    if not track_id or not re.fullmatch(r"[A-Za-z0-9]+", track_id):
        raise RuntimeError(
            "ID Amazon della traccia mancante o non valido."
        )

    url = f"https://music.amazon.it/tracks/{track_id}"

    page.goto(url, wait_until="domcontentloaded")
    pausa(page, 5000)

    chiudi_eventuale_modale(page)

    menu_diretto_id = page.locator(
        f'button[id="{track_id}"][data-testid="IconButton,AlbumTrackEdge_ContextMenu"]'
    )
    if menu_diretto_id.count() == 0:
        menu_diretto_id = page.locator(
            f'[id="{track_id}"][aria-label="Apre il menu"]'
        )

    if menu_diretto_id.count() == 1:
        menu_diretto_id.first.scroll_into_view_if_needed()
        chiudi_eventuale_modale(page)
        menu_diretto_id.first.click()
    elif menu_diretto_id.count() > 1:
        raise RuntimeError(
            "Più pulsanti menu corrispondono allo stesso ID Amazon: "
            + track_id
        )
    else:
        righe = page.locator(
            '[data-testid^="ListItem,track-detail-album-tracklist-track-"]'
        )
        menu = page.locator(
            '[data-testid="IconButton,AlbumTrackEdge_ContextMenu"]'
        )

        if righe.count() > 0:
            if righe.count() != menu.count():
                raise RuntimeError(
                    "Impossibile associare le tracce ai rispettivi menu Amazon "
                    f"per l'ID {track_id}."
                )

            if righe.count() == 1:
                chiudi_eventuale_modale(page)
                menu.nth(0).click()
            else:
                titolo = candidato.get("titolo", "")
                corrispondenze_titolo = []
                for i in range(righe.count()):
                    riga = righe.nth(i)
                    etichetta = riga.get_attribute("aria-label") or ""
                    righe_pulite = filtra_righe_utili(
                        riga.inner_text().splitlines()
                    )
                    titolo_ok = (
                        normalizza(etichetta) == normalizza(titolo)
                        or any(
                            normalizza(r) == normalizza(titolo)
                            for r in righe_pulite
                        )
                    )
                    if titolo_ok:
                        corrispondenze_titolo.append(i)

                if len(corrispondenze_titolo) != 1:
                    raise RuntimeError(
                        "Traccia non identificata univocamente nella pagina "
                        f"dell'ID Amazon {track_id}: {titolo}"
                    )
                chiudi_eventuale_modale(page)
                menu.nth(corrispondenze_titolo[0]).click()
        elif menu.count() == 1:
            chiudi_eventuale_modale(page)
            menu.first.click()
        else:
            raise RuntimeError(
                "Comando contestuale non trovato nella pagina della traccia "
                f"Amazon (ID: {track_id})."
            )

    pausa(page, 700)

    aggiungi = page.locator(
        '[data-testid="OverflowMenu_Option_AddToPlaylist"]:visible'
    )

    try:
        aggiungi.first.wait_for(state="visible", timeout=5000)
    except Exception:
        pass

    if aggiungi.count() != 1:
        raise RuntimeError(
            "Comando Aggiungi alla playlist non individuato "
            f"per l'ID Amazon {track_id}."
        )

    aggiungi.first.click()
    pausa(page, 1200)


def risolvi_matching(page, brano, indice, totale):
    titolo = brano["title"]
    artisti = brano["artists"]
    artista_principale = artisti[0]

    print(
        f"\n[{indice}/{totale}] "
        f"{titolo} — {artisti_testo(brano)}"
    )

    titolo_atteso = normalizza(pulisci_titolo_amazon(titolo))
    titolo_base_atteso = normalizza(titolo_senza_feat(pulisci_titolo_amazon(titolo)))

    def verifica_candidato(candidato):
        titolo_amazon_pulito = pulisci_titolo_amazon(candidato.get("titolo", ""), artista_principale)
        titolo_amazon_norm = normalizza(titolo_amazon_pulito)
        titolo_amazon_base = normalizza(titolo_senza_feat(titolo_amazon_pulito))
        artista_amazon = candidato.get("artista", "")

        titolo_ok = titolo_amazon_norm in (titolo_atteso, titolo_base_atteso) or (
            bool(titolo_amazon_base) and titolo_amazon_base in (titolo_atteso, titolo_base_atteso)
        )
        artista_ok = bool(artista_amazon) and frase_presente(
            artista_amazon,
            artista_principale
        )

        return titolo_ok and artista_ok

    def mostra_candidato(candidato):
        print("Titolo Amazon:", candidato.get("titolo", ""))
        print("Artista Amazon:", candidato.get("artista", ""))
        print("ID Amazon:", candidato.get("id", "NON DISPONIBILE"))

    apri_ricerca(page)
    candidati = cerca_candidati(page, titolo, artisti)

    esatti = [
        c for c in candidati
        if verifica_candidato(c)
    ]

    if len(esatti) == 1 and esatti[0].get("id"):
        print("MATCH AUTOMATICO CONFERMATO:")
        mostra_candidato(esatti[0])
        return esatti[0]

    if esatti:
        candidati = esatti

    while True:
        print("\n--- RISULTATI AMAZON ---")

        if candidati:
            for numero, c in enumerate(candidati, 1):
                print(
                    f"{numero}. {c['titolo']} — "
                    f"{c['artista'] or '[artista non letto]'}"
                )
        else:
            print("Nessun risultato individuato automaticamente.")

        print("\nOPERAZIONI DISPONIBILI:")
        if candidati:
            print("1, 2, 3...  Seleziona il risultato corretto")
        print("M           Ricerca manuale o incolla link Amazon")
        print("R           Ripeti la ricerca automatica")
        print("S           Salta questo brano")
        print("Q           Interrompi e conserva il checkpoint")

        try:
            scelta = input("\nLa tua scelta: ").strip().casefold()
        except EOFError:
            raise RuntimeError(
                "Operazione interrotta volontariamente (EOF stdin). "
                "Checkpoint conservato."
            )

        if scelta == "q":
            raise RuntimeError(
                "Operazione interrotta volontariamente. "
                "Checkpoint conservato."
            )

        if scelta == "s":
            print("BRANO SALTATO:", titolo)
            return {"skip": True}

        if scelta == "r":
            apri_ricerca(page)
            candidati = cerca_candidati(page, titolo, artisti)
            esatti = [
                c for c in candidati
                if verifica_candidato(c)
            ]
            if esatti:
                candidati = esatti
            continue

        if scelta == "m":
            print("\nRICERCA MANUALE AMAZON")
            print("Incolla il link diretto della traccia.")
            print("Lascia vuoto per utilizzare i risultati visibili nel browser.")
            link = input("\nLink Amazon: ").strip()

            if link:
                match_id = re.search(
                    r"/tracks/([A-Za-z0-9]+)",
                    link
                )
                if not match_id:
                    print("Link Amazon non riconosciuto.")
                    continue

                track_id = match_id.group(1)
                url = f"https://music.amazon.it/tracks/{track_id}"

                page.goto(url, wait_until="domcontentloaded")
                pausa(page, 5000)
                chiudi_eventuale_modale(page)
                titolo_pagina = page.title()

                match_dati = re.search(
                    r"Brano\s+(.+?)\s+di\s+(.+?)\s+da\s+(.+?)\s+su Amazon Music",
                    titolo_pagina,
                    re.IGNORECASE
                )

                if not match_dati:
                    print(
                        "Traccia non accessibile o non riconosciuta "
                        "dalla pagina Amazon."
                    )
                    continue

                candidato = {
                    "indice": -1,
                    "titolo": match_dati.group(1).strip(),
                    "artista": match_dati.group(2).strip(),
                    "testo": titolo_pagina,
                    "id": track_id,
                    "url": url
                }

                print("\nMATCH MANUALE ACQUISITO:")
                mostra_candidato(candidato)
                return candidato

            print("\nSeleziona il risultato corretto nel browser.")
            input("Quando hai visualizzato i risultati, premi INVIO...")
            pausa(page, 2000)
            candidati = leggi_candidati_visibili(page)
            continue

        if scelta.isdigit():
            numero = int(scelta)

            if 1 <= numero <= len(candidati):
                selezionato = candidati[numero - 1]

                print("\nRISULTATO SELEZIONATO:")
                mostra_candidato(selezionato)

                if not verifica_candidato(selezionato):
                    print(
                        "\nATTENZIONE: titolo o artista non coincidono "
                        "con Spotify. Risultato rifiutato."
                    )
                    continue

                if not selezionato.get("id"):
                    print(
                        "\nID Amazon non disponibile. "
                        "Usa M e incolla il link diretto della traccia."
                    )
                    continue

                conferma = input(
                    "\nConfermi questo abbinamento? (S/N): "
                ).strip().casefold()

                if conferma == "s":
                    return selezionato

                continue

        print("Scelta non valida. Riprova.")


def completa_matching(page, brani, checkpoint):
    print("\n" + "=" * 65)
    print("FASE 1 - VERIFICA DI TUTTI I BRANI")
    print("Nessuna playlist Amazon verrà modificata in questa fase.")
    print("=" * 65)

    voci = checkpoint.setdefault("tracks", {})

    for i, brano in enumerate(brani, 1):
        chiave = chiave_brano(brano)
        salvato = voci.get(chiave)

        if salvato and salvato.get("status") == "skipped":
            print(
                f"\n[{i}/{len(brani)}] GIÀ SALTATO: "
                f"{brano['title']}"
            )
            continue

        if salvato and salvato.get("status") == "matched":
            amazon = salvato.get("amazon") or {}
            spotify_salvato = salvato.get("spotify", {})

            dati_coerenti = (
                normalizza(spotify_salvato.get("title", ""))
                == normalizza(brano["title"])
                and [
                    normalizza(a) for a in spotify_salvato.get("artists", [])
                ]
                == [
                    normalizza(a) for a in brano["artists"]
                ]
            )

            if (
                dati_coerenti
                and amazon.get("id")
                and amazon.get("url")
            ):
                print(
                    f"\n[{i}/{len(brani)}] GIÀ VERIFICATO: "
                    f"{brano['title']} "
                    f"(ID Amazon: {amazon['id']})"
                )
                continue

            print(
                f"\n[{i}/{len(brani)}] ABBINAMENTO INCOMPLETO: "
                f"{brano['title']}"
            )
            print("È necessario verificare nuovamente la traccia.")

        candidato = risolvi_matching(page, brano, i, len(brani))

        if candidato.get("skip"):
            voci[chiave] = {
                "status": "skipped",
                "spotify": brano,
            }
        else:
            if not candidato.get("id") or not candidato.get("url"):
                raise RuntimeError(
                    "Abbinamento senza ID o URL Amazon: "
                    + brano["title"]
                    + ". Il checkpoint precedente è conservato."
                )

            voci[chiave] = {
                "status": "matched",
                "spotify": brano,
                "amazon": candidato,
            }

        salva_checkpoint(checkpoint)

    checkpoint["phase"] = "sync"
    salva_checkpoint(checkpoint)

    print("\nMATCHING COMPLETATO. Tutti i brani sono abbinati o saltati.")
    return abbinamenti_da_checkpoint(brani, checkpoint)


# ============================================================
# AMAZON: CREAZIONE E AGGIUNTA
# ============================================================

def crea_playlist_da_menu(page, nome):
    page.get_by_text("Crea playlist", exact=True).click()
    pausa(page, 1500)

    campo = page.locator(
        'input[placeholder="Nome playlist…"]'
    )
    campo.fill(nome)

    page.get_by_role(
        "button", name="Salva", exact=True
    ).click()

    pausa(page, 3000)


def aggiungi_brano(page, brano, nome_playlist, url_playlist):
    scelto = brano["amazon"]

    track_id = str(scelto.get("id") or "").strip()
    track_url = str(scelto.get("url") or "").strip()

    if not track_id or not re.fullmatch(r"[A-Za-z0-9]+", track_id) or not track_url:
        raise RuntimeError(
            "Aggiunta bloccata: ID o URL Amazon mancante o non valido per "
            + brano["title"]
        )

    print(
        "\nAGGIUNTA DIRETTA TRAMITE ID AMAZON:",
        track_id
    )

    apri_traccia_amazon(page, scelto)

    if url_playlist is None:
        crea_playlist_da_menu(page, nome_playlist)

        url_playlist = cerca_playlist_amazon(
            page, nome_playlist
        )

        if not url_playlist:
            raise RuntimeError(
                "Playlist creata ma non individuata."
            )

        return url_playlist

    titoli = page.locator(
        '[data-testid="PlaylistItem_Title"]'
    )

    try:
        titoli.first.wait_for(state="visible", timeout=8000)
    except Exception:
        pass

    def trova_voce_playlist():
        esatte = []
        for idx in range(titoli.count()):
            el = titoli.nth(idx)
            if el.inner_text().strip() == nome_playlist.strip():
                esatte.append(el)
        if esatte:
            return esatte
        nome_norm = normalizza(nome_playlist)
        norm = []
        for idx in range(titoli.count()):
            el = titoli.nth(idx)
            if normalizza(el.inner_text()) == nome_norm:
                norm.append(el)
        return norm

    trovate = trova_voce_playlist()

    # Se la lista delle playlist nel dialog ha virtual scroll, scorre il contenitore del dialog
    if not trovate and titoli.count() > 0:
        for _ in range(10):
            try:
                titoli.last.scroll_into_view_if_needed(timeout=1500)
                pausa(page, 500)
            except Exception:
                break
            trovate = trova_voce_playlist()
            if trovate:
                break

    if len(trovate) != 1:
        raise RuntimeError(
            "Playlist Amazon non identificata in modo univoco: "
            + nome_playlist
        )

    trovate[0].scroll_into_view_if_needed()
    trovate[0].click()
    pausa(page, 1200)

    # Se Amazon mostra il popup "Già presente nella playlist -> Aggiungi comunque"
    for label_conferma in ("Aggiungi comunque", "Add anyway", "Aggiungi"):
        btn_dup = page.get_by_role("button", name=label_conferma, exact=True)
        try:
            if btn_dup.count() == 1 and btn_dup.first.is_visible():
                btn_dup.first.click()
                pausa(page, 1000)
                break
        except Exception:
            pass

    attendi_chiusura_modale(page)
    pausa(page, 2500)

    return url_playlist


# ============================================================
# AMAZON: LETTURA E RIMOZIONE BRANI ESTRANEI
# ============================================================

def carica_tutta_la_playlist(page):
    """Scorre gradualmente la pagina per forzare il caricamento degli elementi."""
    altezza_precedente = -1
    for _ in range(15):
        altezza_attuale = page.evaluate("document.body.scrollHeight")
        if altezza_attuale == altezza_precedente:
            break
        altezza_precedente = altezza_attuale
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        pausa(page, 1000)
    page.evaluate("window.scrollTo(0, 0)")
    pausa(page, 800)


def leggi_righe_playlist(page):
    """Legge tutte le righe della playlist scorrendo dall'alto in basso senza dipendere da classi CSS hash."""
    chiudi_eventuale_modale(page)
    try:
        page.locator('[data-testid="IconButton,PlaylistTrack_ContextMenu"]').first.wait_for(
            state="attached",
            timeout=5000,
        )
    except Exception:
        pass
    page.evaluate("window.scrollTo(0, 0)")
    pausa(page, 900)

    righe_raccolte = []
    chiavi_viste = set()

    for step in range(25):
        dati_step = page.evaluate("""
            () => {
                const btns = Array.from(document.querySelectorAll('[data-testid="IconButton,PlaylistTrack_ContextMenu"]'));
                return btns.map((btn, idx) => {
                    const label = btn.getAttribute('aria-label') || '';
                    const row = btn.closest('[data-testid^="ListItem"]')
                        || btn.closest('[role="row"]')
                        || btn.parentElement?.parentElement?.parentElement;
                    const text = row ? (row.innerText || '') : '';
                    const rect = (row || btn).getBoundingClientRect();
                    return {
                        label,
                        text,
                        y: Math.round((rect.top + window.scrollY) / 10),
                        idx
                    };
                });
            }
        """)

        for item in dati_step:
            etichetta = item.get("label") or ""
            prefisso = "Altre opzioni per "
            if not etichetta.startswith(prefisso):
                continue

            titolo = etichetta.replace(prefisso, "", 1).strip()
            righe_pulite = filtra_righe_utili((item.get("text") or "").splitlines())
            testo = "\n".join(righe_pulite)
            if not testo:
                testo = titolo

            y_pos = item.get("y", step * 100 + item.get("idx", 0))
            chiave_riga = f"{y_pos}||{titolo}||{normalizza(testo)}"
            if chiave_riga not in chiavi_viste:
                chiavi_viste.add(chiave_riga)
                righe_raccolte.append({
                    "titolo": titolo,
                    "testo": testo,
                })

        in_fondo = page.evaluate(
            "(window.innerHeight + window.scrollY) >= (document.body.scrollHeight - 40)"
        )
        if in_fondo:
            break
        page.evaluate("window.scrollBy(0, Math.max(450, Math.floor(window.innerHeight * 0.7)))")
        pausa(page, 750)

    page.evaluate("window.scrollTo(0, 0)")
    pausa(page, 400)
    return righe_raccolte


def rimuovi_brani_estranei(
    page, abbinati, saltati, checkpoint
):
    """
    Mantiene una copia dei brani abbinati.
    Protegge integralmente le righe corrispondenti ai brani saltati.
    Rimuove solo brani estranei e duplicati dei brani abbinati.
    """
    righe = leggi_righe_playlist(page)
    da_rimuovere = []
    ambigue = []
    mantenuti = set()

    for riga in righe:
        match_abbinati = [
            i for i, abb in enumerate(abbinati)
            if corrisponde(riga["testo"], abb["spotify"], abb.get("amazon"))
        ]
        match_saltati = [
            i for i, abb in enumerate(saltati)
            if corrisponde(riga["testo"], abb["spotify"], abb.get("amazon"))
        ]

        if len(match_abbinati) + len(match_saltati) > 1:
            ambigue.append(riga)
            continue

        if len(match_saltati) == 1:
            continue

        if len(match_abbinati) == 1:
            indice = match_abbinati[0]
            if indice not in mantenuti:
                mantenuti.add(indice)
            else:
                da_rimuovere.append(riga)
            continue

        titoli_sorgente = [
            normalizza(abb["spotify"]["title"])
            for abb in abbinati + saltati
        ]
        if normalizza(riga["titolo"]) in titoli_sorgente:
            ambigue.append(riga)
        else:
            da_rimuovere.append(riga)

    print("\nBRANI AMAZON:", len(righe))
    print("BRANI SPOTIFY DA SINCRONIZZARE:", len(abbinati))
    print("BRANI SPOTIFY SALTATI E PROTETTI:", len(saltati))
    print("BRANI ESTRANEI O DUPLICATI:", len(da_rimuovere))

    if ambigue:
        print("\nATTENZIONE: MATCH AMBIGUI. Nessuna rimozione eseguita.")
        for riga in ambigue:
            print(riga["testo"])
        raise RuntimeError(
            "Pulizia interrotta: righe ambigue nella playlist Amazon."
        )

    if len(mantenuti) != len(abbinati):
        mancanti = [
            abbinati[i]["spotify"]["title"]
            for i in range(len(abbinati))
            if i not in mantenuti
        ]
        raise RuntimeError(
            "Impossibile identificare tutti i brani abbinati "
            "nella playlist Amazon: " + ", ".join(mancanti)
        )

    def trova_pulsante_menu_bersaglio(bersaglio):
        etichetta_attesa = "Altre opzioni per " + bersaglio["titolo"]
        bersaglio_norm = normalizza(bersaglio["testo"])
        titolo_bersaglio_norm = normalizza(bersaglio["titolo"])

        page.evaluate("window.scrollTo(0, 0)")
        pausa(page, 400)

        for _ in range(25):
            menu = page.locator(
                '[data-testid="IconButton,PlaylistTrack_ContextMenu"]'
            )
            candidati_titolo = []
            for i in range(menu.count()):
                pulsante = menu.nth(i)
                etichetta = (pulsante.get_attribute("aria-label") or "").strip()
                if (
                    etichetta == etichetta_attesa
                    or normalizza(etichetta.replace("Altre opzioni per ", "", 1)) == titolo_bersaglio_norm
                ):
                    riga = pulsante.locator(
                        "xpath=ancestor::*[@data-testid[starts-with(., 'ListItem')] or @role='row'][1]"
                    )
                    testo_riga = ""
                    if riga.count() == 1:
                        testo_riga = "\n".join(
                            filtra_righe_utili(riga.inner_text().splitlines())
                        )
                    testo_norm = normalizza(testo_riga)
                    if testo_norm == bersaglio_norm or (
                        bersaglio_norm and bersaglio_norm in testo_norm
                    ):
                        return pulsante
                    candidati_titolo.append(pulsante)

            if candidati_titolo:
                return candidati_titolo[0]

            in_fondo = page.evaluate(
                "(window.innerHeight + window.scrollY) >= (document.body.scrollHeight - 40)"
            )
            if in_fondo:
                break
            page.evaluate("window.scrollBy(0, Math.max(450, Math.floor(window.innerHeight * 0.7)))")
            pausa(page, 500)

        return None

    rimossi = 0
    for bersaglio in da_rimuovere:
        righe_attuali = leggi_righe_playlist(page)
        presenti = [
            r for r in righe_attuali
            if normalizza(r["titolo"]) == normalizza(bersaglio["titolo"])
        ]
        if not presenti:
            continue

        pulsante_menu = trova_pulsante_menu_bersaglio(bersaglio)
        if pulsante_menu is None:
            raise RuntimeError(
                "Menu del brano da rimuovere non individuato: "
                + bersaglio["titolo"]
            )

        chiudi_eventuale_modale(page)
        pulsante_menu.scroll_into_view_if_needed()
        pausa(page, 300)
        pulsante_menu.click()
        pausa(page, 700)

        comando = page.locator(
            '[data-testid="OverflowMenu_Option_RemoveFromPlaylist"]:visible'
        )
        try:
            comando.first.wait_for(state="visible", timeout=5000)
        except Exception:
            pass

        if comando.count() != 1:
            raise RuntimeError(
                "Comando di rimozione non univoco per: "
                + bersaglio["titolo"]
            )

        print("RIMOZIONE:", bersaglio["titolo"])
        comando.first.click()
        pausa(page, 1800)

        dopo = leggi_righe_playlist(page)
        conteggio_dopo = sum(
            normalizza(r["titolo"]) == normalizza(bersaglio["titolo"])
            and normalizza(r["testo"]) == normalizza(bersaglio["testo"])
            for r in dopo
        )
        conteggio_prima = sum(
            normalizza(r["titolo"]) == normalizza(bersaglio["titolo"])
            and normalizza(r["testo"]) == normalizza(bersaglio["testo"])
            for r in righe_attuali
        )
        if conteggio_dopo >= conteggio_prima:
            raise RuntimeError(
                "Rimozione non verificata per: " + bersaglio["titolo"]
            )

        rimossi += 1
        checkpoint["removed_count"] = checkpoint.get("removed_count", 0) + 1
        salva_checkpoint(checkpoint)

    righe_finali = leggi_righe_playlist(page)
    for abb in abbinati:
        conteggio = sum(
            corrisponde(r["testo"], abb["spotify"], abb.get("amazon"))
            for r in righe_finali
        )
        if conteggio != 1:
            raise RuntimeError(
                "Verifica finale fallita per il brano abbinato: "
                + abb["spotify"]["title"]
            )

    print("\nRIMOZIONI E VERIFICA COMPLETATE.")
    return rimossi


# ============================================================
# SINCRONIZZAZIONE
# ============================================================

def sincronizza(page, brani, abbinamenti, nome, checkpoint):
    print("\n" + "=" * 65)
    print("FASE 2 - SINCRONIZZAZIONE AMAZON")
    print("=" * 65)

    abbinati = [
        a for a in abbinamenti
        if not a.get("skipped")
    ]
    saltati = [
        a for a in abbinamenti
        if a.get("skipped")
    ]

    url_playlist = checkpoint.get("amazon_playlist_url")

    if not url_playlist:
        url_playlist = cerca_playlist_amazon(page, nome)
        if url_playlist:
            checkpoint["amazon_playlist_url"] = url_playlist
            salva_checkpoint(checkpoint)

    if not abbinati and not url_playlist:
        print(
            "Tutti i brani sono stati saltati e la playlist Amazon "
            "non esiste: nessuna modifica eseguita."
        )
        checkpoint["phase"] = "completed"
        salva_checkpoint(checkpoint)
        salva_mappa_playlist_amazon(
            checkpoint.get("spotify_playlist_id"),
            nome,
            url_playlist,
        )
        return

    aggiunti = 0
    gia_presenti = 0

    for i, abbinamento in enumerate(abbinamenti, 1):
        if abbinamento.get("skipped"):
            print(
                f"[{i}/{len(brani)}] SALTATO, non modifico: "
                f"{abbinamento['spotify']['title']}"
            )
            continue

        brano = abbinamento["spotify"]
        amazon = abbinamento.get("amazon", {})

        if not amazon.get("id") or not amazon.get("url"):
            raise RuntimeError(
                "ID o URL Amazon mancante per: " + brano["title"]
                + ". Nessuna modifica eseguita per questo brano."
            )

        print(
            f"\n[{i}/{len(brani)}] CONTROLLO: "
            f"{brano['title']} — {artisti_testo(brano)}"
        )

        if url_playlist:
            page.goto(url_playlist, wait_until="domcontentloaded")
            pausa(page, 2500)
            chiudi_eventuale_modale(page)

            righe = leggi_righe_playlist(page)

            presente = any(
                corrisponde(r["testo"], brano, amazon)
                for r in righe
            )

            if presente:
                print("GIÀ PRESENTE:", brano["title"])
                gia_presenti += 1
                checkpoint["tracks"][chiave_brano(brano)]["sync_status"] = (
                    "present_verified"
                )
                salva_checkpoint(checkpoint)
                continue

        print("AGGIUNGO:", brano["title"])

        url_playlist = aggiungi_brano(
            page,
            {
                **brano,
                "amazon": amazon
            },
            nome,
            url_playlist
        )

        if not url_playlist:
            raise RuntimeError(
                "URL della playlist Amazon non disponibile."
            )

        checkpoint["amazon_playlist_url"] = url_playlist
        salva_checkpoint(checkpoint)

        presente_dopo = False
        righe_lette_verifica = []
        for tentativo in range(3):
            page.goto(url_playlist, wait_until="domcontentloaded")
            pausa(page, 3500 + tentativo * 2000)
            chiudi_eventuale_modale(page)
            righe_lette_verifica = leggi_righe_playlist(page)
            if any(corrisponde(r["testo"], brano, amazon) for r in righe_lette_verifica):
                presente_dopo = True
                break

        if not presente_dopo:
            print(f"Righe lette nella playlist Amazon ({len(righe_lette_verifica)}):")
            for r in righe_lette_verifica:
                print(" -", r["testo"].replace("\n", " | "))
            raise RuntimeError(
                "Aggiunta non verificata: " + brano["title"]
            )

        aggiunti += 1
        checkpoint["tracks"][chiave_brano(brano)]["sync_status"] = (
            "added_verified"
        )
        salva_checkpoint(checkpoint)

        print("AGGIUNTA VERIFICATA.")

    if not url_playlist:
        raise RuntimeError(
            "Non è stato possibile individuare o creare la playlist Amazon."
        )

    page.goto(url_playlist, wait_until="domcontentloaded")
    pausa(page, 3500)
    chiudi_eventuale_modale(page)

    righe_pre_pulizia = leggi_righe_playlist(page)

    mancanti = [
        a["spotify"]["title"]
        for a in abbinati
        if not any(
            corrisponde(r["testo"], a["spotify"], a.get("amazon"))
            for r in righe_pre_pulizia
        )
    ]

    if mancanti:
        raise RuntimeError(
            "Verifica aggiunte fallita prima della pulizia. Brani mancanti: "
            + ", ".join(mancanti)
        )

    checkpoint["phase"] = "cleanup"
    salva_checkpoint(checkpoint)

    print("\n" + "=" * 65)
    print("FASE 3 - PULIZIA BRANI ESTRANEI E DUPLICATI")
    print("=" * 65)

    rimossi = rimuovi_brani_estranei(
        page,
        abbinati,
        saltati,
        checkpoint
    )

    page.goto(url_playlist, wait_until="domcontentloaded")
    pausa(page, 3000)
    chiudi_eventuale_modale(page)
    righe_finali = leggi_righe_playlist(page)

    print("\n" + "=" * 65)
    print("RIEPILOGO SINCRONIZZAZIONE COMPLETATA")
    print("=" * 65)
    print("Playlist Spotify:", checkpoint.get("spotify_playlist_name", ""))
    print("Playlist Amazon:", nome)
    print("Brani Spotify:", len(brani))
    print("Abbinati:", len(abbinati))
    print("Saltati e protetti:", len(saltati))
    print("Già presenti:", gia_presenti)
    print("Aggiunti:", aggiunti)
    print("Rimossi da Amazon:", rimossi)
    print("Brani nella playlist finale:", len(righe_finali))
    print("URL Playlist Amazon:", url_playlist)
    print("=" * 65)

    checkpoint["amazon_playlist_url"] = url_playlist
    checkpoint["phase"] = "completed"
    salva_checkpoint(checkpoint)
    salva_mappa_playlist_amazon(
        checkpoint.get("spotify_playlist_id"),
        nome,
        url_playlist,
    )

    print("Sincronizzazione e pulizia completate. Checkpoint e registro aggiornati.")


# ============================================================
# PROGRAMMA PRINCIPALE
# ============================================================

def main():
    print("\nMUSICABBONA - SPOTIFY -> AMAZON MUSIC")
    print("SINCRONIZZAZIONE INTERATTIVA PLAYLIST")
    print("=" * 65)

    auto_close = "--auto-close" in sys.argv
    nome_da_cli = None
    if "--playlist" in sys.argv:
        idx = sys.argv.index("--playlist")
        if idx + 1 < len(sys.argv):
            nome_da_cli = sys.argv[idx + 1].strip()

    token, playlists_spotify = leggi_playlist_spotify()

    if nome_da_cli:
        trovate = [p for p in playlists_spotify if p["name"] == nome_da_cli]
        if len(trovate) != 1:
            raise RuntimeError(
                f"Playlist Spotify '{nome_da_cli}' non trovata in modo univoco."
            )
        playlist_scelta = trovate[0]
        print(f"\nPlaylist Spotify selezionata automaticamente: {playlist_scelta['name']}")
    else:
        playlist_scelta = scegli_playlist_spotify(playlists_spotify)

    brani = leggi_brani_spotify(token, playlist_scelta["id"])
    print("\nBrani letti da Spotify:", len(brani))

    if not brani:
        raise RuntimeError("La playlist Spotify non contiene brani validi.")

    for i, brano in enumerate(brani, 1):
        print(f"{i}. {brano['title']} — {artisti_testo(brano)}")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILO_AMAZON),
            headless=False
        )
        storage_state_path = CARTELLA / "amazon_storage_state.json"
        if storage_state_path.exists():
            try:
                stato = json.loads(storage_state_path.read_text(encoding="utf-8"))
                cookies = stato.get("cookies", [])
                if cookies:
                    context.add_cookies(cookies)
                    print(f"Caricati {len(cookies)} cookie da amazon_storage_state.json")
            except Exception as e:
                print(f"Avviso: impossibile caricare amazon_storage_state.json: {e}")

        page = (
            context.pages[0]
            if context.pages
            else context.new_page()
        )

        try:
            modalita_op, nome_amazon, url_amazon = risolvi_destinazione_amazon(
                page,
                playlist_scelta
            )

            checkpoint = carica_o_crea_checkpoint(
                playlist=playlist_scelta,
                brani=brani,
                nome_amazon=nome_amazon,
                modalita_operazione=modalita_op,
                url_amazon=url_amazon,
            )

            tracce_checkpoint = checkpoint.get("tracks", {})
            matching_incompleto = (
                checkpoint.get("phase") == "matching"
            )

            for brano in brani:
                voce = tracce_checkpoint.get(chiave_brano(brano), {})

                if voce.get("status") == "skipped":
                    continue

                amazon = voce.get("amazon", {})

                if (
                    voce.get("status") != "matched"
                    or not amazon.get("id")
                    or not amazon.get("url")
                ):
                    matching_incompleto = True
                    break

            if matching_incompleto:
                print("\nCHECKPOINT INCOMPLETO: riprendo il matching.")
                abbinamenti = completa_matching(
                    page, brani, checkpoint
                )
            else:
                print("\nCHECKPOINT COMPLETO: utilizzo gli abbinamenti salvati.")
                abbinamenti = abbinamenti_da_checkpoint(
                    brani, checkpoint
                )

            print("\nMatching completo: inizia la sincronizzazione Amazon.")
            sincronizza(
                page,
                brani,
                abbinamenti,
                nome_amazon,
                checkpoint
            )
            print("\nOPERAZIONE TERMINATA.")
        finally:
            if not auto_close and sys.stdin.isatty():
                try:
                    input("\nPremi INVIO per chiudere il browser...")
                except EOFError:
                    pass
            context.close()


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        if "annullata" in str(e).casefold() or "interrotta volontariamente" in str(e).casefold():
            print(f"\n{e}")
        else:
            raise
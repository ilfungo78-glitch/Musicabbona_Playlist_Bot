
import os
import json
import re

p = "dati/playlist"

nomi = [
    "Ambrogio Isgrò", "Ambrogio Isgro",
    "Tonino Mancuso", "Nessun Confine",
    "Il Rimanente", "Salvatore Parrocchiale",
    "Benny", "Benedetto Recupero",
    "Enzo Bilardo", "Franco Mancuso",
    "Bartolo Mancuso", "Nico Isgrò", "Nico Isgro",
    "Marco Isgrò", "Marco Isgro",
    "Fabrizio Scibilia", "Francesco La Macchia",
    "Giuseppe", "Peppe Ragno",
    "Alessandro Bilardo", "Piero Lamancusa",
    "Salvo Maio", "Miscela Sonica",
    "Barfly", "flm"
]

risultati = []

for f in sorted(os.listdir(p)):
    if not f.endswith(".json"):
        continue

    with open(os.path.join(p, f), encoding="utf-8") as file:
        d = json.load(file)

    nome = d.get("name", "")
    m = re.match(r"^Musicabbona\s+(\d{2})\s+-", nome)

    if not m or not 1 <= int(m.group(1)) <= 48:
        continue

    descrizione = str(d.get("description", ""))
    testo = (nome + " " + descrizione).lower()

    trovati = [n for n in nomi if n.lower() in testo]

    if trovati:
        risultati.append(
            f"{nome} | {d.get('spotify_id', '')} | {descrizione}"
        )

if risultati:
    print("\n".join(risultati))
else:
    print("Nessuna attribuzione personale trovata nelle descrizioni delle Musicabbona 01-48.")

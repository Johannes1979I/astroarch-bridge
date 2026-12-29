"""Catalogo degli oggetti da fotografare, letto dai cataloghi di KStars del Pi.

Fonti (le stesse che usa KStars/Ekos, quindi niente dati da scaricare):
- OpenNGC.kscat (NGC + IC + Messier), di solito in /usr/share/kstars
- 4_SharplessHIIregionCatalog_2.kscat (Sh2), di solito in ~/.local/share/kstars
Sono database SQLite con tabella `cat`.

Dei ~13.000 oggetti si tengono quelli che vale la pena fotografare con un
telescopio amatoriale: tutti i Messier, le galassie luminose o grandi, le
nebulose estese, le planetarie luminose, gli ammassi notevoli, i resti di
supernova estesi e le grandi regioni Sh2 (scartando quelle che sono lo stesso
oggetto di un NGC/IC già in lista).
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
from glob import glob
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

# Tipi di oggetto di KStars (SkyObject::TYPE)
OPEN_CLUSTER, GLOBULAR, NEBULA, PLANETARY, SNR, GALAXY = 3, 4, 5, 6, 7, 8

CATEGORIE = [
    ("galassie", "Galassie"),
    ("nebulose", "Nebulose"),
    ("planetarie", "Nebulose planetarie"),
    ("ammassi", "Ammassi stellari"),
    ("resti_supernova", "Resti di supernova"),
]
_CAT_DI_TIPO = {GALAXY: "galassie", NEBULA: "nebulose", PLANETARY: "planetarie",
                OPEN_CLUSTER: "ammassi", GLOBULAR: "ammassi", SNR: "resti_supernova"}
TIPO_IT = {GALAXY: "galassia", NEBULA: "nebulosa", PLANETARY: "nebulosa planetaria",
           OPEN_CLUSTER: "ammasso aperto", GLOBULAR: "ammasso globulare", SNR: "resto di supernova"}

# Nomi italiani dei soggetti più noti (il catalogo li ha solo in inglese)
NOMI_IT = {
    "M 1": "Nebulosa Granchio", "M 8": "Nebulosa Laguna", "M 11": "Ammasso Anatra Selvatica",
    "M 13": "Grande Ammasso di Ercole", "M 16": "Nebulosa Aquila", "M 17": "Nebulosa Omega",
    "M 20": "Nebulosa Trifida", "M 27": "Nebulosa Manubrio", "M 31": "Galassia di Andromeda",
    "M 33": "Galassia del Triangolo", "M 42": "Grande Nebulosa di Orione", "M 43": "Nebulosa di De Mairan",
    "M 44": "Presepe", "M 45": "Pleiadi", "M 51": "Galassia Vortice", "M 57": "Nebulosa Anello",
    "M 63": "Galassia Girasole", "M 64": "Galassia Occhio Nero", "M 76": "Piccola Nebulosa Manubrio",
    "M 78": "Nebulosa di Orione M78", "M 81": "Galassia di Bode", "M 82": "Galassia Sigaro",
    "M 83": "Galassia Girandola del Sud", "M 97": "Nebulosa Civetta", "M 101": "Galassia Girandola",
    "M 104": "Galassia Sombrero",
    "NGC 7000": "Nebulosa Nord America", "IC 5070": "Nebulosa Pellicano", "IC 1805": "Nebulosa Cuore",
    "IC 1848": "Nebulosa Anima", "NGC 2237": "Nebulosa Rosetta", "IC 434": "Nebulosa Testa di Cavallo",
    "NGC 2024": "Nebulosa Fiamma", "NGC 6960": "Velo occidentale", "NGC 6992": "Velo orientale",
    "NGC 6995": "Velo orientale (NGC 6995)", "NGC 2264": "Nebulosa Cono / Albero di Natale",
    "IC 1396": "Nebulosa Proboscide d'Elefante", "NGC 7635": "Nebulosa Bolla", "NGC 281": "Nebulosa Pac-Man",
    "NGC 1499": "Nebulosa California", "IC 405": "Nebulosa Stella Fiammeggiante", "IC 410": "Nebulosa Girini",
    "NGC 6888": "Nebulosa Crescente", "NGC 7293": "Nebulosa Elica", "IC 5146": "Nebulosa Bozzolo",
    "NGC 2359": "Elmo di Thor", "NGC 7023": "Nebulosa Iris", "NGC 1977": "Nebulosa Uomo che Corre",
    "NGC 869": "Doppio Ammasso di Perseo (h)", "NGC 884": "Doppio Ammasso di Perseo (χ)",
    "IC 342": "Galassia Nascosta", "NGC 253": "Galassia dello Scultore", "NGC 4565": "Galassia Ago",
    "NGC 4631": "Galassia Balena", "NGC 2392": "Nebulosa Eschimese", "NGC 6543": "Nebulosa Occhio di Gatto",
    "IC 443": "Nebulosa Medusa", "Sh2 155": "Nebulosa Grotta", "Sh2 240": "Simeis 147 (Spaghetti)",
    "NGC 7380": "Nebulosa Mago", "NGC 2174": "Nebulosa Testa di Scimmia", "NGC 6946": "Galassia Fuochi d'Artificio",
    "IC 59": "Nebulosa Fantasma di Cassiopea", "IC 63": "Nebulosa Fantasma di Cassiopea (IC 63)",
}

_PERCORSI = [
    "/usr/share/kstars", "~/.local/share/kstars", "/usr/local/share/kstars",
    "~/.local/share/kstars/catalogs",
]


def trova_cataloghi(extra: list[str] | None = None) -> list[Path]:
    """File .kscat utili (OpenNGC e Sharpless) presenti sul sistema."""
    trovati: list[Path] = []
    for base in (extra or []) + _PERCORSI:
        for f in glob(os.path.join(os.path.expanduser(base), "*.kscat")):
            n = os.path.basename(f).lower()
            if ("openngc" in n or "sharpless" in n) and Path(f) not in trovati:
                trovati.append(Path(f))
    return trovati


def _comune(lungo: str | None) -> str:
    sigle = re.compile(r"^(PGC|UGC|NGC|IC|MCG|ESO|CGCG|UGCA|Mrk|Arp|Abell|Cr|Mel|Tr|Ced|LBN|LDN|vdB|Sh2|"
                       r"HCG|PK|PN|Stock|Berk|King|M)\b")
    parti = [p.strip() for p in (lungo or "").split(",")]
    return ", ".join(p for p in parti if p and not sigle.match(p) and re.search(r"[a-z]", p))


def _da_fotografare(tipo: int, mag, a: float, nome: str, comune: str) -> bool:
    if nome.startswith("M "):
        return True
    if nome in NOMI_IT:
        return True
    m = 99.0 if mag is None else float(mag)
    if tipo == GALAXY:
        return (m <= 11.0 and a >= 2.5) or m <= 10.0
    if tipo == NEBULA:
        return m <= 10.0 or a >= 8.0 or bool(comune)
    if tipo == PLANETARY:
        return m <= 11.5 or a >= 1.0
    if tipo == SNR:
        return a >= 10.0 or bool(comune)
    if tipo == OPEN_CLUSTER:
        return m <= 7.5 and a >= 10.0
    if tipo == GLOBULAR:
        return m <= 9.0
    return False


def carica(file: list[Path] | None = None) -> list[dict]:
    """Oggetti da fotografare: dict con id, nome, comune, tipo, categoria,
    ra, dec (J2000, gradi), mag, a, b (arcmin), messier, catalogo."""
    file = file if file is not None else trova_cataloghi()
    ogg: list[dict] = []
    sh2: list[dict] = []
    for f in file:
        try:
            con = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
        except sqlite3.Error as e:
            log.warning("catalogo %s non leggibile: %s", f, e)
            continue
        try:
            colonne = {r[1] for r in con.execute("pragma table_info(cat)")}
            sharpless = "sharpless" in f.name.lower()
            sel = ["type", "ra", "dec", "name", "major_axis", "minor_axis",
                   "magnitude" if "magnitude" in colonne else "NULL",
                   "long_name" if "long_name" in colonne else "NULL"]
            for tipo, ra, dec, nome, a, b, mag, lungo in con.execute(f"select {', '.join(sel)} from cat"):
                if tipo not in _CAT_DI_TIPO or ra is None or dec is None or not nome:
                    continue
                a = float(a or 0)
                comune = _comune(lungo)
                if sharpless:
                    if a >= 30.0 or nome in NOMI_IT:
                        sh2.append(_voce(tipo, ra, dec, nome, a, b, None, comune, "Sh2"))
                    continue
                if _da_fotografare(tipo, mag, a, nome, comune):
                    ogg.append(_voce(tipo, ra, dec, nome, a, b, mag, comune,
                                     "M" if nome.startswith("M ") else "NGC/IC"))
        except sqlite3.Error as e:
            log.warning("catalogo %s: %s", f, e)
        finally:
            con.close()
    # Sh2 che coincidono con un oggetto già in lista (es. Sh2 117 = NGC 7000): via
    if ogg and sh2:
        ra = np.array([o["ra"] for o in ogg]) * np.pi / 180
        de = np.array([o["dec"] for o in ogg]) * np.pi / 180
        for s in sh2:
            r, d = s["ra"] * np.pi / 180, s["dec"] * np.pi / 180
            sep = np.degrees(np.arccos(np.clip(np.sin(d) * np.sin(de) + np.cos(d) * np.cos(de) * np.cos(ra - r), -1, 1)))
            if not np.any(sep * 60 < max(10.0, s["a"] / 3)):
                ogg.append(s)
    else:
        ogg.extend(sh2)
    log.info("catalogo oggetti da fotografare: %d (da %s)", len(ogg), [f.name for f in file])
    return ogg


def _voce(tipo, ra, dec, nome, a, b, mag, comune, catalogo) -> dict:
    return {
        "id": nome.replace(" ", ""), "nome": nome,
        "comune": NOMI_IT.get(nome) or comune or "",
        "tipo": TIPO_IT[tipo], "categoria": _CAT_DI_TIPO[tipo], "kstars_type": tipo,
        "ra": round(float(ra), 4), "dec": round(float(dec), 4),
        "mag": None if mag is None else round(float(mag), 1),
        "a": round(float(a or 0), 1), "b": round(float(b or 0), 1),
        "messier": nome.startswith("M "), "catalogo": catalogo,
    }


_CACHE: list[dict] | None = None


def oggetti() -> list[dict]:
    """Catalogo in memoria (letto una volta sola)."""
    global _CACHE
    if _CACHE is None:
        _CACHE = carica()
    return _CACHE

"""Costellazione (confini IAU) di una lista di coordinate J2000, con il nome in italiano.

Usa astropy.coordinates.get_constellation (confini di Roman 1987 inclusi in
astropy): se astropy manca il piano funziona lo stesso, senza costellazione.
"""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)

NOMI_IT = {
    "And": "Andromeda", "Ant": "Macchina Pneumatica", "Aps": "Uccello del Paradiso", "Aqr": "Acquario",
    "Aql": "Aquila", "Ara": "Altare", "Ari": "Ariete", "Aur": "Auriga", "Boo": "Boote", "Cae": "Bulino",
    "Cam": "Giraffa", "Cnc": "Cancro", "CVn": "Cani da Caccia", "CMa": "Cane Maggiore", "CMi": "Cane Minore",
    "Cap": "Capricorno", "Car": "Carena", "Cas": "Cassiopea", "Cen": "Centauro", "Cep": "Cefeo", "Cet": "Balena",
    "Cha": "Camaleonte", "Cir": "Compasso", "Col": "Colomba", "Com": "Chioma di Berenice",
    "CrA": "Corona Australe", "CrB": "Corona Boreale", "Crv": "Corvo", "Crt": "Cratere", "Cru": "Croce del Sud",
    "Cyg": "Cigno", "Del": "Delfino", "Dor": "Dorado", "Dra": "Dragone", "Equ": "Cavallino", "Eri": "Eridano",
    "For": "Fornace", "Gem": "Gemelli", "Gru": "Gru", "Her": "Ercole", "Hor": "Orologio", "Hya": "Idra",
    "Hyi": "Idra Maschio", "Ind": "Indiano", "Lac": "Lucertola", "Leo": "Leone", "LMi": "Leone Minore",
    "Lep": "Lepre", "Lib": "Bilancia", "Lup": "Lupo", "Lyn": "Lince", "Lyr": "Lira", "Men": "Mensa",
    "Mic": "Microscopio", "Mon": "Unicorno", "Mus": "Mosca", "Nor": "Regolo", "Oct": "Ottante",
    "Oph": "Ofiuco", "Ori": "Orione", "Pav": "Pavone", "Peg": "Pegaso", "Per": "Perseo", "Phe": "Fenice",
    "Pic": "Pittore", "Psc": "Pesci", "PsA": "Pesce Australe", "Pup": "Poppa", "Pyx": "Bussola",
    "Ret": "Reticolo", "Sge": "Freccia", "Sgr": "Sagittario", "Sco": "Scorpione", "Scl": "Scultore",
    "Sct": "Scudo", "Ser": "Serpente", "Sex": "Sestante", "Tau": "Toro", "Tel": "Telescopio",
    "Tri": "Triangolo", "TrA": "Triangolo Australe", "Tuc": "Tucano", "UMa": "Orsa Maggiore",
    "UMi": "Orsa Minore", "Vel": "Vele", "Vir": "Vergine", "Vol": "Pesce Volante", "Vul": "Volpetta",
}


def costellazioni(ra_deg: list[float], dec_deg: list[float]) -> list[dict | None]:
    """[{abbr, name}] (o None) per ogni coppia RA/Dec J2000 in gradi."""
    if not ra_deg:
        return []
    try:
        import astropy.units as u
        from astropy.coordinates import SkyCoord, get_constellation
        sigle = get_constellation(SkyCoord(ra_deg * u.deg, dec_deg * u.deg), short_name=True)
    except Exception as e:  # noqa: BLE001
        log.warning("costellazioni non disponibili: %s", e)
        return [None] * len(ra_deg)
    return [{"abbr": str(s), "name": NOMI_IT.get(str(s), str(s))} for s in sigle]

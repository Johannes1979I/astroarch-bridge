"""Effemeridi a bassa precisione per pianificare la notte (solo numpy).

Precisione: Sole ~0.01°, Luna ~0.3° (formule dell'Astronomical Almanac,
"low precision"), più che sufficiente per dire se un oggetto è alto, se c'è
buio e dove sta la Luna. Coordinate degli oggetti in J2000: la precessione
(≈0.35° in 25 anni) non cambia nulla nella scelta degli oggetti.

Tutte le funzioni accettano tempi Unix (secondi, float o array numpy).
"""
from __future__ import annotations

import numpy as np

_D2R = np.pi / 180.0


def _days(t) -> np.ndarray:
    """Giorni dall'epoca J2000.0 (JD 2451545.0)."""
    return np.asarray(t, dtype=float) / 86400.0 + 2440587.5 - 2451545.0


def lst_deg(t, lon_deg: float) -> np.ndarray:
    """Tempo siderale locale in gradi (longitudine EST positiva)."""
    d = _days(t)
    return np.mod(280.46061837 + 360.98564736629 * d + lon_deg, 360.0)


def _ecl_to_eq(lam_deg, beta_deg, d) -> tuple[np.ndarray, np.ndarray]:
    eps = (23.439 - 0.0000004 * d) * _D2R
    lam, beta = np.asarray(lam_deg) * _D2R, np.asarray(beta_deg) * _D2R
    ra = np.arctan2(np.sin(lam) * np.cos(eps) - np.tan(beta) * np.sin(eps), np.cos(lam))
    dec = np.arcsin(np.sin(beta) * np.cos(eps) + np.cos(beta) * np.sin(eps) * np.sin(lam))
    return np.mod(ra / _D2R, 360.0), dec / _D2R


def sun_radec(t) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(ra°, dec°, longitudine eclittica°) del Sole."""
    d = _days(t)
    L = 280.460 + 0.9856474 * d
    g = (357.528 + 0.9856003 * d) * _D2R
    lam = np.mod(L + 1.915 * np.sin(g) + 0.020 * np.sin(2 * g), 360.0)
    ra, dec = _ecl_to_eq(lam, np.zeros_like(lam), d)
    return ra, dec, lam


def moon_radec(t) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(ra°, dec°, longitudine eclittica°, latitudine eclittica°, parallasse°) della Luna."""
    d = _days(t)
    T = d / 36525.0
    s = lambda a, b: np.sin((a + b * T) * _D2R)  # noqa: E731
    c = lambda a, b: np.cos((a + b * T) * _D2R)  # noqa: E731
    lam = (218.32 + 481267.881 * T + 6.29 * s(135.0, 477198.87) - 1.27 * s(259.3, -413335.36)
           + 0.66 * s(235.7, 890534.22) + 0.21 * s(269.9, 954397.74)
           - 0.19 * s(357.5, 35999.05) - 0.11 * s(186.5, 966404.03))
    beta = (5.13 * s(93.3, 483202.02) + 0.28 * s(228.2, 960400.89)
            - 0.28 * s(318.3, 6003.15) - 0.17 * s(217.6, -407332.21))
    par = (0.9508 + 0.0518 * c(135.0, 477198.87) + 0.0095 * c(259.3, -413335.36)
           + 0.0078 * c(235.7, 890534.22) + 0.0028 * c(269.9, 954397.74))
    lam = np.mod(lam, 360.0)
    ra, dec = _ecl_to_eq(lam, beta, d)
    return ra, dec, lam, beta, par


def altitude(ra_deg, dec_deg, t, lat_deg: float, lon_deg: float) -> np.ndarray:
    """Altezza (°) sull'orizzonte. ra/dec e t si combinano per broadcasting:
    oggetti come colonna (N,1) e tempi come riga (M,) danno una matrice N×M."""
    H = (lst_deg(t, lon_deg) - np.asarray(ra_deg)) * _D2R
    dec = np.asarray(dec_deg) * _D2R
    lat = lat_deg * _D2R
    s = np.sin(lat) * np.sin(dec) + np.cos(lat) * np.cos(dec) * np.cos(H)
    return np.arcsin(np.clip(s, -1.0, 1.0)) / _D2R


def sun_alt(t, lat_deg: float, lon_deg: float) -> np.ndarray:
    ra, dec, _ = sun_radec(t)
    return altitude(ra, dec, t, lat_deg, lon_deg)


def moon_alt(t, lat_deg: float, lon_deg: float) -> np.ndarray:
    """Altezza topocentrica approssimata (corretta per la parallasse)."""
    ra, dec, _, _, par = moon_radec(t)
    alt = altitude(ra, dec, t, lat_deg, lon_deg)
    return alt - par * np.cos(alt * _D2R)


def moon_illumination(t) -> np.ndarray:
    """Frazione illuminata del disco lunare (0 nuova … 1 piena)."""
    _, _, lam_s = sun_radec(t)
    _, _, lam_m, beta_m, _ = moon_radec(t)
    cos_psi = np.cos(beta_m * _D2R) * np.cos((lam_m - lam_s) * _D2R)
    return (1.0 - cos_psi) / 2.0


def separation_deg(ra1, dec1, ra2, dec2) -> np.ndarray:
    """Distanza angolare (°) tra due punti, con broadcasting."""
    r1, d1 = np.asarray(ra1) * _D2R, np.asarray(dec1) * _D2R
    r2, d2 = np.asarray(ra2) * _D2R, np.asarray(dec2) * _D2R
    c = np.sin(d1) * np.sin(d2) + np.cos(d1) * np.cos(d2) * np.cos(r1 - r2)
    return np.arccos(np.clip(c, -1.0, 1.0)) / _D2R


def night_window(now: float, lat_deg: float, lon_deg: float, step_s: float = 300.0) -> dict:
    """Finestra di buio della notte "di stasera".

    Se ora è pomeriggio/sera si guarda la notte che inizia oggi; se è notte
    fonda o mattina, quella in corso. Buio astronomico (Sole < -18°); se a
    quella latitudine e data non c'è, buio nautico (-12°).
    Ritorna {start, end, kind} in tempi Unix, oppure start=None se il Sole
    non scende mai sotto -12° (estate ad alte latitudini).
    """
    import time as _time
    lt = _time.localtime(now - 12 * 3600)        # "oggi" = giorno dell'ultimo mezzogiorno
    noon = _time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1))
    ts = noon + np.arange(0, 24 * 3600 + step_s, step_s)
    alt = sun_alt(ts, lat_deg, lon_deg)
    for soglia, kind in ((-18.0, "astronomico"), (-12.0, "nautico")):
        buio = np.nonzero(alt < soglia)[0]
        if buio.size:
            return {"start": float(ts[buio[0]]), "end": float(ts[buio[-1]]), "kind": kind,
                    "sunset": float(ts[np.nonzero(alt < -0.833)[0][0]]),
                    "sunrise": float(ts[np.nonzero(alt < -0.833)[0][-1]])}
    return {"start": None, "end": None, "kind": "nessuno", "sunset": None, "sunrise": None}

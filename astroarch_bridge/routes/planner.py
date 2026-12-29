"""Route /api/planner - oggetti consigliati per stanotte (sessione guidata).

GET /api/planner/tonight
  Calcola la finestra di buio di stasera, la Luna e, per ogni oggetto del
  catalogo di KStars (sky/catalog.py), quante ore resta sopra `min_alt`,
  quanto sale, quando è più alto, quanto dista dalla Luna e quanto riempie il
  campo del sensore. Restituisce i migliori per categoria con i parametri di
  scatto consigliati (filtro, posa, numero di pose, gain/offset attuali,
  temperatura del sensore se raffreddato).

Sola lettura: non manda nessun comando ai dispositivi. Posizione e ottica
vengono da INDI/Ekos quando sono accesi e restano in cache su disco, così il
piano si può preparare anche di giorno a Ekos spento.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Optional

import numpy as np
from fastapi import APIRouter, Depends, HTTPException

from ..auth import require_token
from ..deps import Bridge, get_bridge
from ..sky import catalog, ephem
from ..sky.costellazioni import costellazioni

router = APIRouter(prefix="/api/planner", tags=["planner"],
                   dependencies=[Depends(require_token)])
log = logging.getLogger(__name__)

CACHE = Path.home() / ".cache" / "astroarch-bridge" / "planner_rig.json"
_NARROW = re.compile(r"ultimate|extreme|enhance|duo|tri[- ]?band|quad|nbz|alp-?t|\bha\b|h-?alpha|oiii|sii|narrow",
                     re.I)
_BROAD = re.compile(r"l-?pro|uv|ir[- ]?cut|\blum|^l$|clear|cls|idas|lps|\bpro\b", re.I)
_EMISSIONE = {"nebulose", "resti_supernova"}


# ---------------------------------------------------------------- posizione e ottica
def _leggi_cache() -> dict:
    try:
        return json.loads(CACHE.read_text())
    except Exception:  # noqa: BLE001
        return {}


def _scrivi_cache(d: dict) -> None:
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(d))
    except Exception as e:  # noqa: BLE001
        log.warning("planner: cache non scritta: %s", e)


async def _sito(bridge: Bridge, cache: dict) -> Optional[dict]:
    from ..weather_online import location_from_state
    try:
        loc = await location_from_state(bridge.state)
    except Exception:  # noqa: BLE001
        loc = None
    if loc:
        return {"lat": loc[0], "lon": loc[1] if loc[1] <= 180 else loc[1] - 360, "elev": loc[2], "source": "indi"}
    s = cache.get("site")
    if s:
        return {**s, "source": "cache"}
    return sito_kstars()


def sito_kstars(cfg: Optional[Path] = None) -> Optional[dict]:
    """Posizione scelta in KStars (~/.config/kstarsrc, [Location]): serve a
    pianificare anche a Ekos/INDI spenti, prima che la cache esista."""
    cfg = cfg or Path.home() / ".config/kstarsrc"
    try:
        testo = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    val: dict[str, float] = {}
    dentro = False
    for riga in testo.splitlines():
        riga = riga.strip()
        if riga.startswith("["):
            dentro = riga == "[Location]"
            continue
        if dentro and "=" in riga:
            k, v = riga.split("=", 1)
            try:
                val[k.strip()] = float(v.strip())
            except ValueError:
                pass
    if "Latitude" not in val or "Longitude" not in val:
        return None
    lon = val["Longitude"]
    return {"lat": val["Latitude"], "lon": lon - 360 if lon > 180 else lon,
            "elev": val.get("Elevation", 0.0), "source": "kstars"}


async def _rig(bridge: Bridge, cache: dict) -> dict:
    """Camera, ottica, filtri e stato del raffreddamento (dal vivo o dalla cache)."""
    rig: dict[str, Any] = {}
    try:
        from .eclipse import _detect_rig, _resolve_camera
        dev = await asyncio.wait_for(_resolve_camera(bridge), 5)
        r = await asyncio.wait_for(_detect_rig(bridge, dev), 8)
        rig = {k: r.get(k) for k in ("device", "focal_length_mm", "aperture_mm", "f_ratio", "pixel_um",
                                     "resolution", "image_scale_arcsec_px", "gain", "offset")}
        rig["camera"] = rig.pop("device")
        rig["cooled"] = bool(await bridge.state.get_property(dev, "CCD_TEMPERATURE"))
    except Exception as e:  # noqa: BLE001
        log.debug("planner: rig dal vivo non disponibile: %s", e)
    try:
        from ._roles import resolve_device
        fw = await resolve_device(bridge.state, "filter_wheel", None)
        nomi = await bridge.state.get_property(fw, "FILTER_NAME") or {}
        rig["filters"] = [e.get("value") for e in nomi.get("elements", []) if e.get("value")]
    except Exception:  # noqa: BLE001
        pass
    vecchio = cache.get("rig") or {}
    if rig.get("focal_length_mm") and rig.get("pixel_um"):
        rig["source"] = "live"
        rig.setdefault("filters", vecchio.get("filters", []))
        return rig
    if vecchio:
        return {**vecchio, **{k: v for k, v in rig.items() if v}, "source": "cache"}
    return {**rig, "source": None}


def _fov_arcmin(rig: dict) -> Optional[tuple[float, float]]:
    try:
        w, h = rig["resolution"]
        k = float(rig["pixel_um"]) / float(rig["focal_length_mm"]) * 206.265 / 60.0
        return round(w * k, 1), round(h * k, 1)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- parametri consigliati
def _filtro(categoria: str, filtri: list[str]) -> Optional[str]:
    if not filtri:
        return None
    if categoria in _EMISSIONE:
        for f in filtri:
            if _NARROW.search(f):
                return f
    for f in filtri:
        if _BROAD.search(f) and not _NARROW.search(f):
            return f
    return None


def _consigli(o: dict, rig: dict, ore_da_ora: float) -> dict:
    filtro = _filtro(o["categoria"], rig.get("filters") or [])
    stretto = bool(filtro and _NARROW.search(filtro))
    base = {"galassie": 180, "planetarie": 120, "ammassi": 90 if o["kstars_type"] == catalog.GLOBULAR else 60,
            }.get(o["categoria"], 300 if stretto else 180)
    fr = rig.get("f_ratio")
    if fr:
        base *= min(2.0, max(0.5, (float(fr) / 5.0) ** 2))
    posa = int(min(600, max(30, round(base / 30.0) * 30)))
    ore = min(max(ore_da_ora, 0.5), 4.0)
    return {
        "exposure_s": posa,
        "count": max(1, int(ore * 3600 * 0.85 / (posa + 8))),
        "filter": filtro,
        "gain": rig.get("gain"),
        "offset": rig.get("offset"),
        "temperature_c": -10 if rig.get("cooled") else None,
    }


# ---------------------------------------------------------------- calcolo
def calcola(ogg: list[dict], lat: float, lon: float, rig: dict, now: float,
            min_alt: float = 30.0, limite: int = 15) -> dict:
    win = ephem.night_window(now, lat, lon)
    if win["end"] is not None and now > win["end"]:
        win = ephem.night_window(now + 12 * 3600, lat, lon)
    if win["start"] is None:
        return {"night": win, "moon": None, "categories": []}
    in_corso = win["start"] <= now <= win["end"]
    t0 = max(now, win["start"])
    passo = 600.0
    ts = np.arange(t0, win["end"] + 1, passo) if win["end"] > t0 else np.array([t0])
    tutta = np.arange(win["start"], win["end"] + 1, 1800.0)

    ra = np.array([o["ra"] for o in ogg])[:, None]
    de = np.array([o["dec"] for o in ogg])[:, None]
    alt = ephem.altitude(ra, de, ts[None, :], lat, lon)            # N×M
    sopra = alt >= min_alt
    ore = sopra.sum(1) * passo / 3600.0
    alt_max = alt.max(1)
    i_max = alt.argmax(1)

    mid = (t0 + win["end"]) / 2.0
    mra, mde, *_ = ephem.moon_radec(mid)
    m_alt = ephem.moon_alt(ts, lat, lon)
    illum = float(ephem.moon_illumination(mid))
    luna_su = float((m_alt > 0).mean())
    sep = ephem.separation_deg(ra[:, 0], de[:, 0], float(mra), float(mde))

    fov = _fov_arcmin(rig)
    corto = min(fov) if fov else None
    curve = ephem.altitude(ra, de, tutta[None, :], lat, lon)

    per_cat: dict[str, list] = {k: [] for k, _ in catalog.CATEGORIE}
    for i, o in enumerate(ogg):
        if ore[i] < 0.5:
            continue
        a = o["a"] or 1.0
        if corto:
            fill = a / corto
            fit = fill / 0.25 if fill < 0.25 else (1.0 if fill <= 0.9 else max(0.3, 0.9 / fill))
            fit = max(0.05, fit)
        else:
            fill, fit = None, 0.7
        if o["mag"] is not None:
            lum = min(1.0, max(0.0, (13.0 - o["mag"]) / 8.0))
        else:
            lum = min(1.0, 0.3 + a / 120.0)
        vicinanza = max(0.0, 1.0 - sep[i] / 90.0)
        pen = illum * luna_su * (0.4 + 0.6 * vicinanza)
        if o["categoria"] in _EMISSIONE:
            pen *= 0.5                       # filtri a banda stretta: la Luna disturba meno
        score = 100.0 * (0.35 * min(ore[i] / 4.0, 1.0)
                         + 0.20 * max(0.0, (alt_max[i] - min_alt) / (90.0 - min_alt))
                         + 0.25 * fit + 0.20 * lum) * (1.0 - 0.6 * pen)
        if o["messier"] or o["comune"]:
            score += 5.0
        idx = np.nonzero(sopra[i])[0]
        per_cat[o["categoria"]].append((score, i, {
            "id": o["id"], "name": o["nome"], "common_name": o["comune"], "type_label": o["tipo"],
            "category": o["categoria"], "ra_deg": o["ra"], "dec_deg": o["dec"], "mag": o["mag"],
            "size_arcmin": [o["a"], o["b"]], "usable_hours": round(float(ore[i]), 1),
            "max_alt": round(float(alt_max[i]), 1), "best_time": float(ts[i_max[i]]),
            "above_from": float(ts[idx[0]]), "above_to": float(ts[idx[-1]] + passo),
            # già fotografabile adesso: è buio e l'oggetto è sopra min_alt
            "up_now": bool(win["start"] <= now < win["end"] and sopra[i][0]),
            "moon_sep": round(float(sep[i]), 1),
            "fov_fill": None if fill is None else round(float(fill), 2),
            "score": round(float(score), 1),
        }))
    categorie = []
    for k, etichetta in catalog.CATEGORIE:
        migliori = sorted(per_cat[k], key=lambda x: -x[0])[:limite]
        lista = []
        for _s, i, d in migliori:
            d["suggested"] = _consigli(ogg[i], rig, d["usable_hours"])
            d["altitude_curve"] = [[float(t), round(float(v), 1)] for t, v in zip(tutta, curve[i])]
            lista.append(d)
        categorie.append({"key": k, "label": etichetta, "objects": lista})
    tutti = [d for c in categorie for d in c["objects"]]
    for d, cost in zip(tutti, costellazioni([d["ra_deg"] for d in tutti], [d["dec_deg"] for d in tutti])):
        d["constellation"] = cost
    return {
        "night": {**win, "in_progress": in_corso},
        "moon": {"illumination": round(illum, 2), "up_fraction": round(luna_su, 2),
                 "max_alt": round(float(m_alt.max()), 1), "ra_deg": round(float(mra), 2),
                 "dec_deg": round(float(mde), 2)},
        "fov_arcmin": list(fov) if fov else None,
        "categories": categorie,
    }


@router.get("/tonight")
async def tonight(min_alt: float = 30.0, limit: int = 15, lat: Optional[float] = None,
                  lon: Optional[float] = None, bridge: Bridge = Depends(get_bridge)) -> dict:
    cache = _leggi_cache()
    if lat is not None and lon is not None:
        sito = {"lat": lat, "lon": lon, "source": "query"}
    else:
        sito = await _sito(bridge, cache)
    if not sito:
        raise HTTPException(status_code=503, detail=(
            "posizione dell'osservatorio sconosciuta: collega una volta la montatura "
            "(INDI GEOGRAPHIC_COORD) e riprova"))
    rig = await _rig(bridge, cache)
    nuova = dict(cache)
    if sito["source"] == "indi":
        nuova["site"] = {k: sito[k] for k in ("lat", "lon", "elev")}
    if rig.get("source") == "live":
        nuova["rig"] = {k: v for k, v in rig.items() if k != "source"}
    if nuova != cache:
        _scrivi_cache(nuova)
    ogg = await asyncio.to_thread(catalog.oggetti)
    if not ogg:
        raise HTTPException(status_code=503, detail="cataloghi di KStars (OpenNGC.kscat) non trovati")
    out = await asyncio.to_thread(calcola, ogg, float(sito["lat"]), float(sito["lon"]), rig,
                                  time.time(), float(min_alt), int(max(1, min(limit, 50))))
    return {"generated_at": time.time(), "site": sito, "rig": rig, "min_alt": min_alt, **out}

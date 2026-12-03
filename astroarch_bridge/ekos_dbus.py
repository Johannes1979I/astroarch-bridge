"""Piccoli accessi DBus a Ekos condivisi fra i moduli del bridge.

Serve soprattutto per sapere **quale camera e' quella di guida**: l'euristica
sui nomi (ASI120/290/"guide"...) non copre camere come la ToupTek
GPCMOS02000KMA, mentre Ekos lo sa con certezza (`Ekos.Guide.camera`).
"""

from __future__ import annotations

import asyncio
import logging
import time

from .dbus_session import KSTARS_NOT_RUNNING, kstars_call_allowed, with_session_bus

log = logging.getLogger(__name__)

_EKOS_SERVICE = "org.kde.kstars"
_EKOS_GUIDE_PATH = "/KStars/Ekos/Guide"
_EKOS_GUIDE_IFACE = "org.kde.kstars.Ekos.Guide"

# cache: il nome cambia solo se l'utente riconfigura il profilo
_cache_value: str | None = None
_cache_ts: float = 0.0
_CACHE_TTL = 30.0
_lock = asyncio.Lock()


async def _qdbus(*args: str, timeout: float = 5.0) -> tuple[int, str]:
    # Stesso bus di tutti gli altri accessi DBus: se KStars gira in una
    # sessione xrdp questo modulo deve seguirlo, altrimenti guide_camera()
    # torna None in silenzio (i chiamanti la avvolgono in except: pass) e i
    # frame della camera di guida tornano a finire nel monitor della home.
    if not await kstars_call_allowed(args):
        # KStars spento: qdbus6 lo farebbe partire (vedi dbus_session.py).
        return -1, KSTARS_NOT_RUNNING
    env = with_session_bus()
    try:
        proc = await asyncio.create_subprocess_exec(
            "qdbus6", *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
    except FileNotFoundError:
        return -1, "qdbus6 non disponibile"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return -1, "timeout"
    return proc.returncode, out.decode("utf-8", "replace").strip()


async def guide_camera(force: bool = False) -> str | None:
    """Nome della camera usata dal modulo Guide di Ekos (None se non nota).

    Risultato in cache per ~30s: viene interrogato ad ogni frame BLOB, non
    vogliamo lanciare un processo qdbus per ogni immagine.
    """
    global _cache_value, _cache_ts
    now = time.monotonic()
    if not force and (now - _cache_ts) < _CACHE_TTL:
        return _cache_value
    async with _lock:
        # un'altra coroutine potrebbe averla appena aggiornata
        now = time.monotonic()
        if not force and (now - _cache_ts) < _CACHE_TTL:
            return _cache_value
        rc, out = await _qdbus(_EKOS_SERVICE, _EKOS_GUIDE_PATH,
                               f"{_EKOS_GUIDE_IFACE}.camera")
        if rc != 0 and out == KSTARS_NOT_RUNNING:
            # Non e' «nessuna camera di guida», e' «non chiedibile adesso»:
            # niente cache, o per 30 s dopo l'avvio di Ekos i frame di guida
            # finirebbero nel monitor della home.
            return None
        _cache_value = out.strip() if (rc == 0 and out.strip()) else None
        _cache_ts = time.monotonic()
        return _cache_value


# --- Camera del modulo Capture -----------------------------------------------
# Serve a riconoscere la configurazione "un solo treno ottico": se il modulo
# Guide usa la STESSA camera del Capture, quella e' la camera principale e non
# una camera di guida dedicata, quindi i suoi frame vanno mostrati nell'app.
_EKOS_CAPTURE_PATH = "/KStars/Ekos/Capture"
_EKOS_CAPTURE_IFACE = "org.kde.kstars.Ekos.Capture"
_cap_cache_value: str | None = None
_cap_cache_ts: float = 0.0
_cap_lock = asyncio.Lock()


async def capture_camera(force: bool = False) -> str | None:
    """Nome della camera del modulo Capture di Ekos (None se non nota)."""
    global _cap_cache_value, _cap_cache_ts
    now = time.monotonic()
    if not force and (now - _cap_cache_ts) < _CACHE_TTL:
        return _cap_cache_value
    async with _cap_lock:
        now = time.monotonic()
        if not force and (now - _cap_cache_ts) < _CACHE_TTL:
            return _cap_cache_value
        rc, out = await _qdbus(_EKOS_SERVICE, _EKOS_CAPTURE_PATH,
                               f"{_EKOS_CAPTURE_IFACE}.camera")
        if rc != 0 and out == KSTARS_NOT_RUNNING:
            return None
        _cap_cache_value = out.strip() if (rc == 0 and out.strip()) else None
        _cap_cache_ts = time.monotonic()
        return _cap_cache_value

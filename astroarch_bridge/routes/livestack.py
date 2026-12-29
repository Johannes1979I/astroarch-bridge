"""Route /api/livestack - live stack delle pose di Ekos (vedi livestack.py).

GET  /api/livestack/status            stack in memoria, quello corrente, errori
GET  /api/livestack/image             JPEG dello stack (target/filter opzionali, max_dim)
POST /api/livestack/reset             {target?}  ricomincia (solo pose salvate da adesso)
POST /api/livestack/enable            {on: bool}

Il ciclo in background guarda la cartella dove Ekos salva le pose (quella
impostata nel modulo Capture dell'optical train attivo) mentre Ekos sta
scattando e nei 15 minuti dopo; ogni posa Light nuova finisce nello stack.
L'impilamento gira su un thread a priorità bassa: la cattura non ne risente.

Gli stack si salvano su disco ogni `livestack_save_s` (e alla chiusura) e si
ricaricano all'avvio: vedi livestack_store.py. Chiudere l'app non c'entra
(il live stack vive nel bridge); così regge anche il riavvio del bridge.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Response

from ..auth import require_token
from .. import livestack_store
from ..livestack import LIVESTACK

router = APIRouter(prefix="/api/livestack", tags=["livestack"],
                   dependencies=[Depends(require_token)])
log = logging.getLogger(__name__)

_FITS = (".fits", ".fit", ".fts")
_POLL_S = 6.0
_DOPO_S = 900.0


def _priorita_bassa() -> None:
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 15)
    except (AttributeError, OSError):
        pass


_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="livestack", initializer=_priorita_bassa)
_DISCO: dict = {"cartella": None, "ogni_s": 600.0, "ultimo": 0.0}


async def _salva(tutto: bool = False) -> None:
    """Salva gli stack nello stesso thread che impila (mai a metà di una somma)."""
    if _DISCO["cartella"] is None:
        return
    try:
        n = await asyncio.get_running_loop().run_in_executor(
            _POOL, livestack_store.salva, LIVESTACK, _DISCO["cartella"], tutto)
        _DISCO["ultimo"] = time.time()
        if n:
            log.info("livestack: %d stack salvati su disco", n)
    except Exception as e:  # noqa: BLE001
        log.warning("livestack: salvataggio su disco fallito: %s", e)


def nuovi_file(root: str, dopo: float, visti: set, stabile_s: float = 2.0) -> list[str]:
    """FITS sotto root modificati dopo `dopo`, non ancora visti e fermi da stabile_s."""
    ora = time.time()
    trovati = []
    for dirpath, _d, files in os.walk(root):
        for fn in files:
            if not fn.lower().endswith(_FITS):
                continue
            p = os.path.join(dirpath, fn)
            if p in visti:
                continue
            try:
                m = os.path.getmtime(p)
            except OSError:
                continue
            if m > dopo and ora - m >= stabile_s:
                trovati.append((m, p))
    return [p for _m, p in sorted(trovati)]


async def _ciclo() -> None:
    from .capture_ekos import _read_active_train_id, _read_ekos_capture_settings, ekos_status
    visti: set[str] = set()
    # dopo un riavvio con stack ricaricati: recupera per 15 min le pose arrivate nel frattempo
    ultimo_attivo = time.time() if LIVESTACK.stacks else 0.0
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(_POLL_S)
        if not LIVESTACK.enabled:
            continue
        try:
            try:
                cap = await ekos_status()
            except Exception:  # noqa: BLE001
                cap = {}
            aj = cap.get("active_job_id")
            if isinstance(aj, int) and aj >= 0:
                ultimo_attivo = time.time()
            if time.time() - ultimo_attivo > _DOPO_S:
                continue
            cartella = _read_ekos_capture_settings(_read_active_train_id()).get("fits_dir")
            if not cartella or not os.path.isdir(cartella):
                continue
            for p in await asyncio.to_thread(nuovi_file, cartella, LIVESTACK.baseline, visti):
                visti.add(p)
                LIVESTACK.processing = os.path.basename(p)
                try:
                    esito = await loop.run_in_executor(_POOL, LIVESTACK.add_file, p)
                    log.info("livestack %s: %s", os.path.basename(p), esito)
                    if not esito.get("skipped"):
                        LIVESTACK.last_error = None
                except Exception as e:  # noqa: BLE001
                    LIVESTACK.last_error = f"{os.path.basename(p)}: {e}"
                    log.warning("livestack: %s", LIVESTACK.last_error)
                finally:
                    LIVESTACK.processing = None
            if len(visti) > 5000:
                visti.clear()
            # azzeramento: subito su disco; pose nuove: al massimo ogni livestack_save_s
            if LIVESTACK.dirty or (time.time() - _DISCO["ultimo"] >= _DISCO["ogni_s"] and any(
                    s.version != s.saved_version for s in list(LIVESTACK.stacks.values()))):
                await _salva()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("livestack: ciclo: %s", e)


_TASK: Optional[asyncio.Task] = None


async def start(enabled: bool = True, cartella: Optional[Path] = None, ogni_s: float = 600.0) -> None:
    global _TASK
    LIVESTACK.enabled = enabled
    _DISCO.update(cartella=cartella, ogni_s=ogni_s, ultimo=time.time())
    if cartella is not None and _TASK is None:
        await asyncio.get_running_loop().run_in_executor(_POOL, livestack_store.carica, LIVESTACK, cartella)
    if _TASK is None:
        _TASK = asyncio.create_task(_ciclo(), name="livestack")


async def stop() -> None:
    global _TASK
    if _TASK is not None:
        await _salva()
        _TASK.cancel()
        try:
            await _TASK
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _TASK = None


@router.get("/status")
async def status() -> dict:
    return LIVESTACK.status()


@router.get("/image")
async def image(target: Optional[str] = None, filter: Optional[str] = None,  # noqa: A002
                max_dim: int = 1600, quality: int = 85) -> Response:
    loop = asyncio.get_running_loop()
    r = await loop.run_in_executor(_POOL, LIVESTACK.render_jpeg, target, filter,
                                   int(max(200, min(max_dim, 4096))), int(max(30, min(quality, 95))))
    if r is None:
        raise HTTPException(status_code=404, detail="nessuno stack: ancora nessuna posa Light impilata")
    jpeg, st = r
    return Response(content=jpeg, media_type="image/jpeg", headers={
        "Cache-Control": "no-store", "X-frames": str(st.frames), "X-rejected": str(st.rejected),
        "X-version": str(st.version), "X-exposure": f"{st.exposure_s:.0f}",
        "X-object": st.target.encode("ascii", "replace").decode(),
        "X-filter": st.filter.encode("ascii", "replace").decode()})


@router.post("/reset")
async def reset(payload: dict = Body(default={})) -> dict:
    LIVESTACK.reset((payload or {}).get("target"))
    await _salva()                  # anche su disco: dopo un riavvio non deve ricomparire
    return {"ok": True, "baseline": LIVESTACK.baseline}


@router.post("/enable")
async def enable(payload: dict = Body(...)) -> dict:
    LIVESTACK.enabled = bool(payload.get("on", True))
    return {"ok": True, "enabled": LIVESTACK.enabled}

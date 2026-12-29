"""Route /api/guide per la schermata Guida con PHD2: avvio, calibrazione,
stop, posa, storico del grafico.

Avviare la guida può durare minuti (stella, calibrazione, assestamento): il
lavoro gira in sottofondo e il suo stato sta in live["job"], che arriva
all'app insieme agli altri dati di PHD2. L'app non aspetta più una risposta
e l'esito vero ("agganciata" o il motivo del fallimento) si vede sempre.
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Body, Depends, HTTPException

from ..auth import require_token
from ..deps import Bridge, get_bridge
from ..phd2 import guida
from .guide import _phd2_http_error

router = APIRouter(prefix="/api/guide", tags=["guide"], dependencies=[Depends(require_token)])
log = logging.getLogger("astroarch_bridge.guide")

_LAVORO: asyncio.Task | None = None


def _in_corso() -> bool:
    return _LAVORO is not None and not _LAVORO.done()


async def _segna(bridge: Bridge, tipo: str, stato: str, msg: str = "") -> None:
    """Aggiorna live["job"] e lo manda subito ai client."""
    bridge.phd2.live["job"] = {"kind": tipo, "state": stato, "msg": msg, "ts": time.time()}
    await bridge.state.update_phd2_live(bridge.phd2.live)


async def _esegui(bridge: Bridge, tipo: str, ricalibra: bool, settle: dict | None) -> None:
    def avviso(m: str) -> None:
        bridge.phd2.live["job"] = {"kind": tipo, "state": "running", "msg": m,
                                   "ts": time.time()}
    try:
        await _segna(bridge, tipo, "running", "")
        esito = await guida.prepara(bridge.phd2, ricalibra=ricalibra, tentativi=2,
                                    pausa=5.0, settle=settle, avviso=avviso)
        await _segna(bridge, tipo, "done", esito)
    except asyncio.CancelledError:
        await _segna(bridge, tipo, "stopped", "")
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("guida (%s) non riuscita: %s", tipo, guida.errore(e))
        await _segna(bridge, tipo, "failed", guida.errore(e))


async def _avvia(bridge: Bridge, tipo: str, ricalibra: bool, settle: dict | None) -> dict:
    global _LAVORO
    phd2 = bridge.phd2
    if phd2.state != "connected":
        raise HTTPException(status_code=503,
                            detail="PHD2 non è collegato al bridge: avvialo e abilita il server")
    if _in_corso() or phd2.live.get("app_state") == "Calibrating":
        raise HTTPException(status_code=409,
                            detail="Un avvio o una calibrazione è già in corso: premi STOP per fermarla")
    if (not ricalibra and phd2.live.get("app_state") == "Guiding"
            and not phd2.live.get("star_lost")):
        return {"ok": True, "already": True}
    _LAVORO = asyncio.create_task(_esegui(bridge, tipo, ricalibra, settle))
    return {"ok": True, "started": True}


def _settle(payload: dict) -> dict | None:
    """Tolleranza chiesta dal client; altrimenti quella di Ekos."""
    base = guida.assestamento()
    dati = {k: float(payload[f"settle_{k}"]) for k in ("pixels", "time", "timeout")
            if payload.get(f"settle_{k}") is not None}
    return {**base, **dati} if dati else None


@router.post("/start")
async def start(payload: dict = Body(default={}),
                bridge: Bridge = Depends(get_bridge)) -> dict:
    """Avvia la guida: collega le periferiche se serve, sceglie la stella,
    calibra se manca la calibrazione, aspetta l'assestamento."""
    return await _avvia(bridge, "start", False, _settle(payload))


@router.post("/calibrate")
async def calibrate(payload: dict = Body(default={}),
                    bridge: Bridge = Depends(get_bridge)) -> dict:
    """Rifà la calibrazione e poi aggancia la guida."""
    return await _avvia(bridge, "calibrate", True, _settle(payload))


@router.post("/stop")
async def stop(bridge: Bridge = Depends(get_bridge)) -> dict:
    if _in_corso():
        _LAVORO.cancel()
        await asyncio.wait([_LAVORO], timeout=5)
    try:
        await bridge.phd2.stop_capture()
    except Exception as e:  # noqa: BLE001
        raise _phd2_http_error("stop", e)
    return {"ok": True}


@router.post("/find_star")
async def find_star(bridge: Bridge = Depends(get_bridge)) -> dict:
    """Selezione automatica della stella. PHD2 la cerca sull'ultima posa:
    se è fermo si avvia prima il loop e si aspetta un'immagine."""
    phd2 = bridge.phd2
    if phd2.live.get("app_state") in guida.ATTIVO:
        raise HTTPException(status_code=409, detail="Ferma prima la guida, poi scegli la stella")
    try:
        if phd2.live.get("app_state") != "Looping":
            await guida.collega(phd2)
            await phd2.loop()
            for _ in range(25):
                if phd2.live.get("app_state") == "Looping":
                    break
                await asyncio.sleep(1)
        r = await phd2.call("find_star", timeout=30.0)
    except guida.GuidaErrore as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise _phd2_http_error("find_star", e)
    return {"ok": True, "result": r}


@router.get("/history")
async def history(bridge: Bridge = Depends(get_bridge)) -> dict:
    """Ultimi passi di guida, così il grafico è pieno appena si apre l'app."""
    return {"units": bridge.phd2.live.get("units"), "steps": list(bridge.phd2.history)}


@router.get("/settings")
async def settings(bridge: Bridge = Depends(get_bridge)) -> dict:
    """Posa di guida, periferiche e calibrazione, lette da PHD2."""
    phd2 = bridge.phd2
    out: dict = {"connection": phd2.state, "settle": guida.assestamento()}
    if phd2.state != "connected":
        return out
    for chiave, metodo in (("equipment_connected", "get_connected"),
                           ("exposure_ms", "get_exposure"),
                           ("exposure_options", "get_exposure_durations"),
                           ("calibrated", "get_calibrated"),
                           ("pixel_scale", "get_pixel_scale"),
                           ("profile", "get_profile"),
                           ("equipment", "get_current_equipment")):
        try:
            out[chiave] = await phd2.call(metodo, timeout=4.0)
        except Exception as e:  # noqa: BLE001
            out[chiave] = None
            log.debug("settings: %s: %s", metodo, guida.errore(e))
    return out


@router.post("/exposure")
async def exposure(payload: dict = Body(...), bridge: Bridge = Depends(get_bridge)) -> dict:
    """Posa della camera di guida, in millisecondi."""
    try:
        ms = int(payload["ms"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="ms (intero) richiesto")
    if not 1 <= ms <= 60000:
        raise HTTPException(status_code=400, detail="posa fuori dai limiti (1-60000 ms)")
    try:
        await bridge.phd2.call("set_exposure", [ms], timeout=8.0)
    except Exception as e:  # noqa: BLE001
        raise _phd2_http_error("set_exposure", e)
    return {"ok": True, "ms": ms}

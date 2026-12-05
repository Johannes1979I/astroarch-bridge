"""Route /weather/watcher: meteo in formato chiave=valore per INDI Weather Watcher.

Il driver indi_watcher_weather legge un URL con curl e non sa mandare il
token del bridge: per questo la route non chiede autenticazione ma risponde
solo a chi si collega dalla macchina stessa (127.0.0.1 / ::1). I dati sono
quelli di /api/observatory/weather_online.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse

from ..deps import Bridge, get_bridge

router = APIRouter(tags=["observatory"])

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@router.get("/weather/watcher", response_class=PlainTextResponse)
async def weather_watcher(request: Request,
                          bridge: Bridge = Depends(get_bridge)) -> PlainTextResponse:
    host = request.client.host if request.client else ""
    if host not in _LOOPBACK:
        raise HTTPException(status_code=403, detail="solo da localhost")
    if bridge.weather is None:
        raise HTTPException(status_code=503, detail="meteo online disattivato")
    data = await bridge.weather.current()
    text = bridge.weather.watcher_text(data)
    if not text:
        raise HTTPException(status_code=503, detail=data.get("error", "dati non disponibili"))
    return PlainTextResponse(text)

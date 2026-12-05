"""Meteo online (Open-Meteo) per osservatori senza sensore di umidità.

Fornisce temperatura, umidità relativa, punto di rugiada, nuvolosità e vento
della zona, presi dal servizio gratuito Open-Meteo (nessuna chiave API).
È una STIMA di zona, non una misura locale: un sensore vero (driver INDI
WEATHER_*) resta la fonte da preferire quando c'è.

La posizione NON è scritta in configurazione: si legge a runtime dalla
proprietà INDI GEOGRAPHIC_COORD (montatura o GPS), così nel repository non
finiscono coordinate.

Un ciclo in background aggiorna i dati ogni 10 minuti e manda un avviso
all'app quando la temperatura scende vicino al punto di rugiada (rischio
condensa su ottiche e specchio). L'avviso si riarma solo quando il margine
torna ampio, per non ripetersi a ogni aggiornamento.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.parse
import urllib.request
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger(__name__)

API_URL = "https://api.open-meteo.com/v1/forecast"
CURRENT_FIELDS = ("temperature_2m", "relative_humidity_2m", "dew_point_2m",
                  "cloud_cover", "wind_speed_10m", "wind_gusts_10m",
                  "surface_pressure")
HOURLY_FIELDS = ("temperature_2m", "relative_humidity_2m", "dew_point_2m",
                 "cloud_cover", "wind_speed_10m")
FORECAST_HOURS = 12
CACHE_SECONDS = 600          # Open-Meteo aggiorna i dati ogni 15 minuti
POLL_SECONDS = 600
HTTP_TIMEOUT = 10
DEW_ALERT_MARGIN = 2.0       # °C tra temperatura e rugiada: sotto → avviso
DEW_REARM_MARGIN = 3.5       # sopra → l'avviso si riarma (isteresi)
DEW_WARN_MARGIN = 4.0        # sotto → rischio "medio" (solo indicato)

Fetcher = Callable[[str], dict]
Alert = Callable[[dict], Awaitable[Any]]
LocationGetter = Callable[[], Awaitable[Optional[tuple[float, float, float]]]]


def dew_risk(margin: Optional[float]) -> str:
    """Livello di rischio condensa dato il margine temperatura − rugiada."""
    if margin is None:
        return "sconosciuto"
    if margin < DEW_ALERT_MARGIN:
        return "alto"
    if margin < DEW_WARN_MARGIN:
        return "medio"
    return "basso"


def normalize_longitude(lon: float) -> float:
    """INDI può dare la longitudine 0..360 (est positivo): la porta a ±180."""
    return lon - 360.0 if lon > 180.0 else lon


def build_url(lat: float, lon: float, elev: Optional[float] = None) -> str:
    params = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{normalize_longitude(lon):.4f}",
        "current": ",".join(CURRENT_FIELDS),
        "hourly": ",".join(HOURLY_FIELDS),
        "forecast_hours": str(FORECAST_HOURS),
        "wind_speed_unit": "kmh",
        "timezone": "UTC",
    }
    if elev is not None:
        params["elevation"] = f"{elev:.0f}"
    return f"{API_URL}?{urllib.parse.urlencode(params)}"


def _http_get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "astroarch-bridge"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_response(data: dict) -> dict:
    cur = data.get("current") or {}

    def num(key: str) -> Optional[float]:
        v = cur.get(key)
        return float(v) if isinstance(v, (int, float)) else None

    temp = num("temperature_2m")
    dew = num("dew_point_2m")
    margin = round(temp - dew, 1) if temp is not None and dew is not None else None
    return {
        "source": "open-meteo",
        "estimate": True,
        "time": cur.get("time"),
        "temperature": temp,
        "humidity": num("relative_humidity_2m"),
        "dew_point": dew,
        "dew_margin": margin,
        "dew_risk": dew_risk(margin),
        "cloud_cover": num("cloud_cover"),
        "wind_speed": num("wind_speed_10m"),
        "wind_gust": num("wind_gusts_10m"),
        "pressure": num("surface_pressure"),
        "forecast": parse_hourly(data.get("hourly") or {}),
    }


def parse_hourly(hourly: dict) -> list[dict]:
    """Previsione ora per ora (UTC) con margine e rischio condensa."""
    times = hourly.get("time") or []

    def col(key: str, i: int) -> Optional[float]:
        vals = hourly.get(key) or []
        v = vals[i] if i < len(vals) else None
        return float(v) if isinstance(v, (int, float)) else None

    out = []
    for i, t in enumerate(times[:FORECAST_HOURS]):
        temp, dew = col("temperature_2m", i), col("dew_point_2m", i)
        margin = round(temp - dew, 1) if temp is not None and dew is not None else None
        out.append({"time": t, "temperature": temp,
                    "humidity": col("relative_humidity_2m", i), "dew_point": dew,
                    "dew_margin": margin, "dew_risk": dew_risk(margin),
                    "cloud_cover": col("cloud_cover", i),
                    "wind_speed": col("wind_speed_10m", i)})
    return out


async def location_from_state(state) -> Optional[tuple[float, float, float]]:
    """Prima GEOGRAPHIC_COORD valida tra i device INDI (montatura, GPS…)."""
    try:
        devices = await state.list_devices()
    except Exception:  # noqa: BLE001
        return None
    for dev in devices:
        prop = await state.get_property(dev, "GEOGRAPHIC_COORD")
        if not prop:
            continue
        vals = {e.get("name"): e.get("value") for e in prop.get("elements", [])}
        lat, lon = vals.get("LAT"), vals.get("LONG")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            continue
        if lat == 0 and lon == 0:      # driver non ancora configurato
            continue
        elev = vals.get("ELEV")
        return float(lat), float(lon), float(elev) if isinstance(elev, (int, float)) else 0.0
    return None


class WeatherOnline:
    def __init__(self, get_location: LocationGetter,
                 on_alert: Optional[Alert] = None,
                 on_dew_alert: Optional[Alert] = None,
                 alert_margin: float = DEW_ALERT_MARGIN,
                 fetcher: Fetcher = _http_get_json,
                 clock: Callable[[], float] = time.time):
        self._get_location = get_location
        self._on_alert = on_alert
        self._on_dew_alert = on_dew_alert
        self.alert_margin = alert_margin
        self.safety_enabled = on_dew_alert is not None
        self._fetch = fetcher
        self._clock = clock
        self._cache: Optional[dict] = None
        self._cache_at = 0.0
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._alert_armed = True

    async def current(self, force: bool = False) -> dict:
        """Dati correnti (dalla cache se recenti). Non solleva eccezioni."""
        async with self._lock:
            now = self._clock()
            if not force and self._cache and now - self._cache_at < CACHE_SECONDS:
                return self._cache
            loc = await self._get_location()
            if loc is None:
                return {"source": "open-meteo", "available": False,
                        "error": "posizione dell'osservatorio non nota "
                                 "(nessun GEOGRAPHIC_COORD dai driver INDI)"}
            url = build_url(*loc)
            try:
                data = await asyncio.to_thread(self._fetch, url)
                result = parse_response(data)
            except Exception as exc:  # noqa: BLE001
                log.warning("meteo online non disponibile: %s", exc)
                if self._cache:
                    return {**self._cache, "stale": True}
                return {"source": "open-meteo", "available": False,
                        "error": f"servizio meteo non raggiungibile: {exc}"}
            result["available"] = True
            result["fetched_at"] = now
            self._cache, self._cache_at = result, now
            return result

    async def step(self) -> None:
        """Un aggiornamento + eventuale avviso condensa."""
        data = await self.current(force=True)
        if not data.get("available") or data.get("stale"):
            return           # mai agire su dati vecchi o mancanti
        margin = data.get("dew_margin")
        if margin is None:
            return
        rearm = max(DEW_REARM_MARGIN, self.alert_margin + 1.5)
        if margin < self.alert_margin and self._alert_armed:
            self._alert_armed = False
            await self._notify(data)
            if self._on_dew_alert:
                try:
                    await self._on_dew_alert(data)
                except Exception:  # noqa: BLE001
                    log.exception("azione su condensa fallita")
        elif margin >= rearm:
            self._alert_armed = True

    def dew_flag(self, data: dict) -> int:
        """0 = nessun rischio, 1 = margine sotto 4 °C, 2 = condensa (allarme)."""
        margin = data.get("dew_margin") if data.get("available") else None
        if margin is None:
            return 0
        if margin < self.alert_margin:
            return 2
        return 1 if margin < DEW_WARN_MARGIN else 0

    def watcher_text(self, data: dict) -> str:
        """Formato chiave=valore per il driver INDI Weather Watcher.

        La chiave `forecast` porta il rischio condensa (0/1/2): nel driver va
        resa l'unica critica, con intervallo OK 0..1, così Ekos va in allarme
        solo per la condensa e non per nuvole o vento stimati da internet.
        """
        if not data.get("available"):
            return ""
        lines = []
        for key, field in (("temperature", "temperature"), ("humidity", "humidity"),
                           ("pressure", "pressure"), ("wind", "wind_speed"),
                           ("gust", "wind_gust"), ("clouds", "cloud_cover")):
            v = data.get(field)
            if isinstance(v, (int, float)):
                lines.append(f"{key}={v:.1f}")
        lines.append(f"forecast={self.dew_flag(data)}")
        return "\n".join(lines) + "\n"

    async def _notify(self, data: dict) -> None:
        if not self._on_alert:
            return
        msg = (f"Rischio condensa: temperatura {data['temperature']:.1f} °C, "
               f"punto di rugiada {data['dew_point']:.1f} °C "
               f"(margine {data['dew_margin']:.1f} °C), umidità "
               f"{data['humidity']:.0f}%. Stima Open-Meteo: controlla "
               f"le fasce anticondensa.")
        try:
            await self._on_alert({"title": "Umidità alta", "message": msg,
                                  "level": "warning", "source": "meteo"})
        except Exception:  # noqa: BLE001
            log.exception("invio avviso condensa fallito")

    async def _run(self) -> None:
        await asyncio.sleep(30)        # lascia ai driver INDI il tempo di connettersi
        while True:
            try:
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("ciclo meteo online")
            await asyncio.sleep(POLL_SECONDS)

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="weather-online")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

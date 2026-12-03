"""Sblocca Ekos quando resta fermo in "Dithering" con PHD2 che guida.

Difetto di KStars 3.8.5 (phd2.cpp): se una stabilizzazione si interrompe e la
guida riparte dal pulsante di PHD2, Ekos crede che PHD2 si stia ancora
stabilizzando. Al dither successivo non manda nulla a PHD2 e aspetta per sempre
(03/12/2026, EQ8).

Gira dentro il bridge (avviato da app.py).

Interviene SOLO se, per almeno STUCK_SECONDS di fila:
- Ekos Guide e' in Dithering (15) e il guider e' PHD2;
- PHD2 e' in guida e NON si sta stabilizzando.
Cosa fa:
- sequenza in attesa del dither (Capture 9) e PHD2 calibrato: manda a PHD2 il
  dither che Ekos non ha mandato, con i valori scelti in Ekos;
- altrimenti chiede a PHD2 solo di attendere la stabilita': non muove nulla.
In entrambi i casi PHD2 annuncia SettleDone e Ekos riparte.
Non ferma la guida, non calibra, non tocca la camera.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Awaitable, Callable

from .ekos_dbus import _qdbus

log = logging.getLogger(__name__)

GUIDE_DITHERING = 15
CAPTURE_DITHERING = 9
POLL_SECONDS = 5.0
STUCK_SECONDS = 20.0
MAX_ATTEMPTS = 2


class Phd2Error(Exception):
    pass


async def phd2_call(method: str, params: dict | None = None, timeout: float = 8.0):
    """Una richiesta a PHD2 su una connessione breve."""
    host = os.environ.get("ASTROARCH_PHD2_HOST", "127.0.0.1")
    port = int(os.environ.get("ASTROARCH_PHD2_PORT", "4400"))
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        req: dict = {"jsonrpc": "2.0", "method": method, "id": 1}
        if params is not None:
            req["params"] = params
        writer.write((json.dumps(req) + "\r\n").encode())
        await writer.drain()
        deadline = time.monotonic() + timeout
        while True:
            line = await asyncio.wait_for(reader.readline(), max(0.1, deadline - time.monotonic()))
            if not line:
                raise Phd2Error("connessione chiusa")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") != 1 or "Event" in msg:
                continue
            if "error" in msg:
                raise Phd2Error(str(msg["error"].get("message", msg["error"])))
            return msg.get("result")
    finally:
        writer.close()


async def ekos_int(module: str, prop: str) -> int | None:
    rc, out = await _qdbus("org.kde.kstars", f"/KStars/Ekos/{module}",
                           f"org.kde.kstars.Ekos.{module}.{prop}")
    try:
        return int(out) if rc == 0 else None
    except ValueError:
        return None


async def ekos_option(name: str, default: float) -> float:
    rc, out = await _qdbus("org.kde.kstars", "/KStars", "org.kde.kstars.getOption", name)
    try:
        return float(out) if rc == 0 else default
    except ValueError:
        return default


class DitherGuard:
    def __init__(self, on_alert: Callable[[dict], Awaitable[dict]]) -> None:
        self._on_alert = on_alert
        self._task: asyncio.Task | None = None
        self._since: float | None = None
        self._attempts = 0
        self._gave_up = False

    def _reset(self) -> None:
        self._since, self._attempts, self._gave_up = None, 0, False

    async def _notify(self, title: str, message: str, level: str) -> None:
        (log.error if level == "error" else log.warning)("%s - %s", title, message)
        try:
            await self._on_alert({"title": title, "message": message, "level": level,
                                  "source": "dither_guard"})
        except Exception as e:
            log.warning("avviso non inviato: %s", e)

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="dither-guard")
        log.info("dither guard: attivo (controllo ogni %s s, intervento dopo %s s)",
                 POLL_SECONDS, STUCK_SECONDS)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        last = ""
        while True:
            try:
                what = await self.step()
            except (OSError, asyncio.TimeoutError, Phd2Error) as e:
                self._since = None
                what = f"phd2 non raggiungibile ({e})"
            except Exception:  # mai far cadere il bridge per questo
                self._since = None
                log.exception("dither guard: controllo fallito")
                what = "errore"
            if what != last:
                log.info("dither guard: %s", what)
                last = what
            await asyncio.sleep(POLL_SECONDS)

    async def step(self) -> str:
        """Un controllo. Ritorna cosa ha fatto (per log e prove)."""
        status = await ekos_int("Guide", "status")
        if status is None:
            # Ekos chiuso o occupato: non e' una prova di blocco
            self._since = None
            return "ekos-non-leggibile"
        if status != GUIDE_DITHERING:
            if self._attempts and not self._gave_up:
                await self._notify("Dither sbloccato", "Ekos era fermo sul dither ed e' ripartito.", "warning")
            self._reset()
            return "ok"
        if self._gave_up:
            return "rinunciato"
        if int(await ekos_option("GuiderType", -1)) != 1:
            self._since = None
            return "non-phd2"
        if await phd2_call("get_app_state") != "Guiding" or await phd2_call("get_settling"):
            self._since = None
            return "phd2-al-lavoro"
        now = time.monotonic()
        if self._since is None:
            self._since = now
            return "sospetto"
        if now - self._since < STUCK_SECONDS:
            return "sospetto"
        self._since = None  # il prossimo tentativo riparte da un'attesa piena
        if self._attempts >= MAX_ATTEMPTS:
            self._gave_up = True
            await self._notify("DITHER BLOCCATO", "Ekos e' fermo sul dither e lo sblocco automatico non e' "
                   "riuscito. In Ekos premi Stop nella guida, poi Guida.", "error")
            return "rinunciato"
        self._attempts += 1
        return await self._unlock()

    async def _unlock(self) -> str:
        settle = {"pixels": await ekos_option("DitherThreshold", 2),
                  "time": int(await ekos_option("DitherSettle", 10)),
                  "timeout": int(await ekos_option("DitherTimeout", 60))}
        pixels = await ekos_option("DitherPixels", 0)
        capture = await ekos_int("Capture", "status")
        calibrated = await phd2_call("get_calibrated")
        # l'ultima parola prima di agire: qualcosa puo' essere cambiato
        if await ekos_int("Guide", "status") != GUIDE_DITHERING:
            return "ripartito-da-solo"
        if capture == CAPTURE_DITHERING and calibrated and pixels > 0:
            try:
                await phd2_call("dither", {"amount": pixels, "raOnly": False, "settle": settle})
                log.warning("Ekos bloccato: dither inviato a PHD2 (%s px)", pixels)
                return "dither"
            except Phd2Error as e:
                log.warning("PHD2 ha rifiutato il dither (%s)", e)
        if not calibrated:
            await self._notify("PHD2 SENZA CALIBRAZIONE", "PHD2 rifiuta il dither: ripristina la calibrazione "
                   "dal suo menu Strumenti. La sequenza riparte senza dither.", "error")
        await phd2_call("guide", {"recalibrate": False, "settle": settle})
        log.warning("Ekos bloccato: chiesta a PHD2 solo la stabilizzazione")
        return "solo-stabilizzazione"

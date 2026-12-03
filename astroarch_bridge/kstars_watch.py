"""Sorveglia l'output di KStars e avvisa l'app se una posa NON viene salvata.

KStars scrive "Saving current image failed!" solo nel proprio log, non nei
messaggi INDI: senza questa sorveglianza l'app non puo' saperlo e una notte
intera di pose va persa in silenzio (01/12/2026: 12 pose da 600 s perse per
una cartella di salvataggio non scrivibile).

KStars viene avviato dal bridge, quindi il suo output finisce nel journal del
servizio del bridge: lo seguiamo con `journalctl -f` dalla riga corrente.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

log = logging.getLogger(__name__)

# (testo cercato nell'output di KStars, titolo avviso, messaggio avviso)
PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("Saving current image failed",
     "POSA NON SALVATA SU DISCO",
     "KStars non riesce a salvare il FITS: controlla cartella di "
     "salvataggio, permessi e spazio. Le pose esposte NON vengono "
     "conservate finche' non si risolve."),
    ("Tempo scaduto per l'esposizione",
     "POSA NON RICEVUTA DA KSTARS",
     "La posa e' finita ma KStars non ha ricevuto l'immagine e la sta "
     "ripetendo: niente salvataggio e niente dither. Rimedio: in Ekos "
     "riavvia la camera (o fermati e chiedi aiuto)."),
    ("Exposure timeout",
     "POSA NON RICEVUTA DA KSTARS",
     "La posa e' finita ma KStars non ha ricevuto l'immagine e la sta "
     "ripetendo: niente salvataggio e niente dither."),
    ("No space left on device",
     "DISCO PIENO",
     "Il disco del Raspberry e' pieno: le pose non vengono salvate."),
)


class KStarsLogWatcher:
    def __init__(self, on_alert: Callable[[dict], Awaitable[dict]],
                 unit: str = "astroarch-bridge.service",
                 min_interval: float = 60.0) -> None:
        self._on_alert = on_alert
        self._unit = unit
        self._min_interval = min_interval
        self._task: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._last: dict[str, float] = {}
        self._counts: dict[str, int] = {}

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="kstars-log-watch")
        log.info("kstars log watch: attivo (unit %s)", self._unit)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        self._kill()

    def _kill(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass

    async def _run(self) -> None:
        while True:
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    "journalctl", "--user", "-u", self._unit,
                    "-f", "-n", "0", "-o", "cat",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                assert self._proc.stdout is not None
                while True:
                    line = await self._proc.stdout.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", "replace")
                    for pattern, title, message in PATTERNS:
                        if pattern in text:
                            await self._fire(pattern, title, message)
            except asyncio.CancelledError:
                self._kill()
                raise
            except Exception as e:  # mai far cadere il bridge per questo
                log.warning("kstars log watch: %s", e)
            finally:
                self._kill()
            await asyncio.sleep(5)

    async def _fire(self, key: str, title: str, message: str) -> None:
        self._counts[key] = self._counts.get(key, 0) + 1
        now = time.monotonic()
        if now - self._last.get(key, -1e9) < self._min_interval:
            return
        self._last[key] = now
        n = self._counts[key]
        text = message if n == 1 else f"{message} ({n} volte da quando il bridge e' attivo)"
        log.error("kstars log watch: %s - %s", title, text)
        try:
            await self._on_alert({"title": title, "message": text,
                                  "level": "error", "source": "kstars"})
        except Exception as e:
            log.warning("kstars log watch: invio avviso fallito: %s", e)

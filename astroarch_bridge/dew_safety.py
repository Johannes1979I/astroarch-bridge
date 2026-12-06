"""Messa in sicurezza per condensa: chiude la sessione, parcheggia, chiude il tetto.

Ekos da solo non basta: il modulo Osservatorio sugli allarmi meteo agisce
solo su cupola/tetto, e lo Scheduler ferma le pose e parcheggia solo se è
lo Scheduler a guidare la sessione. Con una sequenza lanciata a mano dal
modulo Capture nessuno la ferma. Questo modulo fa la sequenza completa
quando il meteo segnala condensa imminente:

  1. avviso all'app
  2. ferma lo Scheduler, interrompe Capture e guida (Ekos + PHD2)
  3. parcheggia la montatura (INDI TELESCOPE_PARK) e attende la conferma
  4. chiede la chiusura del tetto (INDI DOME_PARK sul driver della cupola)

Il tetto NON si chiude se la montatura non risulta parcheggiata. Il driver
della cupola può aggiungere i suoi controlli (per esempio una verifica
visiva da telecamera nello script di park): se rifiuta, l'app riceve un
avviso rosso e il tetto resta com'è.

Disattivato per default (`dew_safety_enabled`): parcheggiare da soli una
montatura è una scelta del singolo osservatorio.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger(__name__)

PARK_TIMEOUT = 300.0     # una EQ8 dal meridiano al park impiega 1-3 minuti
ROOF_TIMEOUT = 240.0     # lo script di park attende montatura + finecorsa
POLL = 2.0

Alert = Callable[[dict], Awaitable[Any]]
DbusCall = Callable[..., Awaitable[tuple[int, str]]]

_SCHEDULER = ("org.kde.kstars", "/KStars/Ekos/Scheduler",
              "org.kde.kstars.Ekos.Scheduler.stop")
# Ekos 3.8: Capture.abort(QString train) vuole il nome del treno ottico;
# senza argomento il metodo non esiste e la sequenza NON viene fermata.
# "" = tutti i treni / camera principale.
_CAPTURE = ("org.kde.kstars", "/KStars/Ekos/Capture",
            "org.kde.kstars.Ekos.Capture.abort", "")
_GUIDE = ("org.kde.kstars", "/KStars/Ekos/Guide",
          "org.kde.kstars.Ekos.Guide.abort")


def _switch_on(prop: Optional[dict], name: str) -> Optional[bool]:
    if not prop:
        return None
    for e in prop.get("elements", []):
        if e.get("name") == name:
            return bool(e.get("value"))
    return None


async def _default_dbus(*args: str) -> tuple[int, str]:
    from .ekos_dbus import _qdbus
    return await _qdbus(*args)


class DewSafety:
    def __init__(self, state, indi, phd2=None, on_alert: Optional[Alert] = None,
                 dbus: DbusCall = _default_dbus,
                 park_timeout: float = PARK_TIMEOUT,
                 roof_timeout: float = ROOF_TIMEOUT, poll: float = POLL,
                 clock: Callable[[], float] = time.monotonic):
        self._state = state
        self._indi = indi
        self._phd2 = phd2
        self._on_alert = on_alert
        self._dbus = dbus
        self._park_timeout = park_timeout
        self._roof_timeout = roof_timeout
        self._poll = poll
        self._clock = clock
        self._running: Optional[asyncio.Task] = None
        self.last_report: list[str] = []

    @property
    def busy(self) -> bool:
        return self._running is not None and not self._running.done()

    async def trigger(self, reason: dict) -> None:
        """Avvia la messa in sicurezza (una sola alla volta)."""
        if self.busy:
            return
        self._running = asyncio.create_task(self.run(reason), name="dew-safety")

    async def wait(self) -> None:
        if self._running:
            await self._running

    # ------------------------------------------------------------------ steps
    async def run(self, reason: dict) -> list[str]:
        report: list[str] = []
        self.last_report = report
        await self._notify("warning", "Condensa: chiudo la sessione",
                           _reason_text(reason) + " Fermo le pose, parcheggio "
                           "la montatura e poi chiudo il tetto.")
        await self._stop_imaging(report)
        mount = await self._find_device("TELESCOPE_PARK", prefer="EQUATORIAL_EOD_COORD")
        if mount is None:
            report.append("montatura non trovata")
            await self._notify("error", "Condensa: montatura non trovata",
                               "Nessun driver con TELESCOPE_PARK: tetto NON chiuso.")
            return report
        parked = await self._park_mount(mount, report)
        if not parked:
            await self._notify("error", "Condensa: montatura NON parcheggiata",
                               "Il parcheggio non è stato confermato entro "
                               f"{int(self._park_timeout)} s. Il tetto NON viene "
                               "chiuso: serve un intervento.")
            return report
        await self._close_roof(report)
        return report

    async def _stop_imaging(self, report: list[str]) -> None:
        for label, call in (("scheduler", _SCHEDULER), ("capture", _CAPTURE),
                            ("guida Ekos", _GUIDE)):
            try:
                rc, out = await self._dbus(*call)
                report.append(f"{label}: {'ok' if rc == 0 else out or rc}")
            except Exception as exc:  # noqa: BLE001
                report.append(f"{label}: {exc}")
        if self._phd2 is not None:
            try:
                await self._phd2.stop_capture()
                report.append("PHD2: fermato")
            except Exception as exc:  # noqa: BLE001
                report.append(f"PHD2: {exc}")

    async def _find_device(self, prop_name: str, prefer: Optional[str] = None) -> Optional[str]:
        found = []
        for dev in await self._state.list_devices():
            if await self._state.get_property(dev, prop_name):
                found.append(dev)
        if prefer and len(found) > 1:
            for dev in found:
                if await self._state.get_property(dev, prefer):
                    return dev
        return found[0] if found else None

    async def _is_parked(self, mount: str) -> bool:
        prop = await self._state.get_property(mount, "TELESCOPE_PARK")
        return bool(_switch_on(prop, "PARK")) and (prop or {}).get("state") != "Busy"

    async def _park_mount(self, mount: str, report: list[str]) -> bool:
        if await self._is_parked(mount):
            report.append("montatura già parcheggiata")
            return True
        await self._indi.send_switch(mount, "TELESCOPE_PARK", {"PARK": True, "UNPARK": False})
        report.append(f"park inviato a {mount}")
        deadline = self._clock() + self._park_timeout
        while self._clock() < deadline:
            await asyncio.sleep(self._poll)
            if await self._is_parked(mount):
                report.append("montatura parcheggiata")
                return True
        report.append("timeout parcheggio")
        return False

    async def _close_roof(self, report: list[str]) -> None:
        dome = await self._find_device("DOME_PARK")
        if dome is None:
            report.append("nessun tetto/cupola")
            await self._notify("info", "Condensa: montatura parcheggiata",
                               "Sessione chiusa e montatura in park. Nessun "
                               "tetto motorizzato da chiudere.")
            return
        prop = await self._state.get_property(dome, "DOME_PARK")
        if _switch_on(prop, "PARK") and (prop or {}).get("state") == "Ok":
            report.append("tetto già chiuso")
            await self._notify("info", "Condensa: osservatorio in sicurezza",
                               "Montatura parcheggiata, tetto già chiuso.")
            return
        await self._indi.send_switch(dome, "DOME_PARK", {"PARK": True, "UNPARK": False})
        report.append(f"chiusura tetto chiesta a {dome}")
        deadline = self._clock() + self._roof_timeout
        state = None
        await asyncio.sleep(self._poll)
        while self._clock() < deadline:
            prop = await self._state.get_property(dome, "DOME_PARK") or {}
            state = prop.get("state")
            if state == "Ok" and _switch_on(prop, "PARK"):
                report.append("tetto chiuso")
                await self._notify("info", "Condensa: osservatorio in sicurezza",
                                   "Pose fermate, montatura parcheggiata, tetto chiuso.")
                return
            if state == "Alert":
                break
            await asyncio.sleep(self._poll)
        report.append(f"tetto NON chiuso (stato {state})")
        await self._notify("error", "Condensa: tetto NON chiuso",
                           "Montatura parcheggiata, ma il tetto non si è chiuso "
                           "(controllo telecamera non superato, centralina non "
                           "raggiungibile o finecorsa non confermato). Controlla "
                           "subito la Tapo.")

    async def _notify(self, level: str, title: str, message: str) -> None:
        log.warning("dew-safety: %s — %s", title, message)
        if not self._on_alert:
            return
        try:
            await self._on_alert({"title": title, "message": message,
                                  "level": level, "source": "meteo"})
        except Exception:  # noqa: BLE001
            log.exception("dew-safety: avviso non inviato")


def _reason_text(reason: dict) -> str:
    try:
        return (f"Temperatura {reason['temperature']:.1f} °C, rugiada "
                f"{reason['dew_point']:.1f} °C (margine {reason['dew_margin']:.1f} °C).")
    except (KeyError, TypeError, ValueError):
        return "Rischio condensa."

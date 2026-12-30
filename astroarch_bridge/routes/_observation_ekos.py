"""Attese "vere" per l'orchestratore /api/observation/run (v0.12.0).

Prima di v0.12.0 observation/run:
  - considerava finito il GOTO appena EQUATORIAL_EOD_COORD era Ok, ma la
    proprietà è GIÀ Ok prima che il driver riceva lo slew: la fase
    "tracking" passava subito, con la montatura ancora ferma o in corsa;
  - risolveva l'ULTIMO frame salvato (last_frame) con il solver interno,
    cioè spesso un'immagine vecchia di un'altra zona di cielo;
  - salvava le pose in una cartella del bridge invece che in quella
    scelta dall'utente in Ekos.

Qui ci sono solo le attese, scritte in modo che i test possano sostituire
le letture di stato (align_status, focus_status, mount_state) senza Ekos.
Il bridge resta un client secondario: legge stati, avvia i moduli Ekos con
le impostazioni che l'utente ha scelto nella GUI e non cambia nulla altro.
"""
from __future__ import annotations

import asyncio
import math
import time
from typing import Awaitable, Callable

ALIGN_PATH = "/KStars/Ekos/Align"

# Ekos::AlignState (ekos.h): 0 idle, 1 complete, 2 failed, 3 aborted,
# 4 progress, 5 successful, 6 syncing, 7 slewing, 8 rotating, 9 suspended
ALIGN_BUSY = {4, 5, 6, 7, 8}
ALIGN_COMPLETE = 1
ALIGN_STOPPED = {2, 3}

# Etichette di focuser_ekos._focus_status_label
FOCUS_BUSY = {"waiting", "progress", "frame_adjusted", "framing", "changing"}
FOCUS_STOPPED = {"failed", "aborted"}

# Quanto può restare "fermo/fallito" un modulo prima di crederci: Ekos
# riprova da solo (nuovo scatto dopo un solve fallito, passo successivo
# dell'autofocus) e tra un tentativo e l'altro lo stato è failed per un
# attimo.
STOP_CONFIRM_S = 8.0


# --------------------------------------------------------------------------
# Letture di stato (sostituibili nei test)
# --------------------------------------------------------------------------

async def align_status() -> int | None:
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    rc, raw = await _dbus_call(EKOS_DBUS_SERVICE, ALIGN_PATH,
                               "org.kde.kstars.Ekos.Align.status")
    raw = raw.strip()
    return int(raw) if rc == 0 and raw.lstrip("-").isdigit() else None


async def align_last_log() -> str:
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    rc, raw = await _dbus_call(EKOS_DBUS_SERVICE, ALIGN_PATH,
                               "org.kde.kstars.Ekos.Align.logText")
    if rc != 0:
        return ""
    for line in raw.split("\n"):
        if line.strip():
            return line.strip()
    return ""


async def align_abort() -> None:
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    await _dbus_call(EKOS_DBUS_SERVICE, ALIGN_PATH,
                     "org.kde.kstars.Ekos.Align.abort")


async def align_solution() -> tuple[float, float] | None:
    """(ra_deg, dec_deg) J2000 dell'ultimo solve di Ekos, se c'è."""
    try:
        from .align import _dbus_call_literal, _parse_dbus_array
        raw = await _dbus_call_literal(
            ALIGN_PATH, "org.kde.kstars.Ekos.Align.getSolutionResult")
        vals = _parse_dbus_array(raw)
        if len(vals) >= 3 and (vals[1] or vals[2]):
            return float(vals[1]), float(vals[2])
    except Exception:
        pass
    return None


async def focus_status() -> str:
    from .focuser_ekos import ekos_state
    st = await ekos_state(train="")
    return st.get("status_label") or "unknown"


async def focus_abort() -> None:
    from .focuser_ekos import ekos_abort
    await ekos_abort({})


# --------------------------------------------------------------------------
# Attesa generica su un modulo Ekos
# --------------------------------------------------------------------------

async def wait_module(read: Callable[[], Awaitable[object]], *,
                      busy: set, done: Callable[[object], bool],
                      stopped: set, timeout: float,
                      should_abort: Callable[[], bool],
                      start_grace: float = 30.0,
                      poll: float = 2.0,
                      stop_confirm: float = STOP_CONFIRM_S,
                      changed: Callable[[], Awaitable[bool]] | None = None,
                      ) -> tuple[str, object]:
    """Aspetta che un modulo Ekos appena avviato arrivi in fondo.

    Ritorna (esito, ultimo_stato) con esito in:
      "done"      il modulo è passato per uno stato di lavoro e ha finito
      "failed"    è rimasto fallito/annullato per stop_confirm secondi
      "not_started" in start_grace secondi non si è mai visto lavorare
      "timeout"   è ancora al lavoro allo scadere
      "aborted"   la sessione è stata annullata dall'utente

    Uno stato "finito" visto PRIMA di uno stato di lavoro vale solo se
    changed() dice che è un risultato nuovo (es. il log è cambiato): così
    il "complete" rimasto dal solve precedente non viene scambiato per
    quello nuovo.
    """
    t0 = time.monotonic()
    seen_busy = False
    stopped_since: float | None = None
    last: object = None
    while True:
        if should_abort():
            return "aborted", last
        now = time.monotonic()
        if now - t0 > timeout:
            return "timeout", last
        last = await read()
        if last in busy:
            seen_busy = True
            stopped_since = None
        elif done(last):
            if seen_busy or (changed is not None and await changed()):
                return "done", last
        elif last in stopped and (seen_busy or (changed is not None and await changed())):
            if stopped_since is None:
                stopped_since = now
            elif now - stopped_since >= stop_confirm:
                return "failed", last
        if not seen_busy and stopped_since is None and now - t0 > start_grace:
            return "not_started", last
        await asyncio.sleep(poll)


# --------------------------------------------------------------------------
# GOTO: aspetta davvero la fine dello slew
# --------------------------------------------------------------------------

def angular_distance_deg(ra1_h: float, dec1: float, ra2_h: float, dec2: float) -> float:
    r1, d1 = math.radians(ra1_h * 15.0), math.radians(dec1)
    r2, d2 = math.radians(ra2_h * 15.0), math.radians(dec2)
    c = (math.sin(d1) * math.sin(d2)
         + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


async def wait_goto(read: Callable[[], Awaitable[tuple[str | None, float | None, float | None]]],
                    target_ra_h: float, target_dec: float, *,
                    timeout: float, should_abort: Callable[[], bool],
                    busy_grace: float = 10.0, near_deg: float = 0.5,
                    poll: float = 0.8) -> tuple[str, str]:
    """Aspetta Busy → Ok su EQUATORIAL_EOD_COORD dopo un GOTO.

    read() → (state, ra_hours, dec_deg) correnti della montatura.
    Ritorna (esito, messaggio) con esito "done" | "failed" | "timeout" |
    "aborted". Se il driver non passa mai per Busy entro busy_grace
    secondi, il GOTO vale solo se la montatura è già entro near_deg dal
    target (slew minuscolo, troppo breve per vederlo); altrimenti è un
    comando ignorato o rifiutato.
    """
    t0 = time.monotonic()
    seen_busy = False
    while True:
        if should_abort():
            return "aborted", "annullato"
        elapsed = time.monotonic() - t0
        if elapsed > timeout:
            return "timeout", f"slew non concluso in {int(timeout)} s"
        state, ra, dec = await read()
        if state == "Alert":
            return "failed", "il driver della montatura ha segnalato un errore (Alert)"
        if state == "Busy":
            seen_busy = True
        elif state == "Ok":
            dist = (angular_distance_deg(ra, dec, target_ra_h, target_dec)
                    if ra is not None and dec is not None else None)
            if seen_busy:
                return "done", ("montatura arrivata sul target"
                                + (f" (scarto {dist * 60:.1f}')" if dist is not None else ""))
            if elapsed > busy_grace:
                if dist is not None and dist <= near_deg:
                    return "done", f"montatura già sul target (scarto {dist * 60:.1f}')"
                where = f" a {dist:.1f}° dal target" if dist is not None else ""
                return "failed", ("GOTO non partito: la montatura non si è mossa"
                                  + where)
        await asyncio.sleep(poll)


async def bridge_autofocus(bridge: Bridge, payload: dict) -> tuple[bool, str]:
    """Autofocus interno del bridge (af_engine="bridge", comportamento < 0.12)."""
    try:
        from .focuser import _AUTOFOCUS_RUNS, _run_autofocus  # type: ignore
        from .align import _resolve_primary_camera
        from ._roles import resolve_device
        foc = await resolve_device(bridge.state, "focuser", payload.get("focuser_device"))
        cam = await _resolve_primary_camera(bridge, payload.get("camera_device"))
        pos_prop = await bridge.state.get_property(foc, "ABS_FOCUS_POSITION")
        cur = pos_prop["elements"][0].get("value", 0) if pos_prop else 0
        run_id_af = f"af_{int(time.time() * 1000)}"
        _AUTOFOCUS_RUNS[run_id_af] = {
            "id": run_id_af, "focuser": foc, "camera": cam,
            "step_size": int(payload.get("af_step_size", 50)),
            "n_steps": int(payload.get("af_n_steps", 9)),
            "exposure": float(payload.get("af_exposure", 2.0)),
            "start_pos": int(cur), "samples": [],
            "best_pos": None, "best_hfr": None,
            "status": "running", "step_idx": 0, "error": None,
        }
        await _run_autofocus(bridge, run_id_af)
        af = _AUTOFOCUS_RUNS[run_id_af]
        if af["status"] == "done":
            return True, f"best pos {af['best_pos']} HFR {af['best_hfr']:.2f}"
        return False, af.get("error") or "autofocus non completato"
    except Exception as e:
        return False, f"errore: {e}"


async def raffredda_subito(bridge, jobs: list) -> str:
    """Accende il raffreddamento alla temperatura più bassa chiesta dai job.

    Ekos aspetterebbe la temperatura solo all'inizio delle pose: così invece il
    sensore si raffredda durante GOTO, centratura e guida. Non tocca nulla se
    nessun job chiede una temperatura o se la camera non ha il raffreddamento."""
    temps = [j.get("temperatureC", j.get("temperature")) for j in jobs]
    temps = [float(t) for t in temps if isinstance(t, (int, float))]
    if not temps:
        return ""
    t = min(temps)
    try:
        from .eclipse import _resolve_camera
        dev = await _resolve_camera(bridge)
        if not await bridge.state.get_property(dev, "CCD_TEMPERATURE"):
            return f"{dev}: nessun raffreddamento"
        if await bridge.state.get_property(dev, "CCD_COOLER"):
            await bridge.indi.send_switch(dev, "CCD_COOLER", {"COOLER_ON": True, "COOLER_OFF": False})
        await bridge.indi.send_number(dev, "CCD_TEMPERATURE", {"CCD_TEMPERATURE_VALUE": t})
        return f"{dev}: raffreddamento a {t:g} °C avviato"
    except Exception as e:  # noqa: BLE001
        return f"raffreddamento non avviato: {e}"


def livestack_nuovo(target: str) -> None:
    """Live stack da zero per l'oggetto: entrano solo le pose salvate da adesso."""
    from ..livestack import LIVESTACK
    LIVESTACK.enabled = True
    LIVESTACK.reset(target)


# ---------------------------------------------------------------- partenza
async def ekos_occupata() -> str | None:
    """Messaggio se Ekos sta già scattando una sequenza, altrimenti None."""
    from .capture_ekos import ekos_status
    try:
        cap = await ekos_status()
    except Exception:  # noqa: BLE001
        return None
    aj = cap.get("active_job_id")
    if isinstance(aj, int) and aj >= 0:
        return (f"Ekos sta già scattando (job {aj + 1} di "
                f"{cap.get('job_count')}): ferma prima la sequenza")
    return None


def ora_locale(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def leggi_partenza(payload: dict) -> float | None:
    """start_at del payload se è nel futuro (oltre 5 s), altrimenti None."""
    from fastapi import HTTPException
    v = payload.get("start_at")
    if v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="start_at: secondi epoch") from None
    if v > time.time() + 86400:
        raise HTTPException(status_code=400, detail="start_at oltre 24 ore")
    return v if v > time.time() + 5 else None


def prepara_attesa(run: dict, start_at: float) -> None:
    run["start_at"] = start_at
    run["phases"].insert(0, {"name": "wait_start", "status": "pending", "started_at": None,
                             "ended_at": None, "msg": f"partenza alle {ora_locale(start_at)}"})


async def attendi_partenza(run: dict, start_at: float) -> bool:
    """Aspetta l'orario di partenza; False se nel frattempo arriva l'abort."""
    while True:
        if run["status"] == "aborting":
            return False
        resto = start_at - time.time()
        if resto <= 0:
            return True
        await asyncio.sleep(min(2.0, resto))   # l'annullo si sente subito


async def in_park(bridge, mount: str) -> bool:
    prop = await bridge.state.get_property(mount, "TELESCOPE_PARK") or {}
    return any(e.get("name") == "PARK" and e.get("value")
               for e in prop.get("elements", []))


async def togli_park(bridge, mount: str, annullata, timeout: float = 30.0) -> bool:
    """Toglie il park e aspetta che il driver lo confermi: un GOTO mandato
    prima della conferma verrebbe rifiutato in silenzio."""
    await bridge.indi.send_switch(mount, "TELESCOPE_PARK",
                                  {"PARK": False, "UNPARK": True})
    fine = time.monotonic() + timeout
    while not annullata() and time.monotonic() < fine:
        prop = await bridge.state.get_property(mount, "TELESCOPE_PARK") or {}
        if prop.get("state") != "Busy" and not await in_park(bridge, mount):
            return True
        await asyncio.sleep(0.5)
    return False

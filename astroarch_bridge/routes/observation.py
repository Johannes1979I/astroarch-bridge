"""Route /api/observation - orchestratore "pre-flight" stile Ekos.

Pipeline:
  1. RESOLVE TARGET (SIMBAD se nome) -> RA/Dec
  2. SLEW + TRACK (mount goto, attesa vera Busy -> Ok)
  3. PLATE SOLVE + centratura con Ekos Align (Capture & Solve, "Slew to target")
  4. SYNC mount: la fa Ekos Align a ogni iterazione
  5. AUTOFOCUS (opzionale, Ekos Focus)
  6. GUIDE CALIBRATE (opzionale, se non già calibrato)
  7. GUIDE START (settle entro N secondi)
  8. CAPTURE LOAD + START (come /api/capture/ekos_run: cartella e
     formato dei file sono quelli scelti dall'utente in Ekos)

Ogni fase: state pending|running|done|failed|skipped + messaggio.
"""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Body, Depends, HTTPException

from ..auth import require_token
from ..deps import Bridge, get_bridge
from ._roles import resolve_device
from . import _observation_ekos as oe
from .. import run_store

router = APIRouter(prefix="/api/observation", tags=["observation"],
                   dependencies=[Depends(require_token)])

_RUNS: dict[str, dict] = {}

# Stati di PHD2 in cui la montatura riceve impulsi di guida
_PHD2_ATTIVO = ("Guiding", "Calibrating", "LostLock")

PHASES = [
    "resolve_target",
    "slew",
    "tracking",
    "plate_solve",
    "sync_mount",
    "autofocus",
    "guide_calibrate",
    "guide_start",
    "capture_load",
    "capture_started",
]


def _new_run(target_name: str | None) -> dict:
    return {
        "id": f"obs_{int(time.time() * 1000)}",
        "target_name": target_name,
        "ra_hours": None,
        "dec_deg": None,
        "phases": [
            {"name": p, "status": "pending", "msg": "", "started_at": None, "ended_at": None}
            for p in PHASES
        ],
        "status": "running",   # running | done | failed | aborted
        "current_phase": None,
        "error": None,
        "created_at": time.time(),
    }


def _phase(run: dict, name: str) -> dict | None:
    for p in run["phases"]:
        if p["name"] == name:
            return p
    return None


def _start_phase(run: dict, name: str) -> dict:
    p = _phase(run, name)
    p["status"] = "running"
    p["started_at"] = time.time()
    run["current_phase"] = name
    return p


def _end_phase(run: dict, name: str, ok: bool, msg: str = "", skipped: bool = False) -> None:
    p = _phase(run, name)
    if p is None:
        return
    p["status"] = "skipped" if skipped else ("done" if ok else "failed")
    p["msg"] = msg
    p["ended_at"] = time.time()


@router.get("/{run_id}")
async def get_run(run_id: str) -> dict:
    run = _RUNS.get(run_id) if run_id != "last" else run_store.ultima(_RUNS)   # /last = la più recente
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    return run


@router.post("/{run_id}/abort")
async def abort_run(run_id: str) -> dict:
    run = _RUNS.get(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="run not found")
    run["status"] = "aborting"
    return {"ok": True}


@router.post("/run")
async def run(payload: dict = Body(...), bridge: Bridge = Depends(get_bridge)) -> dict:
    """Avvia una sessione di osservazione completa.

    Body:
      target_name: str opzionale (sarà risolto SIMBAD)
      ra_hours, dec_deg: float opzionali (alternativa a target_name), JNow
      epoch: "J2000" opzionale - ra_hours/dec_deg sono J2000 e vengono convertiti
      jobs: list[CaptureJob] opzionale (se assente, no capture)
      do_plate_solve: bool default true (Ekos Align centra il target)
      align_timeout: float s, default 600
      do_autofocus: bool default false (Ekos Focus; af_engine="bridge" = vecchio AF interno)
      af_timeout: float s, default 900
      slew_timeout: float s, default 300
      train: str opzionale (optical train per Ekos Capture)
      guide_cal_timeout: float s, default 600 (calibrazione PHD2)
      force: bool default false - avvia anche se Ekos sta scattando (409 altrimenti)
      do_guide_calibrate: bool default false (solo se non già calibrato)
      do_guide_start: bool default true
      use_ekos_capture: bool default true (altrimenti DIRECT)
      start_at: float opzionale (epoch s, max 24 h) - partenza programmata: la
        sessione aspetta nella fase wait_start; il controllo "Ekos sta già
        scattando" si fa all'orario di partenza
      livestack: bool default false - live stack azzerato all'avvio delle pose
      cool_early: bool default true - se i job hanno temperatureC il sensore
        comincia a raffreddarsi già durante il GOTO
    """
    target = payload.get("target_name")
    ra = payload.get("ra_hours")
    dec = payload.get("dec_deg")
    if target is None and (ra is None or dec is None):
        raise HTTPException(status_code=400,
                            detail="target_name o (ra_hours, dec_deg) richiesti")

    start_at = oe.leggi_partenza(payload)
    # Un GOTO in mezzo a una sequenza di Ekos rovina le pose in corso (e
    # ekos_run svuoterebbe la coda): si rifiuta, salvo force=true. Con la
    # partenza programmata il controllo si fa all'orario di partenza.
    if not payload.get("force") and start_at is None:
        msg = await oe.ekos_occupata()
        if msg:
            raise HTTPException(status_code=409, detail=msg)

    run = _new_run(target)
    if start_at is not None:
        oe.prepara_attesa(run, start_at)
    run["payload"] = dict(payload)
    if ra is not None: run["ra_hours"] = float(ra)
    if dec is not None: run["dec_deg"] = float(dec)
    _RUNS[run["id"]] = run
    asyncio.create_task(_run_observation(bridge, run))
    return {"ok": True, "run_id": run["id"]}


async def _run_observation(bridge: Bridge, run: dict) -> None:
    """Esegue le fasi sequenzialmente. Ogni fase aggiorna lo stato in run."""
    payload = run["payload"]

    try:
        if run.get("start_at") and not await _attendi(run):
            return
        # 1. Resolve target
        _start_phase(run, "resolve_target")
        if run["target_name"] and (run["ra_hours"] is None or run["dec_deg"] is None):
            try:
                from astropy.coordinates import SkyCoord
                from ..coords import j2000_to_jnow
                sc = await asyncio.to_thread(SkyCoord.from_name, run["target_name"])
                # SIMBAD restituisce ICRS (J2000): la montatura vuole JNow (EOD)
                run["ra_hours_j2000"] = float(sc.ra.hour)
                run["dec_deg_j2000"] = float(sc.dec.deg)
                run["ra_hours"], run["dec_deg"] = j2000_to_jnow(run["ra_hours_j2000"],
                                                                run["dec_deg_j2000"])
                _end_phase(run, "resolve_target", True,
                           f"{run['target_name']}: RA {run['ra_hours']:.4f}h Dec {run['dec_deg']:.4f}° (JNow)")
            except Exception as e:
                _end_phase(run, "resolve_target", False, f"SIMBAD: {e}")
                run["status"] = "failed"
                run["error"] = "Target resolution failed"
                return
        elif str(payload.get("epoch", "")).upper() == "J2000":
            from ..coords import j2000_to_jnow
            run["ra_hours_j2000"], run["dec_deg_j2000"] = run["ra_hours"], run["dec_deg"]
            run["ra_hours"], run["dec_deg"] = j2000_to_jnow(run["ra_hours"], run["dec_deg"])
            _end_phase(run, "resolve_target", True, "RA/Dec J2000 dal client, convertiti in JNow")
        else:
            _end_phase(run, "resolve_target", True, "RA/Dec forniti dal client")

        if _aborted(run): return

        # Il target in J2000 serve a Ekos Align (setTargetCoords vuole J2000)
        if run.get("ra_hours_j2000") is None:
            from ..coords import jnow_to_j2000
            run["ra_hours_j2000"], run["dec_deg_j2000"] = jnow_to_j2000(
                run["ra_hours"], run["dec_deg"])

        # 2. Slew (manda goto with track action)
        _start_phase(run, "slew")
        try:
            mount = await resolve_device(bridge.state, "mount", payload.get("mount_device"))
            park = await bridge.state.get_property(mount, "TELESCOPE_PARK")
            if park and any(e.get("name") == "PARK" and e.get("value")
                            for e in park.get("elements", [])):
                _end_phase(run, "slew", False,
                           "montatura parcheggiata: togli il park prima di avviare")
                run["status"] = "failed"; run["error"] = "mount parked"; return
            # il sensore si raffredda mentre la montatura punta e centra
            if payload.get("cool_early", True) and payload.get("jobs"):
                run["cooling"] = await oe.raffredda_subito(bridge, payload["jobs"])
            # PHD2 in guida durante un GOTO inseguirebbe la stella che scappa
            # (impulsi a vuoto, poi "stella persa"): va fermato prima. La
            # fase guide_start la riavvia sul nuovo campo, la calibrazione resta.
            nota = ""
            if (bridge.phd2.state == "connected"
                    and bridge.phd2.live.get("app_state") in _PHD2_ATTIVO):
                await bridge.phd2.call("stop_capture", timeout=5.0)
                nota = " (guida PHD2 fermata prima del GOTO)"
            await bridge.indi.send_switch(mount, "ON_COORD_SET",
                                          {"SLEW": False, "TRACK": True, "SYNC": False})
            await bridge.indi.send_number(mount, "EQUATORIAL_EOD_COORD",
                                          {"RA": run["ra_hours"], "DEC": run["dec_deg"]})
            _end_phase(run, "slew", True, f"comando slew inviato a {mount}{nota}")
        except Exception as e:
            _end_phase(run, "slew", False, str(e))
            run["status"] = "failed"; run["error"] = "slew failed"; return

        if _aborted(run): return

        # 3. Tracking - aspetta che lo slew parta (Busy) e finisca (Ok).
        # EQUATORIAL_EOD_COORD è già Ok prima del GOTO: aspettare solo "Ok"
        # faceva passare la fase subito, a montatura ancora in corsa.
        _start_phase(run, "tracking")

        async def _read_mount():
            p = await bridge.state.get_property(mount, "EQUATORIAL_EOD_COORD")
            if not p:
                return None, None, None
            ra = dec = None
            for e in p.get("elements", []):
                if e.get("name") == "RA": ra = e.get("value")
                if e.get("name") == "DEC": dec = e.get("value")
            return p.get("state"), ra, dec

        esito, msg = await oe.wait_goto(
            _read_mount, run["ra_hours"], run["dec_deg"],
            timeout=float(payload.get("slew_timeout", 300)),
            should_abort=lambda: run["status"] == "aborting")
        if esito == "aborted":
            await _stop_mount(bridge, mount)
            _aborted(run); return
        if esito != "done":
            _end_phase(run, "tracking", False, msg)
            run["status"] = "failed"; run["error"] = f"goto {esito}"; return
        _end_phase(run, "tracking", True, msg)

        if _aborted(run): return

        # 4. Plate solve + centratura con Ekos Align ("Slew to target"):
        # Ekos scatta con le impostazioni della sua scheda Align, risolve,
        # sincronizza la montatura e corregge il puntamento finché il
        # target è entro la tolleranza scelta dall'utente.
        if payload.get("do_plate_solve", True):
            _start_phase(run, "plate_solve")
            ok, msg = await _ekos_align_center(bridge, run)
            if run["status"] == "aborting":
                _aborted(run); return
            if not ok:
                _end_phase(run, "plate_solve", False, msg)
                run["status"] = "failed"; run["error"] = "plate_solve failed"; return
            _end_phase(run, "plate_solve", True, msg)
            # 5. La sync l'ha già fatta Ekos Align a ogni iterazione
            _end_phase(run, "sync_mount", True,
                       "fatta da Ekos Align durante la centratura", skipped=True)
        else:
            _end_phase(run, "plate_solve", True, "skipped", skipped=True)
            _end_phase(run, "sync_mount", True, "skipped", skipped=True)

        if _aborted(run): return

        # 6. Autofocus (opzionale): Ekos Focus, con i parametri della sua GUI
        if payload.get("do_autofocus", False):
            _start_phase(run, "autofocus")
            if payload.get("af_engine") == "bridge":
                ok, msg = await oe.bridge_autofocus(bridge, payload)
            else:
                ok, msg = await _ekos_autofocus(run)
            if run["status"] == "aborting":
                _aborted(run); return
            # Non blocca: con il fuoco precedente si può comunque riprendere
            _end_phase(run, "autofocus", ok, msg)
        else:
            _end_phase(run, "autofocus", True, "skipped", skipped=True)

        if _aborted(run): return

        # 7. Guide calibrate (opzionale)
        if payload.get("do_guide_calibrate", False):
            _start_phase(run, "guide_calibrate")
            try:
                if bridge.phd2.state != "connected":
                    _end_phase(run, "guide_calibrate", False, "PHD2 non connesso")
                else:
                    await bridge.phd2.call("clear_calibration", "Both", timeout=5.0)
                    await bridge.phd2.call("guide", {
                        "settle": {"pixels": 1.5, "time": 10.0, "timeout": 60.0},
                        "recalibrate": True,
                    }, timeout=15.0)
                    # Aspetta che esca da Calibrating: con pose di guida da 4 s
                    # la calibrazione dell'EQ8 dura circa 4 minuti, più la
                    # scelta della stella
                    cal_timeout = float(payload.get("guide_cal_timeout", 600))
                    deadline = time.time() + cal_timeout
                    guiding = False
                    # Subito dopo "guide" lo stato letto può essere ancora
                    # "Stopped" (es. PHD2 fermato prima del GOTO): non è un errore
                    t_cal = time.time()
                    while time.time() < deadline:
                        if _aborted(run): return
                        st = bridge.phd2.live.get("app_state")
                        if st == "Guiding":
                            guiding = True
                            break
                        if st == "Stopped" and time.time() - t_cal > 20:
                            _end_phase(run, "guide_calibrate", False,
                                       "calibration interrotta (Stopped)")
                            run["status"] = "failed"; run["error"] = "guide cal stopped"; return
                        await asyncio.sleep(2)
                    if not guiding:
                        _end_phase(run, "guide_calibrate", False,
                                   f"calibrazione non conclusa in {int(cal_timeout // 60)} min")
                        run["status"] = "failed"; run["error"] = "guide cal timeout"; return
                    _end_phase(run, "guide_calibrate", True, "calibration ok")
            except Exception as e:
                _end_phase(run, "guide_calibrate", False, f"{e}")
                run["status"] = "failed"; run["error"] = "guide cal failed"; return
        else:
            _end_phase(run, "guide_calibrate", True, "skipped", skipped=True)

        if _aborted(run): return

        # 8. Guide start
        if payload.get("do_guide_start", True):
            _start_phase(run, "guide_start")
            try:
                if bridge.phd2.state != "connected":
                    _end_phase(run, "guide_start", False, "PHD2 non connesso (skip)",
                               skipped=True)
                else:
                    msg = "guiding attivo"
                    if bridge.phd2.live.get("app_state") != "Guiding":
                        await bridge.phd2.call("guide", {
                            "settle": {"pixels": 1.5, "time": 10.0, "timeout": 90.0},
                            "recalibrate": False,
                        }, timeout=15.0)
                        # Aspetta settled. Se PHD2 non è calibrato, "guide"
                        # calibra prima: serve il tempo della calibrazione.
                        attesa = 180.0
                        if not bridge.phd2.live.get("calibrated"):
                            attesa += float(payload.get("guide_cal_timeout", 600))
                        deadline = time.time() + attesa
                        settled = False
                        while time.time() < deadline:
                            if _aborted(run): return
                            st = bridge.phd2.live.get("app_state")
                            settling = bridge.phd2.live.get("settling")
                            if st == "Guiding" and not settling:
                                settled = True
                                break
                            await asyncio.sleep(2)
                        if not settled:
                            st = bridge.phd2.live.get("app_state")
                            if st != "Guiding":
                                _end_phase(run, "guide_start", False,
                                           f"PHD2 non è in guida (stato {st})")
                                run["status"] = "failed"; run["error"] = "guide not started"
                                return
                            msg = (f"guiding attivo (assestamento non confermato in "
                                   f"{int(attesa // 60)} min)")
                    _end_phase(run, "guide_start", True, msg)
            except Exception as e:
                _end_phase(run, "guide_start", False, f"{e}")
                run["status"] = "failed"; run["error"] = "guide start failed"; return
        else:
            _end_phase(run, "guide_start", True, "skipped", skipped=True)

        if _aborted(run): return

        # 9. Capture load + start (via Ekos): stessa strada di
        # /api/capture/ekos_run, quindi cartella e nome file sono quelli
        # che l'utente ha scelto in Ekos (userdb), train e dither inclusi.
        jobs = payload.get("jobs") or []
        if jobs:
            _start_phase(run, "capture_load")
            if payload.get("use_ekos_capture", True):
                if payload.get("livestack"):      # live stack da zero per questo oggetto
                    oe.livestack_nuovo(run["target_name"] or payload.get("target") or "Observation")
                ok = await _ekos_capture(bridge, run, jobs)
                if not ok:
                    run["status"] = "failed"; return
            else:
                # DIRECT: non avviato qui, l'app userà SequenceRunner
                _end_phase(run, "capture_load", True, "DIRECT mode (app gestisce)",
                           skipped=True)
                _end_phase(run, "capture_started", True, "DIRECT mode", skipped=True)
        else:
            _end_phase(run, "capture_load", True, "no jobs", skipped=True)
            _end_phase(run, "capture_started", True, "no jobs", skipped=True)

        run["status"] = "done"
    except Exception as e:
        run["status"] = "failed"
        run["error"] = f"unexpected: {e}"
    finally:
        run["current_phase"] = None


async def _attendi(run: dict) -> bool:
    """Partenza programmata: aspetta, poi ricontrolla che Ekos sia libero."""
    _start_phase(run, "wait_start")["msg"] = f"partenza alle {oe.ora_locale(run['start_at'])}"
    if not await oe.attendi_partenza(run, run["start_at"]):
        _aborted(run)
        return False
    occupata = None if run["payload"].get("force") else await oe.ekos_occupata()
    altra = next((r for r in _RUNS.values() if r is not run and r["status"] in ("running", "aborting")
                  and r.get("current_phase") not in (None, "wait_start")), None)
    if occupata or altra:
        msg = occupata or f"un'altra sessione è in corso ({altra['target_name']}): non parto"
        _end_phase(run, "wait_start", False, msg)
        run["status"], run["error"] = "failed", msg
        return False
    _end_phase(run, "wait_start", True, f"partita alle {oe.ora_locale(time.time())}")
    return True


def _aborted(run: dict) -> bool:
    if run["status"] == "aborting":
        run["status"] = "aborted"
        return True
    return False


async def _wait_property_state(bridge: Bridge, dev: str, name: str,
                                target_state: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = await bridge.state.get_property(dev, name)
        if p and p.get("state") == target_state:
            return True
        await asyncio.sleep(0.8)
    return False


async def _stop_mount(bridge: Bridge, mount: str) -> None:
    """Sessione annullata durante il GOTO: ferma la montatura."""
    try:
        await bridge.indi.send_switch(mount, "TELESCOPE_ABORT_MOTION", {"ABORT": True})
    except Exception:
        pass


async def _ekos_align_center(bridge: Bridge, run: dict) -> tuple[bool, str]:
    """Capture & Solve di Ekos Align con azione "Slew to target".

    Ekos usa esposizione, binning, train e tolleranza della sua scheda
    Align; il bridge imposta solo il target (J2000) e l'azione, come fa
    /api/align/ekos_capture_and_solve.
    """
    from .align import ekos_capture_and_solve
    payload = run["payload"]
    log_before = await oe.align_last_log()
    try:
        await ekos_capture_and_solve({
            "target_ra_hours": run["ra_hours_j2000"],
            "target_dec_deg": run["dec_deg_j2000"],
            "solver_action": 1,
        }, bridge)
    except HTTPException as e:
        return False, f"Ekos Align non è partito: {e.detail}"
    except Exception as e:
        return False, f"Ekos Align non è partito: {e}"

    async def _log_changed() -> bool:
        return (await oe.align_last_log()) != log_before

    timeout = float(payload.get("align_timeout", 600))
    esito, _ = await oe.wait_module(
        oe.align_status, busy=oe.ALIGN_BUSY,
        done=lambda s: s == oe.ALIGN_COMPLETE, stopped=oe.ALIGN_STOPPED,
        timeout=timeout, should_abort=lambda: run["status"] == "aborting",
        changed=_log_changed)
    if esito in ("aborted", "timeout"):
        await oe.align_abort()
    ultimo = await oe.align_last_log()
    if esito == "done":
        sol = await oe.align_solution()
        pos = (f"RA {sol[0] / 15.0:.4f}h Dec {sol[1]:.4f}° J2000. " if sol else "")
        return True, f"centrato da Ekos Align. {pos}{ultimo}".strip()
    if esito == "failed":
        return False, f"Ekos Align fallito: {ultimo}"
    if esito == "not_started":
        return False, f"Ekos Align non ha iniziato a lavorare: {ultimo}"
    if esito == "timeout":
        return False, f"Ekos Align non ha finito in {int(timeout // 60)} min (fermato): {ultimo}"
    return False, "annullato"


async def _ekos_autofocus(run: dict) -> tuple[bool, str]:
    """Autofocus di Ekos (pulsante Auto Focus), con i parametri della sua GUI."""
    from .focuser_ekos import ekos_start
    payload = run["payload"]
    try:
        await ekos_start({})
    except HTTPException as e:
        return False, f"Ekos Focus non è partito: {e.detail}"
    except Exception as e:
        return False, f"Ekos Focus non è partito: {e}"
    timeout = float(payload.get("af_timeout", 900))
    esito, last = await oe.wait_module(
        oe.focus_status, busy=oe.FOCUS_BUSY,
        done=lambda s: s == "complete", stopped=oe.FOCUS_STOPPED,
        timeout=timeout, should_abort=lambda: run["status"] == "aborting")
    if esito in ("aborted", "timeout"):
        await oe.focus_abort()
    return esito == "done", {
        "done": "autofocus Ekos completato",
        "failed": f"autofocus Ekos non riuscito ({last}): resta il fuoco di prima",
        "not_started": "autofocus Ekos non è partito",
        "timeout": f"autofocus Ekos non finito in {int(timeout // 60)} min (fermato)",
        "aborted": "annullato",
    }[esito]


_CAPTURE_PASSTHROUGH = ("fits_dir", "placeholder_format", "placeholder_suffix",
                        "upload_mode", "master", "ditherAmount", "ditherSettleTime",
                        "ditherSettlePixels", "ditherFrequency", "ditherRaOnly")


async def _ekos_capture(bridge: Bridge, run: dict, jobs: list) -> bool:
    """Carica e avvia la sequenza come /api/capture/ekos_run.

    Aggiorna le fasi capture_load e capture_started; False = sessione fallita.
    """
    from .capture_ekos import (ekos_run, ekos_status, _read_ekos_capture_settings,
                               _read_active_train_id)
    payload = run["payload"]
    req = {
        "jobs": jobs,
        "target": run["target_name"] or payload.get("target") or "Observation",
        "train": payload.get("train") or "",
        "auto_start": True,
    }
    for k in _CAPTURE_PASSTHROUGH:
        if payload.get(k) is not None:
            req[k] = payload[k]
    try:
        res = await ekos_run(req, bridge)
    except HTTPException as e:
        _end_phase(run, "capture_load", False, f"Ekos Capture: {e.detail}")
        run["error"] = "capture load failed"
        return False
    except Exception as e:
        _end_phase(run, "capture_load", False, f"{e}")
        run["error"] = "capture load exception"
        return False
    st = await ekos_status()
    n = st.get("job_count") or 0
    if n <= 0:
        _end_phase(run, "capture_load", False,
                   "la coda di Ekos Capture è vuota dopo il caricamento")
        run["error"] = "capture queue empty"
        return False
    cartella = (req.get("fits_dir")
                or _read_ekos_capture_settings(_read_active_train_id()).get("fits_dir")
                or "cartella impostata in Ekos")
    _end_phase(run, "capture_load", True, f"{n} job in coda Ekos, pose in {cartella}")

    _start_phase(run, "capture_started")
    if not res.get("started"):
        _end_phase(run, "capture_started", False,
                   f"Capture.start: {res.get('start_response') or 'rifiutato'}")
        run["error"] = "capture start failed"
        return False
    await asyncio.sleep(3)
    st = await ekos_status()
    aj = st.get("active_job_id")
    _end_phase(run, "capture_started", True,
               "sequenza avviata in Ekos"
               + (f" (job {aj + 1} di {n})" if isinstance(aj, int) and aj >= 0 else ""))
    return True

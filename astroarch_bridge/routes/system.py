"""Route /api/system: stato globale, snapshot, info."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException

from .. import __version__
from ..auth import require_token
from ..deps import Bridge, get_bridge

router = APIRouter(prefix="/api/system", tags=["system"], dependencies=[Depends(require_token)])


@router.get("/info")
async def info(bridge: Bridge = Depends(get_bridge)) -> dict:
    return {
        "name": "astroarch-bridge",
        "version": __version__,
        "developer": "Zarletti-Osservatorio Jupiter",
    }


@router.get("/snapshot")
async def snapshot(bridge: Bridge = Depends(get_bridge)) -> dict:
    return await bridge.state.snapshot()


@router.get("/connections")
async def connections(bridge: Bridge = Depends(get_bridge)) -> dict:
    snap = await bridge.state.snapshot()
    return snap["connections"]


@router.get("/last_frame")
async def last_frame(bridge: Bridge = Depends(get_bridge)):
    """v0.3.15: ultimo frame JPEG intercettato dalla camera, su richiesta.
    Serve all'app per ricaricare l'immagine quando la WS /ws/frames non la
    re-invia (es. al rientro da background: il frame era già stato
    broadcastato mentre l'app era sospesa). 404 se nessun frame ancora.
    I metadati vanno negli header X-*."""
    from fastapi.responses import Response
    jpeg, meta = await bridge.state.last_jpeg()
    if not jpeg:
        raise HTTPException(status_code=404, detail="nessun frame disponibile")
    headers = {"Cache-Control": "no-store"}
    for k in ("ts", "width", "height", "hfr", "stars", "filter",
              "exposure", "frame_type", "object"):
        v = meta.get(k)
        if v is not None:
            headers[f"X-{k}"] = str(v)
    return Response(content=jpeg, media_type="image/jpeg", headers=headers)


@router.get("/devices")
async def devices(bridge: Bridge = Depends(get_bridge)) -> dict:
    return {"devices": await bridge.state.list_devices()}


# Modelli inequivocabilmente da GUIDA (piccoli sensori, camere su guidino).
_GUIDE_TOKENS = (
    "guide", "guider", "mini", "gpcmos",
    "asi120", "asi174", "asi178", "asi220", "asi224", "asi290",
    "asi385", "asi462", "asi482", "asi585", "asi678", "qhy5",
)
# Modelli inequivocabilmente da IMAGING (sensori grandi / camere raffreddate).
_MAIN_TOKENS = (
    "atr", "asi2600", "asi6200", "asi2400", "asi294", "asi071", "asi533",
    "imx455", "imx571", "imx533", "imx294",
    "2600", "6200", "full frame", "full-frame",
)


@router.get("/camera_roles")
async def camera_roles(bridge: Bridge = Depends(get_bridge)) -> dict:
    """Identifica la camera primaria (imaging) e quella di guida.

    Strategia:
    1. Chiede a PHD2 quale camera sta usando (= guide)
    2. Heuristic sui nomi (ASI120/290/174/Guide/Guider)
    3. Se solo una camera -> primary
    """
    cameras = await bridge.state.find_devices_by_role("CCD_EXPOSURE")
    guide: str | None = None
    method = "none"

    # Step 0: Ekos sa con certezza qual è la camera di guida (guider interno o
    # PHD2 che sia). Piu' affidabile dell'euristica sui nomi, che non copre
    # camere come la ToupTek GPCMOS02000KMA.
    try:
        from ..ekos_dbus import guide_camera
        gcam = await guide_camera()
        if gcam:
            gl = gcam.strip().lower()
            for c in cameras:
                cl = c.lower()
                if cl == gl or cl in gl or gl in cl:
                    guide = c
                    method = "ekos"
                    break
    except Exception:
        pass

    # Step 1: PHD2 -> camera attiva è la guida
    try:
        if guide is None and bridge.phd2.state == "connected":
            eq = await bridge.phd2.call("get_current_equipment", timeout=4.0)
            if isinstance(eq, dict):
                cam_info = eq.get("camera") or {}
                cam_name = (cam_info.get("name") or "").strip()
                if cam_name:
                    cn_low = cam_name.lower()
                    for c in cameras:
                        cl = c.lower()
                        if cl in cn_low or cn_low in cl:
                            guide = c
                            method = "phd2"
                            break
    except Exception:
        pass

    # Step 2: heuristic naming
    if guide is None:
        guide_keywords = ("guide", "guider", "asi120", "asi174",
                          "asi178", "asi290", "asi585", "qhy5")
        for c in cameras:
            cl = c.lower()
            if any(k in cl for k in guide_keywords):
                guide = c
                method = "heuristic"
                break

    # Primary = primo non-guide
    primary: str | None = None
    for c in cameras:
        if c != guide:
            primary = c
            break

    if primary is None and cameras:
        primary = cameras[0]
        guide = None
        method = "single"

    # --- Correzione finale per MODELLO (i nomi camera sono inequivocabili) ---
    # Ekos/PHD2 a volte riportano la guida sbagliata (es. profilo Ekos con la
    # ToupTek ATR2600C impostata come guider): se per nome una camera è
    # chiaramente una GUIDA e un'altra chiaramente una IMAGING, imponiamo quel
    # ruolo, sovrascrivendo l'euristica precedente. Se i nomi non bastano,
    # lasciamo la scelta di prima (conservativo, non peggiora nulla).
    def _is_guide_name(cl: str) -> bool:
        return any(k in cl for k in _GUIDE_TOKENS)

    def _is_main_name(cl: str) -> bool:
        return any(k in cl for k in _MAIN_TOKENS)

    g_by_name = next(
        (c for c in cameras
         if _is_guide_name(c.lower()) and not _is_main_name(c.lower())), None)
    m_by_name = next(
        (c for c in cameras
         if _is_main_name(c.lower()) and not _is_guide_name(c.lower())), None)
    if g_by_name and m_by_name and g_by_name != m_by_name:
        if guide != g_by_name or primary != m_by_name:
            method = "name-override"
        guide = g_by_name
        primary = m_by_name

    return {
        "cameras": cameras,
        "primary": primary,
        "guide": guide,
        "method": method,
    }


@router.get("/simbad")
async def simbad_search(name: str) -> dict:
    """Risolve nome oggetto astronomico in RA/Dec via Sesame (CDS) usando astropy.

    Es: /api/system/simbad?name=M31
    """
    import asyncio
    from astropy.coordinates import SkyCoord
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="empty name")

    def _resolve():
        try:
            from ..coords import j2000_to_jnow
            sc = SkyCoord.from_name(name)
            ra_now, dec_now = j2000_to_jnow(float(sc.ra.hour), float(sc.dec.deg))
            return {
                "name": name,
                "ra_hours": float(sc.ra.hour),          # J2000 (ICRS), come prima
                "dec_deg": float(sc.dec.deg),
                "ra_hours_jnow": ra_now,                # per GOTO/SYNC su EQUATORIAL_EOD_COORD
                "dec_deg_jnow": dec_now,
                "ra_str": sc.ra.to_string(unit="hour", sep=":", precision=2),
                "dec_str": sc.dec.to_string(unit="deg", sep=":", precision=2,
                                            alwayssign=True),
            }
        except Exception as e:
            return {"error": str(e)}

    try:
        result = await asyncio.wait_for(asyncio.to_thread(_resolve), timeout=10.0)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="SIMBAD timeout")
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


# ============================================================================
# LAUNCH GUI APPS (KStars/Ekos + PHD2) — appaiono sul monitor del RPi
# ============================================================================
#
# Lancia i binari come subprocess con DISPLAY/XAUTHORITY dell'utente
# loggato graficamente. La finestra appare sul monitor del RPi (non
# sul telefono — è il modo per "avviare il programma" da remoto).
# Pre-controlla via pgrep per evitare doppi lanci.


def _user_graphical_env() -> dict | None:
    """Trova l'env (DISPLAY, XAUTHORITY, WAYLAND_DISPLAY, …) dell'utente
    UID 1000 loggato graficamente, leggendolo da un processo desktop
    del compositor (plasmashell / kwin / xfwm4 / gnome-shell / mutter).

    Ritorna None se l'utente non ha una sessione grafica attiva — in
    quel caso non possiamo lanciare KStars/PHD2 da remoto.

    Più robusto del precedente "assumi DISPLAY=:0" + XAUTHORITY di
    ~/.Xauthority: quei valori spesso non funzionano perché:
      • SDDM usa un xauth proprio in /var/run/sddm/
      • Wayland non usa DISPLAY classico
      • Multi-seat o login skipped può cambiare il :N
    """
    import os
    import pwd
    try:
        uid = pwd.getpwnam("astronaut").pw_uid
    except KeyError:
        uid = 1000
    # Processi che indicano sessione grafica attiva di un utente
    candidates = ("plasmashell", "kwin_x11", "kwin_wayland", "kwin",
                  "gnome-shell", "mutter", "xfwm4", "xfce4-session",
                  "lxqt-session", "openbox", "marco")
    import subprocess
    for name in candidates:
        try:
            r = subprocess.run(
                ["pgrep", "-u", str(uid), "-x", name],
                capture_output=True, text=True, timeout=2.0)
        except Exception:
            continue
        pids = [p for p in r.stdout.strip().splitlines() if p]
        for pid in pids:
            env_path = f"/proc/{pid}/environ"
            if not os.path.exists(env_path):
                continue
            try:
                with open(env_path, "rb") as f:
                    raw = f.read()
            except PermissionError:
                # leggere /proc/PID/environ di un altro utente richiede
                # privilegi (di solito siamo già nello stesso utente del
                # service systemd-user, ma se siamo systemd-system può
                # fallire). Ritorniamo None per fallback esplicito.
                continue
            env: dict = {}
            for entry in raw.split(b"\x00"):
                if not entry or b"=" not in entry:
                    continue
                k, _, v = entry.partition(b"=")
                env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
            # Verifica che abbia DISPLAY o WAYLAND_DISPLAY
            if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
                return env
    return None


def _gui_env() -> dict:
    """Costruisce l'env per lanciare GUI su display dell'utente loggato.
    Prima tenta lettura da processo desktop reale (robusto); fallback a
    DISPLAY=:0 + ~/.Xauthority se nessuna sessione grafica trovata."""
    import os
    import pwd
    detected = _user_graphical_env()
    if detected is not None:
        # Parto dal mio env (PATH, ecc.) e sovrascrivo con quello reale
        env = os.environ.copy()
        for k in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "HOME",
                  "USER", "LOGNAME", "XDG_RUNTIME_DIR",
                  "XDG_SESSION_TYPE", "DBUS_SESSION_BUS_ADDRESS",
                  "QT_QPA_PLATFORM", "GDK_BACKEND"):
            if k in detected:
                env[k] = detected[k]
        return env
    # Fallback (sessione grafica non trovata)
    env = os.environ.copy()
    env["DISPLAY"] = ":0"
    try:
        u = pwd.getpwuid(1000)
        env["XAUTHORITY"] = os.path.join(u.pw_dir, ".Xauthority")
        env["HOME"] = u.pw_dir
        env["XDG_RUNTIME_DIR"] = f"/run/user/{u.pw_uid}"
        env.setdefault("DBUS_SESSION_BUS_ADDRESS",
                       f"unix:path=/run/user/{u.pw_uid}/bus")
    except KeyError:
        pass
    return env


async def _pgrep_any(*names: str) -> bool:
    """True se almeno uno dei nomi processo passati è in esecuzione
    (esclude zombies — defunct dopo kill non li conta come running).

    Cerca match esatto sul nome. Su AstroArch PHD2 può essere `phd2`
    (wrapper) o `phd2.bin` (binario reale); KStars `kstars`. Le
    rispettive entry zombie sono escluse esplicitamente.
    """
    import asyncio
    for n in names:
        # ps -C <name> -o pid=,state=  → uno per riga; escludo state=Z
        proc = await asyncio.create_subprocess_exec(
            "ps", "-C", n, "-o", "pid=,state=",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0:
            continue
        for line in stdout.decode("utf-8", "replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and "Z" not in parts[1]:
                return True
    return False


async def _pkill(*names: str) -> int:
    """Termina TUTTI i processi vivi tra i nomi candidati. Doppio giro:
    SIGTERM + sleep + SIGKILL ai sopravvissuti. Reaping dei zombie
    figli con waitpid via wait sul processo pkill stesso. Ritorna il
    numero di processi terminati nel primo giro (SIGTERM)."""
    import asyncio
    # 1° giro: SIGTERM a tutti i nomi (sia wrapper `phd2` sia bin `phd2.bin`)
    killed = 0
    for n in names:
        proc = await asyncio.create_subprocess_exec(
            "pkill", "-TERM", "-x", n,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if await proc.wait() == 0:
            killed += 1
    # Attesa graceful shutdown
    await asyncio.sleep(2.0)
    # 2° giro: SIGKILL ai sopravvissuti
    for n in names:
        proc = await asyncio.create_subprocess_exec(
            "pkill", "-KILL", "-x", n,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    return killed


async def _launch_detached(binary: str, *args: str) -> bool:
    """Spawn binary come daemon detached del display utente. True se
    il binario esiste.

    `start_new_session=True` di Python chiama `setsid()` nel child PRIMA
    dell'exec → il processo è in una nuova sessione, non più legato al
    parent (bridge service). Sopravvive al return della HTTP request.
    Niente wrapper `setsid` esterno (causava env mangling intermittente
    su alcuni RPi).

    Usiamo Popen di subprocess (non asyncio.create_subprocess_exec):
    quest'ultimo crea un pipe per il child anche con DEVNULL, e quel
    pipe lega il processo al parent loop. Popen + close_fds=True è
    pulito.
    """
    import os
    import shutil
    import subprocess
    bin_path = shutil.which(binary)
    if bin_path is None:
        return False
    # fork+exec puro, niente parent watcher
    subprocess.Popen(
        [bin_path, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_gui_env(),
        start_new_session=True,
        close_fds=True,
        cwd=os.path.expanduser("~"),
    )
    return True


@router.get("/gui_session_info")
async def gui_session_info() -> dict:
    """Diagnostica: dice se c'è una sessione grafica utente rilevata,
    e quali DISPLAY/WAYLAND_DISPLAY/XAUTHORITY userà il bridge per
    lanciare KStars/PHD2.
    Utile quando launch_kstars fallisce con "could not connect to display"."""
    env = _user_graphical_env()
    return {
        "graphical_session_detected": env is not None,
        "display": env.get("DISPLAY") if env else None,
        "wayland_display": env.get("WAYLAND_DISPLAY") if env else None,
        "xauthority": env.get("XAUTHORITY") if env else None,
        "session_type": env.get("XDG_SESSION_TYPE") if env else None,
        "xdg_runtime_dir": env.get("XDG_RUNTIME_DIR") if env else None,
        "hint": None if env is not None
            else "Loggati graficamente sul desktop del Raspberry "
                 "(SDDM/login screen) prima di poter avviare KStars/PHD2 "
                 "dall'app.",
    }


@router.get("/gui_apps_state")
async def gui_apps_state() -> dict:
    """Stato live di KStars e PHD2 (in esecuzione o no).
    PHD2 su AstroArch è un wrapper script che lancia /usr/bin/phd2.bin
    → cerchiamo entrambi i nomi processo per essere robusti."""
    return {
        "kstars_running": await _pgrep_any("kstars", "kstars.bin"),
        "phd2_running":   await _pgrep_any("phd2", "phd2.bin"),
    }


@router.post("/launch_kstars")
async def launch_kstars() -> dict:
    """Avvia KStars sul desktop del RPi (DISPLAY=:0).
    Se già in esecuzione, no-op."""
    import logging as _log
    _logger = _log.getLogger("astroarch_bridge.system")
    if await _pgrep_any("kstars", "kstars.bin"):
        return {"ok": True, "started": False, "already_running": True}
    ok = await _launch_detached("kstars")
    if not ok:
        raise HTTPException(status_code=503,
            detail="kstars binary not found in PATH")
    from ..dbus_session import forget_kstars_owner
    forget_kstars_owner()
    _logger.info("kstars launched via DISPLAY=:0")
    return {"ok": True, "started": True, "already_running": False}


@router.post("/launch_phd2")
async def launch_phd2() -> dict:
    """Avvia PHD2 sul desktop del RPi. Se già in esecuzione, no-op."""
    import logging as _log
    _logger = _log.getLogger("astroarch_bridge.system")
    if await _pgrep_any("phd2", "phd2.bin"):
        return {"ok": True, "started": False, "already_running": True}
    ok = await _launch_detached("phd2")
    if not ok:
        raise HTTPException(status_code=503,
            detail="phd2 binary not found in PATH")
    _logger.info("phd2 launched via DISPLAY=:0")
    return {"ok": True, "started": True, "already_running": False}


@router.post("/kill_kstars")
async def kill_kstars() -> dict:
    """Termina KStars/Ekos (SIGTERM graceful).
    L'app lo chiama solo quando il sistema Ekos è DISATTIVATO, così
    l'utente non chiude per sbaglio una sessione attiva di osservazione."""
    import logging as _log
    _logger = _log.getLogger("astroarch_bridge.system")
    n = await _pkill("kstars", "kstars.bin")
    # Un «KStars e' sul bus» rimasto in memoria, adesso, farebbe partire
    # proprio la chiamata che lo riavvia (vedi dbus_session.py).
    from ..dbus_session import forget_kstars_owner
    forget_kstars_owner()
    _logger.info("kill_kstars: terminated %d processes", n)
    return {"ok": True, "killed": n}


@router.post("/kill_phd2")
async def kill_phd2() -> dict:
    """Termina PHD2 (SIGTERM graceful)."""
    import logging as _log
    _logger = _log.getLogger("astroarch_bridge.system")
    n = await _pkill("phd2", "phd2.bin")
    _logger.info("kill_phd2: terminated %d processes", n)
    return {"ok": True, "killed": n}


# ============================================================================
# EKOS MASTER CONTROL (clone del quadratino "Start/Stop Ekos" in Setup)
# ============================================================================
#
# Dal pulsante Dashboard "Attiva/Disattiva" della app:
#   - GET  /api/system/ekos_state    → status corrente (ekos + indi)
#   - POST /api/system/ekos_start    → Ekos.start() (carica profilo + INDI + connetti)
#   - POST /api/system/ekos_stop     → Ekos.stop()  (disconnetti + chiudi INDI)
#   - POST /api/system/ekos_toggle   → decide auto in base allo stato
#
# Ekos enum CommunicationStatus:
#   0=Idle, 1=Pending, 2=Started, 3=Error

_EKOS_STATUS_LABELS = {
    0: "idle", 1: "pending", 2: "started", 3: "error",
}


def _label_active(ekos_int: int | None, indi_int: int | None,
                  connected_devices: int = 0) -> str:
    """Restituisce uno dei label semplici per la UI:
    'active' = tutto su, 'inactive' = tutto giù, 'pending' = transizione,
    'error' = errore, 'unknown' = non leggibile.

    NOTA IMPORTANTE: `indiStatus` di Ekos resta a 1=Pending per sempre se
    UNO solo dei driver del profilo non riesce a connettersi (es. XAGYL
    Wheel offline, Weather Watcher offline). Quindi NON possiamo usarlo
    come hard gate per "tutto OK".
    Segnale primario:
      • ekosStatus == 2 (Started)
      • il bridge vede device INDI connessi (almeno 1)
    """
    if ekos_int is None:
        return "unknown"
    # 3 = Error
    if ekos_int == 3:
        return "error"
    if ekos_int == 2:
        # Ekos avviato: se vediamo device connessi via INDI, è attivo.
        if connected_devices > 0:
            return "active"
        # Avviato ma ancora nessun device → fase di apertura driver.
        return "pending"
    if ekos_int == 1:
        return "pending"
    # ekos_int == 0 = Idle (fermo)
    return "inactive"


@router.get("/ekos_state")
async def ekos_state(bridge: Bridge = Depends(get_bridge)) -> dict:
    """Stato master di Ekos + INDI per il pulsante Attiva/Disattiva.
    Combina lo status DBus di Ekos con il numero di device che il bridge
    vede connessi sull'INDI server: questo è più affidabile di indiStatus
    perché ignora i driver opzionali che falliscono."""
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    from ..dbus_session import kstars_on_bus
    ekos_path = "/KStars/Ekos"

    # Conta device INDI visibili e online dal bridge.
    try:
        devices = await bridge.state.list_devices()
        n_devices = len(devices)
    except Exception:
        n_devices = 0

    # KStars spento: il sistema e' giu', e chiederlo a KStars via D-Bus lo
    # farebbe partire (l'app interroga questa rotta ogni 3 s). 'inactive' e
    # non 'unknown': il pulsante master mostra «Tap per avviare Ekos» ed e'
    # vero, perche' ekos_toggle ora avvia KStars per esteso.
    if not await kstars_on_bus():
        return {
            "ekos_status": None,
            "ekos_status_label": "unknown",
            "indi_status": None,
            "indi_status_label": "unknown",
            "connected_devices": n_devices,
            "active": "inactive",
            "kstars_running": False,
        }

    rc1, raw1 = await _dbus_call(EKOS_DBUS_SERVICE, ekos_path,
                                  "org.kde.kstars.Ekos.ekosStatus")
    rc2, raw2 = await _dbus_call(EKOS_DBUS_SERVICE, ekos_path,
                                  "org.kde.kstars.Ekos.indiStatus")
    ekos_int = int(raw1) if rc1 == 0 and raw1.lstrip("-").isdigit() else None
    indi_int = int(raw2) if rc2 == 0 and raw2.lstrip("-").isdigit() else None

    return {
        "kstars_running": True,
        "ekos_status": ekos_int,
        "ekos_status_label": _EKOS_STATUS_LABELS.get(ekos_int, "unknown"),
        "indi_status": indi_int,
        "indi_status_label": _EKOS_STATUS_LABELS.get(indi_int, "unknown"),
        "connected_devices": n_devices,
        "active": _label_active(ekos_int, indi_int, n_devices),
    }


@router.post("/ekos_start")
async def ekos_start() -> dict:
    """Avvia Ekos col profilo attivo (= quadratino Setup di Ekos, modalità ON)."""
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    rc, raw = await _dbus_call(EKOS_DBUS_SERVICE, "/KStars/Ekos",
                                "org.kde.kstars.Ekos.start")
    # Q_NOREPLY: rc=0 quasi sempre, comportamento "fire and forget".
    return {"ok": rc == 0, "raw": raw}


@router.post("/ekos_stop")
async def ekos_stop() -> dict:
    """Ferma Ekos (= quadratino Setup di Ekos, modalità OFF)."""
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    rc, raw = await _dbus_call(EKOS_DBUS_SERVICE, "/KStars/Ekos",
                                "org.kde.kstars.Ekos.stop")
    return {"ok": rc == 0, "raw": raw}


@router.post("/ekos_connect_devices")
async def ekos_connect_devices() -> dict:
    """Connetti tutti i driver INDI del profilo. Equivalente a 'Connetti'
    nel pannello Setup di Ekos (icona spina)."""
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    rc, raw = await _dbus_call(EKOS_DBUS_SERVICE, "/KStars/Ekos",
                                "org.kde.kstars.Ekos.connectDevices")
    return {"ok": rc == 0, "raw": raw}


@router.post("/ekos_disconnect_devices")
async def ekos_disconnect_devices() -> dict:
    """Disconnetti tutti i driver INDI del profilo."""
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    rc, raw = await _dbus_call(EKOS_DBUS_SERVICE, "/KStars/Ekos",
                                "org.kde.kstars.Ekos.disconnectDevices")
    return {"ok": rc == 0, "raw": raw}


# Riferimento forte al compito: asyncio tiene solo riferimenti deboli, e un
# compito senza riferimenti puo' essere raccolto a meta'.
_ekos_start_task = None


def _start_ekos_when_kstars_ready() -> None:
    """Avvia (una volta sola) il compito che aspetta KStars e poi avvia Ekos."""
    import asyncio as _asyncio
    global _ekos_start_task
    if _ekos_start_task is not None and not _ekos_start_task.done():
        return
    _ekos_start_task = _asyncio.create_task(_ekos_start_after_kstars())


async def _ekos_start_after_kstars(timeout: float = 120.0) -> None:
    """Aspetta che KStars abbia preso il suo nome sul bus, poi Ekos.start e
    connectDevices. Su un Raspberry KStars impiega 15-40 s ad avviarsi."""
    import asyncio as _asyncio
    import logging as _log
    import time as _time
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    from ..dbus_session import kstars_on_bus
    _logger = _log.getLogger("astroarch_bridge.system")
    fine = _time.monotonic() + timeout
    while _time.monotonic() < fine:
        if await kstars_on_bus():
            break
        await _asyncio.sleep(1.0)
    else:
        _logger.warning("ekos_toggle: KStars non e' comparso sul bus entro %.0f s,"
                        " Ekos non avviato", timeout)
        return
    # Il nome e' preso, ma l'oggetto /KStars/Ekos puo' arrivare un attimo dopo:
    # si riprova finche' la chiamata riesce.
    for _ in range(15):
        await _asyncio.sleep(2.0)
        rc, _out = await _dbus_call(EKOS_DBUS_SERVICE, "/KStars/Ekos",
                                    "org.kde.kstars.Ekos.start")
        if rc == 0:
            await _asyncio.sleep(0.30)
            await _dbus_call(EKOS_DBUS_SERVICE, "/KStars/Ekos",
                             "org.kde.kstars.Ekos.connectDevices")
            _logger.info("ekos_toggle: KStars avviato su richiesta, Ekos avviato")
            return
    _logger.warning("ekos_toggle: KStars c'e' ma Ekos.start non ha risposto")


@router.post("/ekos_toggle")
async def ekos_toggle(bridge: Bridge = Depends(get_bridge)) -> dict:
    """Toggle automatico: legge lo stato, poi start/stop in base a quello.
    Questo è ciò che usa il pulsante Attiva/Disattiva della Dashboard."""
    import asyncio as _asyncio
    from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
    from ..dbus_session import forget_kstars_owner, kstars_on_bus
    ekos_path = "/KStars/Ekos"

    # Il tocco e' dell'utente, quindi qui KStars SI puo' avviare: ma per
    # esteso, come fa il pulsante KStars, e non come effetto collaterale di
    # una chiamata D-Bus. Ekos parte in sottofondo appena KStars e' sul bus;
    # la risposta torna subito e il polling dell'app mostra l'avanzamento.
    if not await kstars_on_bus():
        if not await _pgrep_any("kstars", "kstars.bin"):
            if not await _launch_detached("kstars"):
                raise HTTPException(status_code=503,
                                    detail="kstars binary not found in PATH")
        forget_kstars_owner()
        _start_ekos_when_kstars_ready()
        return {"ok": True, "from": "inactive", "action": "starting",
                "launching_kstars": True}

    rc1, raw1 = await _dbus_call(EKOS_DBUS_SERVICE, ekos_path,
                                  "org.kde.kstars.Ekos.ekosStatus")
    rc2, raw2 = await _dbus_call(EKOS_DBUS_SERVICE, ekos_path,
                                  "org.kde.kstars.Ekos.indiStatus")
    ekos_int = int(raw1) if rc1 == 0 and raw1.lstrip("-").isdigit() else None
    indi_int = int(raw2) if rc2 == 0 and raw2.lstrip("-").isdigit() else None
    try:
        n_devices = len(await bridge.state.list_devices())
    except Exception:
        n_devices = 0
    cur = _label_active(ekos_int, indi_int, n_devices)

    if cur == "active":
        # Tutto su → spegni
        # Prima disconnect dei device (rispetta l'ordine pulito di Ekos),
        # poi stop. Doppia chiamata per il pattern Q_NOREPLY race-safe.
        await _dbus_call(EKOS_DBUS_SERVICE, ekos_path,
                          "org.kde.kstars.Ekos.disconnectDevices")
        await _asyncio.sleep(0.20)
        await _dbus_call(EKOS_DBUS_SERVICE, ekos_path,
                          "org.kde.kstars.Ekos.stop")
        action = "stopping"
    else:
        # Tutto giù o errore → accendi.
        # start() di Ekos avvia INDI + apre i driver. Se il profilo ha
        # autoConnect=true, anche connectDevices è implicito.
        await _dbus_call(EKOS_DBUS_SERVICE, ekos_path,
                          "org.kde.kstars.Ekos.start")
        await _asyncio.sleep(0.30)
        # Ridondante ma robusto: forziamo anche il connect dei device,
        # nel caso il profilo non sia in autoConnect.
        await _dbus_call(EKOS_DBUS_SERVICE, ekos_path,
                          "org.kde.kstars.Ekos.connectDevices")
        action = "starting"
    return {"ok": True, "from": cur, "action": action}


# ============================================================================
# QR DI ACCOPPIAMENTO con IP Tailscale
# ============================================================================
#
# Il QR mostrato dalla dashboard desktop usa l'IP locale (LAN) come primo
# tentativo. Funziona se telefono e RPi sono sulla stessa WiFi, ma da fuori
# casa serve l'IP Tailscale.
# Questo endpoint genera il QR SEMPRE con l'IP Tailscale (se disponibile),
# fallback all'IP LAN, fallback finale 127.0.0.1.
#
# Endpoint:
#   GET /api/system/qr           → JSON {host, port, token, payload, png_base64}
#   GET /api/system/qr?fmt=png   → image/png binario (Content-Type: image/png)

def _bridge_host_for_qr() -> str:
    """Determina l'host da mettere nel QR.
    Ordine: tailscale ip -4 → primo IP non-loopback non-link-local → '127.0.0.1'.
    """
    import subprocess
    # Tentativo 1: Tailscale
    try:
        r = subprocess.run(["tailscale", "ip", "-4"],
                           capture_output=True, text=True, timeout=2.0)
        if r.returncode == 0:
            ip = r.stdout.strip().splitlines()[0].strip() if r.stdout.strip() else ""
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    # Tentativo 2: hostname -I (prima interfaccia LAN, no loopback)
    try:
        r = subprocess.run(["hostname", "-I"],
                           capture_output=True, text=True, timeout=1.0)
        if r.returncode == 0:
            for ip in r.stdout.strip().split():
                if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                    return ip
    except Exception:
        pass
    return "127.0.0.1"


@router.get("/qr")
async def qr_pairing(fmt: str = "json"):
    """Genera il QR di accoppiamento con l'IP Tailscale.

    Query:
      fmt: "json" (default, ritorna anche PNG in base64) oppure "png" (binary)
    """
    import base64
    import io
    import json as _json
    from fastapi.responses import Response

    from ..config import get_settings
    settings = get_settings()
    host = _bridge_host_for_qr()
    port = settings.port
    token = settings.resolve_token()  # legge da file se .token è vuoto

    payload = _json.dumps({
        "v": 1,
        "type": "astroarch-bridge",
        "host": host,
        "port": port,
        "token": token,
    }, separators=(",", ":"))

    # Genera PNG del QR (M error correction, dimensioni standard per scan rapido)
    try:
        import qrcode
        import qrcode.constants
        qr = qrcode.QRCode(version=None,
                           error_correction=qrcode.constants.ERROR_CORRECT_M,
                           box_size=8, border=2)
        qr.add_data(payload)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QR generation failed: {e}")

    if fmt.lower() == "png":
        return Response(content=png_bytes, media_type="image/png",
                        headers={"Cache-Control": "no-store"})

    return {
        "host": host,
        "port": port,
        "token": token,
        "payload": payload,
        "png_base64": base64.b64encode(png_bytes).decode("ascii"),
    }


# ============================================================================
# SPEGNIMENTO ORDINATO DELL'OSSERVATORIO
# ============================================================================
#
# Perche' esiste: togliere corrente a Linux mentre gira butta via le scritture
# ancora in memoria. I file scritti piu' spesso sono proprio le configurazioni
# (userdb.sqlite di Ekos, kstarsrc, ParkData.xml), e su microSD puo' sparire
# l'intera scheda, perche' il controller perde la propria tabella di mappatura
# interna: un guasto sotto il filesystem, dove il giornale ext4 non arriva.
#
# Come spegne: `systemctl poweroff` SENZA sudo, cioe' chiedendolo a logind.
# Non e' un dettaglio stilistico. La via `sudo` sembra ovvia e non regge:
#   - il servizio puo' girare con NoNewPrivileges=yes, che rende inerti i
#     binari setuid, sudo compreso — e fallisce in silenzio;
#   - la politica di sudo non e' la stessa su tutte le installazioni.
# logind invece risponde CanPowerOff="yes" anche dal contesto del servizio
# utente (verificato con `systemd-run --user ... systemctl --dry-run poweroff`),
# quindi e' l'unica strada che funziona ovunque senza toccare sudoers.
# Il tentativo con `sudo -n` resta come sola rete di sicurezza.

_POWEROFF_GRACE_SECONDS = 3.0   # respiro perche' la risposta HTTP arrivi all'app
_EKOS_STOP_SETTLE_SECONDS = 2.0
_PHD2_BUSY_STATES = {"Guiding", "Calibrating", "LostLock", "Looping"}


async def _shutdown_blockers(bridge: Bridge) -> list[dict]:
    """Motivi per cui spegnere ORA sarebbe una cattiva idea.

    Lista vuota = via libera. Non solleva mai: se un dato non e' leggibile
    non blocca, perche' "Ekos e' spento" e "non riesco a leggerlo" portano
    alla stessa conclusione pratica — non c'e' una sessione da proteggere.
    """
    blockers: list[dict] = []

    # 1. Montatura non in park. E' il piu' importante dei tre: chiudere con
    #    la montatura ferma dove capita significa ripartire senza sapere
    #    dove punta, e il primo movimento puo' finire contro la colonna.
    try:
        from ._roles import first_element, resolve_device
        dev = await resolve_device(bridge.state, "mount", None)
        if dev:
            park = await bridge.state.get_property(dev, "TELESCOPE_PARK") or {}
            if park and not first_element(park, "PARK", False):
                blockers.append({
                    "code": "mount_unparked",
                    "device": dev,
                    "message": "La montatura non e' in park.",
                })
    except Exception:
        pass

    # 2. Sequenza di ripresa in corso: active_job_id >= 0.
    try:
        from .capture_ekos import (_dbus_call, EKOS_CAPTURE_PATH,
                                   EKOS_DBUS_SERVICE)
        rc, val = await _dbus_call(EKOS_DBUS_SERVICE, EKOS_CAPTURE_PATH,
                                   "org.kde.kstars.Ekos.Capture.getActiveJobID")
        if rc == 0 and val.lstrip("-").isdigit() and int(val) >= 0:
            blockers.append({
                "code": "capture_running",
                "job_id": int(val),
                "message": "C'e' una sequenza di ripresa in corso.",
            })
    except Exception:
        pass

    # 3. Guida attiva (PHD2). Lo stato vive nella cache live del bridge.
    try:
        app_state = (bridge.phd2.live or {}).get("app_state")
        if app_state in _PHD2_BUSY_STATES:
            blockers.append({
                "code": "guiding",
                "app_state": app_state,
                "message": f"La guida e' attiva (PHD2: {app_state}).",
            })
    except Exception:
        pass

    return blockers


@router.get("/shutdown_check")
async def shutdown_check(bridge: Bridge = Depends(get_bridge)) -> dict:
    """Cosa succederebbe spegnendo adesso.

    L'app la chiama PRIMA di mostrare la conferma, cosi' l'utente legge i
    motivi nella finestra di conferma invece di ricevere un rifiuto dopo
    aver premuto."""
    blockers = await _shutdown_blockers(bridge)
    return {"safe": not blockers, "blockers": blockers}


async def _graceful_close_and_power(mode: str) -> None:
    """Chiude l'osservatorio nell'ordine giusto, poi spegne.

    Gira come BackgroundTask: quando parte, la risposta HTTP e' gia' stata
    consegnata all'app. Se aspettassimo il poweroff per rispondere, l'app
    vedrebbe solo una connessione caduta e non saprebbe se ha funzionato."""
    import asyncio
    import logging as _log
    _logger = _log.getLogger("astroarch_bridge.system")

    # 1. Ekos giu' per primo: disconnette i driver e chiude l'INDI server in
    #    modo ordinato. Se KStars non c'e', la chiamata DBus fallisce e
    #    proseguiamo: non e' un errore, e' un osservatorio gia' fermo.
    try:
        from .capture_ekos import _dbus_call, EKOS_DBUS_SERVICE
        # Stesso ordine di ekos_toggle: prima si staccano i driver, poi si
        # ferma Ekos. I setter DBus di Ekos sono Q_NOREPLY, quindi rc=0 non
        # significa "fatto": non ci si fida del codice di ritorno, si
        # verifica dopo con _pgrep_any.
        await _dbus_call(EKOS_DBUS_SERVICE, "/KStars/Ekos",
                         "org.kde.kstars.Ekos.disconnectDevices")
        await asyncio.sleep(0.20)
        await _dbus_call(EKOS_DBUS_SERVICE, "/KStars/Ekos",
                         "org.kde.kstars.Ekos.stop")
        await asyncio.sleep(_EKOS_STOP_SETTLE_SECONDS)
    except Exception:
        _logger.warning("shutdown: chiusura Ekos non riuscita, proseguo")

    # 2. PHD2 e KStars: SIGTERM, poi SIGKILL ai sopravvissuti.
    #    _pkill usa `pkill -x` sul nome esatto. Il `-f` qui sarebbe un
    #    disastro: ucciderebbe anche la sessione SSH che ha quella stringa
    #    nella propria riga di comando (successo davvero, 09/09).
    for names in (("phd2", "phd2.bin"), ("kstars", "kstars.bin")):
        try:
            n = await _pkill(*names)
            if n:
                _logger.info("shutdown: terminati %d processi %s", n, names[0])
        except Exception:
            _logger.warning("shutdown: pkill %s non riuscito", names[0])
    from ..dbus_session import forget_kstars_owner
    forget_kstars_owner()

    # 3. Spegnimento vero.
    await asyncio.sleep(_POWEROFF_GRACE_SECONDS)
    verb = "reboot" if mode == "reboot" else "poweroff"
    for cmd in (["systemctl", verb], ["sudo", "-n", "systemctl", verb]):
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if await proc.wait() == 0:
                _logger.info("shutdown: %s accettato (%s)", verb, " ".join(cmd))
                return
        except Exception:
            continue
    _logger.error("shutdown: nessun metodo di %s ha funzionato", verb)


@router.post("/shutdown")
async def shutdown(
    background: BackgroundTasks,
    payload: dict = Body(default={}),
    bridge: Bridge = Depends(get_bridge),
) -> dict:
    """Chiude l'osservatorio e spegne (o riavvia) il Raspberry.

    Body:
      force: bool = False   ignora i motivi di rifiuto elencati sotto
      mode:  str  = "poweroff"   oppure "reboot"

    Rifiuta con 409 se c'e' una sessione in corso — montatura fuori park,
    sequenza attiva o guida in funzione — a meno di force=true. E' lo
    stesso principio di kill_kstars: non si chiude per sbaglio una nottata.

    Non parcheggia la montatura e non tocca la configurazione di Ekos: il
    bridge resta un client secondario non invasivo (CLAUDE.md). Se la
    montatura non e' in park lo dice e si ferma, non decide al posto tuo.

    Risponde SUBITO; la chiusura e lo spegnimento avvengono dopo, cosi'
    l'app puo' mostrare all'utente quando e' sicuro togliere corrente."""
    import logging as _log
    _logger = _log.getLogger("astroarch_bridge.system")

    force = bool(payload.get("force", False))
    mode = str(payload.get("mode", "poweroff"))
    if mode not in ("poweroff", "reboot"):
        raise HTTPException(status_code=400,
                            detail="mode deve essere 'poweroff' o 'reboot'")

    # Consenso esplicito. Non protegge da un attaccante — chi ha il token
    # puo' scriverlo — ma protegge dall'incidente: una POST partita per
    # sbaglio, un client rimasto indietro, un `curl` di prova. Chi spegne
    # un osservatorio deve averlo scritto a lettere.
    if not bool(payload.get("confirm", False)):
        raise HTTPException(status_code=400, detail=(
            "serve \"confirm\": true nel body: questa rotta spegne la macchina"))

    blockers = await _shutdown_blockers(bridge)
    if blockers and not force:
        raise HTTPException(status_code=409, detail={
            "message": "Osservatorio in attivita': spegnimento rifiutato.",
            "blockers": blockers,
        })

    eta = _EKOS_STOP_SETTLE_SECONDS + 4.0 + _POWEROFF_GRACE_SECONDS
    _logger.info("shutdown richiesto: mode=%s force=%s blockers=%d",
                 mode, force, len(blockers))
    background.add_task(_graceful_close_and_power, mode)

    return {
        "ok": True,
        "mode": mode,
        "forced": bool(blockers),
        "blockers": blockers,
        "eta_seconds": round(eta, 1),
    }


@router.post("/reboot")
async def reboot(
    background: BackgroundTasks,
    payload: dict = Body(default={}),
    bridge: Bridge = Depends(get_bridge),
) -> dict:
    """Riavvio ordinato. Stesse protezioni di /shutdown.

    Un `mode` diverso da "reboot" e' un errore, non un dettaglio da
    correggere in silenzio: chi lo ha scritto crede di star chiedendo
    altro, e su questa rotta "altro" vorrebbe dire spegnere."""
    mode = str(payload.get("mode", "reboot"))
    if mode != "reboot":
        raise HTTPException(status_code=400, detail=(
            f"/reboot non accetta mode={mode!r}: usa /shutdown"))
    return await shutdown(background=background,
                          payload={**payload, "mode": "reboot"},
                          bridge=bridge)

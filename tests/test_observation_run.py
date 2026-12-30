"""Una sessione observation/run completa con Ekos, INDI e PHD2 finti.

Controlla l'ordine e i parametri delle chiamate: GOTO in JNow, Ekos Align
con target J2000 e azione "Slew to target", sequenza caricata con la
stessa strada di /api/capture/ekos_run (cartella dell'utente, non quella
del bridge).
"""
import asyncio

import pytest

from astroarch_bridge.routes import _observation_ekos as oe
from astroarch_bridge.routes import align, capture_ekos, observation


class FakeState:
    def __init__(self, eod_states):
        self.eod = list(eod_states)
        self.parked = False

    async def get_property(self, dev, name):
        if name == "TELESCOPE_PARK":
            return {"elements": [{"name": "PARK", "value": self.parked},
                                 {"name": "UNPARK", "value": not self.parked}]}
        if name == "EQUATORIAL_EOD_COORD":
            st = self.eod.pop(0) if len(self.eod) > 1 else self.eod[0]
            return {"state": st, "elements": [{"name": "RA", "value": 3.8},
                                              {"name": "DEC", "value": 68.1}]}
        return None


class FakeIndi:
    def __init__(self):
        self.sent = []

    async def send_switch(self, dev, name, values):
        self.sent.append(("switch", name, values))

    async def send_number(self, dev, name, values):
        self.sent.append(("number", name, values))


class FakePhd2:
    def __init__(self):
        self.state = "connected"
        self.live = {"app_state": "Guiding", "settling": False, "calibrated": True}
        self.calls = []

    async def call(self, method, *a, **k):
        self.calls.append(method)
        return None


class FakeBridge:
    def __init__(self, eod_states):
        self.state = FakeState(eod_states)
        self.indi = FakeIndi()
        self.phd2 = FakePhd2()


@pytest.fixture
def fast(monkeypatch):
    real_sleep = asyncio.sleep

    async def no_wait(_s=0, *a, **k):
        await real_sleep(0)
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    # orologio finto: ogni lettura fa passare un secondo
    clock = [0.0]

    def tick():
        clock[0] += 1.0
        return clock[0]
    monkeypatch.setattr(oe.time, "monotonic", tick)

    async def mount(*a, **k):
        return "EQMod Mount"
    monkeypatch.setattr(observation, "resolve_device", mount)


def _payload(**kw):
    p = {"target_name": "IC 342", "ra_hours": 3.78, "dec_deg": 68.1,
         "epoch": "J2000", "do_guide_start": True,
         "jobs": [{"exposure": 300, "count": 10, "filter": "L-Pro"}]}
    p.update(kw)
    return p


def _start(payload, bridge):
    run = observation._new_run(payload.get("target_name"))
    run["payload"] = dict(payload)
    run["ra_hours"], run["dec_deg"] = payload["ra_hours"], payload["dec_deg"]
    return run


async def test_full_run_uses_ekos_align_and_ekos_run(fast, monkeypatch):
    calls = {}
    align_states = iter([1, 4, 7, 4, 1])

    async def solve(payload, bridge):
        calls["align"] = payload
        return {"ok": True}

    async def status():
        return next(align_states, 1)

    async def last_log():
        return "Target is within acceptable range."

    async def run_seq(req, bridge):
        calls["ekos_run"] = req
        return {"ok": True, "started": True}

    async def cap_status():
        return {"job_count": 1, "active_job_id": 0}

    monkeypatch.setattr(align, "ekos_capture_and_solve", solve)
    monkeypatch.setattr(oe, "align_status", status)
    monkeypatch.setattr(oe, "align_last_log", last_log)

    async def no_solution():
        return None
    monkeypatch.setattr(oe, "align_solution", no_solution)
    monkeypatch.setattr(capture_ekos, "ekos_run", run_seq)
    monkeypatch.setattr(capture_ekos, "ekos_status", cap_status)
    monkeypatch.setattr(capture_ekos, "_read_ekos_capture_settings",
                        lambda _id: {"fits_dir": "/home/utente/Immagini"})
    monkeypatch.setattr(capture_ekos, "_read_active_train_id", lambda: 1)

    bridge = FakeBridge(["Ok", "Busy", "Busy", "Ok"])
    payload = _payload()
    run = _start(payload, bridge)
    await observation._run_observation(bridge, run)

    assert run["status"] == "done", run
    ph = {p["name"]: p for p in run["phases"]}
    assert ph["tracking"]["status"] == "done"
    assert ph["plate_solve"]["status"] == "done"
    assert ph["sync_mount"]["status"] == "skipped"
    assert ph["capture_load"]["status"] == "done"
    assert "/home/utente/Immagini" in ph["capture_load"]["msg"]
    assert ph["capture_started"]["status"] == "done"
    # Align riceve il target J2000 così come arriva dal client
    assert calls["align"]["solver_action"] == 1
    assert calls["align"]["target_ra_hours"] == pytest.approx(3.78)
    assert calls["align"]["target_dec_deg"] == pytest.approx(68.1)
    # GOTO in JNow (precessione dal J2000: RA diversa)
    goto = [s for s in bridge.indi.sent if s[1] == "EQUATORIAL_EOD_COORD"][0][2]
    assert goto["RA"] != pytest.approx(3.78, abs=1e-4)
    # la sequenza passa da ekos_run, senza cartelle imposte dal bridge
    assert calls["ekos_run"]["target"] == "IC 342"
    assert "fits_dir" not in calls["ekos_run"]
    assert calls["ekos_run"]["auto_start"] is True


async def test_parked_mount_stops_before_goto(fast):
    bridge = FakeBridge(["Ok"])
    bridge.state.parked = True
    run = _start({**_payload(), "auto_unpark": False}, bridge)
    await observation._run_observation(bridge, run)
    assert run["status"] == "failed"
    assert not bridge.indi.sent


async def test_parked_mount_is_unparked_before_goto(fast):
    """Il GOTO parte solo dopo che il driver ha confermato l'uscita dal park."""
    bridge = FakeBridge(["Ok", "Busy", "Ok"])
    bridge.state.parked = True
    letture = []
    leggi = bridge.state.get_property

    async def get_property(dev, name):
        if name == "TELESCOPE_PARK" and bridge.indi.sent:
            letture.append(1)
            if len(letture) == 4:
                bridge.state.parked = False
        return await leggi(dev, name)
    bridge.state.get_property = get_property
    run = _start({**_payload(), "do_plate_solve": False}, bridge)
    await observation._run_observation(bridge, run)
    nomi = [s[1] for s in bridge.indi.sent]
    assert nomi[:3] == ["TELESCOPE_PARK", "ON_COORD_SET", "EQUATORIAL_EOD_COORD"]
    assert bridge.indi.sent[0][2] == {"PARK": False, "UNPARK": True}
    assert len(letture) >= 4
    slew = next(p for p in run["phases"] if p["name"] == "slew")
    assert "park tolto" in slew["msg"]


async def test_unpark_refused_stops_without_goto(fast):
    bridge = FakeBridge(["Ok"])
    bridge.state.parked = True
    run = _start(_payload(), bridge)
    await observation._run_observation(bridge, run)
    assert run["status"] == "failed" and run["error"] == "unpark failed"
    assert [s[1] for s in bridge.indi.sent] == ["TELESCOPE_PARK"]


async def test_abort_during_unpark_sends_no_goto(fast):
    bridge = FakeBridge(["Ok"])
    bridge.state.parked = True
    run = _start(_payload(), bridge)
    invia = bridge.indi.send_switch

    async def send_switch(*a):
        await invia(*a)
        run["status"] = "aborting"
    bridge.indi.send_switch = send_switch
    await observation._run_observation(bridge, run)
    assert run["status"] == "aborted"
    assert [s[1] for s in bridge.indi.sent] == ["TELESCOPE_PARK"]


async def test_failed_align_stops_the_session(fast, monkeypatch):
    async def solve(payload, bridge):
        return {"ok": True}
    states = iter([4, 4] + [2] * 50)

    async def status():
        return next(states, 2)

    async def last_log():
        return "Solver failed."
    aborted = []

    async def abort():
        aborted.append(True)
    monkeypatch.setattr(align, "ekos_capture_and_solve", solve)
    monkeypatch.setattr(oe, "align_status", status)
    monkeypatch.setattr(oe, "align_last_log", last_log)
    monkeypatch.setattr(oe, "align_abort", abort)
    bridge = FakeBridge(["Busy", "Ok"])
    run = _start(_payload(), bridge)
    await asyncio.wait_for(observation._run_observation(bridge, run), 30)
    assert run["status"] == "failed"
    assert run["error"] == "plate_solve failed"
    ph = {p["name"]: p for p in run["phases"]}
    assert ph["capture_load"]["status"] == "pending"


async def test_guiding_is_stopped_before_the_goto(fast, monkeypatch):
    order = []
    bridge = FakeBridge(["Busy", "Ok"])
    real_call = bridge.phd2.call

    async def call(method, *a, **k):
        order.append(("phd2", method))
        return await real_call(method, *a, **k)
    bridge.phd2.call = call
    real_number = bridge.indi.send_number

    async def number(dev, name, values):
        order.append(("indi", name))
        return await real_number(dev, name, values)
    bridge.indi.send_number = number
    run = _start(_payload(do_plate_solve=False, do_guide_start=False, jobs=[]), bridge)
    await observation._run_observation(bridge, run)
    assert run["status"] == "done", run
    assert order[:2] == [("phd2", "stop_capture"), ("indi", "EQUATORIAL_EOD_COORD")]
    assert "fermata" in run["phases"][1]["msg"]


async def test_no_stop_when_phd2_is_idle(fast):
    bridge = FakeBridge(["Busy", "Ok"])
    bridge.phd2.live["app_state"] = "Stopped"
    run = _start(_payload(do_plate_solve=False, do_guide_start=False, jobs=[]), bridge)
    await observation._run_observation(bridge, run)
    assert run["status"] == "done", run
    assert "stop_capture" not in bridge.phd2.calls


async def test_run_is_refused_while_ekos_is_capturing(monkeypatch):
    from fastapi import HTTPException

    async def busy():
        return {"job_count": 2, "active_job_id": 0}
    monkeypatch.setattr(capture_ekos, "ekos_status", busy)
    prima = len(observation._RUNS)
    with pytest.raises(HTTPException) as e:
        await observation.run(_payload(), FakeBridge(["Ok"]))
    assert e.value.status_code == 409
    assert len(observation._RUNS) == prima      # nessuna sessione partita


async def test_cooling_starts_with_the_goto_and_livestack_restarts(fast, monkeypatch):
    """Sessione guidata: il sensore si raffredda già durante il GOTO e il live
    stack dell'oggetto riparte da zero quando partono le pose."""
    from astroarch_bridge.livestack import LIVESTACK
    from astroarch_bridge.routes import eclipse
    import numpy as np

    async def ok(*a, **k):
        return {"ok": True, "started": True}

    stati = iter([1, 4, 7, 4, 1])

    async def stato_align():
        return next(stati, 1)

    async def log_align():
        return "Target is within acceptable range."

    async def niente():
        return None

    async def cap_status():
        return {"job_count": 1, "active_job_id": 0}

    async def camera(bridge):
        return "ToupTek ATR2600C"

    monkeypatch.setattr(align, "ekos_capture_and_solve", ok)
    monkeypatch.setattr(oe, "align_status", stato_align)
    monkeypatch.setattr(oe, "align_last_log", log_align)
    monkeypatch.setattr(oe, "align_solution", niente)
    monkeypatch.setattr(capture_ekos, "ekos_run", ok)
    monkeypatch.setattr(capture_ekos, "ekos_status", cap_status)
    monkeypatch.setattr(capture_ekos, "_read_ekos_capture_settings", lambda _id: {"fits_dir": "/x"})
    monkeypatch.setattr(capture_ekos, "_read_active_train_id", lambda: 1)
    monkeypatch.setattr(eclipse, "_resolve_camera", camera)

    bridge = FakeBridge(["Ok", "Busy", "Ok"])
    base_get = bridge.state.get_property

    async def get_property(dev, name):
        if name in ("CCD_TEMPERATURE", "CCD_COOLER"):
            return {"elements": [{"name": "x", "value": 0}]}
        return await base_get(dev, name)
    bridge.state.get_property = get_property

    LIVESTACK.add_array(np.ones((40, 60, 3), np.float32), "IC 342", "L-Pro", 60)
    prima = LIVESTACK.baseline
    payload = _payload(livestack=True, jobs=[
        {"exposureSec": 300, "count": 10, "filter": "L-Pro", "temperatureC": -10},
        {"exposureSec": 300, "count": 10, "filter": "L-Ultimate", "temperatureC": -5}])
    run = _start(payload, bridge)
    await observation._run_observation(bridge, run)

    assert run["status"] == "done", (run["error"], [(p["name"], p["status"], p["msg"]) for p in run["phases"]])
    assert ("switch", "CCD_COOLER", {"COOLER_ON": True, "COOLER_OFF": False}) in bridge.indi.sent
    assert ("number", "CCD_TEMPERATURE", {"CCD_TEMPERATURE_VALUE": -10.0}) in bridge.indi.sent
    assert "-10" in run["cooling"]
    # il raffreddamento parte prima del GOTO
    nomi = [s[1] for s in bridge.indi.sent]
    assert nomi.index("CCD_TEMPERATURE") < nomi.index("EQUATORIAL_EOD_COORD")
    assert ("IC 342", "L-Pro") not in LIVESTACK.stacks and LIVESTACK.baseline >= prima


def _avvio_rapido(monkeypatch, ekos_attiva=-1):
    async def ok(*a, **k):
        return {"ok": True, "started": True}
    stati = iter([1, 4, 7, 4, 1])

    async def stato_align():
        return next(stati, 1)

    async def log_align():
        return "Target is within acceptable range."

    async def niente():
        return None

    async def cap_status():
        return {"job_count": 3, "active_job_id": ekos_attiva}
    monkeypatch.setattr(align, "ekos_capture_and_solve", ok)
    monkeypatch.setattr(oe, "align_status", stato_align)
    monkeypatch.setattr(oe, "align_last_log", log_align)
    monkeypatch.setattr(oe, "align_solution", niente)
    monkeypatch.setattr(capture_ekos, "ekos_run", ok)
    monkeypatch.setattr(capture_ekos, "ekos_status", cap_status)
    monkeypatch.setattr(capture_ekos, "_read_ekos_capture_settings", lambda _id: {"fits_dir": "/x"})
    monkeypatch.setattr(capture_ekos, "_read_active_train_id", lambda: 1)


async def test_scheduled_start_waits_then_runs(fast, monkeypatch):
    import time as _t
    _avvio_rapido(monkeypatch)
    bridge = FakeBridge(["Ok", "Busy", "Ok"])
    payload = _payload(start_at=_t.time() + 0.3)
    run = _start(payload, bridge)
    oe.prepara_attesa(run, payload["start_at"])
    assert run["phases"][0]["name"] == "wait_start"
    task = asyncio.create_task(observation._run_observation(bridge, run))
    await asyncio.sleep(0)
    assert run["current_phase"] == "wait_start" and not bridge.indi.sent   # nessun comando prima dell'ora
    await task
    assert run["status"] == "done", run["error"]
    assert run["phases"][0]["status"] == "done"
    assert any(s[1] == "EQUATORIAL_EOD_COORD" for s in bridge.indi.sent)


async def test_scheduled_start_can_be_aborted_while_waiting(fast, monkeypatch):
    import time as _t
    _avvio_rapido(monkeypatch)
    bridge = FakeBridge(["Ok"])
    run = _start(_payload(), bridge)
    oe.prepara_attesa(run, _t.time() + 3600)
    task = asyncio.create_task(observation._run_observation(bridge, run))
    await asyncio.sleep(0)
    run["status"] = "aborting"
    await task
    assert run["status"] == "aborted" and not bridge.indi.sent


async def test_scheduled_start_does_not_break_a_running_sequence(fast, monkeypatch):
    import time as _t
    _avvio_rapido(monkeypatch, ekos_attiva=1)
    bridge = FakeBridge(["Ok"])
    run = _start(_payload(), bridge)
    oe.prepara_attesa(run, _t.time() + 0.2)
    await observation._run_observation(bridge, run)
    assert run["status"] == "failed" and "Ekos sta già scattando" in run["error"]
    assert not bridge.indi.sent


def test_start_at_validation():
    import time as _t
    from fastapi import HTTPException
    assert oe.leggi_partenza({}) is None
    assert oe.leggi_partenza({"start_at": _t.time() - 60}) is None      # già passato: subito
    assert oe.leggi_partenza({"start_at": _t.time() + 600}) is not None
    for bad in ("domani", _t.time() + 2 * 86400):
        with pytest.raises(HTTPException):
            oe.leggi_partenza({"start_at": bad})

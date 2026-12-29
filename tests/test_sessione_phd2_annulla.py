"""Calibrazione PHD2 nella sessione guidata e sessioni da annullare/togliere.

Bug del 29/12 sull'EQ8: clear_calibration partiva con params "Both" (una
stringa), PHD2 rispondeva "invalid request" con id null, la chiamata
restava appesa 5 s e la fase guide_calibrate falliva con un errore vuoto:
la calibrazione non partiva mai. E una sessione fallita non si poteva né
annullare (restava "aborting" per sempre) né togliere dall'app.
"""
import asyncio
import json

import pytest

from astroarch_bridge import run_store
from astroarch_bridge.phd2.client import Phd2Client, Phd2RpcError
from astroarch_bridge.phd2 import guida
from astroarch_bridge.routes import guide_phd2, observation
from tests.test_observation_run import FakeBridge, _payload, _start, fast  # noqa: F401


class _Writer:
    def __init__(self):
        self.lines = []

    def write(self, b):
        self.lines.append(json.loads(b.decode()))

    async def drain(self):
        pass


def _client():
    c = Phd2Client("localhost", 4400, on_event=lambda _m: None)
    c._writer = _Writer()
    return c


async def test_clear_calibration_sends_an_object_phd2_accepts():
    c = _client()
    t = asyncio.create_task(c.clear_calibration("Both"))
    await asyncio.sleep(0)
    req = c._writer.lines[-1]
    assert req["method"] == "clear_calibration"
    assert req["params"] == {"which": "both"}
    c._dispatch({"jsonrpc": "2.0", "result": 0, "id": req["id"]})
    assert await t == 0


async def test_a_single_value_param_goes_in_a_list():
    c = _client()
    t = asyncio.create_task(c.call("set_paused", True))
    await asyncio.sleep(0)
    assert c._writer.lines[-1]["params"] == [True]
    c._dispatch({"jsonrpc": "2.0", "result": 0, "id": c._writer.lines[-1]["id"]})
    await t


async def test_invalid_request_with_null_id_fails_at_once_with_the_reason():
    c = _client()
    t = asyncio.create_task(c.call("qualcosa", {"x": 1}, timeout=30))
    await asyncio.sleep(0)
    c._dispatch({"jsonrpc": "2.0", "id": None, "error": {
        "code": -32600, "message": "invalid request - params must be an array or object"}})
    with pytest.raises(Phd2RpcError, match="params must be"):
        await asyncio.wait_for(t, 1)


class Phd2Finta:
    """PHD2 finta con gli stessi passaggi di quella vera: "guide" con
    recalibrate calibra e resta in guida sul punto sbagliato (assestamento
    fallito); da ferma aggancia una stella nuova."""

    def __init__(self, calibrata=False, falliti=0, connessa=True):
        self.state = "connected"
        self.live = {"app_state": "Stopped", "settling": False, "calibrated": calibrata,
                     "cal_seq": 0, "settle_seq": 0, "star_lost": False, "snr": 20.0,
                     "avg_dist": 0.4}
        self.calls = []
        self.falliti = falliti      # quanti agganci vanno male prima di uno buono
        self.connessa = connessa

    def _settle(self, ok, errore=None):
        self.live.update(settle_seq=self.live["settle_seq"] + 1, settle_ok=ok,
                         settle_error=errore)

    async def call(self, method, params=None, timeout=10.0):
        self.calls.append((method, params))
        if method == "get_connected":
            return self.connessa
        if method == "set_connected":
            self.connessa = params[0]
        if method == "get_calibrated":
            return self.live["calibrated"]
        if method == "get_app_state":
            return self.live["app_state"]
        if method == "stop_capture":
            self.live["app_state"] = "Stopped"
        if method == "guide":
            assert isinstance(params, dict) and self.live["app_state"] == "Stopped"
            self.live["app_state"] = "Guiding"
            if params["recalibrate"]:
                self.live["calibrated"] = True
                self.live["cal_seq"] += 1
            elif self.falliti:
                self.falliti -= 1
                self.live.update(star_lost=True, snr=3.0)
                self._settle(False, "timed-out waiting for guider to settle")
            else:
                self.live["star_lost"] = False
                self._settle(True)
        return 0


def _senza_pose(**kw):
    p = dict(do_plate_solve=False, do_autofocus=False, do_guide_calibrate=True, jobs=[])
    p.update(kw)
    return _payload(**p)


async def _sessione(phd2, **kw):
    bridge = FakeBridge(["Ok", "Busy", "Ok"])
    bridge.phd2 = phd2
    run = _start(_senza_pose(**kw), bridge)
    await observation._run_observation(bridge, run)
    return run, {p["name"]: p for p in run["phases"]}


async def test_guided_session_calibrates_then_locks_on_a_fresh_star(fast):  # noqa: F811
    phd2 = Phd2Finta()
    run, ph = await _sessione(phd2)
    assert run["status"] == "done", run
    assert ph["guide_calibrate"]["status"] == ph["guide_start"]["status"] == "done"
    guide = [c[1]["recalibrate"] for c in phd2.calls if c[0] == "guide"]
    assert guide == [True, False]        # dopo la calibrazione si riaggancia
    nomi = [c[0] for c in phd2.calls]
    prima, seconda = [i for i, n in enumerate(nomi) if n == "guide"]
    assert "stop_capture" in nomi[prima:seconda]


async def test_a_lost_star_is_retried(fast):  # noqa: F811
    run, ph = await _sessione(Phd2Finta(falliti=2))
    assert run["status"] == "done", run
    assert "tentativo 3" in ph["guide_start"]["msg"]


async def test_no_frames_are_taken_without_a_locked_star(fast):  # noqa: F811
    phd2 = Phd2Finta(falliti=99)
    run, ph = await _sessione(phd2)
    assert run["status"] == "failed"
    assert ph["guide_start"]["status"] == "failed"
    assert "stella di guida persa" in run["error"]
    assert ph["capture_load"]["status"] == "pending"
    assert phd2.live["app_state"] == "Stopped"       # non resta a inseguire il nulla


async def test_missing_calibration_is_done_even_if_not_asked(fast):  # noqa: F811
    phd2 = Phd2Finta(calibrata=False)
    run, _ = await _sessione(phd2, do_guide_calibrate=False)
    assert run["status"] == "done"
    assert [c[1]["recalibrate"] for c in phd2.calls if c[0] == "guide"] == [True, False]


async def test_unplugged_equipment_is_connected(fast):  # noqa: F811
    phd2 = Phd2Finta(connessa=False)
    run, _ = await _sessione(phd2)
    assert run["status"] == "done" and ("set_connected", [True]) in phd2.calls


async def test_star_lost_while_calibrating_starts_over(fast, monkeypatch):  # noqa: F811
    monkeypatch.setattr(guida, "STELLA_PERSA_S", -1.0)
    phd2 = Phd2Finta()
    vera, giri = phd2.call, []

    async def call(method, params=None, timeout=10.0):
        if method == "guide" and params["recalibrate"]:
            giri.append(1)
            if len(giri) < 3:       # PHD2 resta "Calibrating" senza dire altro
                phd2.live.update(app_state="Calibrating", star_lost=True)
                return 0
            phd2.live["star_lost"] = False
        if method == "stop_capture" and phd2.live["app_state"] == "Calibrating":
            phd2.live["calibration_error"] = "Calibration manually stopped"
        return await vera(method, params, timeout)
    phd2.call = call
    run, _ = await _sessione(phd2)
    assert run["status"] == "done", run
    assert len(giri) == 3


def _lanciatore(monkeypatch, phd2, si_apre):
    from astroarch_bridge.routes import system
    lanci = []

    async def launch():
        lanci.append(1)
        if si_apre:
            phd2.state = "connected"
        return {"ok": True, "started": si_apre, "already_running": not si_apre}
    monkeypatch.setattr(system, "launch_phd2", launch)
    phd2.state = "reconnect"
    phd2.riprova = lambda: None
    return lanci


async def test_closed_phd2_is_opened_by_the_session(fast, monkeypatch):  # noqa: F811
    phd2 = Phd2Finta(connessa=False)
    lanci = _lanciatore(monkeypatch, phd2, True)
    run, _ = await _sessione(phd2)
    assert run["status"] == "done", run
    assert lanci == [1] and ("set_connected", [True]) in phd2.calls


async def test_phd2_without_server_stops_with_a_reason(fast, monkeypatch):  # noqa: F811
    phd2 = Phd2Finta()
    _lanciatore(monkeypatch, phd2, False)
    run, ph = await _sessione(phd2, do_guide_calibrate=False)
    assert run["status"] == "failed" and "server" in run["error"]
    assert ph["capture_load"]["status"] == "pending"


async def test_abort_during_guiding_stops_phd2(fast):  # noqa: F811
    phd2 = Phd2Finta(calibrata=True)
    bridge = FakeBridge(["Ok", "Busy", "Ok"])
    bridge.phd2 = phd2
    run = _start(_senza_pose(do_guide_calibrate=False), bridge)
    vera = phd2.call

    async def call(method, params=None, timeout=10.0):
        if method == "guide":            # l'annullo arriva mentre PHD2 lavora
            phd2.live["app_state"] = "Guiding"
            run["status"] = "aborting"
            return 0
        return await vera(method, params, timeout)
    phd2.call = call
    await observation._run_observation(bridge, run)
    assert run["status"] == "aborted"
    assert phd2.live["app_state"] == "Stopped"


def test_error_text_is_never_empty():
    assert "non risponde" in guida.errore(asyncio.TimeoutError())
    assert guida.errore(ValueError()) == "ValueError"


def test_settle_comes_from_ekos(tmp_path):
    cfg = tmp_path / "kstarsrc"
    cfg.write_text("[Capture]\nDitherThreshold=9\n[Guide]\nDitherThreshold=5\n"
                   "DitherSettle=30\nDitherTimeout=60\n", encoding="utf-8")
    assert guida.assestamento(cfg) == {"pixels": 5.0, "time": 30.0, "timeout": 90.0}
    assert guida.assestamento(tmp_path / "manca")["pixels"] == 2.0


def _evento(c, nome, **k):
    c._dispatch({"Event": nome, **k})


def test_guide_errors_are_shown_in_arcsec():
    c = _client()
    _evento(c, "StartGuiding")
    _evento(c, "GuideStep", Frame=1, RADistanceRaw=2.0, DECDistanceRaw=-1.0, SNR=30)
    assert c.live["ra_raw"] == 2.0 and c.live["units"] == "px"
    c.live["pixel_scale"] = 0.5
    _evento(c, "GuideStep", Frame=2, RADistanceRaw=2.0, DECDistanceRaw=-1.0, SNR=30)
    assert (c.live["ra_raw"], c.live["dec_raw"]) == (1.0, -0.5)
    assert c.live["units"] == "arcsec"
    _evento(c, "StarLost", Frame=3, SNR=2)
    assert [p["lost"] for p in c.history] == [False, False, True]


def test_calibration_and_settle_events_reach_the_app():
    c = _client()
    _evento(c, "StartCalibration")
    _evento(c, "Calibrating", dir="West", step=3, dist=12.5)
    assert c.live["app_state"] == "Calibrating" and c.live["calibration"]["step"] == 3
    _evento(c, "CalibrationComplete")
    _evento(c, "StartGuiding")
    assert c.live["cal_seq"] == 1 and c.live["app_state"] == "Guiding"
    _evento(c, "SettleDone", Status=1, Error="timed-out")
    assert c.live["settle_ok"] is False and c.live["settle_seq"] == 1
    _evento(c, "CalibrationFailed", Reason="star lost")
    assert c.live["calibration_error"] == "star lost"
    _evento(c, "GuidingStopped")
    assert c.live["app_state"] == "Stopped" and not c.live["star_lost"]


class _Ponte:
    def __init__(self, phd2):
        self.phd2 = phd2
        self.state = self

    async def update_phd2_live(self, live):
        pass


async def test_guide_screen_start_reports_the_real_outcome(fast):  # noqa: F811
    from fastapi import HTTPException
    phd2 = Phd2Finta()
    b = _Ponte(phd2)
    assert (await guide_phd2.start({}, b))["started"]
    with pytest.raises(HTTPException) as e:      # due tocchi di fila
        await guide_phd2.calibrate({}, b)
    assert e.value.status_code == 409
    await guide_phd2._LAVORO
    assert phd2.live["job"]["state"] == "done"
    assert (await guide_phd2.start({}, b)) == {"ok": True, "already": True}
    phd2.falliti = 99
    await guida.ferma(phd2)
    await guide_phd2.start({}, b)
    await guide_phd2._LAVORO
    assert phd2.live["job"]["state"] == "failed" and "persa" in phd2.live["job"]["msg"]


@pytest.fixture
def runs():
    salvate = dict(observation._RUNS)
    observation._RUNS.clear()
    yield observation._RUNS
    observation._RUNS.clear()
    observation._RUNS.update(salvate)


async def test_abort_of_a_failed_run_does_not_leave_it_aborting(runs):
    runs["a"] = {"id": "a", "status": "failed", "created_at": 1.0, "phases": []}
    r = await observation.abort_run("a")
    assert r["status"] == "failed" and runs["a"]["status"] == "failed"


async def test_abort_of_a_running_run_asks_it_to_stop(runs):
    runs["a"] = {"id": "a", "status": "running", "created_at": 1.0, "phases": []}
    await observation.abort_run("a")
    assert runs["a"]["status"] == "aborting"


async def test_dismiss_hides_the_run_from_last_without_showing_an_older_one(runs):
    runs["vecchia"] = {"id": "vecchia", "status": "failed", "created_at": 1.0, "phases": []}
    runs["nuova"] = {"id": "nuova", "status": "failed", "created_at": 5.0, "phases": []}
    await observation.dismiss_run("nuova")
    with pytest.raises(Exception):
        await observation.get_run("last")
    # resta leggibile per id
    assert (await observation.get_run("nuova"))["dismissed"] is True


async def test_dismiss_of_a_running_run_also_aborts_it(runs):
    runs["a"] = {"id": "a", "status": "running", "created_at": 1.0, "phases": []}
    await observation.dismiss_run("a")
    assert runs["a"]["status"] == "aborting" and runs["a"]["dismissed"] is True


def test_aborted_run_closes_the_phase_in_progress():
    run = observation._new_run("X")
    observation._start_phase(run, "slew")
    run["status"] = "aborting"
    assert observation._aborted(run)
    p = observation._phase(run, "slew")
    assert p["status"] == "failed" and p["msg"] == "annullata"
    assert run["current_phase"] is None


def test_new_run_after_dismiss_shows_again():
    runs = {"a": {"id": "a", "created_at": 1.0, "dismissed": True},
            "b": {"id": "b", "created_at": 2.0}}
    assert run_store.ultima(runs)["id"] == "b"

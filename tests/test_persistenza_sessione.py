"""Il live stack e la sessione guidata reggono il riavvio del bridge.

Errori prevenuti:
- riavvio del bridge (o del Pi) a metà notte: stack perso, l'app non trova più nulla
- pose salvate da Ekos mentre il bridge era spento: mai impilate
- un "Azzera" seguito da un riavvio: il vecchio stack ricompare
- una sessione che stava girando risulta ancora "running" per sempre
"""
from __future__ import annotations

import asyncio
import os
import time

import numpy as np
import pytest

from astroarch_bridge import livestack_store, run_store
from astroarch_bridge.livestack import LiveStack
from astroarch_bridge.routes import livestack as rl
from astroarch_bridge.routes.livestack import nuovi_file

from tests.test_livestack import _scrivi_fits, campo


def _pieno(n=5, filtro="L-Pro"):
    ls = LiveStack()
    for i in range(n):
        ls.add_array(campo(dy=i % 3, dx=-(i % 2), rumore=60, seme=40 + i), "IC 410", filtro, 180)
    return ls


def test_stack_saved_and_reloaded_keeps_frames_and_image(tmp_path):
    ls = _pieno()
    ls.add_array(campo(rumore=60, seme=9), "IC 410", "L-Ultimate", 300)
    ls.ultimo_mtime = 1234.5
    assert livestack_store.salva(ls, tmp_path) == 2
    assert livestack_store.salva(ls, tmp_path) == 0          # niente di nuovo: non riscrive
    prima = {k: s.somma / np.maximum(s.conta, 1)[..., None] for k, s in ls.stacks.items()}

    nuovo = LiveStack()
    assert livestack_store.carica(nuovo, tmp_path) == 2
    assert nuovo.current == ("IC 410", "L-Ultimate")
    assert nuovo.baseline == 1234.5                          # riprende dalle pose dopo l'ultima impilata
    st = nuovo.stacks[("IC 410", "L-Pro")]
    assert (st.frames, st.exposure_s) == (5, 900)
    dopo = st.somma / np.maximum(st.conta, 1)[..., None]
    rif = prima[("IC 410", "L-Pro")]
    assert (np.abs(dopo - rif) <= 1e-3 * np.abs(rif) + 0.05).all()   # float16: errore < 0,1 %
    assert nuovo.render_jpeg("IC 410", "L-Pro") is not None
    # e continua a impilare, registrando sulla media ricaricata (con un dither)
    r = nuovo.add_array(campo(dy=2, dx=1, rumore=60, seme=77), "IC 410", "L-Pro", 180)
    assert r["accepted"] and r["shift"] == [-2, -1] and st.frames == 6


def test_reset_then_restart_does_not_bring_the_old_stack_back(tmp_path):
    ls = _pieno(3)
    livestack_store.salva(ls, tmp_path)
    ls.reset("IC 410")
    assert ls.dirty
    livestack_store.salva(ls, tmp_path)
    assert not ls.dirty and not list(tmp_path.glob("stack_*.npz"))
    nuovo = LiveStack()
    assert livestack_store.carica(nuovo, tmp_path) == 0 and not nuovo.stacks


def test_unreadable_save_starts_from_scratch(tmp_path):
    (tmp_path / "meta.json").write_text("{rotto")
    assert livestack_store.carica(LiveStack(), tmp_path) == 0
    assert livestack_store.carica(LiveStack(), tmp_path / "manca") == 0


def test_frames_saved_while_the_bridge_was_down_are_stacked(tmp_path):
    cartella = tmp_path / "Foto" / "IC_410" / "Light"
    cartella.mkdir(parents=True)
    vecchie = []
    for i in range(3):
        p = cartella / f"IC_410_Light_{i}.fits"
        _scrivi_fits(p, campo(rumore=40, seme=i)[..., 0].astype(np.uint16), IMAGETYP="Light Frame",
                     OBJECT="IC 410", FILTER="L-Pro", EXPTIME=180.0)
        os.utime(p, (1000 + i, 1000 + i))
        vecchie.append(p)
    ls = LiveStack()
    for p in vecchie:
        ls.add_file(str(p))
    assert ls.ultimo_mtime == 1002
    livestack_store.salva(ls, tmp_path / "salvati")
    # bridge spento: Ekos salva un'altra posa
    nuova = cartella / "IC_410_Light_3.fits"
    _scrivi_fits(nuova, campo(rumore=40, seme=3)[..., 0].astype(np.uint16), IMAGETYP="Light Frame",
                 OBJECT="IC 410", FILTER="L-Pro", EXPTIME=180.0)
    os.utime(nuova, (1003, 1003))
    riavviato = LiveStack()
    livestack_store.carica(riavviato, tmp_path / "salvati")
    da_fare = nuovi_file(str(tmp_path / "Foto"), riavviato.baseline, set())
    assert da_fare == [str(nuova)]                          # solo quella nuova, nessun doppione


@pytest.mark.anyio
async def test_start_and_stop_reload_and_save(tmp_path, monkeypatch):
    ls = _pieno(2)
    monkeypatch.setattr(rl, "LIVESTACK", ls)
    await rl.start(True, tmp_path, ogni_s=600)
    await rl.stop()                                          # alla chiusura salva
    assert (tmp_path / "meta.json").is_file()
    altro = LiveStack()
    monkeypatch.setattr(rl, "LIVESTACK", altro)
    await rl.start(True, tmp_path, ogni_s=600)               # all'avvio ricarica
    await rl.stop()
    assert altro.stacks[("IC 410", "L-Pro")].frames == 2


def test_runs_survive_a_restart_and_running_ones_become_failed(tmp_path):
    f = tmp_path / "runs.json"
    runs = {
        "obs_1": {"id": "obs_1", "status": "done", "created_at": 1.0, "phases": []},
        "obs_2": {"id": "obs_2", "status": "running", "created_at": 2.0, "current_phase": "guide_start",
                  "error": None, "phases": [{"name": "guide_start", "status": "running"}]},
    }
    run_store.salva(runs, f)
    dopo: dict = {}
    assert run_store.carica(dopo, f) == 2
    assert dopo["obs_1"]["status"] == "done"
    r = dopo["obs_2"]
    assert r["status"] == "failed" and r["interrupted"] and "riavviato" in r["error"]
    assert r["phases"][0]["status"] == "failed" and r["current_phase"] is None
    assert run_store.ultima(dopo)["id"] == "obs_2"
    assert run_store.ultima({}) is None
    assert run_store.carica({}, tmp_path / "manca.json") == 0


def test_only_the_last_runs_are_kept(tmp_path):
    f = tmp_path / "runs.json"
    runs = {f"r{i}": {"id": f"r{i}", "status": "done", "created_at": float(i)} for i in range(25)}
    run_store.salva(runs, f)
    dopo: dict = {}
    run_store.carica(dopo, f)
    assert sorted(dopo) == sorted(f"r{i}" for i in range(15, 25))


@pytest.mark.anyio
async def test_last_endpoint_returns_the_newest_run():
    from astroarch_bridge.routes import observation
    salvate = dict(observation._RUNS)
    observation._RUNS.clear()
    try:
        with pytest.raises(Exception):
            await observation.get_run("last")
        observation._RUNS["a"] = {"id": "a", "created_at": 1.0}
        observation._RUNS["b"] = {"id": "b", "created_at": 5.0}
        assert (await observation.get_run("last"))["id"] == "b"
        assert (await observation.get_run("a"))["id"] == "a"
    finally:
        observation._RUNS.clear()
        observation._RUNS.update(salvate)

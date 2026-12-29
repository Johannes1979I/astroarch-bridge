"""Messaggi INDI ripetuti: all'app arriva il primo, un richiamo dopo 30 s, poi al massimo uno l'ora.

Caso reale (29/12/2026): il Dome Scripting Gateway senza centralina del tetto
scrive "[ERROR] Failed to read status" ogni 5 s e il telefono suonava di continuo.
"""
from __future__ import annotations

import pytest

from astroarch_bridge import state as st
from astroarch_bridge.indi.protocol import IndiEvent
from astroarch_bridge.state import StateManager


class Orologio:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


async def _ripeti(sm, orologio, testo, n, passo, device="Dome Scripting Gateway"):
    for _ in range(n):
        await sm.handle_indi_event(IndiEvent(kind="message", device=device, payload={"message": testo}))
        orologio.t += passo


def _inoltrati(sm):
    return [m["message"] for m in sm._messages]


@pytest.fixture
def sm(monkeypatch):
    orologio = Orologio()
    monkeypatch.setattr(st.time, "time", orologio)
    s = StateManager()
    s.orologio = orologio
    return s


@pytest.mark.asyncio
async def test_errore_continuo_arriva_poche_volte(sm):
    err = '[ERROR] Failed to read status'
    await _ripeti(sm, sm.orologio, err, 12 * 60, 5.0)      # un'ora intera, ogni 5 s
    inviati = _inoltrati(sm)
    assert inviati[0] == err
    assert "nascondo le prossime ripetizioni per 1 ora" in inviati[1]
    assert len(inviati) == 2                                 # prima era uno ogni 30 s (120)
    sm.orologio.t += 60.0
    await _ripeti(sm, sm.orologio, err, 2, 5.0)              # passata l'ora: un solo richiamo
    assert len(_inoltrati(sm)) == 3
    assert "ripetuto" in _inoltrati(sm)[2] and "nascondo" not in _inoltrati(sm)[2]


@pytest.mark.asyncio
async def test_messaggio_diverso_passa_subito(sm):
    await _ripeti(sm, sm.orologio, '[ERROR] Failed to read status', 10, 5.0)
    await _ripeti(sm, sm.orologio, '[ERROR] Roof stuck', 1, 1.0)
    await _ripeti(sm, sm.orologio, '[ERROR] Failed to read status', 1, 1.0, device="Altro driver")
    inviati = _inoltrati(sm)
    assert '[ERROR] Roof stuck' in inviati
    assert inviati[-1] == '[ERROR] Failed to read status'   # stesso testo, altro device: passa


@pytest.mark.asyncio
async def test_messaggio_sporadico_passa_ogni_volta(sm):
    await _ripeti(sm, sm.orologio, 'Exposure done', 3, 120.0)   # ogni 2 minuti: nessuna raffica
    assert _inoltrati(sm) == ['Exposure done'] * 3

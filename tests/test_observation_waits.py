"""Attese di /api/observation/run (v0.12.0).

Sono i tre punti dove la sessione passava "ok" senza che nulla fosse
successo: il GOTO dato per finito prima di partire, il "complete" rimasto
da un solve precedente scambiato per quello nuovo, un fallimento
momentaneo di Ekos (che poi riprova) preso per definitivo.
"""
from astroarch_bridge.routes import _observation_ekos as oe


def _seq(values):
    it = iter(values)
    last = [None]

    async def read():
        try:
            last[0] = next(it)
        except StopIteration:
            pass
        return last[0]
    return read


def _never():
    return False


# ---------------------------------------------------------------- GOTO

async def test_goto_waits_for_busy_then_ok():
    # Ok iniziale (residuo del puntamento precedente), poi Busy, poi Ok
    read = _seq([("Ok", 1.0, 10.0), ("Busy", 2.0, 20.0), ("Busy", 2.9, 29.0),
                 ("Ok", 3.0, 30.0)])
    esito, msg = await oe.wait_goto(read, 3.0, 30.0, timeout=5, poll=0,
                                    should_abort=_never, busy_grace=1)
    assert esito == "done"
    assert "arrivata" in msg


async def test_goto_never_busy_and_far_is_a_failure(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(oe.time, "monotonic", lambda: clock[0])

    async def read():
        clock[0] += 1.0
        return "Ok", 1.0, 10.0
    esito, msg = await oe.wait_goto(read, 5.0, 40.0, timeout=60, poll=0,
                                    should_abort=_never, busy_grace=5)
    assert esito == "failed"
    assert "non partito" in msg


async def test_goto_tiny_slew_without_busy_is_accepted(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(oe.time, "monotonic", lambda: clock[0])

    async def read():
        clock[0] += 1.0
        return "Ok", 3.0, 30.001
    esito, _ = await oe.wait_goto(read, 3.0, 30.0, timeout=60, poll=0,
                                  should_abort=_never, busy_grace=5)
    assert esito == "done"


async def test_goto_alert_fails_at_once():
    read = _seq([("Busy", 1.0, 1.0), ("Alert", 1.0, 1.0)])
    esito, _ = await oe.wait_goto(read, 3.0, 30.0, timeout=5, poll=0,
                                  should_abort=_never)
    assert esito == "failed"


async def test_goto_abort():
    read = _seq([("Busy", 1.0, 1.0)])
    esito, _ = await oe.wait_goto(read, 3.0, 30.0, timeout=5, poll=0,
                                  should_abort=lambda: True)
    assert esito == "aborted"


# ---------------------------------------------------------- Ekos Align

def _align(read, changed=None, **kw):
    kw.setdefault("timeout", 5)
    kw.setdefault("poll", 0)
    kw.setdefault("start_grace", 1)
    kw.setdefault("stop_confirm", 0)
    return oe.wait_module(read, busy=oe.ALIGN_BUSY,
                          done=lambda s: s == oe.ALIGN_COMPLETE,
                          stopped=oe.ALIGN_STOPPED, should_abort=_never,
                          changed=changed, **kw)


async def test_old_complete_is_not_the_new_result(monkeypatch):
    # "complete" del solve di prima, log invariato: si aspetta il lavoro,
    # poi slewing -> progress -> complete
    read = _seq([1, 1, 4, 7, 4, 1])

    async def unchanged():
        return False
    esito, last = await _align(read, unchanged)
    assert (esito, last) == ("done", 1)


async def test_never_started_is_reported(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(oe.time, "monotonic", lambda: clock[0])

    async def read():
        clock[0] += 1.0
        return 1

    async def unchanged():
        return False
    esito, _ = await _align(read, unchanged, start_grace=3, timeout=60)
    assert esito == "not_started"


async def test_fast_solve_seen_only_through_the_log():
    read = _seq([1])

    async def changed():
        return True
    esito, _ = await _align(read, changed)
    assert esito == "done"


async def test_momentary_failure_then_retry_is_not_final(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(oe.time, "monotonic", lambda: clock[0])
    states = iter([4, 2, 4, 6, 7, 4, 1])

    async def read():
        clock[0] += 2.0
        return next(states)
    esito, _ = await _align(read, stop_confirm=8, timeout=600)
    assert esito == "done"


async def test_lasting_failure_is_final(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(oe.time, "monotonic", lambda: clock[0])
    states = iter([4, 4] + [2] * 20)

    async def read():
        clock[0] += 2.0
        return next(states)
    esito, last = await _align(read, stop_confirm=8, timeout=600)
    assert (esito, last) == ("failed", 2)


async def test_timeout_while_still_working(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(oe.time, "monotonic", lambda: clock[0])

    async def read():
        clock[0] += 10.0
        return 4
    esito, _ = await _align(read, timeout=60)
    assert esito == "timeout"


# ---------------------------------------------------------- Ekos Focus

async def test_focus_labels():
    read = _seq(["complete", "framing", "progress", "progress", "complete"])
    esito, _ = await oe.wait_module(
        read, busy=oe.FOCUS_BUSY, done=lambda s: s == "complete",
        stopped=oe.FOCUS_STOPPED, timeout=5, poll=0, start_grace=1,
        should_abort=_never)
    assert esito == "done"


def test_angular_distance():
    assert abs(oe.angular_distance_deg(0, 0, 1, 0) - 15.0) < 1e-9
    assert oe.angular_distance_deg(5.5, 89.9, 17.5, 89.9) < 0.21

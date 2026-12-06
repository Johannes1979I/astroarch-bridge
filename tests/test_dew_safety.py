"""Messa in sicurezza per condensa: pose ferme, park, tetto solo dopo il park."""
import asyncio

import pytest

from astroarch_bridge import weather_online as wo
from astroarch_bridge.dew_safety import DewSafety


def _sw(park, state="Ok"):
    return {"state": state, "elements": [{"name": "PARK", "value": park},
                                         {"name": "UNPARK", "value": not park}]}


class _State:
    def __init__(self, props):
        self.props = props

    async def list_devices(self):
        return list(self.props)

    async def get_property(self, dev, name):
        return self.props.get(dev, {}).get(name)


class _Indi:
    """Simula i driver: park montatura e tetto riescono (o no) al comando."""
    def __init__(self, state, mount_parks=True, roof_result="Ok"):
        self.state, self.sent = state, []
        self.mount_parks, self.roof_result = mount_parks, roof_result

    async def send_switch(self, dev, name, values):
        self.sent.append((dev, name, values))
        if name == "TELESCOPE_PARK" and self.mount_parks:
            self.state.props[dev][name] = _sw(True)
        if name == "DOME_PARK":
            ok = self.roof_result == "Ok"
            self.state.props[dev][name] = _sw(ok, self.roof_result)


class _Phd2:
    def __init__(self):
        self.stopped = False

    async def stop_capture(self):
        self.stopped = True


def _setup(mount_parked=False, roof=True, **kw):
    props = {"EQMod Mount": {"TELESCOPE_PARK": _sw(mount_parked),
                             "EQUATORIAL_EOD_COORD": {"elements": []}}}
    if roof:
        props["Dome Scripting Gateway"] = {"DOME_PARK": _sw(False)}
    st = _State(props)
    indi = _Indi(st, **kw)
    calls, alerts = [], []

    async def dbus(*args):
        # (metodo, argomenti...): un argomento mancante deve far fallire i test
        calls.append(args[2:] if len(args) > 3 else args[2])
        return 0, ""

    async def alert(p):
        alerts.append(p)

    phd2 = _Phd2()
    ds = DewSafety(st, indi, phd2=phd2, on_alert=alert, dbus=dbus,
                   park_timeout=0.2, roof_timeout=0.2, poll=0.01)
    return ds, indi, calls, alerts, phd2


REASON = {"temperature": 1.0, "dew_point": 0.0, "dew_margin": 1.0}


@pytest.mark.asyncio
async def test_full_sequence_closes_roof_after_park():
    ds, indi, calls, alerts, phd2 = _setup()
    await ds.run(REASON)
    assert calls == ["org.kde.kstars.Ekos.Scheduler.stop",
                     ("org.kde.kstars.Ekos.Capture.abort", ""),
                     "org.kde.kstars.Ekos.Guide.abort"]
    assert phd2.stopped
    names = [s[1] for s in indi.sent]
    assert names == ["TELESCOPE_PARK", "DOME_PARK"]       # park PRIMA del tetto
    assert alerts[-1]["title"] == "Condensa: osservatorio in sicurezza"


@pytest.mark.asyncio
async def test_roof_never_closed_if_mount_does_not_park():
    ds, indi, calls, alerts, _ = _setup(mount_parks=False)
    await ds.run(REASON)
    assert [s[1] for s in indi.sent] == ["TELESCOPE_PARK"]
    assert alerts[-1]["level"] == "error" and "NON parcheggiata" in alerts[-1]["title"]


@pytest.mark.asyncio
async def test_roof_refused_by_driver_raises_red_alert():
    ds, indi, calls, alerts, _ = _setup(roof_result="Alert")
    await ds.run(REASON)
    assert alerts[-1]["level"] == "error" and "tetto NON chiuso" in alerts[-1]["title"]


@pytest.mark.asyncio
async def test_already_parked_and_no_roof():
    ds, indi, calls, alerts, _ = _setup(mount_parked=True, roof=False)
    await ds.run(REASON)
    assert indi.sent == []
    assert "parcheggiata" in alerts[-1]["title"]


@pytest.mark.asyncio
async def test_trigger_runs_once_at_a_time():
    ds, indi, *_ = _setup()
    await ds.trigger(REASON)
    await ds.trigger(REASON)
    await ds.wait()
    assert [s[1] for s in indi.sent].count("TELESCOPE_PARK") == 1


@pytest.mark.asyncio
async def test_weather_hook_and_watcher_text():
    hits = []

    async def on_dew(d):
        hits.append(d)

    async def loc():
        return (42.4, 12.1, 324.0)

    seq = [{"current": {"temperature_2m": 1.0, "dew_point_2m": 0.0,
                        "relative_humidity_2m": 95, "wind_gusts_10m": 20}}]
    w = wo.WeatherOnline(loc, on_dew_alert=on_dew, fetcher=lambda u: seq[0])
    assert w.safety_enabled
    await w.step()
    assert len(hits) == 1
    data = await w.current()
    txt = w.watcher_text(data)
    assert "forecast=2\n" in txt and "temperature=1.0" in txt and "gust=20.0" in txt
    assert w.dew_flag({"available": True, "dew_margin": 3.0}) == 1
    assert w.dew_flag({"available": True, "dew_margin": 6.0}) == 0


@pytest.mark.asyncio
async def test_stale_data_never_triggers():
    hits = []

    async def on_dew(d):
        hits.append(d)

    async def loc():
        return (42.4, 12.1, 324.0)

    w = wo.WeatherOnline(loc, on_dew_alert=on_dew, fetcher=lambda u: (_ for _ in ()).throw(OSError("giù")))
    w._cache = {"available": True, "dew_margin": 0.5}
    await w.step()
    assert hits == []


@pytest.mark.asyncio
async def test_watcher_route_loopback_only():
    from fastapi import HTTPException
    from astroarch_bridge.routes import weather_watcher

    class _Req:
        def __init__(self, host):
            self.client = type("C", (), {"host": host})()

    async def loc():
        return (42.4, 12.1, 324.0)

    class _B:
        weather = wo.WeatherOnline(loc, fetcher=lambda u: {"current": {
            "temperature_2m": 6.0, "dew_point_2m": 0.0}})
    with pytest.raises(HTTPException) as e:
        await weather_watcher.weather_watcher(_Req("100.1.2.3"), bridge=_B())
    assert e.value.status_code == 403
    r = await weather_watcher.weather_watcher(_Req("127.0.0.1"), bridge=_B())
    assert b"forecast=0" in r.body

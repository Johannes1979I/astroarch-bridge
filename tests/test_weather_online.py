"""Meteo online (Open-Meteo): parsing, posizione, cache, avviso condensa."""
import asyncio

import pytest

from astroarch_bridge import weather_online as wo


def _resp(temp, hum, dew, cloud=10, wind=5.0, press=1000.0):
    return {"current": {"time": "2026-12-05T21:45", "temperature_2m": temp,
                        "relative_humidity_2m": hum, "dew_point_2m": dew,
                        "cloud_cover": cloud, "wind_speed_10m": wind,
                        "surface_pressure": press}}


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class _State:
    def __init__(self, props):
        self.props = props

    async def list_devices(self):
        return list(self.props)

    async def get_property(self, dev, name):
        return self.props.get(dev, {}).get(name)


def _geo(lat, lon, elev=300):
    return {"GEOGRAPHIC_COORD": {"elements": [
        {"name": "LAT", "value": lat}, {"name": "LONG", "value": lon},
        {"name": "ELEV", "value": elev}]}}


def test_parse_and_risk():
    r = wo.parse_response(_resp(4.8, 67, -1.0))
    assert r["humidity"] == 67 and r["dew_margin"] == 5.8 and r["dew_risk"] == "basso"
    assert wo.parse_response(_resp(3.0, 85, 0.0))["dew_risk"] == "medio"
    assert wo.parse_response(_resp(1.0, 95, 0.0))["dew_risk"] == "alto"
    assert wo.parse_response({})["dew_risk"] == "sconosciuto"


def test_url_longitude_normalized():
    url = wo.build_url(42.4, 350.0, 300)
    assert "longitude=-10.0000" in url and "relative_humidity_2m" in url
    assert "elevation=300" in url


@pytest.mark.asyncio
async def test_location_skips_unset_driver():
    st = _State({"GPS": _geo(0, 0), "Mount": _geo(42.4, 12.1, 324), "Cam": {}})
    assert await wo.location_from_state(st) == (42.4, 12.1, 324.0)
    assert await wo.location_from_state(_State({"Cam": {}})) is None


@pytest.mark.asyncio
async def test_no_location_reports_unavailable():
    async def noloc():
        return None
    w = wo.WeatherOnline(noloc, fetcher=lambda u: pytest.fail("no fetch"))
    r = await w.current()
    assert r["available"] is False and "posizione" in r["error"]


@pytest.mark.asyncio
async def test_cache_and_stale_on_error():
    calls = []
    clock = _Clock()

    def fetch(url):
        calls.append(url)
        if len(calls) > 1:
            raise OSError("rete giù")
        return _resp(5.0, 70, 0.0)

    async def loc():
        return (42.4, 12.1, 324.0)

    w = wo.WeatherOnline(loc, fetcher=fetch, clock=clock)
    a = await w.current()
    b = await w.current()
    assert a["available"] and a is b and len(calls) == 1
    clock.t += wo.CACHE_SECONDS + 1
    c = await w.current()
    assert c["stale"] is True and c["humidity"] == 70 and len(calls) == 2


@pytest.mark.asyncio
async def test_dew_alert_once_and_rearm():
    seq = [_resp(1.0, 95, 0.0), _resp(1.2, 95, 0.0), _resp(5.0, 70, 0.0),
           _resp(0.5, 97, 0.0)]
    alerts = []

    async def on_alert(p):
        alerts.append(p)

    async def loc():
        return (42.4, 12.1, 324.0)

    w = wo.WeatherOnline(loc, on_alert=on_alert, fetcher=lambda u: seq.pop(0))
    for _ in range(4):
        await w.step()
    assert len(alerts) == 2
    assert alerts[0]["level"] == "warning" and "condensa" in alerts[0]["message"]


@pytest.mark.asyncio
async def test_route_disabled_and_enabled():
    from astroarch_bridge.routes import observatory

    class _B:
        weather = None
    r = await observatory.weather_online(bridge=_B())
    assert r["available"] is False

    async def loc():
        return (42.4, 12.1, 324.0)
    _B.weather = wo.WeatherOnline(loc, fetcher=lambda u: _resp(4.0, 80, 1.0))
    r = await observatory.weather_online(refresh=True, bridge=_B())
    assert r["available"] and r["dew_margin"] == 3.0 and r["dew_risk"] == "medio"


def test_hourly_forecast():
    data = _resp(5.0, 70, 0.0)
    data["hourly"] = {"time": ["2026-12-05T22:00", "2026-12-05T23:00"],
                      "temperature_2m": [6.5, 1.0], "relative_humidity_2m": [57, 96],
                      "dew_point_2m": [-1.4, 0.5], "cloud_cover": [0, 10],
                      "wind_speed_10m": [9.1, None]}
    f = wo.parse_response(data)["forecast"]
    assert [h["dew_risk"] for h in f] == ["basso", "alto"]
    assert f[0]["dew_margin"] == 7.9 and f[1]["wind_speed"] is None
    assert "forecast_hours=12" in wo.build_url(42.4, 12.1)

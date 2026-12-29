"""Pianificatore della notte: effemeridi, catalogo da KStars, scelta degli oggetti."""
from __future__ import annotations

import sqlite3
import time

import numpy as np
import pytest

from astroarch_bridge.routes import planner
from astroarch_bridge.sky import catalog, ephem

LAT, LON = 41.9, 12.5                # Roma


def test_sun_and_moon_agree_with_astropy():
    from astropy.coordinates import AltAz, EarthLocation, SkyCoord, get_body, get_sun
    from astropy.time import Time
    import astropy.units as u
    loc = EarthLocation(lat=LAT * u.deg, lon=LON * u.deg, height=300 * u.m)
    for iso in ("2026-12-29T20:00:00", "2027-03-15T02:30:00", "2027-07-01T22:00:00"):
        t = Time(iso)
        aa = AltAz(obstime=t, location=loc)
        assert abs(float(ephem.sun_alt(t.unix, LAT, LON)) - get_sun(t).transform_to(aa).alt.deg) < 0.1
        assert abs(float(ephem.moon_alt(t.unix, LAT, LON)) - get_body("moon", t, loc).transform_to(aa).alt.deg) < 0.6
        m31 = SkyCoord(ra=10.6848 * u.deg, dec=41.2691 * u.deg).transform_to(aa).alt.deg
        assert abs(float(ephem.altitude(10.6848, 41.2691, t.unix, LAT, LON)) - m31) < 0.6


def test_night_window_is_tonight_both_in_the_afternoon_and_after_midnight():
    pomeriggio = time.mktime((2026, 12, 29, 16, 0, 0, 0, 0, -1))
    notte = time.mktime((2026, 12, 30, 2, 0, 0, 0, 0, -1))
    a = ephem.night_window(pomeriggio, LAT, LON)
    b = ephem.night_window(notte, LAT, LON)
    assert a["kind"] == "astronomico"
    assert abs(a["start"] - b["start"]) < 1 and abs(a["end"] - b["end"]) < 1
    assert a["start"] > pomeriggio and a["end"] > notte
    assert 10 < (a["end"] - a["start"]) / 3600 < 13        # notte d'inverno a 42°N


def _kscat(tmp_path, righe_ngc, righe_sh2=()):
    p = tmp_path / "OpenNGC.kscat"
    c = sqlite3.connect(p)
    c.execute("create table cat(type,ra,dec,magnitude,name,long_name,major_axis,minor_axis,position_angle)")
    c.executemany("insert into cat values(?,?,?,?,?,?,?,?,0)", righe_ngc)
    c.commit(); c.close()
    q = tmp_path / "4_SharplessHIIregionCatalog_2.kscat"
    c = sqlite3.connect(q)
    c.execute("create table cat(type,ra,dec,name,major_axis,minor_axis)")
    c.executemany("insert into cat values(?,?,?,?,?,?)", righe_sh2)
    c.commit(); c.close()
    return [p, q]


def test_catalog_keeps_imaging_targets_and_drops_duplicates(tmp_path):
    file = _kscat(tmp_path, [
        (8, 10.6848, 41.2691, 4.3, "M 31", "Andromeda Galaxy", 177.8, 69.7),
        (8, 11.0, 30.0, 14.5, "NGC 9999", "", 0.5, 0.3),                       # galassia minuscola: no
        (5, 314.8214, 44.5288, 4.0, "NGC 7000", "North America Nebula", 120.0, 30.0),
        (6, 283.3963, 33.0292, 8.8, "M 57", "Ring Nebula", 1.4, 1.0),
        (1, 10.0, 10.0, 5.0, "NGC 1", "", 1.0, 1.0),                            # stella: no
    ], [(5, 314.9, 44.4, "Sh2 117", 120.0, 120.0),                              # = NGC 7000
        (5, 85.251, 28.1038, "Sh2 240", 45.0, 45.0)])
    ogg = catalog.carica(file)
    nomi = {o["nome"]: o for o in ogg}
    assert set(nomi) == {"M 31", "NGC 7000", "M 57", "Sh2 240"}
    assert nomi["M 31"]["comune"] == "Galassia di Andromeda"
    assert nomi["M 57"]["categoria"] == "planetarie"
    assert nomi["Sh2 240"]["categoria"] == "nebulose"


def _obj(nome, cat, tipo, ra, dec, mag, a):
    return {"id": nome.replace(" ", ""), "nome": nome, "comune": "", "tipo": "x", "categoria": cat,
            "kstars_type": tipo, "ra": ra, "dec": dec, "mag": mag, "a": a, "b": a, "messier": nome.startswith("M "),
            "catalogo": "M"}


RIG = {"focal_length_mm": 1200, "pixel_um": 3.76, "resolution": [6224, 4168], "f_ratio": 4.0,
       "gain": 100, "offset": 50, "cooled": True, "filters": ["L-Pro", "L-Ultimate", "Dark"]}


def test_tonight_ranks_visible_objects_and_suggests_parameters():
    ogg = [_obj("M 31", "galassie", 8, 10.6848, 41.2691, 4.3, 177.8),
           _obj("M 33", "galassie", 8, 23.4621, 30.66, 5.7, 70.8),
           _obj("NGC 6744", "galassie", 8, 287.44, -63.86, 8.3, 20.0),     # mai visibile dall'Italia
           _obj("IC 1805", "nebulose", 5, 38.173, 61.4569, 7.0, 60.0),
           _obj("M 42", "nebulose", 5, 83.8187, -5.3897, 4.0, 90.0)]
    now = time.mktime((2026, 12, 29, 17, 0, 0, 0, 0, -1))
    out = planner.calcola(ogg, LAT, LON, RIG, now)
    cat = {c["key"]: c["objects"] for c in out["categories"]}
    assert [o["name"] for o in cat["galassie"]] and "NGC 6744" not in [o["name"] for o in cat["galassie"]]
    neb = {o["name"]: o for o in cat["nebulose"]}
    assert "IC 1805" in neb
    s = neb["IC 1805"]["suggested"]
    assert s["filter"] == "L-Ultimate" and s["temperature_c"] == -10 and s["gain"] == 100
    assert 30 <= s["exposure_s"] <= 600 and s["count"] >= 1
    g = cat["galassie"][0]["suggested"]
    assert g["filter"] == "L-Pro"
    assert out["fov_arcmin"] == pytest.approx([67.0, 44.9], abs=0.2)
    assert all(a["score"] >= b["score"] for a, b in zip(cat["galassie"], cat["galassie"][1:]))
    o = neb["IC 1805"]
    assert o["above_from"] < o["best_time"] < o["above_to"] and o["max_alt"] > 60
    assert len(o["altitude_curve"]) > 10


def test_endpoint_uses_query_position_and_cached_rig(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from astroarch_bridge.auth import require_token

    monkeypatch.setattr(planner, "CACHE", tmp_path / "rig.json")
    (tmp_path / "rig.json").write_text('{"rig": {"focal_length_mm": 264, "pixel_um": 4.63, '
                                      '"resolution": [4144, 2822], "filters": []}}')
    monkeypatch.setattr(catalog, "_CACHE", [_obj("M 31", "galassie", 8, 10.6848, 41.2691, 4.3, 177.8)])

    async def _niente(bridge, cache):
        return {**cache["rig"], "source": "cache"}
    monkeypatch.setattr(planner, "_rig", _niente)
    app = FastAPI()
    app.include_router(planner.router)
    app.dependency_overrides[require_token] = lambda: None
    app.state.bridge = object()
    r = TestClient(app).get("/api/planner/tonight", params={"lat": LAT, "lon": LON})
    assert r.status_code == 200
    j = r.json()
    assert j["site"]["source"] == "query" and j["rig"]["source"] == "cache"
    assert j["fov_arcmin"][0] > 200                        # Askar: campo grande
    assert {c["key"] for c in j["categories"]} == {k for k, _ in catalog.CATEGORIE}


def test_filter_choice():
    assert planner._filtro("nebulose", ["L-Pro", "L-eXtreme"]) == "L-eXtreme"
    assert planner._filtro("nebulose", ["L-Pro"]) == "L-Pro"
    assert planner._filtro("galassie", ["L-Ultimate", "UV/IR Cut"]) == "UV/IR Cut"
    assert planner._filtro("galassie", []) is None
    assert np.isfinite(ephem.moon_illumination(time.time()))


def test_up_now_only_when_dark_and_high():
    ogg = [_obj("IC 1805", "nebulose", 5, 38.173, 61.4569, 7.0, 60.0),
           _obj("M 42", "nebulose", 5, 83.8187, -5.3897, 4.0, 90.0)]
    pomeriggio = time.mktime((2026, 12, 29, 15, 0, 0, 0, 0, -1))
    sera = time.mktime((2026, 12, 29, 20, 0, 0, 0, 0, -1))
    for now, attesi in ((pomeriggio, {"IC 1805": False, "M 42": False}),
                        (sera, {"IC 1805": True, "M 42": False})):     # M 42 sale dopo le 21
        neb = {o["name"]: o for c in planner.calcola(ogg, LAT, LON, RIG, now)["categories"]
               for o in c["objects"]}
        assert {k: neb[k]["up_now"] for k in attesi} == attesi
        if not attesi["M 42"]:
            assert neb["M 42"]["above_from"] > now


def test_site_falls_back_to_kstars_location(tmp_path):
    rc = tmp_path / "kstarsrc"
    rc.write_text("[Capture]\nLatitude=1\n\n[Location]\nCityName=Roma\nElevation=50\n"
                  "Latitude=41.9\nLongitude=347.5\n", encoding="utf-8")
    assert planner.sito_kstars(rc) == {"lat": 41.9, "lon": -12.5, "elev": 50.0, "source": "kstars"}
    assert planner.sito_kstars(tmp_path / "manca") is None
    rc.write_text("[Location]\nCityName=Roma\n", encoding="utf-8")
    assert planner.sito_kstars(rc) is None


def test_constellation_of_each_object_in_italian():
    from astroarch_bridge.sky.costellazioni import NOMI_IT, costellazioni
    assert len(NOMI_IT) == 88
    c = costellazioni([10.6848, 83.8187, 38.173], [41.2691, -5.3897, 61.4569])
    assert [x["abbr"] for x in c] == ["And", "Ori", "Cas"]
    assert c[1]["name"] == "Orione" and c[2]["name"] == "Cassiopea"
    assert costellazioni([], []) == []
    ogg = [_obj("M 31", "galassie", 8, 10.6848, 41.2691, 4.3, 177.8)]
    out = planner.calcola(ogg, LAT, LON, RIG, time.mktime((2026, 12, 29, 17, 0, 0, 0, 0, -1)))
    assert out["categories"][0]["objects"][0]["constellation"] == {"abbr": "And", "name": "Andromeda"}

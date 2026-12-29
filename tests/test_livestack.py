"""Live stack: registrazione con dither e flip, scarto delle pose nuvolose, FITS veri, immagine."""
from __future__ import annotations

import io
import os
import time

import numpy as np
import pytest
from astropy.io import fits
from PIL import Image

from astroarch_bridge.livestack import LiveStack, correla, prepara, _grigio
from astroarch_bridge.routes.livestack import nuovi_file

H, W = 400, 600
RNG = np.random.default_rng(7)
STELLE = [(RNG.uniform(30, H - 30), RNG.uniform(30, W - 30), RNG.uniform(200, 3000)) for _ in range(120)]


def campo(dy=0.0, dx=0.0, rumore=20.0, stelle=STELLE, seme=0):
    yy, xx = np.mgrid[0:H, 0:W]
    img = np.full((H, W), 500.0)
    for y, x, f in stelle:
        img += f * np.exp(-((yy - y - dy) ** 2 + (xx - x - dx) ** 2) / (2 * 1.6 ** 2))
    img += np.random.default_rng(seme).normal(0, rumore, img.shape)
    return np.dstack([img, img * 0.9, img * 0.8]).astype(np.float32)


def test_phase_correlation_finds_the_dither():
    ls = LiveStack()
    ls.add_array(campo(seme=1), "M 31", "L-Pro", 120)
    r = ls.add_array(campo(dy=7, dx=-12, seme=2), "M 31", "L-Pro", 120)
    assert r["accepted"] and r["shift"] == [-7, 12] and not r["flip"]
    st = ls.stacks[("M 31", "L-Pro")]
    assert st.frames == 2 and st.exposure_s == 240


def test_meridian_flip_is_recognised():
    ls = LiveStack()
    rif = campo(seme=1)
    ls.add_array(rif, "M 31", "L-Pro", 120)
    capovolta = campo(dy=3, dx=4, seme=3)[::-1, ::-1].copy()
    r = ls.add_array(capovolta, "M 31", "L-Pro", 120)
    assert r["accepted"] and r["flip"]


def test_cloudy_frame_is_rejected_and_filters_are_kept_apart():
    ls = LiveStack()
    for i in range(3):
        assert ls.add_array(campo(dy=i, dx=-i, seme=10 + i), "M 31", "L-Pro", 120)["accepted"]
    nuvola = campo(stelle=[], rumore=60, seme=99)                  # nessuna stella
    r = ls.add_array(nuvola, "M 31", "L-Pro", 120)
    assert not r["accepted"]
    ls.add_array(campo(seme=5), "M 31", "L-Ultimate", 300)
    s = {(x["target"], x["filter"]): x for x in ls.status()["stacks"]}
    assert s[("M 31", "L-Pro")]["frames"] == 3 and s[("M 31", "L-Pro")]["rejected"] == 1
    assert s[("M 31", "L-Ultimate")]["frames"] == 1
    assert ls.status()["current"]["filter"] == "L-Ultimate"


def test_stacking_lowers_the_noise_and_renders_a_jpeg():
    ls = LiveStack()
    for i in range(8):
        ls.add_array(campo(dy=i % 3, dx=-(i % 4), rumore=80, seme=20 + i), "NGC 7000", "", 60)
    jpeg, st = ls.render_jpeg(max_dim=300)
    im = Image.open(io.BytesIO(jpeg))
    assert im.format == "JPEG" and max(im.size) <= 300 and st.frames == 8
    media = st.somma / np.maximum(st.conta, 1)[..., None]
    fondo = media[150:250, 5:25, 0]                       # zona senza bordi tagliati
    assert fondo.std() < 80 / 2                          # 8 pose: rumore ~ 80/√8
    assert ls.render_jpeg(max_dim=300)[0] is jpeg        # in cache finché non cambia
    ls.reset("NGC 7000")
    assert ls.render_jpeg() is None


def _scrivi_fits(path, dati, **hdr):
    h = fits.Header()
    for k, v in hdr.items():
        h[k] = v
    fits.PrimaryHDU(dati, header=h).writeto(path, overwrite=True)


def test_real_fits_files_bayer_light_only(tmp_path):
    raw = np.zeros((2 * H, 2 * W), dtype=np.uint16)
    c = campo(seme=4)
    raw[0::2, 0::2] = c[..., 0]
    raw[0::2, 1::2] = c[..., 1]
    raw[1::2, 0::2] = c[..., 1]
    raw[1::2, 1::2] = c[..., 2]
    luce = tmp_path / "a" / "Light_001.fits"
    luce.parent.mkdir()
    _scrivi_fits(luce, raw, IMAGETYP="Light Frame", OBJECT="IC 342", FILTER="L-Pro", EXPTIME=600.0, BAYERPAT="RGGB")
    buio = tmp_path / "Dark_001.fits"
    _scrivi_fits(buio, raw, IMAGETYP="Dark Frame", OBJECT="IC 342", EXPTIME=600.0)
    ls = LiveStack(max_dim=500)
    assert "skipped" in ls.add_file(str(buio))
    r = ls.add_file(str(luce))
    assert r["accepted"]
    st = ls.stacks[("IC 342", "L-Pro")]
    assert st.somma.shape == (H * 500 // W, 500, 3) or max(st.somma.shape[:2]) <= 500
    vecchio = time.time() - 100
    os.utime(buio, (vecchio, vecchio))
    os.utime(luce, (vecchio + 50, vecchio + 50))
    assert nuovi_file(str(tmp_path), vecchio - 1, set()) == [str(buio), str(luce)]
    assert nuovi_file(str(tmp_path), vecchio + 10, {str(luce)}) == []


def test_mono_and_rgb_fits_layouts():
    mono = prepara(np.ones((100, 160), dtype=np.uint16), {}, max_dim=4096)
    assert mono.shape == (50, 80, 1)
    rgb = prepara(np.ones((3, 100, 160), dtype=np.float32), {}, max_dim=40)
    assert rgb.shape[2] == 3 and max(rgb.shape[:2]) <= 40
    g = _grigio(campo(seme=1))
    dy, dx, p = correla(np.fft.rfft2(g), g)
    assert (dy, dx) == (0, 0) and p > 20

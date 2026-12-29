"""Live stack delle pose sul Pi (anteprima tipo smart telescope).

Ogni nuova posa Light salvata da Ekos viene:
  1. letta (FITS), ridotta a colori con debayer "superpixel" (metà risoluzione)
     o, se mono, con binning 2×2, poi ridotta ancora fino a ≤ MAX_DIM px;
  2. registrata sulla prima posa dello stack con la correlazione di fase (FFT):
     trova lo spostamento (dither, deriva) e prova anche la rotazione di 180°
     (dopo il flip al meridiano la camera vede il campo capovolto);
  3. scartata se la correlazione è debole (nuvole, stelle perse, posa mossa);
  4. sommata alla media dello stack.
Gli stack sono separati per oggetto e filtro. L'immagine si ottiene con
render_jpeg(): media, stretch automatico per canale, ritaglio dei bordi
coperti da poche pose.

Solo numpy (niente scipy/opencv sui Pi). È un'anteprima: per l'elaborazione
vera restano i FITS originali, che non vengono toccati.
"""
from __future__ import annotations

import io
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np
from PIL import Image

from .images.processor import _debayer_rggb, _percentile_stretch, _read_fits

log = logging.getLogger(__name__)

MAX_DIM = 2048            # lato massimo dello stack (px)
MIN_PICCO = 6.0           # nitidezza minima del picco di correlazione (in deviazioni standard)
MAX_STACK = 3             # stack tenuti in memoria (oggetto+filtro)


@dataclass
class Stack:
    target: str
    filter: str
    somma: Optional[np.ndarray] = None        # H×W×C float32
    conta: Optional[np.ndarray] = None        # H×W uint16 (pose che coprono il pixel)
    rif_fft: Optional[np.ndarray] = None      # FFT del riferimento (finestrato)
    frames: int = 0
    rejected: int = 0
    exposure_s: float = 0.0
    picchi: list = field(default_factory=list)
    last_file: str = ""
    last_ts: float = 0.0
    last_shift: tuple = (0, 0, False)
    version: int = 0
    jpeg: dict = field(default_factory=dict)   # max_dim -> (version, bytes)
    saved_version: int = -1                    # livestack_store: già su disco?
    saved_name: str = ""

    def info(self) -> dict:
        h, w = (self.somma.shape[:2] if self.somma is not None else (0, 0))
        return {"target": self.target, "filter": self.filter, "frames": self.frames,
                "rejected": self.rejected, "exposure_s": round(self.exposure_s, 1),
                "last_file": os.path.basename(self.last_file), "last_ts": self.last_ts,
                "width": w, "height": h, "version": self.version,
                "last_shift_px": list(self.last_shift[:2]), "flipped": bool(self.last_shift[2])}


# ---------------------------------------------------------------- preparazione
def _riduci(a: np.ndarray, k: int) -> np.ndarray:
    """Media su blocchi k×k (taglia i bordi che non fanno un blocco intero)."""
    if k <= 1:
        return a
    h, w = a.shape[0] // k * k, a.shape[1] // k * k
    a = a[:h, :w]
    if a.ndim == 2:
        return a.reshape(h // k, k, w // k, k).mean(axis=(1, 3))
    return a.reshape(h // k, k, w // k, k, a.shape[2]).mean(axis=(1, 3))


def prepara(raw: np.ndarray, header: dict, max_dim: int = MAX_DIM) -> np.ndarray:
    """FITS grezzo -> immagine float32 H×W×C (C=3 a colori, 1 mono) ≤ max_dim."""
    raw = np.asarray(raw)
    if raw.ndim == 3 and raw.shape[0] == 3:           # FITS RGB (3, H, W)
        img = np.moveaxis(raw, 0, -1).astype(np.float32)
    elif raw.ndim == 3 and raw.shape[2] == 3:
        img = raw.astype(np.float32)
    else:
        bayer = header.get("BAYERPAT") or header.get("BAYRPAT")
        d = _debayer_rggb(raw, str(bayer)) if bayer else raw
        if d.ndim == 3:
            img = d.astype(np.float32)
        else:
            img = _riduci(d.astype(np.float32), 2)[..., None]
    k = max(1, math.ceil(max(img.shape[:2]) / max_dim))
    return _riduci(img, k).astype(np.float32)


def _grigio(img: np.ndarray) -> np.ndarray:
    """Immagine per la registrazione: fondo tolto, stelle in evidenza, finestra di Hann."""
    g = img.mean(axis=2)
    g = g - np.median(g)
    np.clip(g, 0, np.percentile(g, 99.95), out=g)
    h, w = g.shape
    return (g * np.outer(np.hanning(h), np.hanning(w))).astype(np.float32)


def correla(rif_fft: np.ndarray, g: np.ndarray) -> tuple[int, int, float]:
    """Spostamento (dy, dx) che porta g sul riferimento e nitidezza del picco."""
    R = rif_fft * np.conj(np.fft.rfft2(g))
    R /= np.abs(R) + 1e-9
    r = np.fft.irfft2(R, s=g.shape)
    i = int(np.argmax(r))
    dy, dx = divmod(i, r.shape[1])
    picco = float((r.flat[i] - r.mean()) / (r.std() + 1e-12))
    h, w = r.shape
    if dy > h // 2:
        dy -= h
    if dx > w // 2:
        dx -= w
    return dy, dx, picco


def _sposta(img: np.ndarray, dy: int, dx: int) -> tuple[np.ndarray, np.ndarray]:
    """Trasla senza riavvolgere: restituisce immagine e maschera dei pixel validi."""
    h, w = img.shape[:2]
    out = np.zeros_like(img)
    m = np.zeros((h, w), dtype=bool)
    ys, yd = (slice(0, h - dy), slice(dy, h)) if dy >= 0 else (slice(-dy, h), slice(0, h + dy))
    xs, xd = (slice(0, w - dx), slice(dx, w)) if dx >= 0 else (slice(-dx, w), slice(0, w + dx))
    out[yd, xd] = img[ys, xs]
    m[yd, xd] = True
    return out, m


# ---------------------------------------------------------------- motore
class LiveStack:
    def __init__(self, max_dim: int = MAX_DIM):
        self.max_dim = max_dim
        self.enabled = True
        self.stacks: dict[tuple[str, str], Stack] = {}
        self.current: Optional[tuple[str, str]] = None
        self.baseline = time.time()            # si impilano solo pose salvate dopo questo istante
        self.ultimo_mtime = 0.0                # data dell'ultima posa letta (per riprendere dopo un riavvio)
        self.dirty = False                     # azzerato dopo l'ultimo salvataggio su disco
        self.last_error: Optional[str] = None
        self.processing: Optional[str] = None
        self._lock = threading.Lock()

    # --- comandi
    def reset(self, target: Optional[str] = None) -> None:
        with self._lock:
            if target:
                for k in [k for k in self.stacks if k[0] == target]:
                    del self.stacks[k]
            else:
                self.stacks.clear()
            self.current = None
            self.baseline = time.time()
            self.ultimo_mtime = 0.0
            self.dirty = True
            self.last_error = None

    def status(self) -> dict:
        with self._lock:
            cur = self.stacks.get(self.current) if self.current else None
            return {"enabled": self.enabled, "processing": self.processing,
                    "last_error": self.last_error, "baseline": self.baseline,
                    "current": cur.info() if cur else None,
                    "stacks": [s.info() for s in sorted(self.stacks.values(), key=lambda s: -s.last_ts)]}

    # --- impilamento (in un thread: CPU)
    def add_file(self, path: str) -> dict:
        try:
            self.ultimo_mtime = max(self.ultimo_mtime, os.path.getmtime(path))
        except OSError:
            pass
        raw, header = _read_fits(Path(path))
        tipo = str(header.get("IMAGETYP") or header.get("FRAME") or "Light").lower()
        if "light" not in tipo:
            return {"skipped": f"posa {tipo}: si impilano solo le Light"}
        target = str(header.get("OBJECT") or "senza nome").strip()
        filtro = str(header.get("FILTER") or "").strip()
        esp = float(header.get("EXPTIME") or header.get("EXPOSURE") or 0)
        return self.add_array(prepara(raw, header, self.max_dim), target, filtro, esp, path)

    def add_array(self, img: np.ndarray, target: str, filtro: str, esp: float, path: str = "") -> dict:
        with self._lock:
            key = (target, filtro)
            st = self.stacks.get(key)
            if st is None or (st.somma is not None and st.somma.shape != img.shape):
                st = Stack(target, filtro)
                self.stacks[key] = st
                while len(self.stacks) > MAX_STACK:
                    vecchio = min(self.stacks.values(), key=lambda s: s.last_ts)
                    del self.stacks[(vecchio.target, vecchio.filter)]
            self.current = key
        g = _grigio(img)
        if st.somma is None:
            with self._lock:
                st.somma = img.copy()
                st.conta = np.ones(img.shape[:2], dtype=np.uint16)
                st.rif_fft = np.fft.rfft2(g)
                self._accetta(st, esp, path, (0, 0, False), None)
            return {"accepted": True, "frames": 1, "reference": True}
        dy, dx, p = correla(st.rif_fft, g)
        dy2, dx2, p2 = correla(st.rif_fft, g[::-1, ::-1])
        flip = p2 > p * 1.2
        if flip:
            img, dy, dx, p = img[::-1, ::-1], dy2, dx2, p2
        soglia = max(MIN_PICCO, 0.35 * float(np.median(st.picchi))) if st.picchi else MIN_PICCO
        h, w = img.shape[:2]
        if p < soglia or abs(dy) > h // 3 or abs(dx) > w // 3:
            with self._lock:
                st.rejected += 1
                st.last_file, st.last_ts = path, time.time()
            return {"accepted": False, "reason": f"correlazione debole ({p:.1f} < {soglia:.1f})"}
        spostata, m = _sposta(img, dy, dx)
        with self._lock:
            st.somma += spostata
            st.conta += m.astype(np.uint16)
            self._accetta(st, esp, path, (dy, dx, flip), p)
        return {"accepted": True, "frames": st.frames, "shift": [dy, dx], "flip": flip, "peak": round(p, 1)}

    def _accetta(self, st: Stack, esp: float, path: str, spost: tuple, picco: Optional[float]) -> None:
        st.frames += 1
        st.exposure_s += esp
        st.last_file, st.last_ts, st.last_shift = path, time.time(), spost
        if picco is not None:
            st.picchi.append(picco)
        st.version += 1

    # --- immagine
    def render_jpeg(self, target: Optional[str] = None, filtro: Optional[str] = None,
                    max_dim: int = 1600, quality: int = 85) -> Optional[tuple[bytes, Stack]]:
        with self._lock:
            if target is not None:
                cand = [s for s in self.stacks.values()
                        if s.target == target and (filtro is None or s.filter == filtro)]
                st = max(cand, key=lambda s: s.last_ts) if cand else None
            else:
                st = self.stacks.get(self.current) if self.current else None
            if st is None or st.somma is None:
                return None
            cache = st.jpeg.get(max_dim)
            if cache and cache[0] == st.version:
                return cache[1], st
            somma, conta, frames, ver = st.somma.copy(), st.conta.copy(), st.frames, st.version
        media = somma / np.maximum(conta, 1)[..., None]
        # ritaglio: solo la zona coperta da quasi tutte le pose
        buone = conta >= max(1, int(frames * 0.7))
        ys, xs = np.nonzero(buone.any(axis=1))[0], np.nonzero(buone.any(axis=0))[0]
        if ys.size and xs.size:
            media = media[ys[0]:ys[-1] + 1, xs[0]:xs[-1] + 1]
        canali = [_percentile_stretch(media[..., c]) for c in range(media.shape[2])]
        arr = np.dstack(canali) if len(canali) == 3 else canali[0]
        im = Image.fromarray(arr)
        if max(im.size) > max_dim:
            k = max_dim / max(im.size)
            im = im.resize((max(1, int(im.size[0] * k)), max(1, int(im.size[1] * k))), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality)
        out = buf.getvalue()
        with self._lock:
            st.jpeg = {max_dim: (ver, out)}
        return out, st


LIVESTACK = LiveStack()

"""Live stack su disco: sopravvive al riavvio del bridge (e del Pi).

Ogni tanto (e alla chiusura del bridge) gli stack in memoria vengono salvati
in ~/.cache/astroarch-bridge/livestack/: per ogni stack la MEDIA (float16,
basta per un'anteprima) e il numero di pose per pixel, più un meta.json.
All'avvio si ricaricano e la "linea di partenza" del live stack diventa la
data dell'ultima posa impilata: le pose salvate da Ekos mentre il bridge era
spento vengono impilate appena riparte, quindi non si perde niente anche se
il salvataggio è di qualche minuto prima.

Il riferimento per la registrazione si ricava dalla media stessa (è già
allineata sulla prima posa). Niente di tutto questo tocca i FITS di Ekos.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import numpy as np

from .livestack import LiveStack, Stack, _grigio

log = logging.getLogger(__name__)

FORMATO = 1
_F16_MAX = 65504.0


def _nome(i: int) -> str:
    return f"stack_{i}.npz"


def _scrivi_atomico(p: Path, scrivi) -> None:
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "wb") as f:
        scrivi(f)
    os.replace(tmp, p)


def salva(ls: LiveStack, cartella: Path, tutto: bool = False) -> int:
    """Salva gli stack cambiati dall'ultimo salvataggio. Ritorna quanti ne ha scritti.

    Va chiamato dallo stesso thread che impila (pool del live stack): così
    nessuna posa viene sommata mentre si legge la matrice."""
    cartella.mkdir(parents=True, exist_ok=True)
    with ls._lock:
        stacks = [s for s in ls.stacks.values() if s.somma is not None]
        current, baseline, ultimo = ls.current, ls.baseline, ls.ultimo_mtime
        ls.dirty = False
    meta, scritti = [], 0
    for i, st in enumerate(stacks):
        nome = _nome(i)
        if tutto or st.version != st.saved_version or st.saved_name != nome:
            media = np.clip(st.somma / np.maximum(st.conta, 1)[..., None], -_F16_MAX, _F16_MAX)
            _scrivi_atomico(cartella / nome, lambda f: np.savez(
                f, media=media.astype(np.float16), conta=st.conta))
            st.saved_version, st.saved_name = st.version, nome
            scritti += 1
        meta.append({"file": nome, "target": st.target, "filter": st.filter, "frames": st.frames,
                     "rejected": st.rejected, "exposure_s": st.exposure_s, "picchi": st.picchi[-200:],
                     "last_file": st.last_file, "last_ts": st.last_ts,
                     "last_shift": list(st.last_shift), "version": st.version})
    dati = {"formato": FORMATO, "saved_at": time.time(), "baseline": baseline, "ultimo_mtime": ultimo,
            "current": list(current) if current else None, "stacks": meta}
    _scrivi_atomico(cartella / "meta.json", lambda f: f.write(json.dumps(dati).encode()))
    tenuti = {m["file"] for m in meta}
    for p in cartella.glob("stack_*.npz"):
        if p.name not in tenuti:
            p.unlink(missing_ok=True)
    return scritti


def carica(ls: LiveStack, cartella: Path) -> int:
    """Ricarica gli stack salvati. Ritorna quanti; 0 se non c'è niente o è illeggibile."""
    try:
        dati = json.loads((cartella / "meta.json").read_text(encoding="utf-8"))
        if dati.get("formato") != FORMATO:
            return 0
        nuovi = {}
        for m in dati.get("stacks") or []:
            with np.load(cartella / m["file"]) as z:
                media, conta = z["media"].astype(np.float32), z["conta"].astype(np.uint16)
            st = Stack(m["target"], m["filter"])
            st.somma = media * np.maximum(conta, 1)[..., None]
            st.conta = conta
            st.rif_fft = np.fft.rfft2(_grigio(media))
            st.frames, st.rejected = int(m["frames"]), int(m["rejected"])
            st.exposure_s, st.picchi = float(m["exposure_s"]), list(m.get("picchi") or [])
            st.last_file, st.last_ts = m.get("last_file", ""), float(m.get("last_ts", 0))
            st.last_shift = tuple(m.get("last_shift") or (0, 0, False))
            st.version = st.saved_version = int(m.get("version", 1))
            st.saved_name = m["file"]
            nuovi[(st.target, st.filter)] = st
    except FileNotFoundError:
        return 0
    except Exception as e:  # noqa: BLE001
        log.warning("livestack: stack salvati illeggibili (%s): si riparte da zero", e)
        return 0
    with ls._lock:
        ls.stacks = nuovi
        cur = tuple(dati["current"]) if dati.get("current") else None
        ls.current = cur if cur in nuovi else None
        ls.ultimo_mtime = float(dati.get("ultimo_mtime") or 0)
        # da qui si riprende: le pose arrivate dopo l'ultima impilata
        ls.baseline = ls.ultimo_mtime or float(dati.get("baseline") or time.time())
    log.info("livestack: ricaricati %d stack (pose dopo %s)", len(nuovi),
             time.strftime("%H:%M:%S", time.localtime(ls.baseline)))
    return len(nuovi)

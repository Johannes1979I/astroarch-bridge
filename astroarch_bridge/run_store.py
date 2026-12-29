"""Le sessioni di observation/run sopravvivono al riavvio del bridge.

Le ultime sessioni (max 10) si scrivono in
~/.cache/astroarch-bridge/observation_runs.json ogni volta che cambiano
(controllo ogni 5 s) e si ricaricano all'avvio. Una sessione che era ancora
"running" quando il bridge si è fermato non può continuare (il suo processo
non c'è più): diventa "failed" con il motivo, così l'app lo dice invece di
perderla. Le pose già passate a Ekos continuano comunque in Ekos, e il live
stack (livestack_store.py) le segue.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

MAX_RUNS = 10
MOTIVO = "il bridge si è riavviato durante la sessione: le fasi rimaste non sono state eseguite"

_TASK: Optional[asyncio.Task] = None


def _testo(runs: dict) -> str:
    ultimi = sorted(runs.values(), key=lambda r: r.get("created_at") or 0)[-MAX_RUNS:]
    return json.dumps(ultimi, default=str)


def salva(runs: dict, file: Path) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_name(file.name + ".tmp")
    tmp.write_text(_testo(runs), encoding="utf-8")
    os.replace(tmp, file)


def carica(runs: dict, file: Path) -> int:
    """Rimette in `runs` le sessioni salvate; quelle interrotte diventano failed."""
    try:
        lista = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    except Exception as e:  # noqa: BLE001
        log.warning("observation: sessioni salvate illeggibili: %s", e)
        return 0
    for r in lista:
        if not isinstance(r, dict) or "id" not in r:
            continue
        if r.get("status") in ("running", "aborting"):
            r["status"] = "failed" if r.get("status") == "running" else "aborted"
            r["error"] = r.get("error") or MOTIVO
            for p in r.get("phases") or []:
                if p.get("status") == "running":
                    p.update(status="failed", msg=MOTIVO, ended_at=time.time())
            r["current_phase"] = None
            r["interrupted"] = True
        runs.setdefault(r["id"], r)
    return len(lista)


def ultima(runs: dict) -> Optional[dict]:
    """La sessione più recente; None se l'utente l'ha tolta (dismiss).

    Non si ripiega sulla precedente: tolta l'ultima, la scheda «riprendi»
    deve sparire, non mostrare una sessione più vecchia."""
    r = max(runs.values(), key=lambda r: r.get("created_at") or 0, default=None)
    return None if r is None or r.get("dismissed") else r


async def _ciclo(runs: dict, file: Path) -> None:
    scritto = _testo(runs)
    while True:
        await asyncio.sleep(5)
        try:
            t = _testo(runs)
            if t != scritto:
                await asyncio.to_thread(salva, runs, file)
                scritto = t
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("observation: salvataggio sessioni fallito: %s", e)


async def start(runs: dict, file: Path) -> None:
    global _TASK
    n = carica(runs, file)
    if n:
        log.info("observation: ricaricate %d sessioni salvate", n)
    if _TASK is None:
        _TASK = asyncio.create_task(_ciclo(runs, file), name="observation-runs")


async def stop(runs: dict, file: Path) -> None:
    global _TASK
    if _TASK is not None:
        _TASK.cancel()
        try:
            await _TASK
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _TASK = None
    try:
        salva(runs, file)
    except Exception as e:  # noqa: BLE001
        log.warning("observation: salvataggio sessioni fallito: %s", e)

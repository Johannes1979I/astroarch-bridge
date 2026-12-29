"""Fasi di guida (PHD2) della sessione observation/run.

Tutto automatico: se PHD2 è chiuso lo apre, collega camera e montatura,
sceglie la stella, calibra (anche se non richiesto, quando la calibrazione
manca) e guida. La sessione passa alle pose solo con la guida agganciata davvero: prima
bastava che PHD2 dicesse "Guiding", anche con la stella persa.
"""
from __future__ import annotations

import logging
from typing import Callable

from ..phd2 import guida

log = logging.getLogger("astroarch_bridge.observation")

# Marcatore: la sessione è stata annullata, chi chiama chiude il run
ANNULLATA = "annullata"


async def fasi_guida(bridge, run: dict, start: Callable, end: Callable) -> bool | str:
    """guide_calibrate + guide_start. True = avanti con le pose; False =
    sessione fallita (stato già scritto nel run); ANNULLATA = abort."""
    payload = run["payload"]
    phd2 = bridge.phd2
    calibra = bool(payload.get("do_guide_calibrate", False))
    guida_si = bool(payload.get("do_guide_start", True))
    timeout_cal = float(payload.get("guide_cal_timeout", 600))

    def annullata() -> bool:
        return run["status"] == "aborting"

    def avviso(nome: str) -> Callable[[str], None]:
        fase = next(p for p in run["phases"] if p["name"] == nome)
        return lambda m: fase.__setitem__("msg", m)

    async def esegui(nome: str, errore_run: str, lavoro) -> bool | str:
        start(run, nome)
        try:
            end(run, nome, True, await lavoro(avviso(nome)))
            return True
        except guida.GuidaAnnullata:
            try:                       # PHD2 non resta a calibrare da solo
                await guida.ferma(phd2)
            except Exception as e:  # noqa: BLE001
                log.warning("PHD2 non fermato dopo l'annullo: %s", guida.errore(e))
            return ANNULLATA
        except Exception as e:  # noqa: BLE001
            motivo = guida.errore(e)
            log.warning("observation: %s non riuscita: %s", nome, motivo)
            end(run, nome, False, motivo)
            run["status"], run["error"] = "failed", f"{errore_run}: {motivo}"
            return False

    async def apri(avv) -> None:
        from .system import launch_phd2
        await guida.apri(phd2, launch_phd2, annullata=annullata, avviso=avv)

    if calibra:
        async def _calibra(avv):
            await apri(avv)
            await guida.calibra(phd2, timeout=timeout_cal, annullata=annullata, avviso=avv)
            if not guida_si:
                await guida.ferma(phd2)
            return "calibrazione completata"
        esito = await esegui("guide_calibrate", "calibrazione guida", _calibra)
        if esito is not True:
            return esito
    else:
        end(run, "guide_calibrate", True, "skipped", skipped=True)

    if not guida_si:
        end(run, "guide_start", True, "skipped", skipped=True)
        return True

    async def _guida(avv):
        await apri(avv)
        live = phd2.live
        if (not calibra and phd2.state == "connected"
                and live.get("app_state") == "Guiding"
                and not live.get("star_lost") and not live.get("settling")):
            return "guida già attiva"
        # Dopo la calibrazione si riaggancia sempre (vedi phd2/guida.py)
        return await guida.prepara(phd2, ricalibra=False, timeout_cal=timeout_cal,
                                   annullata=annullata, avviso=avv)
    return await esegui("guide_start", "guida", _guida)

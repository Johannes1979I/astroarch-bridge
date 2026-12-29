"""Calibrare e agganciare la guida con PHD2, in modo affidabile.

Lo usano la sessione guidata (routes/observation.py) e la schermata Guida
(routes/guide_phd2.py), così le due strade si comportano allo stesso modo.

Due cose di PHD2 che si imparano solo dai log (EQ8, 29/12/2026):

- Se la calibrazione parte dal comando "guide" del server, PHD2 tiene come
  punto di blocco quello di PARTENZA della calibrazione ("keeping sticky lock
  position"). Finita la calibrazione la stella è a 40-45 px da lì, e con il
  gioco in declinazione può non tornarci mai. Perciò finita la calibrazione si
  ferma la guida e si riaggancia: PHD2 sceglie una stella e la blocca dov'è.
- "Guiding" vuol dire solo che PHD2 ci sta provando: la guida è buona quando
  arriva SettleDone con Status 0. Con la stella persa lo stato resta Guiding.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Callable

from .client import Phd2RpcError

log = logging.getLogger("astroarch_bridge.guida")

DIREZIONI = {"West": "ovest", "East": "est", "North": "nord", "South": "sud",
             "Backlash": "gioco in declinazione", "NudgeSouth": "ritorno a sud"}
# Stella non vista per tanto tempo durante la calibrazione: si ricomincia
STELLA_PERSA_S = 40.0
ATTIVO = ("Guiding", "Calibrating", "LostLock", "Paused")
Abort = Callable[[], bool]


class GuidaErrore(Exception):
    """La guida non è partita: il testo è il motivo, da mostrare all'utente."""


class GuidaAnnullata(Exception):
    """L'utente ha annullato mentre si aspettava PHD2."""


def errore(e: BaseException) -> str:
    """Testo leggibile di un'eccezione: TimeoutError ha str() vuoto."""
    if isinstance(e, asyncio.TimeoutError):
        return "PHD2 non risponde (controlla sul desktop che non ci sia una finestra aperta)"
    return str(e) or type(e).__name__


def assestamento(cfg: Path | None = None) -> dict:
    """Tolleranza e tempi di assestamento scelti dall'utente in Ekos.

    Sono le chiavi che Ekos stesso passa a PHD2 come `settle`. Senza kstarsrc
    valgono i default di KStars."""
    val = {"DitherThreshold": 2.0, "DitherSettle": 10.0, "DitherTimeout": 60.0}
    try:
        sezione = ""
        for riga in (cfg or Path.home() / ".config/kstarsrc").read_text(
                encoding="utf-8").splitlines():
            r = riga.strip()
            if r.startswith("["):
                sezione = r
            elif sezione == "[Guide]" and "=" in r:
                k, _, v = r.partition("=")
                if k.strip() in val:
                    try:
                        val[k.strip()] = float(v)
                    except ValueError:
                        pass
    except OSError:
        pass
    durata = max(0.0, val["DitherSettle"])
    return {"pixels": max(0.5, val["DitherThreshold"]), "time": durata,
            "timeout": max(val["DitherTimeout"], durata + 60.0)}


def _controlla(phd2, annullata: Abort) -> None:
    if annullata():
        raise GuidaAnnullata()
    if phd2.state != "connected":
        raise GuidaErrore("PHD2 si è chiuso o si è scollegato dal bridge")


async def apri(phd2, lancia, *, attesa: float = 90.0, annullata: Abort = lambda: False,
               avviso: Callable[[str], None] = lambda _m: None) -> None:
    """Se PHD2 è chiuso lo avvia (`lancia`) e aspetta che il suo server
    risponda. Alla fine PHD2 è collegato al bridge."""
    if phd2.state == "connected":
        return
    avviso("PHD2 è chiuso: lo avvio")
    try:
        esito = await lancia()
    except Exception as e:  # noqa: BLE001
        raise GuidaErrore("PHD2 non si avvia: "
                          + str(getattr(e, "detail", None) or errore(e))) from e
    for _ in range(int(attesa / 2)):
        if annullata():
            raise GuidaAnnullata()
        phd2.riprova()
        await asyncio.sleep(2)
        if phd2.state == "connected":
            await asyncio.sleep(2)      # lascia finire il caricamento del profilo
            return
    if isinstance(esito, dict) and esito.get("already_running"):
        raise GuidaErrore("PHD2 è aperto ma non risponde: nel menu Strumenti di PHD2 "
                          "attiva «Abilita server»")
    raise GuidaErrore(f"PHD2 avviato ma non risponde dopo {int(attesa)} s")


async def ferma(phd2, attesa: float = 20.0) -> None:
    """Ferma PHD2 e aspetta che lo sia davvero (può finire la posa in corso)."""
    await phd2.call("stop_capture", timeout=10.0)
    for _ in range(int(attesa)):
        try:
            st = await phd2.call("get_app_state", timeout=5.0)
        except Exception:  # noqa: BLE001
            st = None
        if st is None:
            st = phd2.live.get("app_state")
        if st not in ATTIVO and st != "Looping":
            phd2.live["app_state"] = st
            return
        await asyncio.sleep(1)
    raise GuidaErrore("PHD2 non si ferma")


async def collega(phd2) -> None:
    """Camera e montatura del profilo PHD2: se sono scollegate le collega."""
    if phd2.state != "connected":
        raise GuidaErrore("PHD2 non è collegato al bridge: avvialo e abilita il server")
    if await phd2.call("get_connected", timeout=5.0) is False:
        log.info("PHD2: periferiche scollegate, le collego")
        await phd2.call("set_connected", [True], timeout=45.0)


async def comando_guida(phd2, *, ricalibra: bool = False, settle: dict | None = None) -> int:
    """Manda "guide" partendo da fermo. Ritorna il contatore degli
    assestamenti PRIMA del comando: serve a riconoscere il suo SettleDone."""
    await collega(phd2)
    if phd2.live.get("app_state") in (*ATTIVO, "Looping"):
        await ferma(phd2)
    params = {"settle": settle or assestamento(), "recalibrate": bool(ricalibra)}
    prima = int(phd2.live.get("settle_seq") or 0)
    try:
        await phd2.call("guide", params, timeout=20.0)
    except Phd2RpcError as e:
        # un "guide" di un altro client (Ekos) ancora in corso
        if "progress" not in str(e).lower():
            raise
        await ferma(phd2)
        prima = int(phd2.live.get("settle_seq") or 0)
        await phd2.call("guide", params, timeout=20.0)
    return prima


def _spiega(live: dict) -> str:
    """Perché l'aggancio non è riuscito, in parole utili."""
    grezzo = str(live.get("settle_error") or "")
    if live.get("star_lost"):
        snr = live.get("snr")
        s = f" (SNR {snr:.0f})" if isinstance(snr, (int, float)) else ""
        return f"stella di guida persa{s}: nuvole, condensa o guida fuori fuoco?"
    if "suitable guide star" in grezzo:
        return "PHD2 non trova una stella adatta: nuvole, posa troppo corta o guida fuori fuoco?"
    if "timed-out" in grezzo:
        px = live.get("avg_dist")
        s = f" (scarto medio {px:.1f} px)" if isinstance(px, (int, float)) else ""
        return f"la stella non resta entro la tolleranza{s}"
    return grezzo or "assestamento non riuscito"


async def _calibra_una(phd2, timeout: float, annullata: Abort,
                       avviso: Callable[[str], None]) -> None:
    # Prima si ferma, poi si azzera l'errore: fermare una calibrazione in
    # corso fa dire a PHD2 "Calibration manually stopped", che non riguarda
    # quella che sta per partire.
    await collega(phd2)
    if phd2.live.get("app_state") in (*ATTIVO, "Looping"):
        await ferma(phd2)
    fatte = int(phd2.live.get("cal_seq") or 0)
    phd2.live["calibration_error"] = None
    phd2.live["star_lost"] = False
    prima = await comando_guida(phd2, ricalibra=True)
    inizio = time.monotonic()
    vista = inizio                      # ultima volta con la stella visibile
    while time.monotonic() - inizio < timeout:
        _controlla(phd2, annullata)
        live = phd2.live
        if int(live.get("cal_seq") or 0) > fatte:
            return
        if live.get("calibration_error"):
            raise GuidaErrore(str(live["calibration_error"]))
        if int(live.get("settle_seq") or 0) > prima and not live.get("settle_ok"):
            raise GuidaErrore(_spiega(live))
        if live.get("app_state") == "Stopped" and time.monotonic() - inizio > 30:
            raise GuidaErrore("PHD2 è stato fermato")
        if not live.get("star_lost"):
            vista = time.monotonic()
        elif time.monotonic() - vista > STELLA_PERSA_S:
            # PHD2 aspetterebbe la stella all'infinito
            raise GuidaErrore(_spiega(live))
        cal = live.get("calibration")
        if isinstance(cal, dict) and cal.get("dir"):
            avviso(f"{DIREZIONI.get(cal['dir'], cal['dir'])}, passo {cal.get('step')}")
        await asyncio.sleep(1)
    raise GuidaErrore(f"non conclusa in {int(timeout // 60)} min")


async def calibra(phd2, *, timeout: float = 600.0, tentativi: int = 3, pausa: float = 15.0,
                  annullata: Abort = lambda: False,
                  avviso: Callable[[str], None] = lambda _m: None) -> None:
    """Rifà la calibrazione, riprovando da capo con una stella nuova se non
    riesce. Alla fine PHD2 sta guidando sul punto sbagliato (vedi sopra): il
    chiamante deve usare aggancia()."""
    for n in range(1, tentativi + 1):
        try:
            await _calibra_una(phd2, timeout, annullata, avviso)
            return
        except (GuidaErrore, Phd2RpcError) as e:
            log.warning("calibrazione %d/%d non riuscita: %s", n, tentativi, errore(e))
            if phd2.state != "connected" or n == tentativi:
                try:
                    await ferma(phd2)       # non resti a cercare la stella
                except Exception:  # noqa: BLE001
                    pass
                raise GuidaErrore(f"calibrazione non riuscita: {errore(e)}") from e
            avviso(f"tentativo {n + 1} di {tentativi}: {errore(e)}")
            for _ in range(int(pausa)):
                _controlla(phd2, annullata)
                await asyncio.sleep(1)


async def aggancia(phd2, *, tentativi: int = 3, pausa: float = 30.0,
                   settle: dict | None = None,
                   annullata: Abort = lambda: False,
                   avviso: Callable[[str], None] = lambda _m: None) -> str:
    """Sceglie una stella, guida e aspetta che l'assestamento sia riuscito.

    Riprova da capo (stella nuova) perché una velatura passa in pochi minuti.
    Ritorna il messaggio di esito, o alza GuidaErrore con il motivo."""
    motivo = ""
    for n in range(1, tentativi + 1):
        if n > 1:
            avviso(f"tentativo {n} di {tentativi}: {motivo}")
            for _ in range(int(pausa)):
                _controlla(phd2, annullata)
                await asyncio.sleep(1)
        settle = settle or assestamento()
        try:
            prima = await comando_guida(phd2, settle=settle)
        except Phd2RpcError as e:
            motivo = errore(e)
            continue
        inizio = time.monotonic()
        limite = float(settle["timeout"]) + 120.0   # più la scelta della stella
        motivo = "PHD2 non ha confermato l'assestamento"
        while time.monotonic() - inizio < limite:
            _controlla(phd2, annullata)
            live = phd2.live
            if int(live.get("settle_seq") or 0) > prima:
                if live.get("settle_ok"):
                    return "guida agganciata" + (f" al tentativo {n}" if n > 1 else "")
                px = live.get("avg_dist")
                if (live.get("app_state") == "Guiding" and not live.get("star_lost")
                        and isinstance(px, (int, float)) and px <= settle["pixels"]):
                    return f"guida attiva (scarto medio {px:.1f} px)"
                motivo = _spiega(live)
                break
            await asyncio.sleep(1)
        log.warning("aggancio %d/%d non riuscito: %s", n, tentativi, motivo)
    try:
        await ferma(phd2)      # non lasciare PHD2 a inseguire una stella persa
    except Exception:  # noqa: BLE001
        pass
    raise GuidaErrore(motivo)


async def prepara(phd2, *, ricalibra: bool, timeout_cal: float = 600.0,
                  tentativi: int = 3, pausa: float = 30.0, settle: dict | None = None,
                  annullata: Abort = lambda: False,
                  avviso: Callable[[str], None] = lambda _m: None) -> str:
    """Calibra se serve (o se richiesto), poi aggancia."""
    if ricalibra or await calibrazione_mancante(phd2):
        avviso("calibrazione")
        await calibra(phd2, timeout=timeout_cal, annullata=annullata, avviso=avviso)
        avviso("")      # l'ultimo passo non resti scritto durante l'aggancio
    return await aggancia(phd2, tentativi=tentativi, pausa=pausa, settle=settle,
                          annullata=annullata, avviso=avviso)


async def calibrazione_mancante(phd2) -> bool:
    """True se PHD2 non ha una calibrazione. Nel dubbio dice di no."""
    await collega(phd2)
    ok = await phd2.call("get_calibrated", timeout=5.0)
    if ok is None:
        ok = phd2.live.get("calibrated", True)
    return ok is False

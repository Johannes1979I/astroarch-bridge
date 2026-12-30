# Astroarch Bridge — Python backend

> **Python daemon that bridges the Android app to KStars/Ekos, INDI and PHD2.**
> Runs on the Raspberry Pi 5 inside AstroArch as a systemd user service.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-blue?style=flat-square&logo=python)](#)
[![Service](https://img.shields.io/badge/systemd-user--service-purple?style=flat-square)](#)

**Author**: Zarletti-Osservatorio Jupiter
**Companion repo (Android app)**: [Johannes1979I/astroarch-interface-app](https://github.com/Johannes1979I/astroarch-interface-app)

---

## What this repo contains

This is the **backend bridge** of Astroarch Interface — a FastAPI +
WebSocket Python daemon that connects to:

- **Ekos** via DBus (`qdbus6`, `dbus-monitor` for signals)
- **INDI server** via raw TCP XML protocol (port 7624) as a *secondary
  client* that does not disturb Ekos
- **PHD2** via its JSON-RPC server (port 4400)
- **KStars userdb** read-only (`~/.local/share/kstars/userdb.sqlite`)
  to inherit the user's optical-train settings

…and exposes the result over HTTPS REST + two WebSockets (one for
state, one for camera frames) for the Android app.

You need **both** the app and this bridge to use the system:

| Repo | What it is | Where it runs |
|---|---|---|
| **astroarch-bridge** *(this one)* | Python daemon | the Raspberry Pi 5 (AstroArch) |
| [**astroarch-interface-app**](https://github.com/Johannes1979I/astroarch-interface-app) | Flutter / Android app | the phone |

---

## Architecture

```
       Android app                 Tailscale (WireGuard)         Raspberry Pi 5 (AstroArch)
   ┌─────────────────┐                                       ┌──────────────────────────────┐
   │                 │ ─────HTTPS / WSS───────────────────► │  astroarch-bridge :8765      │
   │  Astroarch      │                                       │   ├─ REST   /api/*           │
   │  Interface      │ ◄────── live snapshots ──────────── │   ├─ WS     /ws/state        │
   │  (Flutter)      │                                       │   └─ WS     /ws/frames       │
   │                 │                                       │                              │
   │  14 screens     │                                       │   ┌─ INDI client TCP :7624  │
   │  Provider       │                                       │   │  + enableBLOB (parallel │
   │  WebSocket      │                                       │   │    to Ekos, no impact)  │
   │                 │                                       │   ├─ PHD2 client TCP :4400  │
   │                 │                                       │   ├─ Ekos via DBus (qdbus6)│
   │                 │                                       │   ├─ dbus-monitor for      │
   │                 │                                       │   │  Ekos signals (HFR…)   │
   │                 │                                       │   └─ KStars userdb (RO)    │
   └─────────────────┘                                       │                              │
                                                             │  KStars/Ekos (untouched)     │
                                                             │  PHD2 (untouched)            │
                                                             └──────────────────────────────┘
```

**Key design principle**: the bridge is a *non-invasive secondary
client*. It does NOT modify Ekos's UPLOAD_MODE, target coordinates,
save folders, placeholder formats, or any other user-configured
field. It reads them from the canonical sources (DBus, INDI, KStars
userdb) and forwards to the app.

---

## Quick start (AstroArch users)

> Tested on AstroArch (ArchLinux ARM) + Raspberry Pi 5. Setup time: **~5 minutes**.

Install it directly via pacman with `sudo pacman -S astroarch-bridge`

If you want to test it locally and run it/modify be sure to have uv installed, otherwise install it via `sudo pacman -S python-uv` then:

### 1) Clone + install

```bash
ssh astronaut@RPI_IP
git clone https://github.com/Johannes1979I/astroarch-bridge
cd astroarch-bridge
make run-app (or uv run astroarch_bridge)
```

The script:

- copies the bridge to `/home/astronaut/astroarch-bridge/`
- creates and enables the systemd user service
  `astroarch-bridge.service` (auto-starts at boot)
- generates a **random token** saved in `~/.config/astroarch-bridge/token`
- prints the **Tailscale URL**, **LAN URL** and **token** to put in
  the app

### 2) Install Tailscale (if not already)

```bash
sudo pacman -S tailscale
sudo systemctl enable --now tailscaled
sudo tailscale up
```

### 3) Install the Android app

Grab the latest APK from the companion repo:

→ [**astroarch-interface-app/releases**](https://github.com/Johannes1979I/astroarch-interface-app/releases/latest)

### 4) Pair

Open the app → **SCAN QR** (the bridge ships a small desktop widget
that shows the QR on the AstroArch desktop), or **Enter manually**:

- **Host**: Pi's Tailscale IP (`tailscale ip -4`)
- **Port**: `8765`
- **Token**: printed by `install.sh`

---

## Service management

```bash
# Status
systemctl --user status astroarch-bridge

# Live log
journalctl --user -u astroarch-bridge -f

# Restart after upgrade
systemctl --user restart astroarch-bridge

# Upgrade
cd ~/astroarch-bridge
git pull
systemctl --user restart astroarch-bridge
```

The bridge auto-restarts on crash and on Pi reboot.

---

## What the bridge inherits from your Ekos profile

The bridge is read-only on these settings — it preserves what you
have configured in Ekos:

- ✅ **FITS save folder** (Capture → Cartella) — from
  `opticaltrainsettings.fileDirectoryT`
- ✅ **Placeholder format** (Capture → Formato) — from
  `placeholderFormatT`
- ✅ **Optical train ID** — from `~/.config/kstarsrc → CaptureTrainID`
- ✅ **Camera, focuser, filter wheel** — from `Ekos.Focus.camera/.focuser/...`
- ✅ **Target coordinates** — from `Ekos.Align.getTargetCoords` (and
  re-pushed from the app's active target before every solve)
- ✅ **PHD2 server endpoint** at `127.0.0.1:4400`
- ✅ **INDI server endpoint** at `127.0.0.1:7624`

If Ekos already works on your desktop, the bridge works without any
extra configuration.

---

### Condensa: meteo di zona e messa in sicurezza (v0.10–0.11)

- `GET /api/observatory/weather_online`: meteo di zona da Open-Meteo (temperatura,
  umidità, punto di rugiada, rischio condensa, previsione 12 h). Posizione da
  `GEOGRAPHIC_COORD` dei driver INDI.
- `GET /weather/watcher` (solo da localhost, senza token): gli stessi dati in
  formato `chiave=valore` per il driver INDI **Weather Watcher**, così Ekos li
  vede. La chiave `forecast` è il rischio condensa: 0 nessuno, 1 margine < 4 °C,
  2 condensa. Nel driver rendi critico solo *Forecast* con intervallo OK 0..1.
- `ASTROARCH_DEW_SAFETY_ENABLED=true` (spento per default): quando il margine
  temperatura − rugiada scende sotto `ASTROARCH_DEW_ALERT_MARGIN` (2 °C) il
  bridge ferma Scheduler, Capture e guida, parcheggia la montatura e, solo a
  park confermato, chiede la chiusura del tetto (`DOME_PARK`). Se il driver del
  tetto rifiuta, l'app riceve un avviso rosso.

### Sessione completa: observation/run con i moduli Ekos (v0.12)

`POST /api/observation/run` ora usa gli stessi moduli che useresti a mano in Ekos:

- **GOTO**: aspetta che la montatura parta (`Busy`) e arrivi (`Ok`); se è
  parcheggiata o il GOTO non parte, la sessione si ferma con un messaggio chiaro.
- **Centratura**: Ekos Align *Capture & Solve* con azione *Slew to target* sul
  target J2000, con esposizione, binning e tolleranza della scheda Align. Prima
  il bridge risolveva l'ultimo file salvato, spesso vecchio.
- **Autofocus** (`do_autofocus`): Ekos Focus con i parametri della sua GUI
  (`af_engine: "bridge"` per il vecchio autofocus interno).
- **Pose**: stessa strada di `capture/ekos_run`, quindi cartella e nome dei file
  sono quelli scelti in Ekos, con train e dither. La fase fallisce se la coda di
  Ekos resta vuota.

Tempi massimi regolabili: `slew_timeout` (300 s), `align_timeout` (600 s),
`af_timeout` (900 s).

### Sessione guidata: oggetti di stanotte e live stack (v0.13)

- `GET /api/planner/tonight` (`min_alt` 30°, `limit` 15): finestra di buio,
  Luna e i migliori oggetti per categoria (galassie, nebulose, planetarie,
  ammassi, resti di supernova). Per ognuno: ore sopra `min_alt`, altezza
  massima, ora migliore, distanza dalla Luna, quanto riempie il campo del
  sensore, curva di altezza e parametri consigliati (filtro della ruota, posa,
  numero di pose, gain/offset attuali, temperatura se la camera è raffreddata).
  Il catalogo è quello di KStars sul Pi (OpenNGC + Sharpless); posizione e
  ottica vengono da INDI/Ekos e restano in cache, così il piano si prepara
  anche a Ekos spento. Sola lettura.
- **Live stack** (`/api/livestack/status|image|reset|enable`): ogni posa Light
  che Ekos salva viene ridotta, registrata sulla prima (correlazione di fase,
  anche dopo il flip al meridiano), scartata se nuvolosa e mediata. Uno stack
  per oggetto e filtro; l'immagine è un JPEG con stretch automatico. Gira a
  priorità bassa e non tocca i FITS originali.
- `observation/run` accetta `livestack: true` (stack da zero all'avvio delle
  pose) e, se i job hanno `temperatureC`, accende il raffreddamento già
  durante il GOTO (`cool_early`, attivo di default).
- **Partenza programmata** (v0.13.1): `observation/run` con `start_at` (epoch,
  max 24 h) aspetta nella fase `wait_start` (annullabile) e all'orario
  ricontrolla che Ekos non stia già scattando. Il piano segna con `up_now` gli
  oggetti fotografabili subito; `above_from` è l'ora in cui superano
  `min_alt` col buio. Se INDI non ha mai dato la posizione, il piano usa
  quella scelta in KStars (`kstarsrc`, `[Location]`).
- **Reggono il riavvio del bridge** (v0.14.0): il live stack si salva in
  `~/.cache/astroarch-bridge/livestack/` (media float16 + pose per pixel, ogni
  `ASTROARCH_LIVESTACK_SAVE_S` = 600 s e alla chiusura) e si ricarica
  all'avvio; le pose salvate da Ekos mentre il bridge era spento vengono
  impilate appena riparte. Le ultime 10 sessioni di `observation/run` stanno in
  `~/.cache/astroarch-bridge/observation_runs.json`: dopo un riavvio una
  sessione rimasta a metà risulta `failed` con `interrupted: true` e il motivo.
  `GET /api/observation/last` dà la sessione più recente (da qualunque
  client: app, visore), così l'app la ritrova anche se è stata chiusa.
- **Montatura in park** (v0.14.2): `observation/run` toglie il park da sola,
  aspetta la conferma del driver e solo dopo manda il GOTO. Il tetto **non**
  viene controllato: va aperto prima dell'avvio (o della partenza programmata).
  Con `auto_unpark: false` la sessione si ferma come prima.
- **Calibrazione PHD2 e sessioni da chiudere** (v0.14.1): la fase
  `guide_calibrate` cancellava la calibrazione con un parametro che PHD2
  rifiuta (`"Both"` invece di `{"which": "both"}`), così la calibrazione non
  partiva mai; ora parte, e se la guida era rimasta accesa la ferma prima.
  Il client PHD2 chiude subito (con il motivo) le richieste che PHD2 rifiuta
  con id null. `POST /api/observation/{id}/abort` su una sessione già finita
  non la lascia più `aborting` per sempre; `POST /api/observation/{id}/dismiss`
  la toglie da `/last` (l'app non la ripropone) e, se è in corso, la annulla.
- **Guida PHD2 tutta automatica** (v0.14.1, `phd2/guida.py`, usata dalla sessione
  e dalla schermata Guida): apre PHD2 se è chiuso, collega camera e montatura,
  sceglie la stella, calibra se serve, riaggancia una stella nuova dopo la
  calibrazione (altrimenti PHD2 tiene il punto di partenza, a decine di pixel) e
  aspetta un assestamento **riuscito**, con la tolleranza impostata in Ekos.
  Stella persa: riprova fino a 3 volte, poi si ferma e dice perché; non parte
  mai con le pose senza guida.
- **Dati di guida corretti** (v0.14.1): errori e RMS in arcosecondi quando la
  scala è nota (`units`), avanzamento di calibrazione e assestamento, ultimo
  avviso, esito dell'ultimo avvio (`job`). `/api/guide/start` e `/calibrate`
  rispondono subito e lavorano in sottofondo; `/dither` riporta l'esito vero.
  Nuovi: `GET /api/guide/history`, `GET /api/guide/settings`,
  `POST /api/guide/exposure`.
- Ogni oggetto del piano ha la sua **costellazione** (`constellation`:
  sigla IAU e nome italiano, confini IAU via astropy) (v0.13.2).

## API surface

REST endpoints (under `/api/`):

```
system/    snapshot, info, connections, devices, camera_roles,
           simbad, ekos_state, ekos_start, ekos_stop, ekos_toggle,
           qr (pairing QR with Tailscale IP),
           gui_apps_state, launch_kstars, launch_phd2  (v0.2.30+)
mount/     status, goto, park, unpark, abort, track, slew, slew_rate
camera/    status, expose, abort, cooler, gain, offset, binning, ...
focuser/   status, abs, rel, abort, autofocus (iterative bridge),
           ekos_state, ekos_start, ekos_abort, ekos_curve (Ekos native)
filter_wheel/  status, select
guide/     status, start, stop, dither, loop, clear_calibration,
           pause, find_star, calibrate, profile, star_image
align/     status, solve, ekos_full_status, ekos_capture_and_solve,
           ekos_align_set, ekos_align_abort, polar_align/run
capture/   ekos_alive, ekos_run, ekos_status, ekos_abort,
           ekos_clear, ekos_user_settings, preview_esq
notify/    push, recent   (offline alerts from external tools)
observation/  run, status, abort, dismiss, last   (full pre-flight orchestrator)
planner/   tonight   (recommended targets for the night, by category)
livestack/ status, image, reset, enable   (live stack of Ekos lights)
files/     recent, preview, delete, disk_usage
indi/      devices/{dev}/properties, refresh, connect, disconnect
observatory/  status, weather_online, dome/shutter, dust_cap, flat_panel
scheduler/  weather_safe, sky_state, jobs
setup/     profiles, active_drivers
```

WebSockets:

```
/ws/state    JSON snapshots + incremental updates (INDI props, PHD2 live…)
/ws/frames   binary JPEG frames + meta (BLOB intercept from cameras)
```

Auth: every endpoint (except `/healthz`) requires `Authorization:
Bearer <token>`.

---

## Offline notifications

Under a dark sky there is usually no connectivity, so alerting services
that relay through the internet are of no use. Any program running
alongside the bridge can instead send it a plain UDP datagram, which the
bridge republishes on `/ws/state` as a `notification` event — every
client already connected (Android app, browser, tablet) shows it, with
no extra infrastructure and no internet.

```bash
# plain text
echo -n "KStars has stopped." | nc -u -w0 127.0.0.1 5005

# or JSON, for a level and a title
echo -n '{"title":"Weather","message":"clouds incoming","level":"warning"}' \
  | nc -u -w0 127.0.0.1 5005
```

The listener binds to **loopback only** by default, because the normal
sender runs on the same machine as KStars. To receive from another host
on the observing LAN, set `ASTROARCH_NOTIFY_UDP_HOST=0.0.0.0`; bear in
mind that anyone on that network can then post a notification. Set
`ASTROARCH_NOTIFY_UDP_ENABLED=false` to close the socket entirely.

| Env var | Default |
|---|---|
| `ASTROARCH_NOTIFY_UDP_ENABLED` | `true` |
| `ASTROARCH_NOTIFY_UDP_HOST` | `127.0.0.1` |
| `ASTROARCH_NOTIFY_UDP_PORT` | `5005` |

A datagram that is neither valid JSON nor valid UTF-8 is still
delivered, as text, with the undecodable bytes replaced — a malformed
alert is worth more than a silent one, and the listener never dies on
bad input. Note that a plain-text datagram is trusted to be plain text:
whatever a sender puts in it shows up in the app.

Senders that already speak HTTP can use `POST /api/notify` instead,
which takes the same fields and requires the bearer token. The last 50
notifications are kept in memory: they ride along in the WebSocket
snapshot, so a tablet that was asleep still sees what it missed on
reconnect, and `GET /api/notify/recent` returns them on demand.
## Serving a web UI (optional)

The bridge can serve a pre-built web interface from the same origin as
its own API. Point `ASTROARCH_WEB_DIR` at a folder containing an
`index.html` and it is mounted at `/ui`; if the folder is absent
nothing is mounted and the bridge behaves exactly as before. The path
must be absolute — an empty or relative `ASTROARCH_WEB_DIR` is refused
rather than publishing the daemon's working directory.

```bash
ASTROARCH_WEB_DIR=/usr/share/astroarch-bridge/web astroarch-bridge
# then, from any device on the same network:
#   http://astroarch.local:8765/ui/      (or just :8765/, which redirects)
```

Same-origin is the point, not a convenience. A page served over HTTPS
from anywhere else cannot call `http://astroarch.local:8765` at all —
browsers block mixed content with no workaround available to the page.
Serving the UI from the bridge sidesteps that and CORS together, and
needs no certificate, which matters in the field where there is no
internet to obtain or renew one.

**Why `/ui` and not `/`.** A catch-all mount on the root matches every
path before the framework can do anything else, and three things break
as a result — all measured on a running daemon, not guessed:
`/api/system/info/` and `/healthz/` stop redirecting and start 404ing;
a wrong verb on a real endpoint turns from an honest 405 into a 404, so
a live route looks like it does not exist; and a WebSocket to any
unrouted path reaches the static handler, which answers with a 500 and
a traceback in the journal instead of a clean rejection. Under `/ui`
none of that applies, and same-origin still holds.

Inside the mount, unknown paths fall back to `index.html` so that
client-side routes survive a reload — except for paths that look like
files, so a missing `main.dart.js` stays an honest 404 rather than
becoming HTML the browser would report as a baffling syntax error.

⚠️ **The mount carries no authentication.** Every API router requires
the bearer token; this one cannot, because a browser has no way to send
a token when it fetches its own first page. Whatever `ASTROARCH_WEB_DIR`
points at is readable by anyone who can reach port 8765. Point it at a
UI build and at nothing else.

### Pre-loading your bridges into the web UI (optional, v0.13.3)

The app saves its bridges in the browser's localStorage, which is
per-address: the UI served by one Pi does not know your other Pi, and a new
browser knows none. If you want every browser that opens `/ui/` to find
your bridges ready, create `~/.config/astroarch-bridge/web_seed.json` (or
point `ASTROARCH_WEB_SEED_FILE` elsewhere) **on the Pi, never in a repo**:

```json
{"bridges": [
   {"id": "seed_main", "name": "Main scope", "host": "100.64.0.10"},
   {"id": "seed_second", "name": "Second scope", "host": "100.64.0.11", "port": 8765}
 ],
 "active": "seed_main"}
```

The bridge adds a small script to `index.html` that writes this list only
when the browser has no bridges saved, so it never overwrites your own.
`token` per bridge is optional: if missing, this bridge's own token is used.
The file is read at every page load (no restart needed) and app updates
do not remove it. No file, or an invalid one, means nothing changes.

⚠️ With a seed file the token is **in the page**, readable by anyone who can
reach port 8765. Use it only on a private network (e.g. Tailscale).

---

## Tech stack

| | |
|---|---|
| HTTP / WS | FastAPI + uvicorn |
| Async runtime | asyncio |
| Image processing | astropy (FITS, SIMBAD, AltAz, WCS), Pillow, numpy |
| INDI client | custom incremental XML protocol parser |
| Ekos integration | `qdbus6` subprocess calls + `dbus-monitor` for signals |
| PHD2 integration | custom JSON-RPC TCP client |
| Plate solving | `solve-field` (astrometry.net) fallback + `Ekos.Align.captureAndSolve` |
| QR generation | `qrcode[pil]` |
| Service | systemd user unit, auto-restart, journal |
| Auth | bearer token (auto-generated at first start) |

No new dependencies beyond what AstroArch already provides + the
Python packages listed in `requirements.txt`.

---

## Project structure

```
astroarch_bridge/
├── __init__.py
├── __main__.py          — entrypoint (`python -m astroarch_bridge`)
├── app.py               — FastAPI app + lifecycle + WS hubs
├── auth.py              — bearer-token middleware
├── config.py            — pydantic-settings (port, token, paths)
├── deps.py              — DI helpers (Bridge container)
├── state.py             — StateManager (INDI mirror, PHD2 live, frames)
├── indi/                — INDI XML parser + client
├── phd2/                — PHD2 JSON-RPC client
├── images/processor.py  — FITS auto-stretch (PixInsight STF), star/HFR
├── routes/              — REST endpoints (one module per area)
├── ws/                  — WebSocket endpoints + hubs
└── …
deploy/
├── install.sh           — one-command installer
├── astroarch-bridge.service  — systemd user unit
└── PKGBUILD             — optional Arch package recipe
desktop_dashboard/       — small Tk widget for the AstroArch desktop
                          that shows the pairing QR with Tailscale IP
```

---

## Documentation

- 📄 [**User Manual PDF**](AstroarchInterface_Manual.pdf) — full printable guide (covers both app and bridge)
- 🔧 [**DEPLOY.md**](DEPLOY.md) — step-by-step deployment guide

---

## License

[MIT](LICENSE) — feel free to use, modify, distribute. Please keep
attribution to Zarletti-Osservatorio Jupiter.

---

## Team & contributors

This project is built and improved by a small community of astrophotographers.

| | Role | Contributions |
|---|---|---|
| **Gianpaolo Zarletti** (Zarletti-Osservatorio Jupiter) | Creator, lead developer & maintainer | Concept, architecture, app + bridge development |
| **Mattia Procopio** ([MattBlack85](https://github.com/MattBlack85)) | Co-maintainer · packaging & distribution | `uv` migration, Makefile, pacman packaging, PKGBUILD & CI |
| **Stéphane Carlin** ([sc74](https://github.com/sc74)) | Contributor | Multi-user PKGBUILD, broadcast-stream fix, desktop dashboard i18n (FR/ES/DE) |
| **Benoit "Tucniak"** ([BenoitBotton](https://github.com/BenoitBotton)) | Contributor | French app localization, QA & testing on multiple hardware |

Want to help? PRs and ideas are very welcome.

## Credits (third-party)

- **AstroArch** — [github.com/devDucks/astroarch](https://github.com/devDucks/astroarch)
- **KStars / Ekos** — [edu.kde.org/kstars](https://edu.kde.org/kstars/)
- **PHD2** — [openphdguiding.org](https://openphdguiding.org/)
- **astrometry.net** — [astrometry.net](https://astrometry.net/)

🌙 **Clear skies!** — Zarletti-Osservatorio Jupiter & contributors

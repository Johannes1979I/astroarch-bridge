"""Optional: pre-load the bridge list into the web UI served under /ui.

The app keeps its saved bridges in the browser's localStorage, which is
per-origin: the page served by one Pi does not know the other Pi, and a
fresh browser knows neither. When the owner wants it, the bridge can add a
tiny script to index.html that writes a list of bridges into localStorage,
but only when the browser has none saved (it never overwrites a user's own
list).

The list lives in a LOCAL file on the Pi, never in the repository:
`~/.config/astroarch-bridge/web_seed.json` (or ASTROARCH_WEB_SEED_FILE):

    {"bridges": [
        {"id": "seed_eq8",   "name": "EQ8",   "host": "100.x.y.z"},
        {"id": "seed_askar", "name": "Askar", "host": "100.x.y.w", "port": 8765}
     ],
     "active": "seed_eq8"}

`token` per bridge is optional: if missing, this bridge's own token is used
(the usual setup has the same token on every Pi). With no file, nothing
changes. The file is read at every request, so editing it needs no restart.

Security trade-off, by design: with a seed file the token ends up in the
page, readable by anyone who can reach port 8765 (e.g. the Tailscale
network). That is the price of the automatic login, chosen by the owner.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger(__name__)

MARK = "ASTROARCH_BRIDGE_SEED"


def _bridges(raw: dict, own_token: str) -> list[dict]:
    out = []
    for i, b in enumerate(raw.get("bridges") or []):
        if not isinstance(b, dict) or not str(b.get("host") or "").strip():
            raise ValueError(f"bridge #{i + 1} without host")
        port = int(b.get("port", 8765))
        if not 0 < port < 65536:
            raise ValueError(f"bridge #{i + 1}: bad port {port}")
        out.append({
            "id": str(b.get("id") or f"seed_{i + 1}"),
            "name": str(b.get("name") or b["host"]),
            "host": str(b["host"]).strip(),
            "port": port,
            "token": str(b.get("token") or own_token),
            "useHttps": bool(b.get("use_https", False)),
        })
    if not out:
        raise ValueError("no bridges")
    return out


def seed_script(seed_file: Optional[Path], token_fn: Callable[[], str]) -> Optional[str]:
    """The <script> block to add to index.html, or None (no file / invalid)."""
    if seed_file is None:
        return None
    try:
        if not seed_file.is_file():
            return None
        raw = json.loads(seed_file.read_text(encoding="utf-8"))
        bridges = _bridges(raw, token_fn())
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as e:
        log.warning("web seed ignored (%s): %s", seed_file, e)
        return None
    active = str(raw.get("active") or bridges[0]["id"])
    if active not in {b["id"] for b in bridges}:
        active = bridges[0]["id"]
    # shared_preferences_web stores every value JSON-encoded: the list is a
    # JSON string encoded once more, the active id a JSON string.
    data = json.dumps({"list": bridges, "active": active}).replace("</", "<\\/")
    js = ("(function(){try{var d=" + data + ";var k='flutter.bridges_v1';var vuota=true;"
          "try{var a=JSON.parse(JSON.parse(localStorage.getItem(k)));vuota=!Array.isArray(a)||a.length===0;}"
          "catch(e){vuota=true;}"
          "if(vuota){var now=new Date().toISOString();"
          "d.list.forEach(function(b){b.addedAt=now;b.lastUsedAt=null;});"
          "localStorage.setItem(k,JSON.stringify(JSON.stringify(d.list)));"
          "localStorage.setItem('flutter.activeBridgeId',JSON.stringify(d.active));}}catch(e){}})();")
    return f"<!-- {MARK} (local to this bridge) -->\n<script>{js}</script>\n<!-- /{MARK} -->\n"


def inject(html: str, block: str) -> str:
    if MARK in html:
        return html
    i = html.lower().find("</head>")
    return html[:i] + block + html[i:] if i >= 0 else block + html

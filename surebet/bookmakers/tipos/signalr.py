"""SignalR 2 (ASP.NET, protokol 1.5) – minimálny klient `livehub` webu Tipos, len transport WebSocket.

Postup ako jquery.signalR 2.2 na webe: GET negotiate -> WebSocket connect (prvý rámec {"C", "S": 1}) -> GET start
({"Response": "started"}). Rámce servera: {} keepalive (~10 s), {"I", "R"|"E"} výsledok volania, {"C", "M": [...]}
správy hubu, {"T": 1} server žiada nové spojenie, {"D": 1} koniec spojenia. Zdroj: HAR + app.min.js (INTEGRATION.md).
"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any, Callable

import websocket

from . import api

PATH = "/Api/signalr"
HUB = "livehub"
PROTOCOL = "1.5"
WS_BASE = "wss" + api.BASE[len("https"):]
DATA = json.dumps([{"name": HUB}], separators=(",", ":"))
CONNECT_TIMEOUT = 10.0


class HubError(Exception):
    """Spojenie sa nedá ďalej používať (zatvorené, nečitateľný rámec, server žiada nové spojenie)."""


def messages(raw: str | bytes) -> list[tuple]:
    """Jeden rámec -> [("result", I, R, E) | ("push", metóda, argumenty)]; keepalive {} -> []."""
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise HubError(f"nečitateľný rámec: {e}") from e
    if not isinstance(data, dict):
        raise HubError("rámec nie je objekt")
    if data.get("T") == 1 or data.get("D") == 1:
        raise HubError("server ukončil spojenie" if data.get("D") == 1 else "server žiada nové spojenie")
    out: list[tuple] = []
    if "I" in data and "P" not in data:                     # P = priebežný stav dlhého volania (web ho nepoužíva)
        out.append(("result", str(data["I"]), data.get("R"), data.get("E")))
    for m in data.get("M") or ():
        if isinstance(m, dict):
            args = m.get("A")
            out.append(("push", str(m.get("M") or ""), list(args) if isinstance(args, list) else []))
    return out


class Connection:
    """Jedno spojenie; používa ho jediné vlákno. `frames`/`bytes` = prijaté rámce a znaky (prevádzkové počty)."""

    def __init__(self, ws, keepalive: float = 20.0):
        self.ws, self.keepalive = ws, keepalive
        self.frames = self.bytes = 0
        self._next = 0

    def invoke(self, method: str, *args: Any) -> str:
        i = str(self._next)
        self._next += 1
        try:
            self.ws.send(json.dumps({"H": HUB, "M": method, "A": list(args), "I": i}, separators=(",", ":")))
        except (websocket.WebSocketException, OSError) as e:
            raise HubError(f"odoslanie: {type(e).__name__}: {e}") from e
        return i

    def recv(self, timeout: float) -> list[tuple] | None:
        """-> správy jedného rámca, None = do `timeout` nič neprišlo."""
        self.ws.settimeout(timeout)
        try:
            raw = self.ws.recv()
        except websocket.WebSocketTimeoutException:
            return None
        except (websocket.WebSocketException, OSError) as e:
            raise HubError(f"spojenie: {type(e).__name__}: {e}") from e
        if not raw:
            raise HubError("spojenie zatvorené serverom")
        self.frames += 1
        self.bytes += len(raw)
        return messages(raw)

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:                                        # noqa: BLE001 – zatvára sa aj pokazené spojenie
            pass


def _json(r, step: str) -> dict:
    if not r.ok:
        raise api.ApiError(f"signalr {step}: {r.error} {r.status or ''}".strip(), blocked=r.error == "blocked")
    if not isinstance(r.data, dict):
        raise HubError(f"signalr {step}: odpoveď nie je objekt")
    return r.data


def connect(http, ws_factory: Callable[..., Any] = websocket.create_connection) -> Connection:
    """negotiate -> connect -> start cez `http` (PoliteHTTP LIVE pruhu: limity, 401/403 = blokované).

    WebSocket transport proxy nepoužíva. Ak HTTP pruh beží cez nakonfigurovanú proxy, spojenie sa
    odmietne fail-closed ešte pred negotiate: priamy socket mimo schválenej trasy nikdy nevznikne."""
    lane_proxy = getattr(http, "_proxy", None)
    if lane_proxy is not None and getattr(lane_proxy, "enabled", False):
        raise HubError("proxy_transport_unsupported: SignalR WebSocket nepodporuje proxy trasu "
                       "(LIVE detail je vypnutý, žiadne priame spojenie)")
    neg = _json(http.get(PATH + "/negotiate", {"clientProtocol": PROTOCOL, "connectionData": DATA}, "hub"),
                "negotiate")
    token = neg.get("ConnectionToken")
    if not isinstance(token, str) or not token or not neg.get("TryWebSockets"):
        raise HubError("signalr negotiate: bez ConnectionToken alebo bez WebSocket transportu")
    query = {"transport": "webSockets", "clientProtocol": PROTOCOL, "connectionToken": token, "connectionData": DATA}
    try:
        ws = ws_factory(f"{WS_BASE}{PATH}/connect?{urllib.parse.urlencode(query)}", timeout=CONNECT_TIMEOUT)
    except websocket.WebSocketBadStatusException as e:
        status = getattr(e, "status_code", None)
        raise api.ApiError(f"signalr connect: HTTP {status}", blocked=status in (401, 403)) from e
    except (websocket.WebSocketException, OSError) as e:
        raise HubError(f"signalr connect: {type(e).__name__}: {e}") from e
    conn = Connection(ws, float(neg.get("KeepAliveTimeout") or 20.0))
    try:
        ws.settimeout(CONNECT_TIMEOUT)
        first = json.loads(ws.recv() or "null")
        if not isinstance(first, dict) or first.get("S") != 1:
            raise HubError(f"signalr connect: bez inicializačného rámca ({str(first)[:80]})")
        started = _json(http.get(PATH + "/start", query, "hub"), "start")
        if started.get("Response") != "started":
            raise HubError(f"signalr start: {started!r}"[:120])
    except (websocket.WebSocketException, OSError, ValueError) as e:
        conn.close()
        raise HubError(f"signalr connect: {type(e).__name__}: {e}") from e
    except BaseException:
        conn.close()
        raise
    return conn

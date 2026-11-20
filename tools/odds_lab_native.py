"""Krátke diagnostické okná nad existujúcimi adaptérmi, bez scanneru a bez reconnectu."""
from __future__ import annotations

import re
import signal
import threading
import time
from collections import Counter
from dataclasses import replace
from urllib.parse import urlsplit

import requests
import websocket

SECONDS = 300
LIMITS = {
    "fortuna": (1800, {"prematch": 0.25, "live": 0.5}),
    "tipos": (600, {"prematch": 1.0, "live": 1.0}),
    "nike": (300, {"offer": 1.0}),
}


class Window:
    def __init__(self, seconds, max_http, intervals):
        self.end = time.monotonic() + seconds
        self.max_http, self.intervals = max_http, intervals
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.reason = None
        self.starts = Counter()
        self.next_at = dict.fromkeys(intervals, 0.0)
        self.ws = 0

    def cut(self, reason):
        with self.lock:
            if not self.stop.is_set():
                self.reason = reason
                self.stop.set()

    def admit(self, lane):
        while True:
            with self.lock:
                now = time.monotonic()
                if now >= self.end:
                    self.cut("koniec okna")
                if lane is None and self.ws:
                    self.cut("nepovolený druhý WS upgrade")
                if sum(self.starts.values()) >= self.max_http:
                    self.cut("vyčerpaný HTTP rozpočet")
                if self.stop.is_set():
                    raise requests.RequestException(self.reason)
                if lane is None:
                    self.ws += 1
                    return
                delay = self.next_at[lane] - now
                if delay <= 0:
                    self.starts[lane] += 1
                    self.next_at[lane] = now + self.intervals[lane]
                    return
            self.stop.wait(min(delay, max(0, self.end - now)))


def at(u, protocol, host, path):
    return u.scheme == protocol and u.netloc in (host, host + ":443") and re.fullmatch(path, u.path)


def guard_http(window, session, lane, routes, *, allow_404=False):
    send = session.send
    session.trust_env = False

    def check(response, **_kw):
        headers = response.headers
        html = "text/html" in headers.get("Content-Type", "").lower()
        if (response.status_code != 200 and not (allow_404 and response.status_code == 404)
                or html or headers.get("cf-mitigated", "").lower() == "challenge"):
            window.cut(f"HTTP {response.status_code} / odmietnutie obsahu")
            response.close()
            raise requests.RequestException(window.reason)
        return response

    def guarded(request, **kw):
        u = urlsplit(request.url)
        if not any(request.method == method and at(u, "https", host, path) for method, host, path in routes):
            window.cut("HTTP mimo schválených natívnych trás")
            raise requests.RequestException(window.reason)
        window.admit(lane)
        kw["allow_redirects"] = False
        # Requests môže čítať telo na prípravu Response.next aj pri allow_redirects=False.
        hooks = request.hooks["response"]
        hooks.insert(0, check)
        try:
            return send(request, **kw)
        except requests.RequestException as exc:
            window.cut(f"HTTP: {type(exc).__name__}")
            raise
        finally:
            hooks.pop(0)

    session.send = guarded


def guard_ws(window, connect, host, path):
    def guarded(url, **kw):
        if not at(urlsplit(url), "wss", host, path):
            window.cut("WS mimo schválenej natívnej trasy")
            raise requests.RequestException(window.reason)
        window.admit(None)
        kw["redirect_limit"] = 0
        try:
            return connect(url, **kw)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            window.cut(f"WS: {type(exc).__name__}" + (f" HTTP {status}" if status else ""))
            raise
    return guarded


def protect(window, http, lane, routes, *, allow_404=False):
    guard_http(window, http.session, lane, routes, allow_404=allow_404)
    send = http._send

    def checked(*args):
        result = send(*args)
        if not result.ok and not (allow_404 and result.status == 404):
            window.cut(f"HTTP: {result.error}")
        return result

    http._send = checked


def stop_on_close(window, conn, method):
    close = getattr(conn, method)

    def stopped(*args, **kw):
        window.cut("LIVE relácia skončila; bez reconnectu")
        return close(*args, **kw)

    setattr(conn, method, stopped)


def fortuna(window, adapter):
    from surebet.fortuna.api import FortunaHTTP

    live = adapter._live
    idx = r"[a-zA-Z0-9:_-]+"
    structure = rf"/offer/structure/api/v1_0(?:/live)?/(?:sports|sport/{idx}/(?:tournaments|races)|tournament/{idx}/(?:matches|outrights))"
    markets = rf"/offer/markets/api/v1_0/(?:fixtures/markets/overview|fixture/{idx}/markets)"
    routes = (("GET", "api.ifortuna.sk", structure), ("GET", "api.ifortuna.sk", markets))
    for lane, http in (("prematch", adapter._engine.http), ("live", live.http)):
        protect(window, http, lane, routes, allow_404=True)
    info = FortunaHTTP("https://ws-offer.ifortuna.sk", 0.5, lane="live", timeout=5,
                       max_in_flight=1, max_bytes=16 * 1024)
    protect(window, info, "live", (("GET", "ws-offer.ifortuna.sk", "/stomp/info"),))

    def get_info(url):
        result = info.get("/stomp/info?" + urlsplit(url).query, endpoint="info")
        if not isinstance(result.data, dict):
            window.cut("SockJS info: neplatná odpoveď")
        return result

    live.info_fetch = get_info
    connect = guard_ws(window, websocket.create_connection, "ws-offer.ifortuna.sk",
                       r"/stomp/[0-9]+/[a-z0-9]+/websocket")
    live._ws_factory = lambda url: connect(url, timeout=10, suppress_origin=True,
                                          header={"User-Agent": "surebet-scanner (native Python collector)"})
    native_session = live._ws_session

    def one_session():
        try:
            native_session()
        finally:
            window.cut("LIVE relácia skončila; bez reconnectu")

    live._ws_session = one_session


def tipos(window, adapter):
    from surebet.bookmakers.tipos import api, signalr

    host, prefix = "tipkurz.etipos.sk", "/WebServices"
    def route(method, path):
        return method, host, re.escape(prefix + path)

    protect(window, adapter.client.http, "prematch",
            tuple(route("POST", p) for p in (api.INIT, api.CATEGORIES, api.EVENTS, api.EVENT)))
    protect(window, adapter.client.live_http, "live", (
        route("POST", api.INIT), route("POST", api.LIVE),
        route("GET", signalr.PATH + "/negotiate"), route("GET", signalr.PATH + "/start")))
    connect = guard_ws(window, websocket.create_connection, host, prefix + signalr.PATH + "/connect")

    def hub():
        try:
            conn = signalr.connect(adapter.client.live_http, connect)
        except Exception as exc:
            window.cut(f"SignalR: {type(exc).__name__}")
            raise
        stop_on_close(window, conn, "close")
        return conn

    adapter.hub = hub


def nike(window, adapter):
    protect(window, adapter._pre_http.client, "offer", (("GET", "www.nike.sk",
        r"/api-gw/nikeone/v1/(?:init-data/portal|boxes/search/portal|boxes/extended/sport-event-id)"),))
    protect(window, adapter._live_http.client, "offer", (("GET", "push.nike.sk", "/snapshot"),))
    connect = guard_ws(window, websocket.create_connection, "push.nike.sk", "/ws/push")

    def socket_factory():
        ws = connect("wss://push.nike.sk/ws/push", origin=adapter.info.site.rstrip("/"), timeout=5,
                     header=["User-Agent: surebet-scanner (native Niké collector)"])
        stop_on_close(window, ws, "shutdown")
        return ws

    adapter._socket_factory = socket_factory


def run(key, port, *, seconds=SECONDS):
    from surebet.ingestion import runtime, wire
    from surebet.ingestion.contract import Health

    runner = runtime.runner(key)
    limit, intervals = LIMITS[key]
    window = Window(seconds, limit, intervals)
    {"fortuna": fortuna, "tipos": tipos, "nike": nike}[key](window, runner.adapter)
    server = wire.serve(runtime.STORE, host="127.0.0.1", port=port)
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(seconds + 5)
    print(f"{key}: {seconds} s / {limit} HTTP a 1 WS; http://127.0.0.1:{server.server_port}/odds/v1/sources")
    try:
        while not window.stop.is_set() and time.monotonic() < window.end:
            runner.pump()
            runtime.write_status(time.time())
            window.stop.wait(min(0.5, max(0, window.end - time.monotonic())))
        window.cut("koniec okna")
    except KeyboardInterrupt:
        window.cut("prerušené")
    finally:
        window.cut("zastavené")
        print(f"STOP: {window.reason} · HTTP {dict(window.starts)} · WS {window.ws}", flush=True)
        try:
            for batch in runner.adapter.collect():
                runtime.STORE.apply(replace(batch, health=Health(False, "stopped", (window.reason,), 1)))
            runtime.write_status(time.time(), force=True)
        finally:
            server.shutdown()
            server.server_close()
            runner.stop()
            signal.alarm(0)
    return int(window.reason not in {"koniec okna", "prerušené"})

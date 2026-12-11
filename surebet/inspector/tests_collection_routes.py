"""Offline HTTP a UNIX kontrola ovládania zberu, bez systemd."""
from __future__ import annotations

import http.client
import json
import socket
import tempfile
import threading
from pathlib import Path

from .collection_routes import register_collection_routes
from .server import RouteRegistry, make_server


def run():
    with tempfile.TemporaryDirectory(prefix="sb-", dir="/tmp") as directory:
        path = Path(directory) / "ops.sock"
        received = []
        with socket.socket(socket.AF_UNIX) as broker:
            broker.bind(str(path))
            broker.listen(1)

            def serve():
                for _ in range(3):
                    conn, _ = broker.accept()
                    with conn, conn.makefile("rb") as f:
                        data = json.loads(f.readline())
                        received.append(data)
                        conn.sendall(b'[200,{"sources":{"tipsport":{"bookmaker":"TipsportSK","running":null,'
                                     b'"recovery":{"last":{"started":4.0}}}},"ok":true}]\n')

            threading.Thread(target=serve, daemon=True).start()
            routes = RouteRegistry()
            modes = {"TipsportSK/prematch": {"ingesting": False},
                     "TipsportSK/prematch-cdp": {"ingesting": True, "state": "ok", "last_batch": 5.0,
                                                 "collected_at": 4.8, "market_confirmed_at": 3.0}}
            register_collection_routes(routes, str(path), lambda: {"modes": modes})
            with make_server(None, None, port=0, routes=routes) as http:
                threading.Thread(target=http.serve_forever, daemon=True).start()
                port = http.server_address[1]
                origin = f"http://127.0.0.1:{port}"
                valid = {"Origin": origin, "X-Surebet-Operator": "1", "Content-Type": "application/json"}

                def call(method, http_headers, body=None):
                    conn = http_client(port)
                    try:
                        conn.request(method, "/api/collection", body, http_headers)
                        resp = conn.getresponse()
                        return resp.status, json.loads(resp.read())
                    finally:
                        conn.close()

                try:
                    cmd = {"action": "stop_all", "confirm": True}
                    assert call("POST", {}, json.dumps(cmd))[0] == 403
                    assert call("POST", {**valid, "Origin": "https://example.test"}, json.dumps(cmd))[0] == 403
                    assert call("POST", valid, "{} ")[0] == 400
                    assert call("POST", valid, " " * 3000)[0] == 413
                    assert not received
                    code, status = call("GET", {})
                    tipsport = status["sources"]["tipsport"]
                    assert code == 200 and tipsport["running"] is True, status
                    assert tipsport["health"] == {"ingesting": True, "state": "ok", "last_batch": 5.0,
                                                  "collected_at": 4.8, "market_confirmed_at": 3.0}, tipsport
                    # dávka prijatá po obnove (5.0 > 4.0), ale kurzy v nej potvrdené pred obnovou -> nie je dôkaz
                    assert tipsport["recovery"]["verification"] == "pending", tipsport
                    modes["TipsportSK/prematch-cdp"]["market_confirmed_at"] = 4.5
                    tipsport = call("GET", {})[1]["sources"]["tipsport"]
                    # trh potvrdený po obnove (4.5 > 4.0), bez nového STOP -> obnova overená skutočným príjmom
                    assert tipsport["recovery"]["verification"] == "verified", tipsport
                    assert call("POST", valid, json.dumps(cmd))[0] == 200
                    assert received == [{"data": {}}, {"data": {}}, {"data": cmd}]
                finally:
                    http.shutdown()
    print("collection_routes: OK")


def http_client(port):
    return http.client.HTTPConnection("127.0.0.1", port, timeout=5)


if __name__ == "__main__":
    run()

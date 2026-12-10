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
        token = "A" * 32
        received = []
        with socket.socket(socket.AF_UNIX) as broker:
            broker.bind(str(path))
            broker.listen(1)

            def serve():
                for _ in range(2):
                    conn, _ = broker.accept()
                    with conn, conn.makefile("rb") as f:
                        data = json.loads(f.readline())
                        received.append(data)
                        conn.sendall(b'[200,{"sources":{},"ok":true}]\n')

            threading.Thread(target=serve, daemon=True).start()
            routes = RouteRegistry()
            register_collection_routes(routes, str(path), lambda: {})
            with make_server(None, None, port=0, routes=routes) as http:
                threading.Thread(target=http.serve_forever, daemon=True).start()
                port = http.server_address[1]
                origin = f"http://127.0.0.1:{port}"
                auth = {"Authorization": "Bearer " + token}
                valid = {**auth, "Origin": origin, "X-Surebet-Operator": "1", "Content-Type": "application/json"}

                def call(method, http_headers, body=None):
                    conn = http_client(port)
                    try:
                        conn.request(method, "/api/collection", body, http_headers)
                        resp = conn.getresponse()
                        return resp.status, json.loads(resp.read())
                    finally:
                        conn.close()

                try:
                    assert call("GET", {})[0] == 401
                    cmd = {"action": "stop_all", "confirm": True}
                    assert call("POST", auth, json.dumps(cmd))[0] == 403
                    assert call("POST", {**valid, "Origin": "https://example.test"}, json.dumps(cmd))[0] == 403
                    assert call("POST", valid, "{} ")[0] == 400
                    assert call("POST", valid, " " * 3000)[0] == 413
                    assert not received
                    assert call("GET", auth)[0] == 200
                    assert call("POST", valid, json.dumps(cmd))[0] == 200
                    assert received == [{"token": token, "data": {}}, {"token": token, "data": cmd}]
                finally:
                    http.shutdown()
    print("collection_routes: OK")


def http_client(port):
    return http.client.HTTPConnection("127.0.0.1", port, timeout=5)


if __name__ == "__main__":
    run()

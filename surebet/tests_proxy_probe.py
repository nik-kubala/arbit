"""Transport tests use socket pairs only; no external DNS or upstream connections."""
import base64
import json
import socket
import ssl
import sys
import threading
import unittest
from unittest.mock import patch

from surebet import proxy_probe as pp


class ProbeTests(unittest.TestCase):
    route = dict(scheme="http", host="marker.invalid", port=8080, username="u@%", password="a:b /%")

    def exchange(self, reply, **changes):
        client, server = socket.socketpair()
        with server:
            server.settimeout(1)
            server.sendall(reply)
            server.shutdown(socket.SHUT_WR)
            with patch.object(pp, "_connect", return_value=client):
                result = pp.probe(dict(self.route, **changes), 1)
            self.redacted(result)
            return result, server.recv(4096)

    def redacted(self, result):
        for val in ("marker", "u@%", "a:b", "Basic", "secret"):
            self.assertNotIn(val, json.dumps(result))

    def test_http_connect_authenticated_and_status(self):
        for status, code in ((200, None), (407, "proxy_auth_required_407"), (403, "proxy_denied_403"),
                             (502, "proxy_connect_rejected"), (204, "proxy_connect_rejected")):
            result, request = self.exchange(f"HTTP/1.1 {status} secret\r\n\r\n".encode())
            self.assertTrue(request.startswith(b"CONNECT example.com:443 HTTP/1.1\r\n"))
            self.assertIn(b"Proxy-Authorization: Basic " + base64.b64encode(b"u@%:a:b /%"), request)
            self.assertEqual(result["error"], code)
            self.assertEqual(result["ok"], code is None)
        self.assertFalse(self.exchange(b"HTTP/1.1 200 OK\r\n")[0]["ok"])

    def test_https_verifies_before_auth(self):
        with patch.object(ssl.SSLContext, "wrap_socket", side_effect=ssl.SSLError("secret")) as wrap:
            result, sent = self.exchange(b"", scheme="https")
            self.assertEqual(wrap.call_args.kwargs["server_hostname"], self.route["host"])
            self.assertEqual(sent, b"")
            self.assertEqual(result["error"], "proxy_tls_error")

    def test_socks_auth_and_remote_dns(self):
        reply = b"\x05\x02\x01\x00\x05\x00\x00\x01" + bytes(6)
        result, request = self.exchange(reply, scheme="socks5")
        self.assertTrue(result["ok"])
        self.assertEqual(request, b"\x05\x01\x02\x01\x03u@%\x06a:b /%\x05\x01\x00\x03\x0bexample.com\x01\xbb")
        for msg in (b"\x05\x02\x01\x01", b"\x05\xff", b"\x05\x00"):
            self.assertEqual(self.exchange(msg, scheme="socks5h")[0]["error"], "socks5_auth_failed")
        with patch.dict(sys.modules, {"socks": None}), patch.object(socket, "getaddrinfo") as dns:
            result = pp.probe(dict(self.route, scheme="socks5"), 1)
            self.assertEqual(result["error"], "socks5_unavailable_install_pysocks")
            dns.assert_not_called()

    def test_classification_and_no_direct(self):
        for exc, code in ((socket.gaierror("secret"), "proxy_dns_error"),
                          (ConnectionRefusedError("secret"), "proxy_tcp_unreachable"),
                          (TimeoutError("secret"), "proxy_timeout")):
            with patch.object(pp, "_connect", side_effect=exc) as dial:
                result = pp.probe(self.route, 1)
                self.assertEqual(dial.call_count, 1)
                self.assertEqual(result["error"], code)
                self.redacted(result)
        with patch.object(socket, "socket") as sock:
            answers = [(2, 1, 6, "", (ip, 8080)) for ip in ("1.1.1.1", "127.0.0.1")]
            with patch.object(socket, "getaddrinfo", return_value=answers):
                self.assertEqual(pp.probe(self.route, 1)["error"], "proxy_address_denied")
                self.assertFalse(pp.probe(dict(self.route, scheme="direct"), 1)["ok"])
            sock.assert_not_called()

    def test_inspector_socket_failure_and_safe_response(self):
        from surebet.ingestion.transport.proxy import ResolvedProxy
        spec = ResolvedProxy("monacobet", True, "http", self.route["host"], 8080, "u@%", "a:b /%")
        with patch.object(socket.socket, "connect", side_effect=FileNotFoundError("secret")), \
                patch.object(pp, "probe") as dial:
            self.assertEqual(pp.inspector_probe(spec, 1)["error"], "proxy_service_unavailable")
            dial.assert_not_called()
        client, server = socket.socketpair()
        with client, server, patch.object(pp, "_inspector_peer", return_value=True), \
                patch.object(pp, "probe", return_value={"ok": False, "error": "proxy_timeout", "raw": "secret"}) as probe:
            task = threading.Thread(target=pp.serve, args=(server,))
            task.start()
            with patch.object(pp, "_service_socket", return_value=client):
                out = pp.inspector_probe(spec, 1)
            task.join(2)
            self.assertFalse(task.is_alive())
            self.assertEqual(probe.call_args.args[0], self.route)
            self.assertEqual(out["error"], "proxy_timeout")
            self.redacted(out)

    def test_central_config_diagnostics_are_redacted_too(self):
        from surebet import bookmaker_config as config
        for mode in ("http", "https", "socks5"):
            spec = config._parse_proxy(dict(mode=mode, host=self.route["host"], port=8080,
                                            credentials_ref="secret", telemetry_label="marker"), "fixture")
            self.redacted([repr(spec), spec.redacted_dict()])
            self.assertEqual(spec.redacted_dict()["mode"], mode)

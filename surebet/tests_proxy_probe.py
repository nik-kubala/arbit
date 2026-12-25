"""Transport tests use socket pairs only; no external DNS or upstream connections."""
import base64
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock

from surebet import proxy_probe as pp


class ProbeTests(unittest.TestCase):
    route = dict(scheme="http", host="marker.invalid", port=8080, username="u@%", password="a:b /%")

    def exchange(self, reply, *, verify_target=False, **changes):
        client, server = socket.socketpair()
        with client, server:
            server.settimeout(1)
            server.sendall(reply)
            server.shutdown(socket.SHUT_WR)
            with patch.object(pp, "_connect", return_value=client), \
                    patch.object(pp, "_verify_target", wraps=pp._verify_target if verify_target else None):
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

    def test_collector_basic_auth_matches_requests_and_chrome_uses_utf8(self):
        from requests.adapters import HTTPAdapter
        from surebet.ingestion.transport import proxy
        spec = proxy.ResolvedProxy("nike", True, "http", "marker.invalid", 8080, "á", "é")
        expected = HTTPAdapter().proxy_headers(spec.proxy_url())["Proxy-Authorization"].encode("ascii")
        client, peer = socket.socketpair()
        with peer, patch.object(pp, "_connect", return_value=client), patch.object(pp, "_verify_target"):
            peer.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            self.assertTrue(proxy.test_proxy_connection(spec)["ok"])
            self.assertIn(b"Proxy-Authorization: " + expected, peer.recv(4096))
        _, request = self.exchange(b"HTTP/1.1 200 OK\r\n\r\n", username="á", password="é")
        self.assertIn(b"Basic " + base64.b64encode("á:é".encode()), request)

    def test_invalid_collector_credentials_fail_before_dial(self):
        with patch.object(pp, "_connect") as dial:
            for scheme in ("http", "https"):
                for field in ("username", "password"):
                    result = pp.probe(dict(self.route, scheme=scheme, **{field: "secret€"}), collector=True)
                    self.assertEqual(result["error"], "proxy_credentials_invalid")
                    self.redacted(result)
            dial.assert_not_called()

    def test_service_expired_deadline_and_max_budget(self):
        for delta in (-1, 10 * pp.TIMEOUT):
            client, server = socket.socketpair()
            with client, server, patch.object(pp, "_inspector_peer", return_value=True), \
                    patch.object(pp, "probe", return_value={"ok": True}) as dial:
                client.settimeout(1)
                frame = {"route": self.route, "deadline": time.monotonic() + delta}
                client.sendall(json.dumps(frame).encode() + b"\n")
                pp.serve(server)
                if delta < 0:
                    dial.assert_not_called()
                    self.assertEqual(client.recv(128), b"proxy_timeout\n")
                else:
                    dial.assert_called_once_with(self.route, pp.TIMEOUT, collector=True)
                    self.assertEqual(client.recv(128), b"connected\n")

    def test_false_connect_success_does_not_authorize_resume(self):
        for reply in (b"HTTP/1.1 200 OK\r\n\r\n<html>secret</html>",
                      b"HTTP/1.1 200 OK\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nfail"):
            result, _ = self.exchange(reply, verify_target=True)
            self.assertFalse(result["ok"])
        with patch.object(ssl.SSLObject, "do_handshake", side_effect=ssl.SSLCertVerificationError("secret")):
            result, _ = self.exchange(b"HTTP/1.1 200 OK\r\n\r\n", verify_target=True)
            self.assertEqual(result["error"], "proxy_target_tls_error")

    def test_local_connect_and_verified_target_handshake(self):
        with tempfile.TemporaryDirectory() as root:
            pem = str(Path(root) / "fixture.pem")
            key = str(Path(root) / "fixture.key")
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=example.com", "-addext", "subjectAltName=DNS:example.com",
                            "-keyout", key, "-out", pem], capture_output=True, check=True)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.num_tickets = 0
            ctx.load_cert_chain(pem, key)
            client, peer = socket.socketpair()
            peer.settimeout(2)
            verified = threading.Event()
            def upstream():
                with peer:
                    if not peer.recv(4096).startswith(b"CONNECT example.com:443 "):
                        return
                    peer.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                    with ctx.wrap_socket(peer, server_side=True):
                        verified.set()
            task = threading.Thread(target=upstream)
            task.start()
            with patch.dict(os.environ, SSL_CERT_FILE=pem), patch.object(pp, "_connect", return_value=client):
                result = pp.probe(self.route, 2)
            task.join(3)
            self.assertTrue(result["ok"])
            self.assertTrue(verified.is_set())

    def test_dns_deadline_and_private_answers(self):
        release = threading.Event()
        def delayed(*args, **kwargs):
            release.wait(1)
            raise socket.gaierror
        try:
            with patch.object(socket, "getaddrinfo", side_effect=delayed):
                start = time.monotonic()
                err = pp.probe(self.route, 0.05)["error"]
                self.assertLess(time.monotonic() - start, .6)
                self.assertEqual(err, "proxy_timeout")
        finally:
            release.set()
        with patch.object(socket, "getaddrinfo", return_value=[(10, 1, 6, "", ("fec0::1", 8080))]), \
                patch.object(socket, "socket") as dial:
            self.assertEqual(pp.probe(self.route, 1)["error"], "proxy_address_denied")
            dial.assert_not_called()

    def test_wrong_service_identity_and_bad_frame_never_dial(self):
        import struct
        peer = Mock()
        peer.getsockopt.return_value = struct.pack("3i", 123, 123, 123)
        with patch.object(socket, "SO_PEERCRED", 17, create=True), \
                patch("pwd.getpwnam") as user, patch("pathlib.Path.read_text") as text:
            user.return_value.pw_uid = 124
            self.assertFalse(pp._inspector_peer(peer))
            user.return_value.pw_uid = 123
            text.return_value = "0::/system.slice/other.service"
            self.assertFalse(pp._inspector_peer(peer))
            text.return_value = "0::/system.slice/surebet-server-inspector.service"
            self.assertTrue(pp._inspector_peer(peer))
            text.side_effect = PermissionError
            with patch.object(pp, "probe") as dial:
                pp.serve(peer)
                dial.assert_not_called()
        client, server = socket.socketpair()
        with client, server, patch.object(pp, "_inspector_peer", return_value=True), \
                patch.object(pp, "probe") as dial:
            client.sendall(b'{"target":"secret"}\n')
            pp.serve(server)
            dial.assert_not_called()

    @patch.dict(sys.modules, {"socks": Mock()})
    def test_socks_auth_and_remote_dns(self):
        reply = b"\x05\x02\x01\x00\x05\x00\x00\x01" + bytes(6)
        result, request = self.exchange(reply, scheme="socks5")
        self.assertTrue(result["ok"])
        self.assertEqual(request, b"\x05\x01\x02\x01\x03u@%\x06a:b /%\x05\x01\x00\x03\x0bexample.com\x01\xbb")
        for msg in (b"\x05\x02\x01\x01", b"\x05\xff", b"\x05\x00"):
            self.assertEqual(self.exchange(msg, scheme="socks5h")[0]["error"], "socks5_auth_failed")

    def test_missing_socks_driver_fails_before_dns(self):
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
        for name in ("port", "connect_timeout_sec", "pool_maxsize"):
            raw = dict(mode="http", host=self.route["host"], port=8080)
            raw[name] = "secret"
            with self.assertRaises(config.ConfigError) as err:
                config._parse_proxy(raw, "fixture")
            self.redacted(str(err.exception))

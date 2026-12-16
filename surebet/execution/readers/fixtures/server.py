"""Local multi-port HTTP fixture server & portable Chromium launcher helper.

Binds strictly to ``127.0.0.1:0`` across TWO independent ``ThreadingHTTPServer``
instances so MonacoBetSK's DualSoft sportsbook iframe is served from a genuine
cross-origin ``http://127.0.0.1:<iframe_port>`` origin inside real Chromium.

Zero external network requests, zero CDN dependencies, and zero mutating HTTP
handlers (only ``GET`` and ``HEAD`` are served).
"""
from __future__ import annotations

import os
import shutil
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import bookmaker_pages, gate_pages
from .gate_pages import GateResponseSpec

DEFAULT_CHROMIUM_ARGS: tuple[str, ...] = (
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
    "--disable-background-networking",
    "--disable-default-apps",
    "--disable-sync",
    "--metrics-recording-only",
)


def resolve_chromium_binary() -> str | None:
    """Return an explicit Chrome/Chromium binary path if available on macOS/Linux."""
    candidates: list[str | None] = [
        os.environ.get("PHASE_B_CHROME_BIN"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    return None


def launch_headless_chromium(playwright_obj: Any, *, extra_args: tuple[str, ...] = ()) -> Any:
    """Launch real headless Chromium portably across macOS and Linux (proxmox2).

    Priority order:
    1. ``PHASE_B_CHROME_BIN`` env var (if pointing to a real executable)
    2. ``channel="chrome"``
    3. ``/Applications/Google Chrome.app/Contents/MacOS/Google Chrome``
    4. ``/usr/bin/google-chrome`` / ``/usr/bin/chromium`` / ``/usr/bin/chromium-browser``
    5. Default Playwright bundled ``p.chromium.launch(headless=True)``
    """
    args = list(DEFAULT_CHROMIUM_ARGS) + list(extra_args)
    attempts: list[dict[str, Any]] = []

    env_bin = os.environ.get("PHASE_B_CHROME_BIN")
    if env_bin and Path(env_bin).is_file():
        attempts.append({"executable_path": env_bin, "headless": True, "args": args})

    attempts.append({"channel": "chrome", "headless": True, "args": args})

    for path_candidate in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ):
        if path_candidate and Path(path_candidate).is_file():
            attempts.append({"executable_path": path_candidate, "headless": True, "args": args})

    attempts.append({"headless": True, "args": args})

    errors: list[str] = []
    seen: set[tuple[str | None, str | None]] = set()
    for kwargs in attempts:
        key = (kwargs.get("channel"), kwargs.get("executable_path"))
        if key in seen:
            continue
        seen.add(key)
        try:
            return playwright_obj.chromium.launch(**kwargs)
        except Exception as exc:  # pragma: no cover - fallback loop across OSes
            errors.append(f"{key}: {exc}")
    raise RuntimeError("Failed to launch headless Chromium: " + "; ".join(errors))


class _PortServer:
    """Single ``ThreadingHTTPServer`` strictly bound to ``127.0.0.1:0``."""

    def __init__(self, name: str, router: Any) -> None:
        self.name = name
        self._router = router
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []

        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                owner._serve(self, send_body=True)

            def do_HEAD(self) -> None:
                owner._serve(self, send_body=False)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port: int = int(self._httpd.server_address[1])
        self.origin: str = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name=f"phaseb-fixture-{name}",
        )
        self._thread.start()

    def _serve(self, handler: BaseHTTPRequestHandler, *, send_body: bool) -> None:
        parsed = urlsplit(handler.path)
        spec: GateResponseSpec = self._router(parsed.path)
        payload = spec.body.encode("utf-8")
        with self._lock:
            self.requests.append(
                {
                    "method": handler.command,
                    "path": handler.path,
                    "status": spec.status,
                }
            )
        handler.send_response(spec.status)
        handler.send_header("Content-Type", spec.content_type)
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "no-store")
        for key, value in spec.headers:
            handler.send_header(key, value)
        handler.end_headers()
        if send_body:
            handler.wfile.write(payload)

    def clear_requests(self) -> None:
        with self._lock:
            self.requests.clear()

    def snapshot_requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.requests)

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class LocalFixtureServer:
    """Multi-port local HTTP fixture cluster for all 7 bookmakers + access gates.

    Starts two localhost servers:
    - ``main_origin`` (``http://127.0.0.1:<main_port>``): all 7 bookmaker pages
      and WAF/CAPTCHA/login/HTTP gate endpoints.
    - ``iframe_origin`` (``http://127.0.0.1:<iframe_port>``): distinct port
      serving the MonacoBetSK DualSoft cross-origin sportsbook iframe.
    """

    def __init__(self) -> None:
        self._iframe_server = _PortServer("monaco-iframe", self._route_iframe)
        self._main_server = _PortServer("main", self._route_main)

    @property
    def main_port(self) -> int:
        return self._main_server.port

    @property
    def iframe_port(self) -> int:
        return self._iframe_server.port

    @property
    def main_origin(self) -> str:
        return self._main_server.origin

    @property
    def iframe_origin(self) -> str:
        return self._iframe_server.origin

    def url(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.main_origin}{path}"

    def iframe_url(self, path: str = "/sportsbook") -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.iframe_origin}{path}"

    def clear_requests(self) -> None:
        self._main_server.clear_requests()
        self._iframe_server.clear_requests()

    def all_requests(self) -> list[dict[str, Any]]:
        return self._main_server.snapshot_requests() + self._iframe_server.snapshot_requests()

    def close(self) -> None:
        self._main_server.close()
        self._iframe_server.close()

    def __enter__(self) -> "LocalFixtureServer":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ok(self, html_doc: str) -> GateResponseSpec:
        return GateResponseSpec(status=200, headers=(), body=html_doc)

    def _route_iframe(self, path: str) -> GateResponseSpec:
        if path == "/sportsbook":
            return self._ok(bookmaker_pages.monacobet_iframe_sportsbook_page())
        if path == "/blocked-sportsbook":
            return gate_pages.blocked_child_iframe_response()
        return GateResponseSpec(status=404, headers=(), body="Not found", content_type="text/plain; charset=utf-8")

    def _route_main(self, path: str) -> GateResponseSpec:
        # Local stubs for challenge/captcha iframes (zero external network traffic)
        if path.startswith("/stub/"):
            return gate_pages.local_iframe_stub(path)

        # Bookmaker pages
        if path == "/fortuna/active":
            return self._ok(bookmaker_pages.fortuna_active_page())
        if path == "/fortuna/empty":
            return self._ok(bookmaker_pages.fortuna_empty_page())
        if path == "/fortuna/cancelled-dual-proof":
            return self._ok(bookmaker_pages.fortuna_cancelled_dual_proof_page())
        if path == "/fortuna/substring-collision":
            return self._ok(bookmaker_pages.fortuna_substring_collision_page())
        if path == "/fortuna/dynamic-stake":
            return self._ok(bookmaker_pages.fortuna_dynamic_js_stake_page())
        if path == "/fortuna/multi-ticket-storno":
            return self._ok(bookmaker_pages.fortuna_multi_ticket_storno_page())
        if path == "/fortuna/blocked-child-iframe":
            return self._ok(
                bookmaker_pages.fortuna_with_blocked_child_iframe_page("/gate/blocked-child-frame")
            )

        if path == "/nike/active":
            return self._ok(bookmaker_pages.nike_active_page())
        if path == "/nike/empty":
            return self._ok(bookmaker_pages.nike_empty_page())
        if path == "/nike/cancelled-dual-proof":
            return self._ok(bookmaker_pages.nike_cancelled_dual_proof_page())

        if path == "/tipos/active-cap":
            return self._ok(bookmaker_pages.tipos_active_cap_page(cap_text="20 € -> 4 €"))
        if path == "/tipos/active-cap-slovak":
            return self._ok(
                bookmaker_pages.tipos_active_cap_page(
                    cap_text="Maximálny vklad znížený: 20,00 € → 4,00 €"
                )
            )
        if path == "/tipos/receipt-rejected":
            return self._ok(bookmaker_pages.tipos_receipt_variant_page("rejected"))
        if path == "/tipos/receipt-void":
            return self._ok(bookmaker_pages.tipos_receipt_variant_page("void"))
        if path == "/tipos/receipt-settled":
            return self._ok(bookmaker_pages.tipos_receipt_variant_page("settled"))

        if path == "/synottip/active":
            return self._ok(bookmaker_pages.synottip_active_page())
        if path == "/synottip/public-header-login":
            return self._ok(bookmaker_pages.synottip_public_header_login_page(active_betslip=False))
        if path == "/synottip/active-header-login":
            return self._ok(bookmaker_pages.synottip_public_header_login_page(active_betslip=True))
        if path == "/synottip/topbar-login":
            return self._ok(bookmaker_pages.synottip_topbar_div_login_page())
        if path == "/synottip/public-landing-header-login":
            return self._ok(bookmaker_pages.synottip_public_landing_header_login_no_betslip_page())
        if path == "/synottip/div-bar-sportsbook-offer":
            return self._ok(bookmaker_pages.synottip_div_bar_sportsbook_no_betslip_page())
        if path == "/synottip/header-login-with-captcha":
            return gate_pages.synottip_header_login_with_captcha_gate()
        if path == "/synottip/header-login-with-challenge":
            return gate_pages.synottip_header_login_with_challenge_gate()

        if path == "/tipsport/active":
            return self._ok(bookmaker_pages.tipsport_active_page())

        if path == "/stake/active-open":
            return self._ok(bookmaker_pages.stake_active_page(receipt_status="open"))
        if path == "/stake/active-settled":
            return self._ok(bookmaker_pages.stake_active_page(receipt_status="settled"))

        if path in ("/monacobet/kurzy", "/kurzy"):
            return self._ok(bookmaker_pages.monacobet_outer_page(self.iframe_url("/sportsbook")))
        if path == "/monacobet/kurzy-ambiguous":
            return self._ok(
                bookmaker_pages.monacobet_outer_page(
                    self.iframe_url("/sportsbook"),
                    duplicate_iframe=True,
                )
            )
        if path == "/monacobet/kurzy-empty":
            return self._ok(
                bookmaker_pages.monacobet_outer_page(
                    self.iframe_url("/sportsbook"),
                    omit_iframe=True,
                )
            )
        if path == "/monacobet/kurzy-blocked-iframe":
            return self._ok(
                bookmaker_pages.monacobet_outer_page(
                    self.iframe_url("/blocked-sportsbook"),
                )
            )

        # Fail-closed WAF / CAPTCHA / login / HTTP gates
        if path == "/gate/cloudflare":
            return gate_pages.cloudflare_challenge_gate()
        if path == "/gate/turnstile":
            return gate_pages.turnstile_captcha_gate()
        if path == "/gate/recaptcha":
            return gate_pages.recaptcha_captcha_gate()
        if path in ("/gate/login-wall", "/login", "/sk/prihlasenie"):
            return gate_pages.login_wall_gate()
        if path == "/gate/login-wall-plain":
            return gate_pages.plain_login_wall_gate()
        if path == "/gate/login-wall-bare-div":
            return gate_pages.bare_div_login_wall_gate()
        if path == "/gate/login-modal-over-content":
            return gate_pages.login_modal_over_content_gate()
        if path == "/gate/redirect-login":
            return gate_pages.redirect_to_login_gate("/login")
        if path == "/gate/redirect-prihlasenie":
            return gate_pages.redirect_to_login_gate("/sk/prihlasenie")
        if path in ("/gate/maintenance", "/sk/udrzba"):
            return gate_pages.maintenance_gate(status=200)
        if path == "/gate/maintenance-503":
            return gate_pages.maintenance_gate(status=503)
        if path == "/gate/redirect-maintenance":
            return gate_pages.redirect_to_login_gate("/sk/udrzba")
        if path == "/gate/geo-block":
            return gate_pages.geo_block_gate(status=200)
        if path == "/gate/451":
            return gate_pages.geo_block_gate(status=451)
        if path == "/gate/blocked-child-frame":
            return gate_pages.blocked_child_iframe_response()
        if path == "/gate/login-self-certifying":
            return gate_pages.self_certifying_content_login_wall_gate()
        if path == "/gate/login-non-aria-modal":
            return gate_pages.non_aria_modal_login_over_betslip_gate(wrapper_class="modal")
        if path == "/gate/login-cdk-overlay":
            return gate_pages.non_aria_modal_login_over_betslip_gate(wrapper_class="cdk-overlay-container")
        if path == "/gate/login-custom-overlay":
            return gate_pages.non_aria_modal_login_over_betslip_gate(wrapper_class="custom-gate-box")
        if path == "/gate/login-copy-no-pw":
            return gate_pages.login_copy_only_gate(include_header_and_betslip=False)
        if path == "/gate/login-copy-with-header-betslip":
            return gate_pages.login_copy_only_gate(include_header_and_betslip=True)
        if path == "/gate/monacobet-unrelated-iframe-login":
            return gate_pages.monacobet_unrelated_iframe_login_wall_gate()
        if path == "/gate/neterror-dom":
            return gate_pages.neterror_dom_fallback_gate()
        if path == "/gate/429":
            return gate_pages.http_429_rate_limit_gate("60")
        if path == "/gate/407":
            return gate_pages.http_407_proxy_auth_gate()
        if path == "/gate/403":
            return gate_pages.http_403_access_denied_gate()
        if path == "/gate/401":
            return gate_pages.http_401_unauthorized_gate()
        if path == "/gate/500":
            return gate_pages.http_500_internal_error_gate()
        if path == "/gate/404":
            return gate_pages.http_404_not_found_gate()

        return GateResponseSpec(status=404, headers=(), body="Not found", content_type="text/plain; charset=utf-8")


class LocalMock407ProxyServer:
    """Minimal loopback-only HTTP proxy returning ``407 Proxy Authentication Required``.

    Used for offline P1 #2 tests proving ``tools.prefill_proxy.relay`` +
    ``surebet.execution.readers.cli`` fail closed when an upstream proxy rejects
    credentials (never returning ``rc=0`` or ``betslip.is_empty=True`` on
    ``chrome-error://``).
    """

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.request_count: int = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.1)
        self.port: int = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(
            target=self._serve_loop,
            daemon=True,
            name="phaseb-mock-407-proxy",
        )
        self._thread.start()

    def _serve_loop(self) -> None:
        response = (
            b"HTTP/1.1 407 Proxy Authentication Required\r\n"
            b'Proxy-Authenticate: Basic realm="offline-mock-proxy"\r\n'
            b"Content-Length: 0\r\n"
            b"Connection: close\r\n"
            b"\r\n"
        )
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(2.0)
                buf = b""
                while b"\r\n\r\n" not in buf and len(buf) < 16384:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                if buf:
                    with self._lock:
                        self.request_count += 1
                    conn.sendall(response)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def __enter__(self) -> "LocalMock407ProxyServer":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

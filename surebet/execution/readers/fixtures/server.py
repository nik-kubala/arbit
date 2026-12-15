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

        # Fail-closed WAF / CAPTCHA / login / HTTP gates
        if path == "/gate/cloudflare":
            return gate_pages.cloudflare_challenge_gate()
        if path == "/gate/turnstile":
            return gate_pages.turnstile_captcha_gate()
        if path == "/gate/recaptcha":
            return gate_pages.recaptcha_captcha_gate()
        if path in ("/gate/login-wall", "/login"):
            return gate_pages.login_wall_gate()
        if path == "/gate/redirect-login":
            return gate_pages.redirect_to_login_gate("/login")
        if path == "/gate/429":
            return gate_pages.http_429_rate_limit_gate("60")
        if path == "/gate/407":
            return gate_pages.http_407_proxy_auth_gate()
        if path == "/gate/403":
            return gate_pages.http_403_access_denied_gate()
        if path == "/gate/401":
            return gate_pages.http_401_unauthorized_gate()

        return GateResponseSpec(status=404, headers=(), body="Not found", content_type="text/plain; charset=utf-8")

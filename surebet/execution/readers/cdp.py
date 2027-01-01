"""Pure-stdlib Python 3.11+ strictly READ-ONLY Chrome DevTools Protocol (CDP) client.

Designed for zero-dependency execution on ``proxmox2`` (Debian 13 ``/usr/bin/python3`` +
``/usr/bin/chromium``, ZERO pip/apt installs required) and macOS Google Chrome.

Hard architectural guarantee:
- Runtime CDP method allowlist (``ALLOWED_READONLY_CDP_METHODS``) blocks every input,
  script evaluation, DOM mutation, cookie write, or request interception command fail-closed.
- Exposes a Playwright-compatible read-only ``Page`` / ``Frame`` / ``Locator`` interface
  (``.url``, ``.title()``, ``.frames``, ``.main_frame``, ``.locator()``, ``.screenshot()``)
  including full cross-origin OOPIF iframe inspection via ``Target.attachToTarget``.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import html.parser
import json
import os
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from ...chrome_flags import chrome_keychain_args
from ...session_balance import MAX_SESSION_NODES, cdp_session_attributes
from .models import ReadOnlyLockViolationError, sanitize_text

# Strictly read-only CDP command allowlist (enforced at runtime before any frame is sent).
ALLOWED_READONLY_CDP_METHODS: frozenset[str] = frozenset(
    {
        "Browser.getVersion",
        "Browser.close",
        "Target.getTargets",
        "Target.createTarget",
        "Target.attachToTarget",
        "Target.detachFromTarget",
        "Target.closeTarget",
        "Target.setAutoAttach",
        "Page.enable",
        "Page.navigate",
        "Page.getFrameTree",
        "Page.captureScreenshot",
        "Network.enable",
        "DOM.enable",
        "DOM.getDocument",
        "DOM.querySelector",
        "DOM.querySelectorAll",
        "DOM.getOuterHTML",
        "DOM.getAttributes",
        "DOM.getBoxModel",
        "DOM.describeNode",
        "DOMSnapshot.captureSnapshot",
        "CSS.enable",
        "CSS.getComputedStyleForNode",
        "CSS.getMatchedStylesForNode",
    }
)

DEFAULT_CDP_PORT: int = 9299

# Reserved production Chromium CDP ports on proxmox2 (must NEVER be touched or attached to).
RESERVED_CDP_PORTS: frozenset[int] = frozenset({9222, 9223})

DEFAULT_CHROME_CANDIDATES: tuple[str, ...] = (
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)

_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_URL_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_LOGGED_OUT_JS_DIALOG_RE = re.compile(
    r"odhl[aá]s|vypr[sš]|platnos[tť]\s+prihl[aá]senia|session\s+expired|auto.?logout",
    re.IGNORECASE,
)


def assert_safe_navigation_url(url: Any, *, allow_about_blank: bool = False) -> str:
    """Enforce strict http(s):// navigation URLs with non-empty host and zero embedded creds.

    When ``allow_about_blank=True`` (used solely for initial ``Target.createTarget`` blank tab
    creation), exact ``"about:blank"`` is also permitted. Every other scheme, opaque URL,
    control character, missing hostname, invalid port, or embedded username/password fails
    closed with ``ReadOnlyLockViolationError``.
    """
    if not isinstance(url, str) or not url:
        raise ReadOnlyLockViolationError(
            "Navigation URL must be a non-empty http:// or https:// string"
        )
    if _URL_CTRL_RE.search(url) or url != url.strip():
        raise ReadOnlyLockViolationError(
            "Navigation URL must not contain control characters or surrounding whitespace"
        )
    if allow_about_blank and url == "about:blank":
        return url

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ReadOnlyLockViolationError(
            f"Forbidden navigation URL scheme {scheme!r}: only http:// and https:// are permitted"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ReadOnlyLockViolationError(
            "Navigation URL must not contain embedded credentials"
        )
    if not parsed.hostname:
        raise ReadOnlyLockViolationError(
            f"Navigation URL missing hostname: {sanitize_text(url)!r}"
        )
    try:
        _ = parsed.port
    except ValueError:
        raise ReadOnlyLockViolationError(
            f"Navigation URL has invalid port: {sanitize_text(url)!r}"
        ) from None
    return url


def _atomic_write_bytes_0600(path: str | Path, data: bytes) -> Path:
    """Atomically write ``data`` to ``path`` with mode ``0600``, rejecting symlink targets."""
    out_path = Path(path)

    def _reject_unsafe_existing_target() -> None:
        try:
            st = os.lstat(out_path)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, f"Refusing to write to symlink target: {out_path}")
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing to write to non-regular target: {out_path}")

    _reject_unsafe_existing_target()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    open_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
    )
    tmp_path: Optional[Path] = None
    fd = -1
    for _ in range(8):
        cand = out_path.parent / f".{out_path.name}.tmp.{os.getpid()}.{secrets.token_hex(12)}"
        try:
            fd = os.open(str(cand), open_flags, 0o600)
            tmp_path = cand
            break
        except FileExistsError:
            continue
    if fd < 0 or tmp_path is None:
        raise OSError(errno.EEXIST, f"Failed to allocate unique temp file for {out_path}")

    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _reject_unsafe_existing_target()
        os.replace(str(tmp_path), str(out_path))
        tmp_path = None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(str(tmp_path))
            except OSError:
                pass
    return out_path

_BLOCK_TAGS: frozenset[str] = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)
_IGNORED_TEXT_TAGS: frozenset[str] = frozenset({"script", "style", "noscript", "template"})


class CdpProtocolError(RuntimeError):
    """Raised on CDP transport or protocol errors."""


class _HtmlTextExtractor(html.parser.HTMLParser):
    """Minimal stdlib HTML-to-text extractor preserving block newlines like ``inner_text``."""

    def __init__(self, *, preserve_block_newlines: bool = True) -> None:
        super().__init__(convert_charrefs=True)
        self._preserve_newlines = preserve_block_newlines
        self._ignore_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _IGNORED_TEXT_TAGS:
            self._ignore_depth += 1
        elif self._preserve_newlines and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _IGNORED_TEXT_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
        elif self._preserve_newlines and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._ignore_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        if not self._preserve_newlines:
            return raw
        lines = [line.strip() for line in raw.splitlines()]
        non_empty = [line for line in lines if line]
        return "\n".join(non_empty)


def _extract_text_from_html(outer_html: str, *, inner_mode: bool = True) -> str:
    parser = _HtmlTextExtractor(preserve_block_newlines=inner_mode)
    parser.feed(outer_html)
    parser.close()
    return parser.get_text()


class _StdlibWebSocket:
    """Loopback-only RFC 6455 WebSocket client built purely on Python ``socket``."""

    def __init__(self, ws_url: str, *, timeout: float = 15.0) -> None:
        parsed = urlsplit(ws_url)
        if parsed.scheme != "ws":
            raise CdpProtocolError(f"Only ws:// loopback CDP URLs are supported, got {parsed.scheme!r}")
        host = (parsed.hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            raise CdpProtocolError(f"Refusing non-loopback CDP WebSocket host: {host!r}")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._closed = False
        self._handshake(host, port, path)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key_bytes = base64.b64encode(os.urandom(16))
        key_str = key_bytes.decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key_str}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        self._sock.sendall(req)

        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise CdpProtocolError("CDP WebSocket closed during handshake")
            self._buf.extend(chunk)
            if len(self._buf) > 65536:
                raise CdpProtocolError("CDP WebSocket handshake header too large")

        head_end = self._buf.index(b"\r\n\r\n")
        head_raw = bytes(self._buf[:head_end]).decode("latin-1")
        del self._buf[: head_end + 4]

        lines = head_raw.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise CdpProtocolError(f"CDP WebSocket handshake rejected: {lines[0] if lines else 'empty'}")

        hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, _, v = line.partition(":")
                hdrs[k.strip().lower()] = v.strip()

        expected_accept = base64.b64encode(
            hashlib.sha1((key_str + _WS_MAGIC_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if hdrs.get("sec-websocket-accept") != expected_accept:
            raise CdpProtocolError("CDP WebSocket handshake Sec-WebSocket-Accept mismatch")

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise CdpProtocolError("CDP WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise CdpProtocolError("CDP WebSocket is closed")
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, *, timeout: Optional[float] = None) -> str:
        if timeout is not None:
            self._sock.settimeout(timeout)
        fragments: list[bytes] = []
        while True:
            first2 = self._recv_exact(2)
            fin = bool(first2[0] & 0x80)
            opcode = first2[0] & 0x0F
            masked = bool(first2[1] & 0x80)
            length = first2[1] & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._recv_exact(8))
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:  # Ping -> reply Pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                self._closed = True
                raise CdpProtocolError("CDP WebSocket closed by browser")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
        try:
            self._sock.close()
        except Exception:
            pass


class ReadOnlyCdpClient:
    """Strictly read-only CDP JSON-RPC transport enforcing ``ALLOWED_READONLY_CDP_METHODS``."""

    def __init__(self, ws_url: str, *, timeout: float = 15.0) -> None:
        self._ws = _StdlibWebSocket(ws_url, timeout=timeout)
        self._next_id = 1
        self._events: list[dict[str, Any]] = []
        self._default_timeout = timeout

    def send(
        self,
        method: str,
        params: Optional[Mapping[str, Any]] = None,
        *,
        session_id: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        if method not in ALLOWED_READONLY_CDP_METHODS:
            raise ReadOnlyLockViolationError(
                f"CDP method {method!r} is forbidden in strictly read-only Phase B mode"
            )
        if method == "Page.navigate":
            nav_url = params.get("url") if isinstance(params, Mapping) else None
            assert_safe_navigation_url(nav_url, allow_about_blank=False)
        elif method == "Target.createTarget":
            target_url = params.get("url") if isinstance(params, Mapping) else None
            assert_safe_navigation_url(target_url, allow_about_blank=True)
        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = dict(params)
        if session_id:
            payload["sessionId"] = session_id

        self._ws.send_text(json.dumps(payload))
        deadline = time.monotonic() + (timeout if timeout is not None else self._default_timeout)

        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP command {method!r} timed out")
            raw = self._ws.recv_text(timeout=rem)
            msg = json.loads(raw)
            if "id" not in msg:
                self._events.append(msg)
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                err = msg["error"]
                raise CdpProtocolError(f"CDP {method} error: {err.get('message', err)}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}

    def pump_events(self, *, duration: float = 0.1) -> list[dict[str, Any]]:
        """Drain queued events and optionally listen passively for ``duration`` seconds."""
        deadline = time.monotonic() + max(0.0, duration)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                raw = self._ws.recv_text(timeout=rem)
            except (socket.timeout, TimeoutError):
                break
            except CdpProtocolError:
                break
            msg = json.loads(raw)
            if "id" not in msg:
                self._events.append(msg)
        out = list(self._events)
        self._events.clear()
        return out

    def drain_events(self) -> list[dict[str, Any]]:
        out = list(self._events)
        self._events.clear()
        return out

    def close(self) -> None:
        self._ws.close()


class ReadOnlyCdpLocator:
    """Playwright-compatible strictly read-only locator backed by CDP ``DOM.*`` & ``CSS.*``."""

    def __init__(
        self,
        scope: ReadOnlyCdpFrame,
        selector: str,
        *,
        parent_locator: Optional[ReadOnlyCdpLocator] = None,
        index: Optional[int] = None,
    ) -> None:
        self._scope = scope
        self._selector = selector
        self._parent = parent_locator
        self._index = index

    def _resolve_node_ids(self) -> list[int]:
        if self._parent is not None:
            parent_ids = self._parent._resolve_node_ids()
            if not parent_ids:
                return []
            node_ids: list[int] = []
            for pid in parent_ids:
                try:
                    res = self._scope._send(
                        "DOM.querySelectorAll",
                        {"nodeId": pid, "selector": self._selector},
                    )
                    for nid in res.get("nodeIds") or ():
                        if isinstance(nid, int) and nid > 0:
                            node_ids.append(nid)
                except CdpProtocolError:
                    continue
        else:
            root_id = self._scope._get_root_node_id()
            if root_id is None:
                return []
            try:
                res = self._scope._send(
                    "DOM.querySelectorAll",
                    {"nodeId": root_id, "selector": self._selector},
                )
                node_ids = [
                    nid for nid in (res.get("nodeIds") or ()) if isinstance(nid, int) and nid > 0
                ]
            except CdpProtocolError:
                return []

        if self._index is not None:
            if 0 <= self._index < len(node_ids):
                return [node_ids[self._index]]
            return []
        return node_ids

    def _resolve_single_node_id(self) -> Optional[int]:
        ids = self._resolve_node_ids()
        return ids[0] if ids else None

    def count(self) -> int:
        return len(self._resolve_node_ids())

    def nth(self, index: int) -> ReadOnlyCdpLocator:
        return ReadOnlyCdpLocator(
            self._scope,
            self._selector,
            parent_locator=self._parent,
            index=index,
        )

    @property
    def first(self) -> ReadOnlyCdpLocator:
        return self.nth(0)

    def locator(self, selector: str) -> ReadOnlyCdpLocator:
        return ReadOnlyCdpLocator(
            self._scope,
            selector,
            parent_locator=self,
        )

    def get_attribute(self, name: str, *, timeout: Optional[int] = None) -> Optional[str]:
        del timeout
        nid = self._resolve_single_node_id()
        if nid is None:
            return None
        try:
            res = self._scope._send("DOM.getAttributes", {"nodeId": nid})
        except CdpProtocolError:
            return None
        attrs = res.get("attributes") or ()
        target = name.lower()
        for i in range(0, len(attrs) - 1, 2):
            if str(attrs[i]).lower() == target:
                return str(attrs[i + 1])
        return None

    def _outer_html(self) -> Optional[str]:
        nid = self._resolve_single_node_id()
        if nid is None:
            return None
        try:
            res = self._scope._send("DOM.getOuterHTML", {"nodeId": nid})
        except CdpProtocolError:
            return None
        val = res.get("outerHTML")
        return str(val) if isinstance(val, str) else None

    def inner_text(self, *, timeout: Optional[int] = None) -> str:
        del timeout
        html_str = self._outer_html()
        if html_str is None:
            return ""
        return _extract_text_from_html(html_str, inner_mode=True)

    def text_content(self, *, timeout: Optional[int] = None) -> Optional[str]:
        del timeout
        html_str = self._outer_html()
        if html_str is None:
            return None
        return _extract_text_from_html(html_str, inner_mode=False)

    def input_value(self, *, timeout: Optional[int] = None) -> str:
        del timeout
        nid = self._resolve_single_node_id()
        if nid is None:
            return ""
        # Prefer read-only DOMSnapshot.captureSnapshot (captures live JS/React-mutated input.value
        # without any Runtime.evaluate call), falling back to the HTML value attribute.
        try:
            desc = self._scope._send("DOM.describeNode", {"nodeId": nid})
            node_info = desc.get("node")
            backend_id = node_info.get("backendNodeId") if isinstance(node_info, Mapping) else None
            if isinstance(backend_id, int) and backend_id > 0:
                snap = self._scope._send("DOMSnapshot.captureSnapshot", {"computedStyles": []})
                strings = snap.get("strings") or ()
                for doc in snap.get("documents") or ():
                    if not isinstance(doc, Mapping):
                        continue
                    nodes = doc.get("nodes")
                    if not isinstance(nodes, Mapping):
                        continue
                    backend_ids = nodes.get("backendNodeId") or ()
                    try:
                        node_idx = backend_ids.index(backend_id)
                    except ValueError:
                        continue
                    iv = nodes.get("inputValue")
                    if isinstance(iv, Mapping):
                        indices = iv.get("index") or ()
                        values = iv.get("value") or ()
                        try:
                            pos = indices.index(node_idx)
                        except ValueError:
                            pos = -1
                        if 0 <= pos < len(values):
                            str_idx = values[pos]
                            if isinstance(str_idx, int) and 0 <= str_idx < len(strings):
                                return str(strings[str_idx])
                    break
        except CdpProtocolError:
            pass
        val = self.get_attribute("value")
        if val is not None:
            return val
        return ""

    def is_disabled(self) -> bool:
        if self.get_attribute("disabled") is not None:
            return True
        aria_dis = self.get_attribute("aria-disabled")
        if aria_dis is not None and aria_dis.strip().lower() == "true":
            return True
        return False

    def is_enabled(self) -> bool:
        return not self.is_disabled()

    def is_visible(self) -> bool:
        nid = self._resolve_single_node_id()
        if nid is None:
            return False
        if self.get_attribute("hidden") is not None:
            return False
        try:
            style_res = self._scope._send("CSS.getComputedStyleForNode", {"nodeId": nid})
            styles = {
                str(entry.get("name", "")).lower(): str(entry.get("value", "")).strip().lower()
                for entry in (style_res.get("computedStyle") or ())
                if isinstance(entry, Mapping)
            }
            if styles.get("display") == "none":
                return False
            if styles.get("visibility") in ("hidden", "collapse"):
                return False
            if styles.get("opacity") == "0":
                return False
        except CdpProtocolError:
            pass
        try:
            box_res = self._scope._send("DOM.getBoxModel", {"nodeId": nid})
            model = box_res.get("model")
            if not isinstance(model, Mapping):
                return False
            width = model.get("width", 0)
            height = model.get("height", 0)
            return bool(width and height and width > 0 and height > 0)
        except CdpProtocolError:
            return False

    def is_proven_hidden(self) -> bool:
        """True only on readable evidence. Unlike ``not is_visible()``, a failed read proves nothing."""
        nid = self._resolve_single_node_id()
        if nid is None:
            return False
        try:
            entries = self._scope._send("CSS.getComputedStyleForNode", {"nodeId": nid}).get("computedStyle") or ()
            styles = {e.get("name"): str(e.get("value", "")).strip().lower() for e in entries if isinstance(e, Mapping)}
            if (styles.get("display") == "none" or styles.get("visibility") in ("hidden", "collapse")
                    or styles.get("opacity") == "0"):
                return True
            model = self._scope._send("DOM.getBoxModel", {"nodeId": nid}).get("model")
        except CdpProtocolError:
            return False
        return isinstance(model, Mapping) and (model.get("width") == 0 or model.get("height") == 0)


class _SessionNode(ReadOnlyCdpLocator):
    """Pin one read-only observation. A selector index may move during hydration."""

    def __init__(self, scope: ReadOnlyCdpFrame, root: int, node_id: int) -> None:
        super().__init__(scope, "")
        self._root = root
        self._id = node_id

    def session_identity(self):
        if self._scope._get_root_node_id() != self._root:
            raise CdpProtocolError("stale session document")
        return self._scope, self._root, self._id

    def _resolve_single_node_id(self) -> int:
        return self.session_identity()[-1]

    def session_attributes(self):
        result = self._scope._send("DOM.getAttributes", {"nodeId": self._resolve_single_node_id()})
        return cdp_session_attributes(result["attributes"])

    def query_all(self, selector: str):
        return self._scope.session_nodes(selector, parent=self._resolve_single_node_id())

    def inner_text(self, *, timeout: Optional[int] = None) -> str:
        # Preserve text separators for validation; splitlines() would erase controls.
        parser = _HtmlTextExtractor()
        parser.feed(self._outer_html() or "")
        parser.close()
        return "".join(parser._parts).strip(" \r\n")


class ReadOnlyCdpFrame:
    """Playwright-compatible read-only frame handle (main frame, same-process frame, or OOPIF)."""

    def __init__(
        self,
        client: ReadOnlyCdpClient,
        *,
        session_id: str,
        url: str,
        frame_id: Optional[str] = None,
        root_node_id: Optional[int] = None,
    ) -> None:
        self._client = client
        self._session_id = session_id
        self._url = url
        self._frame_id = frame_id
        self._fixed_root_node_id = root_node_id
        self._cached_doc_node_id: Optional[int] = None

    @property
    def url(self) -> str:
        return self._url

    def _send(
        self,
        method: str,
        params: Optional[Mapping[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        return self._client.send(method, params, session_id=self._session_id, timeout=timeout)

    def _invalidate_doc_cache(self) -> None:
        self._cached_doc_node_id = None

    def _get_root_node_id(self) -> Optional[int]:
        if self._fixed_root_node_id is not None:
            return self._fixed_root_node_id
        if self._cached_doc_node_id is not None:
            return self._cached_doc_node_id
        try:
            res = self._send("DOM.getDocument", {"depth": -1, "pierce": False})
        except CdpProtocolError:
            return None
        root = res.get("root")
        if isinstance(root, Mapping):
            nid = root.get("nodeId")
            if isinstance(nid, int) and nid > 0:
                self._cached_doc_node_id = nid
                return nid
        return None

    def title(self) -> str:
        loc = self.locator("title")
        if loc.count() <= 0:
            return ""
        return loc.first.inner_text()

    def locator(self, selector: str) -> ReadOnlyCdpLocator:
        return ReadOnlyCdpLocator(self, selector)

    def session_nodes(self, selector: str, *, parent: int | None = None) -> list[_SessionNode]:
        root = self._get_root_node_id()
        if not root:
            raise CdpProtocolError("missing session document")
        result = self._send("DOM.querySelectorAll", {"nodeId": parent or root, "selector": selector})
        ids = result["nodeIds"]
        if len(ids) > MAX_SESSION_NODES or any(type(n) is not int or n <= 0 for n in ids):
            raise CdpProtocolError("invalid session selection")
        return [_SessionNode(self, root, n) for n in ids]


class ReadOnlyCdpPage(ReadOnlyCdpFrame):
    """Playwright-compatible strictly read-only CDP page supporting main + OOPIF iframes."""

    def __init__(
        self,
        client: ReadOnlyCdpClient,
        *,
        target_id: str,
        session_id: str,
    ) -> None:
        super().__init__(client, session_id=session_id, url="about:blank")
        self._target_id = target_id
        self._oopif_sessions: dict[str, str] = {}  # targetId -> sessionId
        self._last_response_meta: Optional[dict[str, Any]] = None
        self._main_frame_id: Optional[str] = None
        self._enable_readonly_domains()

    def _enable_readonly_domains(self) -> None:
        self._send("Page.enable")
        self._send("Network.enable")
        self._send("DOM.enable")
        self._send("CSS.enable")
        try:
            tree = self._send("Page.getFrameTree")
            frame = tree.get("frameTree", {}).get("frame", {})
            if isinstance(frame, Mapping) and frame.get("id"):
                self._main_frame_id = str(frame["id"])
                if frame.get("url"):
                    self._url = str(frame["url"])
        except CdpProtocolError:
            pass

    @property
    def main_frame(self) -> ReadOnlyCdpFrame:
        return self

    @property
    def last_response_meta(self) -> Optional[dict[str, Any]]:
        return dict(self._last_response_meta) if self._last_response_meta is not None else None

    def goto(self, url: str, *, timeout_ms: int = 25000) -> dict[str, Any]:
        """Navigate strictly read-only to ``url`` and capture main-document HTTP metadata."""
        assert_safe_navigation_url(url, allow_about_blank=False)
        self._invalidate_doc_cache()
        self._client.drain_events()

        timeout_s = max(1.0, float(timeout_ms) / 1000.0)
        nav_res = self._send("Page.navigate", {"url": url}, timeout=timeout_s)
        frame_id = str(nav_res.get("frameId") or self._main_frame_id or "")
        if frame_id:
            self._main_frame_id = frame_id
        nav_error_text = str(nav_res.get("errorText") or "").strip()

        deadline = time.monotonic() + timeout_s
        loaded = False
        loading_failed = False
        loading_error_text = ""
        main_blocked_reason = ""
        dom_ready_at: Optional[float] = None
        redirect_chain: list[dict[str, Any]] = []
        main_status: Optional[int] = None
        main_headers: dict[str, str] = {}
        main_url: str = url
        main_request_id: Optional[str] = None
        main_request_ids: set[str] = set()
        subframe_document_request_ids: set[str] = set()
        subframe_loading_errors: list[str] = []
        js_dialog: Optional[dict[str, Any]] = None

        def _check_js_dialog(ev_obj: Mapping[str, Any]) -> bool:
            nonlocal js_dialog
            if ev_obj.get("sessionId") and ev_obj.get("sessionId") != self._session_id:
                return False
            if ev_obj.get("method") != "Page.javascriptDialogOpening":
                return False
            p = ev_obj.get("params") or {}
            # Never store or log raw dialog message text (may carry PII/account tokens).
            js_dialog = {
                "type": str(p.get("type") or ""),
                "logged_out_alert": bool(_LOGGED_OUT_JS_DIALOG_RE.search(str(p.get("message") or ""))),
            }
            return True

        while time.monotonic() < deadline:
            events = self._client.pump_events(duration=0.1)
            for ev in events:
                if _check_js_dialog(ev):
                    break
                if ev.get("sessionId") and ev.get("sessionId") != self._session_id:
                    continue
                method = ev.get("method")
                params = ev.get("params") or {}
                if method == "Network.requestWillBeSent":
                    rtype = str(params.get("type") or "")
                    ev_fid = str(params.get("frameId") or "")
                    ev_rid = str(params.get("requestId") or "")
                    if rtype == "Document":
                        if self._main_frame_id and ev_fid and ev_fid != self._main_frame_id:
                            if ev_rid:
                                subframe_document_request_ids.add(ev_rid)
                        else:
                            if ev_rid:
                                main_request_id = ev_rid
                                main_request_ids.add(ev_rid)
                            redir = params.get("redirectResponse")
                            if isinstance(redir, Mapping):
                                rh = {
                                    str(k).lower(): str(v)
                                    for k, v in (redir.get("headers") or {}).items()
                                }
                                redirect_chain.append(
                                    {
                                        "url": str(redir.get("url") or ""),
                                        "status": redir.get("status"),
                                        "location": rh.get("location", ""),
                                    }
                                )
                elif method == "Network.responseReceived":
                    rtype = str(params.get("type") or "")
                    ev_fid = str(params.get("frameId") or "")
                    ev_rid = str(params.get("requestId") or "")
                    is_subframe_resp = bool(
                        (ev_rid and ev_rid in subframe_document_request_ids)
                        or (self._main_frame_id and ev_fid and ev_fid != self._main_frame_id)
                    )
                    if (
                        rtype == "Document"
                        and not is_subframe_resp
                        and (
                            (self._main_frame_id and ev_fid == self._main_frame_id)
                            or (ev_rid and ev_rid in main_request_ids)
                            or (main_request_id and ev_rid == main_request_id)
                            or not self._main_frame_id
                        )
                    ):
                        resp = params.get("response") or {}
                        if isinstance(resp, Mapping):
                            st = resp.get("status")
                            if isinstance(st, int):
                                main_status = st
                            main_url = str(resp.get("url") or main_url)
                            raw_h = resp.get("headers") or {}
                            if isinstance(raw_h, Mapping):
                                main_headers = {str(k).lower(): str(v) for k, v in raw_h.items()}
                elif method == "Network.loadingFailed":
                    rtype = str(params.get("type") or "")
                    ev_rid = str(params.get("requestId") or "")
                    canceled = bool(params.get("canceled", False))
                    err_txt = str(params.get("errorText") or "").strip()
                    blk_reason = str(params.get("blockedReason") or "").strip()
                    if not canceled:
                        is_known_subframe = bool(ev_rid and ev_rid in subframe_document_request_ids)
                        is_main_doc_failure = (
                            not is_known_subframe
                            and (
                                (bool(main_request_ids) and ev_rid in main_request_ids)
                                or (not main_request_ids and rtype == "Document")
                            )
                        )
                        if is_main_doc_failure:
                            loading_error_text = err_txt or blk_reason or "loading_failed"
                            if blk_reason:
                                main_blocked_reason = blk_reason
                            loading_failed = True
                        elif rtype == "Document" and err_txt:
                            detail = f"{err_txt}({blk_reason})" if blk_reason else err_txt
                            if len(subframe_loading_errors) < 10:
                                subframe_loading_errors.append(detail)
                elif method == "Page.domContentEventFired":
                    if dom_ready_at is None:
                        dom_ready_at = time.monotonic()
                elif method == "Page.loadEventFired":
                    loaded = True

            if js_dialog is not None:
                break
            if loaded:
                # Brief passive settle for child iframe navigation/attachment.
                for settle_ev in self._client.pump_events(duration=0.15):
                    if _check_js_dialog(settle_ev):
                        break
                break
            if nav_error_text or loading_failed:
                for fail_ev in self._client.pump_events(duration=0.1):
                    if _check_js_dialog(fail_ev):
                        break
                break
            if dom_ready_at is not None and (time.monotonic() - dom_ready_at) >= 1.5:
                break

        # Refresh actual committed URL from frame tree (skip when a modal JS dialog blocks Blink).
        if js_dialog is not None:
            self._url = main_url
        else:
            try:
                tree = self._send("Page.getFrameTree")
                frame = tree.get("frameTree", {}).get("frame", {})
                if isinstance(frame, Mapping) and frame.get("url"):
                    self._url = str(frame["url"])
                    main_url = self._url
            except CdpProtocolError:
                self._url = main_url

        self._invalidate_doc_cache()
        meta_out: dict[str, Any] = {
            "status": main_status,
            "headers": main_headers,
            "url": main_url,
            "redirect_chain": redirect_chain,
            "content_type": main_headers.get("content-type", ""),
            "error_text": nav_error_text or loading_error_text,
            "blocked_reason": main_blocked_reason,
            "subframe_loading_errors": subframe_loading_errors,
            "is_subresource": False,
        }
        if js_dialog is not None:
            meta_out["javascript_dialog"] = js_dialog
        self._last_response_meta = meta_out
        return self.last_response_meta or {}

    @property
    def frames(self) -> list[ReadOnlyCdpFrame]:
        """Return main frame + all child frames (both same-process and cross-origin OOPIF iframes)."""
        result: list[ReadOnlyCdpFrame] = [self]
        seen_urls_and_ids: set[tuple[str, str]] = {(self._main_frame_id or "main", self._url)}

        # 1. Discover cross-origin OOPIF iframe targets via Target.getTargets.
        try:
            targets_res = self._client.send("Target.getTargets")
            for info in targets_res.get("targetInfos") or ():
                if not isinstance(info, Mapping):
                    continue
                if info.get("type") != "iframe":
                    continue
                tid = str(info.get("targetId") or "")
                turl = str(info.get("url") or "")
                if not tid or not turl or turl == "about:blank":
                    continue
                sid = self._oopif_sessions.get(tid)
                if sid is None:
                    try:
                        att = self._client.send(
                            "Target.attachToTarget",
                            {"targetId": tid, "flatten": True},
                        )
                        sid = str(att.get("sessionId") or "")
                        if sid:
                            self._oopif_sessions[tid] = sid
                            self._client.send("DOM.enable", session_id=sid)
                            self._client.send("CSS.enable", session_id=sid)
                    except CdpProtocolError:
                        continue
                if sid:
                    effective_url = ""
                    try:
                        doc_res = self._client.send(
                            "DOM.getDocument",
                            {"depth": 0, "pierce": False},
                            session_id=sid,
                        )
                        root_node = doc_res.get("root")
                        if isinstance(root_node, Mapping):
                            committed_url = str(root_node.get("documentURL") or "").strip()
                            if committed_url:
                                effective_url = committed_url
                    except CdpProtocolError:
                        effective_url = ""
                    if not effective_url or effective_url == "about:blank":
                        continue
                    seen_urls_and_ids.add((tid, effective_url))
                    result.append(
                        ReadOnlyCdpFrame(
                            self._client,
                            session_id=sid,
                            url=effective_url,
                            frame_id=tid,
                        )
                    )
        except CdpProtocolError:
            pass

        # 2. Discover same-process child iframes via DOM.getDocument(pierce=True).
        try:
            doc_res = self._send("DOM.getDocument", {"depth": -1, "pierce": True})
            root = doc_res.get("root")
            if isinstance(root, Mapping):
                nid = root.get("nodeId")
                if isinstance(nid, int) and nid > 0:
                    self._cached_doc_node_id = nid
                self._collect_same_process_iframes(root, result, seen_urls_and_ids)
        except CdpProtocolError:
            pass

        return result

    def _collect_same_process_iframes(
        self,
        node: Mapping[str, Any],
        out: list[ReadOnlyCdpFrame],
        seen: set[tuple[str, str]],
    ) -> None:
        cd = node.get("contentDocument")
        if isinstance(cd, Mapping):
            cd_url = str(cd.get("documentURL") or "")
            cd_nid = cd.get("nodeId")
            fid = str(node.get("frameId") or f"node:{cd_nid}")
            if (
                cd_url
                and cd_url != "about:blank"
                and isinstance(cd_nid, int)
                and cd_nid > 0
                and not any(u == cd_url and f == fid for f, u in seen)
            ):
                # Skip if already attached as an OOPIF with the same target/frame ID.
                if not any(f == fid for f, _ in seen):
                    seen.add((fid, cd_url))
                    out.append(
                        ReadOnlyCdpFrame(
                            self._client,
                            session_id=self._session_id,
                            url=cd_url,
                            frame_id=fid,
                            root_node_id=cd_nid,
                        )
                    )
        for child in node.get("children") or ():
            if isinstance(child, Mapping):
                self._collect_same_process_iframes(child, out, seen)

    def screenshot(self, *, path: Optional[str | Path] = None, full_page: bool = False) -> bytes:
        params: dict[str, Any] = {"format": "png"}
        if full_page:
            params["captureBeyondViewport"] = True
        res = self._send("Page.captureScreenshot", params)
        raw_b64 = str(res.get("data") or "")
        data = base64.b64decode(raw_b64)
        if path is not None:
            _atomic_write_bytes_0600(path, data)
        return data

    def close(self) -> None:
        for tid, sid in list(self._oopif_sessions.items()):
            try:
                self._client.send("Target.detachFromTarget", {"sessionId": sid})
            except Exception:
                pass
            self._oopif_sessions.pop(tid, None)
        try:
            self._client.send("Target.closeTarget", {"targetId": self._target_id})
        except Exception:
            pass


def detect_chrome_binary(explicit_path: Optional[str] = None) -> Optional[str]:
    """Locate Chromium / Google Chrome binary (explicit -> env -> Linux/macOS defaults)."""
    candidates: list[str] = []
    if explicit_path:
        candidates.append(explicit_path)
    env_bin = os.environ.get("PHASE_B_CHROME_BIN")
    if env_bin:
        candidates.append(env_bin)
    candidates.extend(DEFAULT_CHROME_CANDIDATES)
    for cand in candidates:
        p = Path(cand)
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
    for name in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


def assert_cdp_port_allowed(cdp_port: int) -> int:
    """Validate CDP port bounds and strictly forbid reserved production CDP ports (9222, 9223)."""
    if isinstance(cdp_port, bool) or not isinstance(cdp_port, int):
        raise ValueError(f"CDP port must be an integer, got {cdp_port!r}")
    if cdp_port in RESERVED_CDP_PORTS:
        raise ReadOnlyLockViolationError(
            f"CDP port {cdp_port} is reserved for production browser services (forbidden: {sorted(RESERVED_CDP_PORTS)})"
        )
    if cdp_port < 0 or cdp_port > 65535:
        raise ValueError(f"Invalid CDP port: {cdp_port!r}")
    return cdp_port


def _pick_free_loopback_port() -> int:
    for _ in range(16):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port not in RESERVED_CDP_PORTS:
            return port
    raise CdpProtocolError("Failed to allocate a non-reserved ephemeral loopback CDP port")


def _assert_loopback_port_free(port: int) -> None:
    """Fail closed if anything is already listening on ``127.0.0.1:<port>``."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.3)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise CdpProtocolError(
                f"Refusing to launch Chromium: 127.0.0.1:{port} is already listening "
                "(will never attach to or close a pre-existing browser)"
            )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bind_sock:
        try:
            bind_sock.bind(("127.0.0.1", port))
        except OSError as exc:
            raise CdpProtocolError(
                f"Refusing to launch Chromium: 127.0.0.1:{port} cannot be bound ({exc.__class__.__name__})"
            ) from None


def _read_devtools_active_port(profile_path: Path, expected_port: int) -> Optional[str]:
    """Read and validate ``<profile_path>/DevToolsActivePort`` owned by our spawned Chromium."""
    active_file = profile_path / "DevToolsActivePort"
    try:
        raw = active_file.read_text(encoding="utf-8")
    except OSError:
        return None
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    if lines[0] != str(expected_port):
        return None
    ws_path = lines[1]
    if not ws_path.startswith("/devtools/browser/"):
        return None
    return ws_path


_DEVTOOLS_LISTENING_RE = re.compile(
    r"DevTools listening on (ws://(?:127\.0\.0\.1|localhost|\[::1\]):([0-9]+)(/devtools/browser/[^\s]+))"
)


def _start_stderr_devtools_watcher(
    proc: subprocess.Popen[bytes],
    expected_port: int,
) -> tuple[threading.Event, list[str]]:
    """Drain ``proc.stderr`` continuously and capture ONLY our spawned browser's DevTools ws URL."""
    ready_ev = threading.Event()
    captured: list[str] = []

    def _drain() -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            for raw_line in stream:
                if not raw_line:
                    break
                if not captured:
                    line = raw_line.decode("utf-8", errors="replace")
                    m = _DEVTOOLS_LISTENING_RE.search(line)
                    if m and int(m.group(2)) == expected_port:
                        captured.append(m.group(1))
                        ready_ev.set()
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t = threading.Thread(target=_drain, name="phaseb-ro-cdp-stderr", daemon=True)
    t.start()
    return ready_ev, captured


def _wait_for_cdp_debugger_url(
    cdp_port: int,
    *,
    proc: subprocess.Popen[bytes],
    profile_path: Path,
    stderr_ws_urls: list[str],
    timeout_s: float = 15.0,
) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    version_url = f"http://127.0.0.1:{cdp_port}/json/version"
    deadline = time.monotonic() + timeout_s
    last_err: Optional[str] = None
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            raise CdpProtocolError(
                f"Spawned Chromium exited prematurely (rc={rc}); refusing to attach to any "
                f"pre-existing listener on 127.0.0.1:{cdp_port}"
            )
        expected_ws_path = _read_devtools_active_port(profile_path, cdp_port)
        if expected_ws_path is None and stderr_ws_urls:
            parsed_stderr = urlsplit(stderr_ws_urls[0])
            if parsed_stderr.port == cdp_port and parsed_stderr.path.startswith("/devtools/browser/"):
                expected_ws_path = parsed_stderr.path
        if expected_ws_path is None:
            time.sleep(0.05)
            continue
        try:
            with opener.open(version_url, timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ws_url = data.get("webSocketDebuggerUrl")
                if isinstance(ws_url, str) and ws_url.startswith("ws://"):
                    parsed = urlsplit(ws_url)
                    if (
                        (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
                        and parsed.port == cdp_port
                        and parsed.path == expected_ws_path
                    ):
                        if proc.poll() is not None:
                            raise CdpProtocolError(
                                "Spawned Chromium exited during CDP handshake; refusing attach"
                            )
                        return ws_url
                    last_err = "CDP browser ws path mismatch with owned Chromium"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_err = str(exc)
        time.sleep(0.05)
    raise CdpProtocolError(
        f"Owned Chromium CDP endpoint 127.0.0.1:{cdp_port} did not become ready within {timeout_s:.1f}s "
        f"({sanitize_text(str(last_err))})"
    )


def assert_safe_chrome_args(args: Sequence[str]) -> None:
    """Reject sandbox-disabling or web-security-disabling Chromium CLI flags fail-closed."""
    for arg in args:
        low = str(arg).strip().lower()
        if (low.startswith("--no-") or low.startswith("--disable-")) and "sandbox" in low:
            raise ReadOnlyLockViolationError(
                "Disabling the Chromium sandbox is strictly forbidden in Phase B read-only pilot"
            )
        if low.startswith("--disable-") and "web-security" in low:
            raise ReadOnlyLockViolationError(
                "Disabling Chromium web security is strictly forbidden in Phase B read-only pilot"
            )


def _probe_unix_socket_active(socket_path: str) -> bool:
    """Return True if ``socket_path`` has an active listener (fail closed on ambiguity)."""
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:
        return False
    sock = socket.socket(af_unix, socket.SOCK_STREAM)
    try:
        sock.settimeout(0.3)
        sock.connect(socket_path)
        return True
    except OSError as exc:
        if exc.errno in (errno.ECONNREFUSED, errno.ENOENT, errno.ENOTSOCK, errno.ENOTDIR):
            return False
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EAGAIN, errno.EWOULDBLOCK, errno.EINPROGRESS):
            return True
        # Long paths or platform-specific socket errors: treat existing non-dangling target as active (fail closed).
        return os.path.exists(socket_path)
    finally:
        try:
            sock.close()
        except OSError:
            pass


def cleanup_stale_singleton_locks(profile_path: Path | str) -> tuple[str, ...]:
    """Remove ONLY verified-stale Chromium Singleton* and DevToolsActivePort lock files.

    Fail-closed guarantees:
    - Refuses path traversal (``..``) and symlinked profile directories.
    - If ``SingletonLock`` exists, verifies it is a symlink of the form ``<hostname>-<pid>``
      on the local host whose PID is confirmed dead (``ProcessLookupError``). Any live PID,
      ``PermissionError``, foreign hostname, or unexpected format raises ``CdpProtocolError``
      so active Chromium / VNC login sessions are NEVER clobbered.
    - If ``SingletonSocket`` exists, verifies no active UNIX socket listener responds before
      unlinking.
    """
    p = Path(profile_path)
    if ".." in p.parts:
        raise ReadOnlyLockViolationError(f"Refusing path traversal in browser profile path: {p}")
    try:
        st_dir = os.lstat(str(p))
    except FileNotFoundError:
        return ()
    if stat.S_ISLNK(st_dir.st_mode):
        raise ReadOnlyLockViolationError(f"Refusing symlinked browser profile directory: {p}")
    if not stat.S_ISDIR(st_dir.st_mode):
        raise ReadOnlyLockViolationError(f"Browser profile path is not a directory: {p}")

    # 1. Inspect SingletonLock without following symlinks.
    lock_path = p / "SingletonLock"
    lock_present = False
    try:
        st_lock = os.lstat(str(lock_path))
        lock_present = True
    except FileNotFoundError:
        st_lock = None

    if lock_present and st_lock is not None:
        if not stat.S_ISLNK(st_lock.st_mode):
            raise CdpProtocolError(
                f"Refusing to clobber unexpected non-symlink SingletonLock in {p}"
            )
        target = os.readlink(str(lock_path))
        lock_host, sep, pid_str = target.rpartition("-")
        if not sep or not lock_host or not pid_str.isascii() or not pid_str.isdigit():
            raise CdpProtocolError(
                f"Refusing to clobber unrecognized SingletonLock target {target!r} in {p}"
            )
        pid = int(pid_str)
        if pid <= 0:
            raise CdpProtocolError(f"Refusing to clobber invalid SingletonLock PID {pid} in {p}")
        local_host = socket.gethostname()
        if lock_host != local_host:
            raise CdpProtocolError(
                f"Profile {p} SingletonLock belongs to foreign host {lock_host!r} "
                f"(local={local_host!r}); refusing to clobber potentially active session"
            )
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass  # Verified dead PID on this host.
        except PermissionError:
            raise CdpProtocolError(
                f"Profile {p} SingletonLock points to live PID {pid} (EPERM); "
                "refusing to clobber active session"
            ) from None
        else:
            raise CdpProtocolError(
                f"Profile {p} SingletonLock points to live Chromium PID {pid}; "
                "refusing to clobber active session"
            )

    # 2. Inspect SingletonSocket without clobbering an active UNIX socket listener.
    sock_path = p / "SingletonSocket"
    sock_present = False
    try:
        st_sock = os.lstat(str(sock_path))
        sock_present = True
    except FileNotFoundError:
        st_sock = None

    if sock_present and st_sock is not None:
        if stat.S_ISLNK(st_sock.st_mode):
            raw_target = os.readlink(str(sock_path))
            probe_target = (
                raw_target if os.path.isabs(raw_target) else str(p / raw_target)
            )
        elif stat.S_ISSOCK(st_sock.st_mode):
            probe_target = str(sock_path)
        else:
            raise CdpProtocolError(
                f"Refusing to clobber unexpected non-socket SingletonSocket in {p}"
            )
        if _probe_unix_socket_active(probe_target):
            raise CdpProtocolError(
                f"Profile {p} SingletonSocket has an active Chromium listener; "
                "refusing to clobber active session"
            )

    # 3. Safe to remove verified-stale lock artifacts only.
    removed: list[str] = []
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
        item = p / name
        try:
            os.lstat(str(item))
        except FileNotFoundError:
            continue
        try:
            item.unlink()
            removed.append(name)
        except FileNotFoundError:
            continue
    return tuple(removed)


@contextmanager
def launch_readonly_cdp_browser(
    *,
    chrome_bin: Optional[str] = None,
    cdp_port: int = DEFAULT_CDP_PORT,
    user_data_dir: Optional[str | Path] = None,
    headless: bool = True,
    extra_args: Sequence[str] = (),
    timeout_ms: int = 25000,
) -> Iterator[ReadOnlyCdpPage]:
    """Launch isolated Chromium with loopback-only CDP and yield a ``ReadOnlyCdpPage``.

    Zero external Python dependencies. Refuses reserved ports (9222, 9223) and occupied
    ports, verifies ownership via ``DevToolsActivePort`` + process liveness, and always
    terminates only the owned Chromium process and cleans ephemeral profiles in ``finally``.
    """
    binary = detect_chrome_binary(chrome_bin)
    if not binary:
        raise FileNotFoundError(
            "No Chromium/Chrome binary found (checked --chrome-bin, PHASE_B_CHROME_BIN, "
            "/usr/bin/chromium, /usr/bin/google-chrome, macOS Google Chrome)"
        )
    assert_safe_chrome_args(extra_args)

    checked_port = assert_cdp_port_allowed(cdp_port)
    port = _pick_free_loopback_port() if checked_port == 0 else checked_port
    assert_cdp_port_allowed(port)
    _assert_loopback_port_free(port)

    temp_profile: Optional[tempfile.TemporaryDirectory[str]] = None
    if user_data_dir is None:
        temp_profile = tempfile.TemporaryDirectory(prefix="phaseb-ro-cdp-")
        profile_path = Path(temp_profile.name)
    else:
        profile_path = Path(user_data_dir)
        if ".." in profile_path.parts:
            raise ReadOnlyLockViolationError(f"Refusing path traversal in user_data_dir: {profile_path}")
        if profile_path.is_symlink():
            raise ReadOnlyLockViolationError(f"Refusing symlinked user_data_dir: {profile_path}")
        profile_path.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        os.chmod(str(profile_path), 0o700)
    except OSError:
        pass

    # Fail closed if an active session owns the profile; remove only verified-stale locks.
    cleanup_stale_singleton_locks(profile_path)

    cmd: list[str] = [
        binary,
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_path}",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--password-store=basic",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "--metrics-recording-only",
        "--renderer-process-limit=1",
        "--mute-audio",
        "--window-size=1280,920",
    ]
    if headless:
        cmd.append("--headless=new")
    cmd.extend(str(a) for a in extra_args)
    if temp_profile is not None:
        cmd.extend(flag for flag in chrome_keychain_args() if flag not in cmd)
    cmd.append("about:blank")

    assert_safe_chrome_args(cmd[1:])

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        close_fds=True,
    )
    _stderr_ev, stderr_ws_urls = _start_stderr_devtools_watcher(proc, port)
    client: Optional[ReadOnlyCdpClient] = None
    page: Optional[ReadOnlyCdpPage] = None
    browser_owned = False
    try:
        timeout_s = max(5.0, float(timeout_ms) / 1000.0)
        ws_url = _wait_for_cdp_debugger_url(
            port,
            proc=proc,
            profile_path=profile_path,
            stderr_ws_urls=stderr_ws_urls,
            timeout_s=min(timeout_s, 20.0),
        )
        client = ReadOnlyCdpClient(ws_url, timeout=timeout_s)
        browser_owned = True
        created = client.send("Target.createTarget", {"url": "about:blank"})
        target_id = str(created.get("targetId") or "")
        if not target_id:
            raise CdpProtocolError("CDP Target.createTarget returned empty targetId")
        attached = client.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session_id = str(attached.get("sessionId") or "")
        if not session_id:
            raise CdpProtocolError("CDP Target.attachToTarget returned empty sessionId")
        page = ReadOnlyCdpPage(client, target_id=target_id, session_id=session_id)
        yield page
    finally:
        if page is not None and browser_owned and proc.poll() is None:
            try:
                page.close()
            except Exception:
                pass
        if client is not None:
            if browser_owned and proc.poll() is None:
                try:
                    client.send("Browser.close")
                except Exception:
                    pass
            try:
                client.close()
            except Exception:
                pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
        if temp_profile is not None:
            try:
                temp_profile.cleanup()
            except Exception:
                pass


__all__ = [
    "ALLOWED_READONLY_CDP_METHODS",
    "CdpProtocolError",
    "DEFAULT_CDP_PORT",
    "DEFAULT_CHROME_CANDIDATES",
    "RESERVED_CDP_PORTS",
    "ReadOnlyCdpClient",
    "ReadOnlyCdpFrame",
    "ReadOnlyCdpLocator",
    "ReadOnlyCdpPage",
    "_atomic_write_bytes_0600",
    "assert_cdp_port_allowed",
    "assert_safe_chrome_args",
    "assert_safe_navigation_url",
    "cleanup_stale_singleton_locks",
    "detect_chrome_binary",
    "launch_readonly_cdp_browser",
]

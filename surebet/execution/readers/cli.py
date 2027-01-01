"""Strictly READ-ONLY Phase B browser inspection CLI (zero-dep CDP default + optional Playwright).

Usage::

    PHASE_B_LIVE_EXECUTION=0 PHASE_B_READONLY_ONLY=1 \\
      python3 -m surebet.execution.readers.cli \\
        --bookmaker FortunaSK \\
        --proxy-config /etc/surebet-phase-b/proxy.json \\
        --report-out /var/lib/surebet-phase-b/reports/fortuna.json

Hard safety guarantees:
- Enforces ``PHASE_B_LIVE_EXECUTION=0`` & ``PHASE_B_READONLY_ONLY=1`` BEFORE any I/O.
- Fail-closed proxy routing (per-bookmaker ``0600``/``0400`` JSON, live TCP preflight,
  ``tools.prefill_proxy.relay`` loopback relay, exact Chromium anti-leak flags, ZERO direct fallback).
- Zero-dependency pure-stdlib CDP backend by default (for ``proxmox2`` without pip/playwright).
- Writes ``0600`` sanitized JSON reports and never disables Chromium's sandbox.

``--offline-fixture`` checks the input URL for loopback only. The operator must supply
trusted synthetic content and an isolated test profile. PNG pixels are not redacted.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import stat
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urljoin, urlsplit

from ... import bookmaker_registry
from ...chrome_flags import chrome_keychain_args
from ...proxy_probe import preflight_tcp
from ..storno import canonical_bookmaker
from .cdp import (
    DEFAULT_CDP_PORT,
    RESERVED_CDP_PORTS,
    _atomic_write_bytes_0600,
    assert_cdp_port_allowed,
    assert_safe_chrome_args,
    assert_safe_navigation_url,
    cleanup_stale_singleton_locks,
    detect_chrome_binary,
    launch_readonly_cdp_browser,
)
from .models import (
    ALL_READONLY_BOOKMAKERS,
    AccessGateKind,
    AccessGateVerdict,
    PHASE_B_LIVE_EXECUTION_ENV,
    PHASE_B_READONLY_ONLY_ENV,
    ReadOnlyLockViolationError,
    ReadOnlyProbeReport,
    ReadOnlyProxyConfigError,
    assert_readonly_pilot_locks,
    sanitize_payload,
    sanitize_text,
)
from .registry import probe_readonly_page
from .selectors import get_selector_spec
from .waf import _extract_response_meta

PHASE_B_PROXY_CONFIG_ENV: str = "PHASE_B_PROXY_CONFIG"
PHASE_B_RO_PROXY_CONFIG_ENV: str = "PHASE_B_RO_PROXY_CONFIG"
PHASE_B_ALLOW_DIRECT_ENV: str = "SUREBET_PHASE_B_ALLOW_DIRECT"
PREFILL_PROXY_FAIL_CLOSED_ENV: str = "PREFILL_PROXY_FAIL_CLOSED"
PHASE_B_RO_CDP_PORT_ENV: str = "PHASE_B_RO_CDP_PORT"
PHASE_B_RO_PROFILES_DIR_ENV: str = "PHASE_B_RO_PROFILES_DIR"

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_FORBIDDEN_LOCAL_HOSTNAMES: frozenset[str] = frozenset(
    {"localhost", "ip6-localhost", "ip6-loopback"}
)
_FORBIDDEN_PROXY_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fc00::/7"),
)
_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
_FALSEY_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_HOST_RE = re.compile(r"^[a-zA-Z0-9._:-]+$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "<",
    ">",
    "redacted",
    "changeme",
    "placeholder",
    "replace_me",
    "replace-me",
    "example.invalid",
)


@dataclass(frozen=True)
class ProxyRoute:
    """Validated upstream proxy route (repr omits endpoint and credentials)."""

    bookmaker: str
    scheme: str
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None

    def __repr__(self) -> str:
        has_auth = bool(self.username)
        return (
            f"ProxyRoute(bookmaker={self.bookmaker!r}, scheme={self.scheme!r}, "
            f"auth={has_auth})"
        )


def assert_cli_pilot_locks(
    env: Optional[Mapping[str, str]] = None,
    *,
    offline_fixture: bool = False,
) -> None:
    """Enforce Phase B read-only pilot environment locks fail-closed."""
    environ: Mapping[str, str] = os.environ if env is None else env
    assert_readonly_pilot_locks(env=environ)

    if not offline_fixture:
        raw_direct = environ.get(PHASE_B_ALLOW_DIRECT_ENV)
        if raw_direct is not None and raw_direct.strip() != "0":
            raise ReadOnlyLockViolationError(
                f"{PHASE_B_ALLOW_DIRECT_ENV} must be '0' (or unset), got {raw_direct!r}; "
                "direct datacenter fallback is forbidden"
            )
        raw_fc = environ.get(PREFILL_PROXY_FAIL_CLOSED_ENV)
        if raw_fc is not None and raw_fc.strip().lower() in _FALSEY_VALUES:
            raise ReadOnlyLockViolationError(
                f"{PREFILL_PROXY_FAIL_CLOSED_ENV} must not be disabled ({raw_fc!r})"
            )


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ReadOnlyProxyConfigError("Duplicate JSON key in proxy config")
        out[k] = v
    return out


def _looks_like_placeholder(value: str) -> bool:
    low = value.strip().lower()
    return any(marker in low for marker in _PLACEHOLDER_MARKERS)


def _assert_production_proxy_host(canonical_book: str, host: str) -> None:
    """Reject loopback, RFC1918 private, link-local, and unspecified proxy hosts in prod mode."""
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    low = bare.rstrip(".").lower()
    if (
        low in _FORBIDDEN_LOCAL_HOSTNAMES
        or low.endswith(".localhost")
        or low.endswith(".local")
    ):
        raise ReadOnlyProxyConfigError(
            f"Proxy entry for {canonical_book} forbids local/loopback host in production mode"
        )
    if bare.isdigit():
        raise ReadOnlyProxyConfigError(
            f"Proxy entry for {canonical_book} forbids ambiguous integer host in production mode"
        )
    try:
        ip_obj = ipaddress.ip_address(bare)
    except ValueError:
        parts = [p for p in bare.split(".") if p]
        if parts and all(_NUMERIC_LABEL_RE.fullmatch(p) for p in parts):
            raise ReadOnlyProxyConfigError(
                f"Proxy entry for {canonical_book} forbids non-canonical numeric host in production mode"
            ) from None
        return

    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped

    if (
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or any(ip_obj in net for net in _FORBIDDEN_PROXY_NETWORKS if ip_obj.version == net.version)
    ):
        raise ReadOnlyProxyConfigError(
            f"Proxy entry for {canonical_book} forbids loopback/private/link-local/unspecified "
            "host in production mode"
        )


def _validate_proxy_fields(
    canonical_book: str,
    *,
    scheme_raw: Any,
    host_raw: Any,
    port_raw: Any,
    username: Any,
    password: Any,
    allow_local_proxy: bool = False,
    allow_unauth_proxy: bool = False,
) -> ProxyRoute:
    if not isinstance(scheme_raw, str) or scheme_raw.strip().lower() not in ("http", "https", "socks5"):
        raise ReadOnlyProxyConfigError(
            f"Proxy entry for {canonical_book} requires type/scheme 'http', 'https' or 'socks5'"
        )
    scheme = scheme_raw.strip().lower()

    if (
        not isinstance(host_raw, str)
        or not host_raw.strip()
        or _looks_like_placeholder(host_raw)
        or not _HOST_RE.fullmatch(host_raw.strip())
    ):
        raise ReadOnlyProxyConfigError(
            f"Proxy entry for {canonical_book} has missing, invalid, or placeholder host"
        )
    host = host_raw.strip()
    if not allow_local_proxy:
        _assert_production_proxy_host(canonical_book, host)

    if isinstance(port_raw, bool) or not isinstance(port_raw, int) or not (1 <= port_raw <= 65535):
        raise ReadOnlyProxyConfigError(
            f"Proxy entry for {canonical_book} requires integer port in 1..65535"
        )

    if (username is None) != (password is None):
        raise ReadOnlyProxyConfigError(
            f"Proxy entry for {canonical_book} must specify both username and password or neither"
        )
    if not allow_unauth_proxy and (username is None or password is None):
        raise ReadOnlyProxyConfigError(
            f"Proxy entry for {canonical_book} requires non-empty username and password in production mode"
        )
    if username is not None and password is not None:
        if (
            not isinstance(username, str)
            or not username.strip()
            or ":" in username
            or _CTRL_RE.search(username)
            or _looks_like_placeholder(username)
        ):
            raise ReadOnlyProxyConfigError(
                f"Proxy entry for {canonical_book} has invalid or placeholder username"
            )
        if (
            not isinstance(password, str)
            or not password
            or _CTRL_RE.search(password)
            or _looks_like_placeholder(password)
        ):
            raise ReadOnlyProxyConfigError(
                f"Proxy entry for {canonical_book} has invalid or placeholder password"
            )
        try:
            if scheme == "socks5" and max(len(username.encode()), len(password.encode())) > 255:
                raise ReadOnlyProxyConfigError("SOCKS5 credentials exceed 255 bytes")
        except UnicodeEncodeError:
            raise ReadOnlyProxyConfigError("Invalid UTF-8 proxy credentials") from None

    return ProxyRoute(
        bookmaker=canonical_book,
        scheme=scheme,
        host=host,
        port=port_raw,
        username=username,
        password=password,
    )


def _parse_proxy_url_string(
    canonical_book: str,
    raw_url: str,
    *,
    allow_local_proxy: bool = False,
    allow_unauth_proxy: bool = False,
) -> ProxyRoute:
    s = raw_url.strip()
    if not s or s.lower() == "direct":
        raise ReadOnlyProxyConfigError(f"DIRECT or empty proxy string forbidden for {canonical_book}")
    if _looks_like_placeholder(s):
        raise ReadOnlyProxyConfigError(f"Placeholder proxy URL forbidden for {canonical_book}")
    if re.search(r"[\s\x00-\x1f]|%(?![0-9a-fA-F]{2})", s):
        raise ReadOnlyProxyConfigError(f"Malformed proxy URL for {canonical_book}")
    try:
        parts = urlsplit(s)
        username = unquote(parts.username, errors="strict") if parts.username is not None else None
        password = unquote(parts.password, errors="strict") if parts.password is not None else None
    except ValueError:
        raise ReadOnlyProxyConfigError(f"Malformed proxy URL for {canonical_book}") from None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ReadOnlyProxyConfigError(
            f"Proxy URL for {canonical_book} must not contain path, query, or fragment"
        )
    try:
        port = parts.port
    except ValueError:
        raise ReadOnlyProxyConfigError(
            f"Proxy URL for {canonical_book} has invalid port"
        ) from None
    return _validate_proxy_fields(
        canonical_book,
        scheme_raw=parts.scheme,
        host_raw=parts.hostname,
        port_raw=port,
        username=username,
        password=password,
        allow_local_proxy=allow_local_proxy,
        allow_unauth_proxy=allow_unauth_proxy,
    )


def _parse_proxy_entry(
    canonical_book: str,
    entry: Any,
    *,
    allow_local_proxy: bool = False,
    allow_unauth_proxy: bool = False,
) -> ProxyRoute:
    if entry is None:
        raise ReadOnlyProxyConfigError(f"Proxy entry for {canonical_book} is null (direct forbidden)")
    if isinstance(entry, str):
        return _parse_proxy_url_string(
            canonical_book,
            entry,
            allow_local_proxy=allow_local_proxy,
            allow_unauth_proxy=allow_unauth_proxy,
        )
    if not isinstance(entry, Mapping):
        raise ReadOnlyProxyConfigError(
            f"Proxy entry for {canonical_book} must be a JSON object or HTTP, HTTPS or SOCKS5 proxy URL"
        )

    if entry.keys() - {"mode", "type", "scheme", "host", "port", "username", "password", "url"}:
        raise ReadOnlyProxyConfigError("Proxy entry contains disallowed keys")
    if "mode" in entry:
        mode_raw = entry["mode"]
        if not isinstance(mode_raw, str) or mode_raw.strip().lower() != "proxy":
            raise ReadOnlyProxyConfigError("Invalid proxy mode (DIRECT forbidden)")

    if "type" in entry and "scheme" in entry and entry["type"] != entry["scheme"]:
        raise ReadOnlyProxyConfigError(f"Conflicting proxy schemes for {canonical_book}")
    if "url" in entry:
        if not isinstance(entry["url"], str) or entry.keys() - {"mode", "url"}:
            raise ReadOnlyProxyConfigError(f"Ambiguous proxy URL for {canonical_book}")
        return _parse_proxy_url_string(
            canonical_book,
            entry["url"],
            allow_local_proxy=allow_local_proxy,
            allow_unauth_proxy=allow_unauth_proxy,
        )

    return _validate_proxy_fields(
        canonical_book,
        scheme_raw=entry.get("type", entry.get("scheme")),
        host_raw=entry.get("host"),
        port_raw=entry.get("port"),
        username=entry.get("username"),
        password=entry.get("password"),
        allow_local_proxy=allow_local_proxy,
        allow_unauth_proxy=allow_unauth_proxy,
    )


def load_and_validate_proxy_route(
    proxy_config_path: str | Path,
    bookmaker: str,
    allow_unauth_or_local_proxy: bool = False,
    *,
    _allow_local_proxy_only: bool = False,
) -> ProxyRoute:
    """Load, permission-check (``<= 0600``), normalize, and validate a bookmaker proxy route.

    Strictly forbids ``default`` / ``_default`` wildcards, ``direct`` mode, placeholders,
    duplicate alias keys, symlinks, and FIFOs (via ``O_NONBLOCK`` + ``S_ISREG``).
    In default production mode (``allow_unauth_or_local_proxy=False``), requires non-empty
    username & password AND rejects loopback, RFC1918 private, link-local, and unspecified
    proxy hosts.
    """
    canonical_book = canonical_bookmaker(bookmaker)
    if canonical_book not in ALL_READONLY_BOOKMAKERS:
        raise ReadOnlyProxyConfigError(f"Unsupported bookmaker for proxy routing: {bookmaker!r}")

    path = Path(proxy_config_path)
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(str(path), open_flags)
    except OSError as exc:
        raise ReadOnlyProxyConfigError(
            f"Proxy config unavailable or symlink rejected: {path} ({exc.__class__.__name__})"
        ) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ReadOnlyProxyConfigError(f"Proxy config is not a regular file: {path}")
        if info.st_size <= 0 or info.st_size > 65536:
            raise ReadOnlyProxyConfigError(f"Proxy config size out of bounds (1..65536 bytes): {path}")
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            raise ReadOnlyProxyConfigError(
                f"Proxy config {path} permissions {oct(mode)} are too permissive (must be <= 0600)"
            )
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            try:
                raw_data = json.load(handle, object_pairs_hook=_unique_json_pairs)
            except (ValueError, RecursionError):
                raise ReadOnlyProxyConfigError("Invalid proxy config JSON") from None
    finally:
        if fd >= 0:
            os.close(fd)

    if not isinstance(raw_data, Mapping):
        raise ReadOnlyProxyConfigError("Proxy config root must be a JSON object")

    normalized_entries: dict[str, Any] = {}
    for raw_key, raw_val in raw_data.items():
        if raw_key in ("default", "_default"):
            raise ReadOnlyProxyConfigError(
                f"Wildcard proxy key {raw_key!r} is forbidden; configure each bookmaker explicitly"
            )
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ReadOnlyProxyConfigError("Proxy config contains empty bookmaker key")
        norm_key = raw_key if raw_key in bookmaker_registry.SESSION_BOOKS else canonical_bookmaker(raw_key)
        if norm_key not in bookmaker_registry.SESSION_BOOKS:
            raise ReadOnlyProxyConfigError("Proxy config contains unrecognized bookmaker key")
        if norm_key in normalized_entries:
            raise ReadOnlyProxyConfigError(
                f"Proxy config contains duplicate alias keys mapping to {norm_key!r}"
            )
        normalized_entries[norm_key] = raw_val

    if canonical_book not in normalized_entries:
        raise ReadOnlyProxyConfigError(
            f"Proxy config {path} missing explicit entry for bookmaker {canonical_book!r} (no direct or wildcard fallback)"
        )

    return _parse_proxy_entry(
        canonical_book,
        normalized_entries[canonical_book],
        allow_local_proxy=bool(allow_unauth_or_local_proxy or _allow_local_proxy_only),
        allow_unauth_proxy=bool(allow_unauth_or_local_proxy),
    )


def preflight_proxy_tcp(route: ProxyRoute, *, timeout_s: float = 5.0, allow_loopback: bool = False) -> None:
    """Verify upstream proxy TCP host:port is reachable (fail-closed, zero direct fallback)."""
    try:
        preflight_tcp(route.host, route.port, timeout_s, allow_loopback=allow_loopback)
    except (OSError, ValueError):
        raise ReadOnlyProxyConfigError(
            f"Upstream proxy for {route.bookmaker} is unreachable or forbidden; refusing direct fallback"
        ) from None


def build_chrome_proxy_args(relay_port: int) -> tuple[str, ...]:
    """Exact Chromium anti-leak proxy flags matching ``tools/prefill.py``."""
    if isinstance(relay_port, bool) or not isinstance(relay_port, int) or not (1 <= relay_port <= 65535):
        raise ValueError(f"Invalid loopback relay port: {relay_port!r}")
    return (
        f"--proxy-server=http://127.0.0.1:{relay_port}",
        "--proxy-bypass-list=<-loopback>",
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        "--disable-quic",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    )


def build_offline_fixture_chrome_args(*, playwright: bool = False) -> tuple[str, ...]:
    """Isolate local fixtures, including reused profiles. Playwright supplies its own defaults."""
    return (
        *(() if playwright else chrome_keychain_args()),
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        "--disable-quic",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    )


def _validate_offline_fixture_url(url: str) -> None:
    assert_safe_navigation_url(url, allow_about_blank=False)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ReadOnlyProxyConfigError(
            f"--offline-fixture strictly requires 127.0.0.1/localhost URL, refused host {host!r}"
        )


def resolve_profile_dir(
    canonical_book: str,
    *,
    user_data_dir: Optional[str] = None,
    profiles_root: Optional[str] = None,
) -> Optional[Path]:
    """Validate and resolve a persistent per-bookmaker profile path fail-closed.

    Rejects path traversal (``..``), control characters, unknown bookmakers, and symlinks.
    When ``user_data_dir`` is given it takes precedence; otherwise ``profiles_root``
    resolves strictly to ``<profiles_root>/<canonical_book>``.
    """
    norm_book = canonical_bookmaker(canonical_book)
    if norm_book not in ALL_READONLY_BOOKMAKERS:
        raise ValueError(
            f"Unsupported bookmaker for profile resolution: {canonical_book!r}; "
            f"expected one of {ALL_READONLY_BOOKMAKERS}"
        )

    def _validate_dir_path(raw: str, label: str) -> Path:
        cleaned = raw.strip()
        if not cleaned or _CTRL_RE.search(cleaned):
            raise ReadOnlyLockViolationError(f"Invalid {label}: must be non-empty without control chars")
        p = Path(cleaned)
        if ".." in p.parts:
            raise ReadOnlyLockViolationError(f"Refusing path traversal in {label}: {cleaned!r}")
        try:
            st = os.lstat(str(p))
            if stat.S_ISLNK(st.st_mode):
                raise ReadOnlyLockViolationError(f"Refusing symlinked {label}: {cleaned!r}")
            if not stat.S_ISDIR(st.st_mode):
                raise ReadOnlyLockViolationError(f"{label} exists and is not a directory: {cleaned!r}")
        except FileNotFoundError:
            pass
        return p

    if user_data_dir is not None and user_data_dir.strip():
        return _validate_dir_path(user_data_dir, "--user-data-dir")

    if profiles_root is not None and profiles_root.strip():
        root_path = _validate_dir_path(profiles_root, "--profiles-root")
        target = root_path / norm_book
        if target.parent != root_path or target.name != norm_book:
            raise ReadOnlyLockViolationError(
                f"Resolved profile path escaped profiles root for {norm_book!r}"
            )
        return _validate_dir_path(str(target), "persistent profile dir")

    return None


def _write_private_json(path: str | Path, payload: Mapping[str, Any]) -> None:
    raw = (json.dumps(sanitize_payload(payload), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    _atomic_write_bytes_0600(path, raw)


def _load_prefill_relay():
    from tools.prefill_proxy import relay

    return relay


def _require_account_access(bookmaker: str, url: str) -> None:
    if bookmaker_registry.account_navigation_stopped(bookmaker, url):
        raise ReadOnlyLockViolationError("access_stop")


def _require_observed_access(bookmaker: str, page: Any, response: Any) -> None:
    """Reject observed redirects before inspecting the page or taking a screenshot."""
    current = page.url
    _require_account_access(bookmaker, current)
    meta = _extract_response_meta(response)
    reported = meta.get("url") or current
    _require_account_access(bookmaker, reported)
    for hop in meta.get("redirect_chain", ()):
        if not isinstance(hop, Mapping):
            raise ReadOnlyLockViolationError("access_stop")
        source = hop.get("url") or reported
        _require_account_access(bookmaker, source)
        if hop.get("location"):
            _require_account_access(bookmaker, urljoin(source, hop["location"]))


def _run_cdp_probe(
    *,
    bookmaker: str,
    url: str,
    chrome_bin: Optional[str],
    cdp_port: int,
    user_data_dir: Optional[str],
    headless: bool,
    extra_args: Sequence[str],
    timeout_ms: int,
    ticket_id: Optional[str],
    allowed_frame_origins: Optional[Sequence[str]],
    screenshot_out: Optional[str],
) -> ReadOnlyProbeReport:
    assert_safe_navigation_url(url, allow_about_blank=False)
    _require_account_access(bookmaker, url)
    with launch_readonly_cdp_browser(
        chrome_bin=chrome_bin,
        cdp_port=cdp_port,
        user_data_dir=user_data_dir,
        headless=headless,
        extra_args=extra_args,
        timeout_ms=timeout_ms,
    ) as page:
        _require_account_access(bookmaker, url)
        response_meta = page.goto(url, timeout_ms=timeout_ms)
        _require_observed_access(bookmaker, page, response_meta)
        report = probe_readonly_page(
            bookmaker,
            page,
            ticket_id=ticket_id,
            response_meta=response_meta,
            allowed_frame_origins=allowed_frame_origins,
        )
        if screenshot_out and not report.gate.blocked and report.gate.kind is AccessGateKind.NONE:
            page.screenshot(path=screenshot_out, full_page=True)
        return report


def _run_playwright_probe(
    *,
    bookmaker: str,
    url: str,
    chrome_bin: Optional[str],
    user_data_dir: Optional[str],
    headless: bool,
    extra_args: Sequence[str],
    timeout_ms: int,
    ticket_id: Optional[str],
    allowed_frame_origins: Optional[Sequence[str]],
    screenshot_out: Optional[str],
) -> ReadOnlyProbeReport:
    assert_safe_navigation_url(url, allow_about_blank=False)
    _require_account_access(bookmaker, url)
    from playwright.sync_api import sync_playwright

    binary = detect_chrome_binary(chrome_bin)
    launch_args = [
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--password-store=basic",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "--metrics-recording-only",
        "--renderer-process-limit=1",
        "--window-size=1280,920",
        *[str(a) for a in extra_args],
    ]
    assert_safe_chrome_args(launch_args)
    with sync_playwright() as pw:
        browser = None
        context = None
        page = None
        try:
            if user_data_dir:
                pdir = Path(user_data_dir)
                if ".." in pdir.parts:
                    raise ReadOnlyLockViolationError(f"Refusing path traversal in user_data_dir: {pdir}")
                if pdir.is_symlink():
                    raise ReadOnlyLockViolationError(f"Refusing symlinked user_data_dir: {pdir}")
                pdir.mkdir(parents=True, mode=0o700, exist_ok=True)
                try:
                    os.chmod(str(pdir), 0o700)
                except OSError:
                    pass
                cleanup_stale_singleton_locks(pdir)
                kwargs: dict[str, Any] = {
                    "headless": headless,
                    "args": launch_args,
                    "timeout": timeout_ms,
                }
                if binary:
                    kwargs["executable_path"] = binary
                else:
                    kwargs["channel"] = "chrome"
                context = pw.chromium.launch_persistent_context(str(pdir), **kwargs)
                page = context.pages[0] if context.pages else context.new_page()
            else:
                kwargs = {
                    "headless": headless,
                    "args": launch_args,
                    "timeout": timeout_ms,
                }
                if binary:
                    kwargs["executable_path"] = binary
                else:
                    kwargs["channel"] = "chrome"
                browser = pw.chromium.launch(**kwargs)
                context = browser.new_context(viewport={"width": 1280, "height": 920})
                page = context.new_page()

            _require_account_access(bookmaker, url)
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            _require_observed_access(bookmaker, page, response)
            report = probe_readonly_page(
                bookmaker,
                page,
                ticket_id=ticket_id,
                response_meta=response,
                allowed_frame_origins=allowed_frame_origins,
            )
            if screenshot_out and not report.gate.blocked and report.gate.kind is AccessGateKind.NONE:
                png_bytes = page.screenshot(full_page=True)
                _atomic_write_bytes_0600(screenshot_out, png_bytes)
            return report
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m surebet.execution.readers.cli",
        description="Strictly READ-ONLY Phase B browser inspection CLI (zero clicks, fail-closed proxy).",
    )
    parser.add_argument(
        "--bookmaker",
        required=True,
        help=f"Target bookmaker name or alias ({', '.join(bookmaker_registry.SESSION_BOOKS)}).",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Target URL to inspect read-only (defaults to bookmaker's safe public landing URL).",
    )
    parser.add_argument(
        "--backend",
        choices=("cdp", "playwright"),
        default="cdp",
        help="Browser inspection backend: 'cdp' (default, zero pip deps) or 'playwright'.",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=None,
        help=f"Loopback CDP port for --backend cdp (default: env {PHASE_B_RO_CDP_PORT_ENV} or {DEFAULT_CDP_PORT}; 0=ephemeral).",
    )
    parser.add_argument(
        "--report-out",
        default=None,
        help="Path to write 0600 sanitized JSON report.",
    )
    parser.add_argument(
        "--screenshot-out",
        default=None,
        help="Unredacted PNG path (0600), only for --offline-fixture with a clear access gate.",
    )
    parser.add_argument(
        "--proxy-config",
        default=None,
        help=f"Path to 0600/0400 proxy JSON (fallback: {PHASE_B_PROXY_CONFIG_ENV} / {PHASE_B_RO_PROXY_CONFIG_ENV}).",
    )
    parser.add_argument(
        "--chrome-bin",
        default=None,
        help="Explicit Chromium/Chrome binary path (fallback: PHASE_B_CHROME_BIN or OS auto-detect).",
    )
    parser.add_argument(
        "--user-data-dir",
        default=None,
        help="Optional isolated browser profile directory (0700).",
    )
    parser.add_argument(
        "--profiles-root",
        default=None,
        help=(
            "Optional persistent per-bookmaker profiles root (resolves <root>/<CanonicalBookmaker> "
            f"with 0700; fallback env {PHASE_B_RO_PROFILES_DIR_ENV} in non-offline mode when --user-data-dir is unset)."
        ),
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=25000,
        help="Navigation & inspection timeout in milliseconds (default: 25000).",
    )
    parser.add_argument(
        "--offline-fixture",
        action="store_true",
        help="Trusted synthetic fixtures only. Checks the loopback URL, not page content. Never use real data or profiles.",
    )
    parser.add_argument(
        "--allowed-frame-origin",
        action="append",
        default=None,
        help="Explicit allowed iframe origin (repeatable; used for MonacoBetSK local cross-origin tests).",
    )
    parser.add_argument(
        "--ticket-id",
        default=None,
        help="Optional ticket ID to focus receipt/storno read-only inspection.",
    )
    parser.add_argument(
        "--dry-run-preflight",
        action="store_true",
        help="Validate master locks, proxy permissions/schema, and TCP proxy reachability without launching Chromium.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run Chromium headed (for Xvfb :99 pilot sessions; default is headless).",
    )
    parser.add_argument(
        "--allow-loopback-proxy-for-test",
        action="store_true",
        help="Test-only opt-in permitting loopback/local proxy hosts (still requires auth; forbidden in production).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None, *, env: Optional[Mapping[str, str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    environ: Mapping[str, str] = os.environ if env is None else env

    try:
        # 1. Master read-only safety locks FIRST (fail-closed).
        assert_cli_pilot_locks(env=environ, offline_fixture=bool(args.offline_fixture))

        canonical_book = canonical_bookmaker(args.bookmaker)
        if canonical_book not in ALL_READONLY_BOOKMAKERS:
            raise ValueError(
                f"Unsupported bookmaker {args.bookmaker!r}; expected one of {ALL_READONLY_BOOKMAKERS}"
            )
        spec = get_selector_spec(canonical_book)
        target_url = args.url if args.url is not None else spec.default_probe_url
        # 2. Enforce strict http(s):// navigation URL in ALL modes (including --dry-run-preflight & --offline-fixture).
        assert_safe_navigation_url(target_url, allow_about_blank=False)
        if not args.dry_run_preflight:
            _require_account_access(canonical_book, target_url)

        if args.cdp_port is not None:
            cdp_port = assert_cdp_port_allowed(int(args.cdp_port))
        else:
            raw_port = environ.get(PHASE_B_RO_CDP_PORT_ENV)
            if raw_port is not None and raw_port.strip():
                if not raw_port.strip().isdigit():
                    raise ValueError(f"Invalid {PHASE_B_RO_CDP_PORT_ENV}={raw_port!r}")
                cdp_port = assert_cdp_port_allowed(int(raw_port.strip()))
            else:
                cdp_port = assert_cdp_port_allowed(DEFAULT_CDP_PORT)

        effective_profiles_root = args.profiles_root
        if effective_profiles_root is None and not args.user_data_dir and not args.offline_fixture:
            env_profiles_dir = environ.get(PHASE_B_RO_PROFILES_DIR_ENV)
            if env_profiles_dir and env_profiles_dir.strip():
                effective_profiles_root = env_profiles_dir.strip()
        resolved_profile_dir = resolve_profile_dir(
            canonical_book,
            user_data_dir=args.user_data_dir,
            profiles_root=effective_profiles_root,
        )
        effective_user_data_dir = str(resolved_profile_dir) if resolved_profile_dir is not None else None

        route: Optional[ProxyRoute] = None
        if args.offline_fixture:
            if not args.url:
                raise ReadOnlyProxyConfigError("--offline-fixture requires explicit loopback --url")
            _validate_offline_fixture_url(target_url)
        else:
            proxy_cfg_path = (
                args.proxy_config
                or environ.get(PHASE_B_PROXY_CONFIG_ENV)
                or environ.get(PHASE_B_RO_PROXY_CONFIG_ENV)
            )
            if not proxy_cfg_path:
                raise ReadOnlyProxyConfigError(
                    "Proxy config is required for non-offline inspection "
                    f"(pass --proxy-config or set {PHASE_B_PROXY_CONFIG_ENV})"
                )
            route = load_and_validate_proxy_route(
                proxy_cfg_path,
                canonical_book,
                _allow_local_proxy_only=bool(args.allow_loopback_proxy_for_test),
            )
            preflight_proxy_tcp(route, allow_loopback=bool(args.allow_loopback_proxy_for_test))

        if args.dry_run_preflight:
            preflight_summary: dict[str, Any] = {
                "ok": True,
                "mode": "dry_run_preflight",
                "readonly_mode": True,
                "bookmaker": canonical_book,
                "target_url": sanitize_text(target_url),
                "backend": args.backend,
                "cdp_port": cdp_port,
                "offline_fixture": bool(args.offline_fixture),
                "profile_mode": "persistent" if effective_user_data_dir else "ephemeral",
                "user_data_dir": effective_user_data_dir,
                "proxy_route": (
                    {
                        "scheme": route.scheme,
                        "authenticated": bool(route.username),
                    }
                    if route is not None
                    else None
                ),
                "chrome_bin_detected": detect_chrome_binary(args.chrome_bin),
                "locks": {
                    PHASE_B_LIVE_EXECUTION_ENV: environ.get(PHASE_B_LIVE_EXECUTION_ENV, "0"),
                    PHASE_B_READONLY_ONLY_ENV: environ.get(PHASE_B_READONLY_ONLY_ENV),
                },
                "observed_at": time.time(),
            }
            if args.report_out:
                _write_private_json(args.report_out, preflight_summary)
            sys.stdout.write(json.dumps(sanitize_payload(preflight_summary), indent=2) + "\n")
            return 0

        relay_failed = False
        report: Optional[ReadOnlyProbeReport] = None
        probe_exc: Optional[Exception] = None
        with ExitStack() as stack:
            relay_handle = None
            if route is not None:
                relay_fn = _load_prefill_relay()
                relay_handle = stack.enter_context(
                    relay_fn(route.scheme, route.host, route.port, route.username, route.password)
                )
                extra_args: tuple[str, ...] = build_chrome_proxy_args(relay_handle.port)
            else:
                extra_args = build_offline_fixture_chrome_args(playwright=args.backend == "playwright")

            # Page pixels cannot be sanitized like JSON. In particular a relay failure may
            # invalidate the apparent page verdict after the backend has already returned.
            screenshot_out = args.screenshot_out if args.offline_fixture else None
            try:
                if args.backend == "cdp":
                    report = _run_cdp_probe(
                        bookmaker=canonical_book,
                        url=target_url,
                        chrome_bin=args.chrome_bin,
                        cdp_port=cdp_port,
                        user_data_dir=effective_user_data_dir,
                        headless=not bool(args.headed),
                        extra_args=extra_args,
                        timeout_ms=int(args.timeout_ms),
                        ticket_id=args.ticket_id,
                        allowed_frame_origins=args.allowed_frame_origin,
                        screenshot_out=screenshot_out,
                    )
                else:
                    report = _run_playwright_probe(
                        bookmaker=canonical_book,
                        url=target_url,
                        chrome_bin=args.chrome_bin,
                        user_data_dir=effective_user_data_dir,
                        headless=not bool(args.headed),
                        extra_args=extra_args,
                        timeout_ms=int(args.timeout_ms),
                        ticket_id=args.ticket_id,
                        allowed_frame_origins=args.allowed_frame_origin,
                        screenshot_out=screenshot_out,
                    )
            except Exception as exc:
                probe_exc = exc

            if relay_handle is not None and relay_handle.failed.is_set():
                relay_failed = True

        if relay_failed:
            now_ts = time.time()
            blocked_gate = AccessGateVerdict(
                blocked=True,
                kind=AccessGateKind.HTTP_407_PROXY_AUTH,
                reason="upstream_proxy_relay_failed_407_or_unreachable",
                http_status=407,
                url=sanitize_text(target_url),
                observed_at=now_ts,
            )
            failed_report = ReadOnlyProbeReport(
                bookmaker=canonical_book,
                page_url=sanitize_text(target_url),
                observed_at=now_ts,
                readonly_mode=True,
                gate=blocked_gate,
                warnings=("upstream_proxy_relay_failed",),
                metadata={
                    "backend": args.backend,
                    "proxy_relay_failed": True,
                },
            )
            sanitized = failed_report.to_sanitized_dict()
            if args.report_out:
                _write_private_json(args.report_out, sanitized)
            sys.stdout.write(json.dumps(sanitized, indent=2, ensure_ascii=False) + "\n")
            sys.stderr.write(
                f"ERROR: Upstream proxy relay failed for {canonical_book} "
                "(HTTP 407 proxy auth rejected or upstream unreachable; fail-closed)\n"
            )
            return 2

        if probe_exc is not None:
            raise probe_exc
        assert report is not None

        sanitized = report.to_sanitized_dict()
        if args.report_out:
            _write_private_json(args.report_out, sanitized)
        sys.stdout.write(json.dumps(sanitized, indent=2, ensure_ascii=False) + "\n")
        return 0

    except (ReadOnlyLockViolationError, ReadOnlyProxyConfigError, ValueError, KeyError, FileNotFoundError) as exc:
        sys.stderr.write(f"ERROR: {sanitize_text(str(exc))}\n")
        return 2
    except Exception as exc:
        sys.stderr.write(f"ERROR: {exc.__class__.__name__}: {sanitize_text(str(exc))}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "PHASE_B_ALLOW_DIRECT_ENV",
    "PHASE_B_PROXY_CONFIG_ENV",
    "PHASE_B_RO_CDP_PORT_ENV",
    "PHASE_B_RO_PROFILES_DIR_ENV",
    "PHASE_B_RO_PROXY_CONFIG_ENV",
    "PREFILL_PROXY_FAIL_CLOSED_ENV",
    "ProxyRoute",
    "assert_cli_pilot_locks",
    "build_arg_parser",
    "build_chrome_proxy_args",
    "build_offline_fixture_chrome_args",
    "load_and_validate_proxy_route",
    "main",
    "preflight_proxy_tcp",
    "resolve_profile_dir",
]

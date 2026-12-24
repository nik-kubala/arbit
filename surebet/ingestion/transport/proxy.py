"""Centralizovaná per-bookmaker proxy konfigurácia a fail-closed transport pre Python (C9).

Každá stávkovka má nezávislú konfiguráciu proxy (`proxies.json` + oddelený súbor tajomstiev
`proxy_secrets.json` s právami 0600). Prihlasovacie údaje nikdy nejdú do logov, diagnostiky,
bežných API odpovedí ani do `proxies.json`.

Bezpečnostné invarianty:
- Zlyhanie alebo neplatná konfigurácia zapnutej proxy NIKDY nesmie potichu spadnúť na priame spojenie.
- `session.trust_env = False` pri každom pripojení cez tento modul: prostredie (`HTTP_PROXY` atď.)
  nesmie neúmyselne presmerovať iného bookmakera.
- Test spojenia overuje iba TCP / handshake voči samotnej proxy (nikdy neposiela požiadavky na stávkovku).
- Tipos zachováva `ACCESS-STOP` a ostatné ochrany prístupu bez automatickej rotácie IP/trás a jeho
  autorizácia je výhradne cez proxy – chýbajúca/zakázaná trasa je `blocked:*`, nikdy `direct`.
"""
from __future__ import annotations

import base64
import hashlib
import uuid
import importlib.util
import json
import os
import re
import socket
import ssl
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from ... import bookmaker_config

SCHEMA = "surebet-proxies/1"
ENV_PROXIES_FILE = "SUREBET_PROXIES_FILE"
VALID_PROTOCOLS = ("http", "https", "socks5", "socks5h")
DEFAULT_BOOKMAKERS = ("fortuna", "nike", "tipos", "stake", "monacobet")

_CRED_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@")
_HOST_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]{1,253}$")


class ProxyConfigError(RuntimeError):
    """Neplatná alebo nepoužiteľná konfigurácia proxy – fail-closed."""


def redact_proxy_text(text: str | None) -> str:
    """Odstráni `user:pass@` z ľubovoľnej URL alebo chybovej správy pred logovaním/API."""
    if not text:
        return ""
    return _CRED_URL_RE.sub(r"\1***@", str(text))


def socks_available() -> bool:
    """Či je v aktuálnom Python prostredí nainštalovaný `socks` (PySocks) pre SOCKS5."""
    return importlib.util.find_spec("socks") is not None


@dataclass(frozen=True)
class _ProxyFields:
    bookmaker: str
    enabled: bool = False
    protocol: str = "http"
    host: str | None = None
    port: int | None = None
    username: str | None = None
    password: str | None = None
    credentials_ref: str | None = None
    source: str = "direct"                  # "proxies.json" | "bookmakers.json" | "direct"
    error: str | None = None


@dataclass(frozen=True, repr=False)
class ResolvedProxy(_ProxyFields):
    @property
    def private_route(self) -> bool:
        return self.bookmaker.strip().lower() in ("monacobet", "monacobetsk")

    def __repr__(self):
        if self.private_route:
            return f"ResolvedProxy({self.public_dict()!r})"
        return super().__repr__()

    @property
    def _error_code(self):
        if not self.private_route or not self.error:
            return self.error
        code = self.error.partition(":")[0]
        if code in ("invalid_protocol", "missing_proxy_secret", "proxy_config_missing", "proxy_config_unreadable",
                    "proxy_config_invalid", "proxy_secrets_unreadable", "proxy_secrets_invalid", "proxy_host_required",
                    "proxy_host_invalid", "proxy_port_invalid", "proxy_port_range", "socks5_unavailable_install_pysocks",
                    "source_policy_unavailable", "proxy_required", "proxy_entry_missing_or_disabled"):
            return code
        return "proxy_config_error"

    @property
    def effective_route(self) -> str:
        if not self.enabled:
            return "direct"
        if self.error:
            return f"blocked:{self._error_code}"
        if self.private_route:
            return "proxy"
        return f"{self.protocol}://{self.host}:{self.port}"

    def proxy_url(self) -> str | None:
        """Zostaví URL pre `requests.Session.proxies` (nikdy ju neloguj ani nevracaj do API)."""
        if not self.enabled:
            return None
        if self.error:
            raise ProxyConfigError(self._error_code)
        if not self.host or not self.port:
            raise ProxyConfigError("proxy_missing_host_or_port")
        scheme = self.protocol
        if scheme == "socks5":
            # Remote DNS cez proxy (ochrana pred DNS leakom pri SOCKS5)
            scheme = "socks5h"
        if scheme in ("socks5", "socks5h") and not socks_available():
            raise ProxyConfigError("socks5_unavailable_install_pysocks")
        auth = ""
        if self.username is not None and self.username != "":
            u = quote(self.username, safe="")
            p = quote(self.password or "", safe="")
            auth = f"{u}:{p}@"
        return f"{scheme}://{auth}{self.host}:{self.port}"

    def public_dict(self) -> dict[str, Any]:
        """Bezpečný pohľad pre API, diagnostiku a metriky – bez hesiel a používateľských mien."""
        private = self.private_route
        protocol = self.protocol if not private or self.protocol in VALID_PROTOCOLS else "invalid"
        return {
            "bookmaker": self.bookmaker,
            "enabled": self.enabled,
            "protocol": protocol if self.enabled else "direct",
            "host": self.host if self.enabled and not private else None,
            "port": self.port if self.enabled and not private else None,
            "has_credentials": bool(self.username or self.password or self.credentials_ref),
            "credentials_ref": None if private else self.credentials_ref,
            "source": self.source,
            "effective_route": self.effective_route,
            "error": redact_proxy_text(self._error_code) or None,
        }


def _atomic_write_json(path: Path, data: dict[str, Any], *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        if mode is not None:
            os.chmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        if mode is not None:
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _validate_host_port(host: Any, port: Any) -> tuple[str, int]:
    if not isinstance(host, str) or not host.strip():
        raise ProxyConfigError("proxy_host_required")
    h = host.strip()
    if any(c in h for c in ("/", "@", " ", "\r", "\n", "\t")) or not _HOST_RE.match(h):
        raise ProxyConfigError("proxy_host_invalid")
    if isinstance(port, bool):
        raise ProxyConfigError("proxy_port_invalid")
    try:
        p = int(port)
    except (TypeError, ValueError) as e:
        raise ProxyConfigError("proxy_port_invalid") from e
    if not (1 <= p <= 65535):
        raise ProxyConfigError("proxy_port_range")
    return h, p


def _resolve_secret(credentials_ref: str | None, secrets: dict[str, dict[str, str]]) -> tuple[str | None, str | None, str | None]:
    """Vráti (username, password, error). Pri neexistujúcej referencii vráti chybu (fail-closed)."""
    if not credentials_ref:
        return None, None, None
    ref = str(credentials_ref).strip()
    if ref.startswith("env:"):
        env_key = ref[4:].strip()
        raw = os.environ.get(env_key, "")
        if not raw:
            return None, None, f"missing_proxy_secret:{ref}"
        user, sep, pwd = raw.partition(":")
        return (user, pwd, None) if sep else (user, "", None)
    rec = secrets.get(ref)
    if isinstance(rec, dict) and rec.get("username") is not None:
        return str(rec.get("username") or ""), str(rec.get("password") or ""), None
    env_fallback = os.environ.get(f"SUREBET_PROXY_CRED_{re.sub(r'[^A-Za-z0-9_]', '_', ref).upper()}")
    if env_fallback:
        user, sep, pwd = env_fallback.partition(":")
        return (user, pwd, None) if sep else (user, "", None)
    return None, None, f"missing_proxy_secret:{ref}"


def test_proxy_connection(spec: ResolvedProxy, *, timeout: float = 5.0,
                          probe_fn: Callable[[ResolvedProxy, float], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Overí dosiahnuteľnosť a protokolový handshake samotnej proxy bez akéhokoľvek volania stávkovky."""
    if spec.private_route and not spec.enabled:
        return _private_test({"ok": False, "status": "config_error"})
    result = _probe(spec, timeout, probe_fn)
    return _private_test(result) if spec.private_route else result


def _private_test(result):
    # Aj starší last_test môže obsahovať adresu, text výnimky alebo nepovolené polia.
    if not isinstance(result, dict):
        return None
    status = result.get("status")
    if status not in ("connected", "direct", "unreachable", "config_error", "unsupported_protocol"):
        status = "unknown"
    ok = result.get("ok") is True
    error = None
    if not ok:
        error = "proxy_auth_required_407" if "proxy_auth_required_407" in str(result.get("error")) else "proxy_error"
    return {"ok": ok, "status": status, "error": error,
            "effective_route": "direct" if status == "direct" else "proxy" if ok else "failed:proxy",
            **{k: result[k] for k in ("tested_at", "latency_ms") if type(result.get(k)) in (int, float)}}


def _probe(spec, timeout, probe_fn):
    if probe_fn is not None:
        res = dict(probe_fn(spec, timeout))
        if res.get("error"):
            res["error"] = redact_proxy_text(str(res["error"]))
        return res
    started = time.monotonic()
    if not spec.enabled:
        return {
            "ok": True,
            "latency_ms": 0.0,
            "effective_route": "direct",
            "status": "direct",
            "error": None,
            "tested_at": time.time(),
        }
    if spec.error:
        return {
            "ok": False,
            "latency_ms": 0.0,
            "effective_route": spec.effective_route,
            "status": "config_error",
            "error": redact_proxy_text(spec.error),
            "tested_at": time.time(),
        }
    if spec.protocol in ("socks5", "socks5h") and not socks_available():
        return {
            "ok": False,
            "latency_ms": 0.0,
            "effective_route": "blocked:socks5_unavailable_install_pysocks",
            "status": "unsupported_protocol",
            "error": "socks5_unavailable_install_pysocks",
            "tested_at": time.time(),
        }
    try:
        from contextlib import ExitStack
        with ExitStack() as stack:
            sock = stack.enter_context(socket.create_connection((str(spec.host), int(spec.port)), timeout=timeout))
            if spec.protocol == "https":
                sock = stack.enter_context(ssl.create_default_context().wrap_socket(sock, server_hostname=spec.host))
            sock.settimeout(timeout)
            if spec.protocol in ("socks5", "socks5h"):
                # SOCKS5 greeting: version 5, 1 or 2 methods (0x00 no-auth, 0x02 user/pass)
                methods = b"\x00\x02" if spec.username else b"\x00"
                sock.sendall(bytes([5, len(methods)]) + methods)
                resp = sock.recv(2)
                if len(resp) < 2 or resp[0] != 5:
                    raise OSError("invalid_socks5_greeting")
                if resp[1] not in methods:
                    raise OSError("socks5_auth_method_rejected")
                if resp[1] == 0x02:
                    u = (spec.username or "").encode("utf-8")
                    p = (spec.password or "").encode("utf-8")
                    sock.sendall(bytes([1, len(u)]) + u + bytes([len(p)]) + p)
                    auth_resp = sock.recv(2)
                    if auth_resp != b"\x01\x00":
                        raise OSError("socks5_auth_failed")
            else:
                # HTTP/HTTPS proxy: pasívny OPTIONS/CONNECT bez cielenia stávkovky; TCP + validná HTTP odpoveď alebo TCP spojenie stačí
                hdrs = ["OPTIONS * HTTP/1.1", f"Host: {spec.host}:{spec.port}"]
                if spec.username:
                    tok = base64.b64encode(f"{spec.username}:{spec.password or ''}".encode("utf-8")).decode("ascii")
                    hdrs.append(f"Proxy-Authorization: Basic {tok}")
                hdrs.append("Connection: close")
                sock.sendall(("\r\n".join(hdrs) + "\r\n\r\n").encode("ascii"))
                first = sock.recv(64)
                if not re.match(rb"HTTP/1\.[01] \d{3}\b", first):
                    raise OSError("invalid_proxy_response")
                if first[9:12] == b"407":
                    raise OSError("proxy_auth_required_407")
                if first[9:12] == b"403":
                    raise OSError("proxy_denied_403")
                if spec.private_route and first[9:10] != b"2":
                    raise OSError("proxy_probe_rejected")
        latency = round((time.monotonic() - started) * 1000.0, 1)
        return {
            "ok": True,
            "latency_ms": latency,
            "effective_route": spec.effective_route,
            "status": "connected",
            "error": None,
            "tested_at": time.time(),
        }
    except (OSError, ValueError) as e:
        latency = round((time.monotonic() - started) * 1000.0, 1)
        return {
            "ok": False,
            "latency_ms": latency,
            "effective_route": f"failed:{spec.protocol}://{spec.host}:{spec.port}",
            "status": "unreachable",
            "error": redact_proxy_text(f"{type(e).__name__}: {e}"),
            "tested_at": time.time(),
        }


def apply_proxy_to_session(session, spec: ResolvedProxy | None) -> str:
    """Aplikuje `ResolvedProxy` na `requests.Session` fail-closed. Vráti `effective_route`."""
    # Vždy vypni ambientné HTTP_PROXY/HTTPS_PROXY, aby jedna stávkovka neovplyvnila druhú.
    session.trust_env = False
    if spec is None or not spec.enabled:
        session.proxies = {}
        return "direct"
    url = spec.proxy_url()
    session.proxies = {"http": url, "https": url}
    return spec.effective_route


class ProxyConfigStore:
    """Centrálne úložisko per-bookmaker proxy konfigurácie pre Inspector aj kolektory."""

    def __init__(self, path: str | Path, *, secrets_path: str | Path | None = None,
                 budgets_path: str | Path | None = None,
                 probe_fn: Callable[[ResolvedProxy, float], dict[str, Any]] | None = None):
        self.path = Path(path)
        self.secrets_path = Path(secrets_path) if secrets_path is not None else self.path.with_name("proxy_secrets.json")
        self._budgets_path = budgets_path
        self._probe_fn = probe_fn
        self._lock = threading.RLock()
        self.monaco_stop = None

    @staticmethod
    def _revision(stop, entry):
        if not stop:
            return None
        try:
            st = stop.stat()
        except FileNotFoundError:
            return None
        except OSError:
            return "unknown"
        data = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, entry.get("updated_at"), entry.get("credentials_ref"),
                entry.get("protocol"), entry.get("host"), entry.get("port"))
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()

    def resume_requested(self, stop):
        entry = self._load_public(required=True)["bookmakers"].get("monacobet", {})
        revision = self._revision(stop, entry)
        return bool(revision and revision != "unknown" and entry.get("enabled")
                    and entry.get("resume") == revision and 0 <= time.time() - entry.get("requested_at", 0) < 60)

    def request_resume(self, revision):
        with self._lock:
            row = self.view_one("monacobet")
            if not row["resume_allowed"] or revision != row["revision"]:
                return False
            spec = self.resolve("monacobet")
        probe = test_proxy_connection(spec, probe_fn=self._probe_fn)
        if not probe["ok"] or probe["status"] != "connected":
            return False
        with self._lock:
            doc = self._load_public(required=True)
            entry = doc["bookmakers"].get("monacobet", {})
            if revision != self._revision(self.monaco_stop, entry) or self.resolve("monacobet") != spec:
                return False
            entry.update(resume=revision, requested_at=time.time(), last_test=probe)
            _atomic_write_json(self.path, doc, mode=0o600)
            return True

    @staticmethod
    def _check_update(key, payload, prev, proto, host, port):
        if key == "monacobetsk" or (key == "monacobet" and payload.get("credentials_ref")):
            raise ProxyConfigError("invalid_proxy_reference")
        if key != "monacobet":
            if ((host, port, proto) != (prev.get("host"), prev.get("port"), prev.get("protocol"))
                    and host and prev.get("credentials_ref") and not payload.get("clear_credentials")
                    and not payload.get("credentials_ref")
                    and not (payload.get("username") and payload.get("password"))):
                raise ProxyConfigError("enter_both_credentials_or_clear")
            return
        if payload.get("enabled") is not True or proto not in VALID_PROTOCOLS or not host or not port:
            raise ProxyConfigError("proxy_required")
        changed = (host, port, proto) != (prev.get("host"), prev.get("port"), prev.get("protocol"))
        user, password = payload.get("username"), payload.get("password")
        if (bool(user) != bool(password) or (user and (not isinstance(user, str) or not isinstance(password, str)
                or ":" in user or payload.get("clear_credentials"))) or (changed and prev.get("credentials_ref")
                and not user and not payload.get("clear_credentials"))):
            raise ProxyConfigError("enter_both_credentials_or_clear")

    def _load_public(self, *, required: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError as e:
            if required:
                raise ProxyConfigError("proxy_config_missing") from e
            return {"schema": SCHEMA, "bookmakers": {}}
        except (OSError, ValueError) as e:
            raise ProxyConfigError("proxy_config_unreadable") from e
        if (not isinstance(raw, dict) or raw.get("schema") != SCHEMA
                or not isinstance(raw.get("bookmakers"), dict)
                or any(not isinstance(v, dict) or not isinstance(v.get("enabled"), bool)
                       for v in raw["bookmakers"].values())):
            raise ProxyConfigError("proxy_config_invalid")
        return raw

    def _load_secrets(self) -> dict[str, dict[str, str]]:
        # Chýbajúci súbor pri prvom nastavení je prázdny; poškodený nesmieme prepísať.
        try:
            raw = json.loads(self.secrets_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            raise ProxyConfigError("proxy_secrets_unreadable") from e
        if not isinstance(raw, dict) or any(not isinstance(v, dict) for v in raw.values()):
            raise ProxyConfigError("proxy_secrets_invalid")
        out: dict[str, dict[str, str]] = {}
        for k, v in raw.items():
            if isinstance(v, dict):
                out[str(k)] = {"username": str(v.get("username") or ""), "password": str(v.get("password") or "")}
        return out

    def _budgets(self) -> dict[str, bookmaker_config.SourceAuthorization]:
        try:
            return bookmaker_config.load_source_budgets(self._budgets_path)
        except Exception:
            return {}

    def resolve(self, bookmaker: str, *, required: bool = False) -> ResolvedProxy:
        key = str(bookmaker or "").strip().lower()
        with self._lock:
            pub = self._load_public(required=required)["bookmakers"].get(key)
            secrets = self._load_secrets() if pub and pub.get("credentials_ref") else {}
        if not isinstance(pub, dict) or not pub.get("enabled"):
            return ResolvedProxy(bookmaker=key, enabled=False, source="direct")
        proto = str(pub.get("protocol") or "http").strip().lower()
        if proto not in VALID_PROTOCOLS:
            return ResolvedProxy(bookmaker=key, enabled=True, protocol=proto,
                                 source="proxies.json", error=f"invalid_protocol:{proto}")
        try:
            host, port = _validate_host_port(pub.get("host"), pub.get("port"))
        except ProxyConfigError as e:
            return ResolvedProxy(bookmaker=key, enabled=True, protocol=proto,
                                 source="proxies.json", error=str(e))
        cred_ref = pub.get("credentials_ref")
        user, pwd, err = _resolve_secret(cred_ref, secrets)
        if err is None and proto in ("socks5", "socks5h") and not socks_available():
            err = "socks5_unavailable_install_pysocks"
        return ResolvedProxy(
            bookmaker=key,
            enabled=True,
            protocol=proto,
            host=host,
            port=port,
            username=user,
            password=pwd,
            credentials_ref=str(cred_ref) if cred_ref else None,
            source="proxies.json",
            error=err,
        )

    def save(self, bookmaker: str, payload: dict[str, Any]) -> dict[str, Any]:
        key = str(bookmaker or "").strip().lower()
        if not key or not re.match(r"^[a-z0-9_-]{2,32}$", key):
            raise ProxyConfigError("invalid_bookmaker_key")
        enabled = bool(payload.get("enabled"))
        proto = str(payload.get("protocol") or "http").strip().lower()
        if enabled and proto not in VALID_PROTOCOLS:
            raise ProxyConfigError("invalid_protocol" if key == "monacobet" else f"invalid_protocol:{proto}")
        mode = payload.get("mode")
        if mode is not None and (key != "tipsport" or mode != "direct" or enabled):
            raise ProxyConfigError("conflicting_proxy_mode")
        host, port = (None, None)
        if enabled:
            host, port = _validate_host_port(payload.get("host"), payload.get("port"))
        with self._lock:
            doc = self._load_public()
            secrets = self._load_secrets()
            prev = doc["bookmakers"].get(key) or {}
            self._check_update(key, payload, prev, proto, host, port)
            cred_ref = prev.get("credentials_ref")
            clear_creds = bool(payload.get("clear_credentials"))
            has_new_user = "username" in payload and payload.get("username") not in (None, "")
            has_new_pass = "password" in payload and payload.get("password") not in (None, "")
            if clear_creds:
                cred_ref = None
            elif has_new_user or has_new_pass:
                # A reader holding the old registry must never send new secrets to the old host.
                prev_sec = secrets.get(cred_ref, {})
                cred_ref = f"proxy:{key}:" + uuid.uuid4().hex
                secrets[cred_ref] = {
                    "username": str(payload.get("username")) if has_new_user else str(prev_sec.get("username") or ""),
                    "password": str(payload.get("password")) if has_new_pass else str(prev_sec.get("password") or ""),
                }
            elif payload.get("credentials_ref"):
                cred_ref = str(payload["credentials_ref"]).strip()
            entry = {
                "enabled": enabled,
                "protocol": proto if enabled else "http",
                "host": host,
                "port": port,
                "has_credentials": bool(cred_ref),
                "credentials_ref": cred_ref,
                "updated_at": time.time(),
                "last_test": prev.get("last_test") if (prev.get("host") == host and prev.get("port") == port and prev.get("protocol") == proto and prev.get("enabled") == enabled) else None,
            }
            if key == "monacobet":
                entry["last_test"] = _private_test(entry["last_test"])
            if key == "tipsport" and not enabled:
                # Vypnutá proxy zostáva uloženou alternatívou; vypnutie samo nepovoľuje direct.
                for field in ("host", "port", "protocol"):
                    if field in prev:
                        entry[field] = prev[field]
                if mode == "direct" or prev.get("mode") == "direct":
                    entry["mode"] = "direct"
            doc["bookmakers"][key] = entry
            _atomic_write_json(self.secrets_path, secrets, mode=0o600)
            _atomic_write_json(self.path, doc, mode=0o600)
            old = prev.get("credentials_ref")
            owned = old and (old == f"proxy:{key}" or str(old).startswith(f"proxy:{key}:")
                             or (key == "monacobet" and str(old).startswith("monacobet:")))
            if owned and old != cred_ref and not any(
                    b.get("credentials_ref") == old for b in doc["bookmakers"].values()):
                secrets.pop(old, None)
                _atomic_write_json(self.secrets_path, secrets, mode=0o600)
        return self.view_one(key)

    def test(self, bookmaker: str, payload: dict[str, Any] | None = None, *, timeout: float = 5.0) -> dict[str, Any]:
        key = str(bookmaker or "").strip().lower()
        if payload:
            # Test s neuloženými alebo práve zadanými údajmi bez ukladania hesiel do logov
            enabled = bool(payload.get("enabled", True))
            proto = str(payload.get("protocol") or "http").strip().lower()
            err = None
            host, port = None, None
            if enabled:
                if proto not in VALID_PROTOCOLS:
                    err = f"invalid_protocol:{proto}"
                else:
                    try:
                        host, port = _validate_host_port(payload.get("host"), payload.get("port"))
                    except ProxyConfigError as e:
                        err = str(e)
            with self._lock:
                secrets = self._load_secrets()
                prev = self._load_public()["bookmakers"].get(key) or {}
            self._check_update(key, payload, prev, proto, host, port)
            user = payload.get("username") or None
            pwd = payload.get("password") or None
            if user is None and prev.get("credentials_ref") and not payload.get("clear_credentials"):
                u2, p2, e2 = _resolve_secret(prev.get("credentials_ref"), secrets)
                user, pwd = u2, p2
                if err is None and e2 is not None:
                    err = e2
            spec = ResolvedProxy(bookmaker=key, enabled=enabled, protocol=proto, host=host, port=port,
                                 username=user, password=pwd, credentials_ref=prev.get("credentials_ref"),
                                 source="preview", error=err)
        else:
            spec = self.resolve(key)
        res = test_proxy_connection(spec, timeout=timeout, probe_fn=self._probe_fn)
        if not payload:
            with self._lock:
                doc = self._load_public()
                entry = doc["bookmakers"].setdefault(key, {"enabled": False, "protocol": "http", "host": None, "port": None})
                entry["last_test"] = res
                _atomic_write_json(self.path, doc, mode=0o600)
        return {"bookmaker": key, "test": res, "config": self.view_one(key)}

    def view_one(self, bookmaker: str) -> dict[str, Any]:
        key = str(bookmaker or "").strip().lower()
        spec = self.resolve(key)
        with self._lock:
            pub = self._load_public()["bookmakers"].get(key) or {}
        auth = self._budgets().get(key)
        if not spec.enabled and (spec.private_route or (auth is not None and auth.proxy_authorization_kind)):
            # Autorizácia výhradne cez proxy: chýbajúca trasa sa nesmie zobraziť ako direct.
            spec = ResolvedProxy(bookmaker=key, enabled=True, source="direct", error="proxy_required")
        revision = self._revision(self.monaco_stop, pub) if spec.private_route else None
        if spec.private_route and self.monaco_stop and self._revision(self.monaco_stop.with_name(self.monaco_stop.name + ".resuming"), pub):
            revision = "unknown"
        return {
            **spec.public_dict(),
            **({"revision": revision, "resume_allowed": bool(revision and revision != "unknown" and not spec.error)}
               if spec.private_route else {}),
            **({"effective_route": "explicit-direct" if pub.get("mode") == "direct"
                                   else "blocked:explicit_route_required",
                "protocol": pub.get("protocol"), "host": pub.get("host"), "port": pub.get("port"),
                "has_credentials": bool(pub.get("credentials_ref"))}
               if key == "tipsport" and not spec.enabled else {}),
            "bookmaker_name": auth.bookmaker if auth else key.capitalize(),
            "updated_at": pub.get("updated_at") if not spec.private_route or type(pub.get("updated_at")) in (int, float) else None,
            "last_test": _private_test(pub.get("last_test")) if spec.private_route else pub.get("last_test"),
            "active_restriction": ("ACCESS-STOP" if revision else None) if spec.private_route else (
                auth.active_restriction if auth else None),
            "proxy_authorization_kind": auth.proxy_authorization_kind if auth else None,
            "proxy_authorization_note": auth.proxy_authorization_note if auth else "",
            "socks5_supported": socks_available(),
        }

    def view_all(self, bookmakers: tuple[str, ...] = DEFAULT_BOOKMAKERS) -> dict[str, Any]:
        with self._lock:
            stored = list(self._load_public()["bookmakers"].keys())
        keys = list(dict.fromkeys([*bookmakers, *stored]))
        return {
            "schema": SCHEMA,
            "config_path": str(self.path),
            "socks5_supported": socks_available(),
            "bookmakers": [self.view_one(k) for k in keys],
        }


def resolve_proxy_for_bookmaker(bookmaker: str, *, bookmaker_cfg: bookmaker_config.BookmakerEffectiveConfig | None = None,
                                proxies_file: str | Path | None = None) -> ResolvedProxy:
    """Vyhodnotí proxy pre jedného bookmakera.

    Priorita:
      1. Centrálny `proxies.json` (`proxies_file` alebo `SUREBET_PROXIES_FILE`), ak pre bookmakera existuje zapnutý záznam.
      2. `bookmaker_cfg.proxy` z `surebet-bookmakers-config/1` (`bookmakers.json`), ak `mode != 'direct'`.
      3. `direct`.

    Ak zdroj dokumentuje autorizáciu výhradne cez proxy, platný register bez zapnutého záznamu alebo chýbajúca
    trasa vráti `blocked:*` – nikdy priame spojenie.
    """
    key = str(bookmaker or "").strip().lower()
    try:
        auth = bookmaker_config.load_source_budgets()[key]
    except (ValueError, KeyError, TypeError, OSError):
        return ResolvedProxy(bookmaker=key, enabled=True, source="source_budgets.json",
                             error="source_policy_unavailable")
    proxy_only = key == "monacobet" or bool(auth.proxy_authorization_kind)
    pf = proxies_file or os.environ.get(ENV_PROXIES_FILE)
    if pf:
        store = ProxyConfigStore(pf)
        try:
            spec = store.resolve(key, required=True)
        except ProxyConfigError as e:
            return ResolvedProxy(bookmaker=key, enabled=True, source="proxies.json", error=str(e))
        if spec.enabled or spec.error:
            return spec
        if proxy_only:
            return ResolvedProxy(bookmaker=key, enabled=True, source="proxies.json",
                                 error="proxy_entry_missing_or_disabled")
    if key == "monacobet":
        return ResolvedProxy(bookmaker=key, enabled=True, source="proxies.json", error="proxy_required")
    if bookmaker_cfg is not None and bookmaker_cfg.proxy.mode != "direct":
        ps = bookmaker_cfg.proxy
        secrets: dict[str, dict[str, str]] = {}
        if pf:
            secrets = ProxyConfigStore(pf)._load_secrets()
        user, pwd, err = _resolve_secret(ps.credentials_ref, secrets)
        if err is None and ps.mode in ("socks5", "socks5h") and not socks_available():
            err = "socks5_unavailable_install_pysocks"
        return ResolvedProxy(
            bookmaker=key,
            enabled=True,
            protocol=ps.mode,
            host=ps.host,
            port=ps.port,
            username=user,
            password=pwd,
            credentials_ref=ps.credentials_ref,
            source="bookmakers.json",
            error=err,
        )
    if proxy_only:
        return ResolvedProxy(bookmaker=key, enabled=True, source="direct", error="proxy_required")
    return ResolvedProxy(bookmaker=key, enabled=False, source="direct")


def register_proxy_routes(routes, store: ProxyConfigStore) -> None:
    """Registruje Inspector HTTP API pre per-bookmaker proxy konfiguráciu (`/api/proxies*`)."""

    def _list(q, _headers):
        try:
            return 200, store.view_all()
        except ProxyConfigError as e:
            return 503, {"error": str(e)}

    def _save(payload, q, _headers):
        if not isinstance(payload, dict):
            return 400, {"error": "json"}
        bk = str(payload.get("bookmaker") or q.get("bk") or "").strip().lower()
        if not bk:
            return 400, {"error": "bookmaker_required"}
        if payload.get("credentials_ref"):
            return 400, {"error": "invalid_proxy_reference"}
        try:
            rec = store.save(bk, payload)
        except ProxyConfigError as e:
            return 400, {"error": str(e)}
        return 200, {"ok": True, "bookmaker": bk, "config": rec, "all": store.view_all()}

    def _test(payload, q, _headers):
        if not isinstance(payload, dict):
            return 400, {"error": "json"}
        bk = str(payload.get("bookmaker") or q.get("bk") or "").strip().lower()
        if not bk:
            return 400, {"error": "bookmaker_required"}
        if payload.get("credentials_ref"):
            return 400, {"error": "invalid_proxy_reference"}
        preview = payload if any(k in payload for k in ("host", "port", "protocol", "enabled")) else None
        try:
            out = store.test(bk, preview)
        except ProxyConfigError as e:
            return 400, {"error": str(e)}
        return 200, {"ok": bool(out["test"].get("ok")), **out}

    def _resume(payload, q, _headers):
        if not isinstance(payload, dict) or payload.get("bookmaker") != "monacobet" or payload.get("confirmed") is not True:
            return 400, {"error": "confirmation_required"}
        try:
            if store.request_resume(payload.get("revision")):
                return 200, {"ok": True}
        except (ProxyConfigError, OSError):
            return 503, {"error": "proxy_unavailable"}
        return 409, {"error": "proxy_or_stop_changed"}

    routes.add_post("/api/proxies/resume", _resume)
    routes.add_get("/api/proxies", _list)
    routes.add_post("/api/proxies/save", _save)
    routes.add_post("/api/proxies/test", _test)

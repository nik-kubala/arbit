"""Centralizovaná per-bookmaker proxy konfigurácia a fail-closed transport pre Python (C9).

Každá stávkovka má nezávislú konfiguráciu proxy (`proxies.json` + oddelený súbor tajomstiev
`proxy_secrets.json` s právami 0600). Prihlasovacie údaje nikdy nejdú do logov, diagnostiky,
bežných API odpovedí ani do `proxies.json`.

Bezpečnostné invarianty:
- Zlyhanie alebo neplatná konfigurácia zapnutej proxy NIKDY nesmie potichu spadnúť na priame spojenie.
- `session.trust_env = False` pri každom pripojení cez tento modul: prostredie (`HTTP_PROXY` atď.)
  nesmie neúmyselne presmerovať iného bookmakera.
- Test overí tunel cez proxy na pevný neutrálny cieľ bez požiadavky na stávkovku.
- Tipos zachováva `ACCESS-STOP` a ostatné ochrany prístupu bez automatickej rotácie IP/trás a jeho
  autorizácia je výhradne cez proxy – chýbajúca/zakázaná trasa je `blocked:*`, nikdy `direct`.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import ipaddress
import json
import os
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from ... import bookmaker_config, proxy_probe
from ...bookmaker_registry import BOOK_KEYS, DISPLAY_NAMES
from ...proxy_probe import ERRORS

SCHEMA = "surebet-proxies/1"
ENV_PROXIES_FILE = "SUREBET_PROXIES_FILE"
VALID_PROTOCOLS = ("http", "https", "socks5", "socks5h")
DEFAULT_BOOKMAKERS = tuple(BOOK_KEYS.values())
_BOOK_NAMES = {key: DISPLAY_NAMES[book] for book, key in BOOK_KEYS.items()}

_HOST_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]{1,253}$")
_CONFIG_ERRORS = {
    "invalid_protocol": "Vyberte protokol proxy.",
    "missing_proxy_secret": "Chýbajú uložené prihlasovacie údaje. Zadajte ich znova alebo ich vymažte.",
    "proxy_host_required": "Zadajte adresu proxy.",
    "proxy_host_invalid": "Zadajte názov hostiteľa alebo IP adresu bez protokolu a portu.",
    "proxy_port_invalid": "Zadajte číselný port proxy.",
    "proxy_port_range": "Zadajte port od 1 do 65535.",
    "proxy_required": "Najprv nastavte a zapnite proxy.",
    "proxy_config_changed": "Konfigurácia proxy sa zmenila. Načítajte stránku znova a skontrolujte zmeny.",
    "proxy_or_stop_changed": "Zmenila sa proxy alebo revízia STOP. Načítajte aktuálny stav.",
    "proxy_unavailable": "Konfigurácia proxy nie je dostupná.",
    "proxy_config_missing": "Chýba konfigurácia proxy.",
    "proxy_config_invalid": "Neplatná konfigurácia proxy.",
    "proxy_config_unreadable": "Konfigurácia proxy sa nedá načítať.",
    "proxy_secrets_unreadable": "Prihlasovacie údaje sa nedajú načítať.",
    "proxy_secrets_invalid": "Uložené prihlasovacie údaje sú neplatné.",
    "source_policy_unavailable": "Pravidlá prístupu nie sú dostupné.",
    "proxy_entry_missing_or_disabled": "Proxy chýba alebo je vypnutá.",
    "invalid_proxy_reference": "Neplatný odkaz na prihlasovacie údaje.",
    "invalid_bookmaker_key": "Neplatná stávkovka.",
    "conflicting_proxy_mode": "Neplatný režim proxy.",
}


def _failure(code):
    detail = ERRORS.get(code) or _CONFIG_ERRORS.get(code)
    if not detail:
        return {"error": "proxy_error", "detail": "Overenie proxy zlyhalo."}
    return {"error": code, "detail": detail}


class ProxyConfigError(RuntimeError):
    """Neplatná alebo nepoužiteľná konfigurácia proxy – fail-closed."""


def redact_proxy_text(text: str | None) -> str:
    """Výnimka môže obsahovať aj samostatný host, URL alebo prihlasovacie údaje."""
    if not text:
        return ""
    code = str(text).partition(":")[0]
    if code in _CONFIG_ERRORS or code in ERRORS:
        return code
    if re.search(r"(?:HTTP|Tunnel connection failed:)\s+407\b|proxy_auth_required_407", str(text)):
        return "proxy_auth_required_407"
    return "proxy_error"


def socks_available() -> bool:
    """Či je v aktuálnom Python prostredí nainštalovaný `socks` (PySocks) pre SOCKS5."""
    return importlib.util.find_spec("socks") is not None


def _credential_error(protocol, user, password):
    if user is None and password is None:
        return None
    try:
        if not user or not user.strip() or ":" in user:
            return "proxy_credentials_invalid"
        if protocol in ("socks5", "socks5h"):
            if not password or max(len(user.encode()), len(password.encode())) > 255:
                return "proxy_credentials_invalid"
        else:
            (user + ":" + (password or "")).encode("latin-1")
    except UnicodeEncodeError:
        return "proxy_credentials_invalid"
    return None


@dataclass(frozen=True, repr=False)
class ResolvedProxy:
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

    def same_connection(self, other: ResolvedProxy) -> bool:
        # A masked form and explicit credentials may resolve to the same connection.
        return (self.bookmaker, self.enabled, self.protocol, self.host, self.port, self.username, self.password) == (
            other.bookmaker, other.enabled, other.protocol, other.host, other.port, other.username, other.password)

    @property
    def private_route(self) -> bool:
        return self.bookmaker.strip().lower() in ("monacobet", "monacobetsk")

    def __repr__(self):
        return f"ResolvedProxy({self.public_dict()!r})"

    @property
    def _error_code(self):
        return redact_proxy_text(self.error) or None

    @property
    def effective_route(self) -> str:
        if not self.enabled:
            return "direct"
        if self.error:
            return f"blocked:{self._error_code}"
        return "proxy"

    def proxy_url(self) -> str | None:
        """Zostaví URL pre `requests.Session.proxies` (nikdy ju neloguj ani nevracaj do API)."""
        if not self.enabled:
            return None
        if self.error:
            raise ProxyConfigError(self._error_code)
        if not self.host or not self.port:
            raise ProxyConfigError("proxy_missing_host_or_port")
        if error := _credential_error(self.protocol, self.username, self.password):
            raise ProxyConfigError(error)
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
        host = _normalize_host(self.host)
        if ":" in host:
            host = f"[{host}]"
        return f"{scheme}://{auth}{host}:{self.port}"

    def public_dict(self) -> dict[str, Any]:
        """Bezpečný pohľad pre API, diagnostiku a metriky – bez hesiel a používateľských mien."""
        protocol = self.protocol if self.protocol in VALID_PROTOCOLS else "invalid"
        return {
            "bookmaker": self.bookmaker,
            "enabled": self.enabled,
            "protocol": protocol if self.enabled else "direct",
            "host": None,
            "port": None,
            "has_credentials": bool(self.username or self.password or self.credentials_ref),
            "credentials_ref": None,
            "source": self.source,
            "effective_route": self.effective_route,
            "error": self._error_code,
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


def _normalize_host(host: Any) -> str:
    if not isinstance(host, str) or not host.strip():
        raise ProxyConfigError("proxy_host_required")
    h = host.strip()
    if not _HOST_RE.fullmatch(h):
        raise ProxyConfigError("proxy_host_invalid")
    if any(c in h for c in ":[]"):
        if h.startswith("[") and h.endswith("]"):
            h = h[1:-1]
        try:
            return str(ipaddress.IPv6Address(h))
        except ValueError:
            raise ProxyConfigError("proxy_host_invalid") from None
    return h


def _validate_host_port(host: Any, port: Any) -> tuple[str, int]:
    h = _normalize_host(host)
    if type(port) not in (int, str):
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
    if not ref.startswith("env:") and ref in secrets:
        rec = secrets[ref]
        user, pwd = rec.get("username"), rec.get("password")
    else:
        key = (ref[4:].strip() if ref.startswith("env:") else
               f"SUREBET_PROXY_CRED_{re.sub(r'[^A-Za-z0-9_]', '_', ref).upper()}")
        user, _, pwd = os.environ.get(key, "").partition(":")
    if not isinstance(user, str) or not user.strip() or ":" in user or not isinstance(pwd, str):
        return None, None, "missing_proxy_secret"
    return user, pwd, None


def test_proxy_connection(spec: ResolvedProxy, *, timeout: float = proxy_probe.TIMEOUT,
                          probe_fn: Callable[[ResolvedProxy, float], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Inspector dodáva klienta socketu. Zlyhanie klienta nikdy neskúša inú trasu."""
    error = spec._error_code
    if not spec.enabled or not spec.host or not spec.port or spec.protocol not in VALID_PROTOCOLS:
        error = error or "proxy_required"
    if spec.protocol in ("socks5", "socks5h") and not socks_available():
        error = "socks5_unavailable_install_pysocks"
    if error:
        return {"ok": False, "status": "config_error", "effective_route": "failed:proxy",
                "tested_at": time.time(), "latency_ms": 0, **_failure(error)}
    try:
        if probe_fn is not None:
            result = probe_fn(spec, timeout)
        else:
            route = dict(scheme=spec.protocol, host=spec.host, port=spec.port,
                         username=spec.username, password=spec.password)
            result = proxy_probe.probe(route, timeout, collector=True)
    except Exception:
        result = {"status": "unreachable", "error": "proxy_service_unavailable", "tested_at": time.time()}
    return _safe_test(result if isinstance(result, dict) else {})


def _safe_number(value):
    return value if type(value) in (int, float) and 0 <= value < 10**13 else None


def _safe_test(result):
    """Rovnaký filter pre sondu aj staré last_test vrátane starých textov výnimiek."""
    if not isinstance(result, dict):
        return None
    status = result.get("status")
    ok = result.get("ok") is True and status == "connected" and result.get("error") is None
    if not ok and status not in ("unreachable", "config_error", "unsupported_protocol"):
        status = "unknown"
    code = redact_proxy_text(result.get("error"))
    if code not in ERRORS:
        code = "proxy_config_error" if status == "config_error" else "proxy_error"
    return {"ok": ok, "status": status, "effective_route": "proxy" if ok else "failed:proxy",
            **({"error": None} if ok else _failure(code)),
            **{k: _safe_number(result.get(k)) for k in ("tested_at", "latency_ms")}}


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
        self._form_key = os.urandom(32)
        self.monaco_stop = None

    def _config_revision(self, key, entry):
        # Maskované polia nemožno kontrolovať na klientovi. História testov ani
        # obnova nemenia konfiguráciu; po reštarte treba formulár načítať znova.
        fields = ("enabled", "mode", "protocol", "host", "port", "credentials_ref", "updated_at")
        data = json.dumps([key, *(entry.get(k) for k in fields)]).encode()
        return hmac.digest(self._form_key, data, "sha256").hex()

    def _check_revision(self, key, payload, entry):
        if "config_revision" in payload and payload["config_revision"] != self._config_revision(key, entry):
            raise ProxyConfigError("proxy_config_changed")

    def _revision(self, stop, entry):
        if not stop:
            return None
        try:
            st = stop.stat()
        except FileNotFoundError:
            return None
        except OSError:
            return "unknown"
        # Kolektor overuje rovnakú verziu po schválení aj po prevzatí STOP.
        # Tajomstvo z prostredia nemá spoločnú overiteľnú verziu medzi procesmi.
        secret_version = None
        ref = entry.get("credentials_ref")
        if ref:
            ref = str(ref).strip()
            try:
                if ref.startswith("env:") or ref not in self._load_secrets():
                    return "unknown"
                sec = self.secrets_path.stat()
            except (OSError, ProxyConfigError):
                return "unknown"
            secret_version = (sec.st_dev, sec.st_ino, sec.st_mtime_ns, sec.st_ctime_ns, sec.st_size)
        data = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, entry.get("enabled"),
                entry.get("updated_at"), entry.get("credentials_ref"), secret_version,
                entry.get("protocol"), entry.get("host"), entry.get("port"))
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()

    def resume_requested(self, stop):
        entry = self._load_public(required=True)["bookmakers"].get("monacobet", {})
        if not entry.get("enabled") or not entry.get("resume"):
            return False
        revision = self._revision(stop, entry)
        return bool(revision and revision != "unknown"
                    and entry.get("resume") == revision and 0 <= time.time() - entry.get("requested_at", 0) < 60)

    def request_resume(self, revision):
        return self._resume_error(revision) is None

    def _resume_error(self, revision):
        with self._lock:
            row = self.view_one("monacobet")
            if not revision or revision != row["revision"] or revision == "unknown":
                return "proxy_or_stop_changed"
            if not row["resume_allowed"]:
                return row["error"] or "proxy_required"
            spec = self.resolve("monacobet")
        probe = test_proxy_connection(spec, probe_fn=self._probe_fn)
        if not probe["ok"]:
            return probe["error"]
        with self._lock:
            doc = self._load_public(required=True)
            entry = doc["bookmakers"].get("monacobet", {})
            current = self.view_one("monacobet")
            if not current["resume_allowed"] or revision != current["revision"] or self.resolve("monacobet") != spec:
                return "proxy_or_stop_changed"
            entry.update(resume=revision, requested_at=time.time(), last_test=probe)
            _atomic_write_json(self.path, doc, mode=0o600)
            return None

    @staticmethod
    def _candidate(key, payload, prev, secrets, *, testing=False):
        """Prázdne polia dopĺňame pred porovnaním trasy, heslo až po ňom."""
        if not re.fullmatch(r"[a-z0-9_-]{2,32}", key):
            raise ProxyConfigError("invalid_bookmaker_key")
        ref = payload.get("credentials_ref")
        if key == "monacobetsk" or (ref and (key == "monacobet" or not isinstance(ref, str))):
            raise ProxyConfigError("invalid_proxy_reference")
        enabled = testing or payload.get("enabled", prev.get("enabled", True))
        if not isinstance(enabled, bool) or (key == "monacobet" and not enabled):
            raise ProxyConfigError("proxy_required")
        mode = payload.get("mode")
        if mode is not None and (key != "tipsport" or mode != "direct" or enabled):
            raise ProxyConfigError("conflicting_proxy_mode")
        proto = str(payload.get("protocol") or prev.get("protocol") or "http").strip().lower()
        if proto not in VALID_PROTOCOLS:
            raise ProxyConfigError("invalid_protocol")
        host, port = payload.get("host"), payload.get("port")
        if host is None or (isinstance(host, str) and not host.strip()):
            host = prev.get("host")
        if port in (None, ""):
            port = prev.get("port")
        if enabled or host or port is not None:
            host, port = _validate_host_port(host, port)
        try:
            old_host = _normalize_host(prev.get("host"))
        except ProxyConfigError:
            old_host = None
        changed = (host, port, proto) != (old_host, prev.get("port"), prev.get("protocol") or "http")
        old_ref = prev.get("credentials_ref")
        clear = payload.get("clear_credentials", False)
        user, password = payload.get("username"), payload.get("password")
        if (not isinstance(clear, bool) or any(v is not None and not isinstance(v, str) for v in (user, password))
                or (user and ":" in user) or (clear and (user or password or ref))
                or (changed and old_ref and not clear and not (user and password))):
            raise ProxyConfigError("enter_both_credentials_or_clear")
        error = None
        if user or password:
            if ref:
                raise ProxyConfigError("invalid_proxy_reference")
            if not (user and password):
                old_user, old_password, _ = _resolve_secret(old_ref, secrets)
                user, password = user or old_user, password or old_password
            if not user or not password or not host:
                raise ProxyConfigError("enter_both_credentials_or_clear")
        else:
            ref = None if clear else ref or old_ref
            user, password, error = _resolve_secret(ref, secrets)
        if invalid := _credential_error(proto, user, password):
            raise ProxyConfigError(invalid)
        return ResolvedProxy(key, enabled, proto, host, port, user, password, ref, "preview", error)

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
        return raw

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
                                 source="proxies.json", error="invalid_protocol")
        try:
            host, port = _validate_host_port(pub.get("host"), pub.get("port"))
        except ProxyConfigError as e:
            return ResolvedProxy(bookmaker=key, enabled=True, protocol=proto,
                                 source="proxies.json", error=str(e))
        cred_ref = pub.get("credentials_ref")
        user, pwd, err = _resolve_secret(cred_ref, secrets)
        err = err or _credential_error(proto, user, pwd)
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
        with self._lock:
            doc = self._load_public()
            prev = doc["bookmakers"].get(key) or {}
            self._check_revision(key, payload, prev)
            secrets = self._load_secrets()
            spec = self._candidate(key, payload, prev, secrets)
            # Interné nastavenie referencie môže predchádzať dodaniu tajomstva.
            if spec.error and ("config_revision" in payload or (spec.enabled and not payload.get("credentials_ref"))):
                raise ProxyConfigError(spec.error)
            cred_ref = spec.credentials_ref
            if not cred_ref and spec.username:
                # A reader holding the old registry must never send new secrets to the old host.
                cred_ref = f"proxy:{key}:" + uuid.uuid4().hex
                secrets[cred_ref] = {"username": spec.username, "password": spec.password}
                _atomic_write_json(self.secrets_path, secrets, mode=0o600)
            entry = {
                "enabled": spec.enabled,
                "protocol": spec.protocol,
                "host": spec.host,
                "port": spec.port,
                "has_credentials": bool(cred_ref),
                "credentials_ref": cred_ref,
                "updated_at": time.time(),
                "last_test": None,
            }
            if all(prev.get(k) == entry[k] for k in ("enabled", "host", "port", "protocol", "credentials_ref")):
                entry["last_test"] = _safe_test(prev.get("last_test"))
            if key == "tipsport" and not spec.enabled:
                # Vypnutá proxy zostáva uloženou alternatívou; vypnutie samo nepovoľuje direct.
                if payload.get("mode") == "direct" or prev.get("mode") == "direct":
                    entry["mode"] = "direct"
            doc["bookmakers"][key] = entry
            _atomic_write_json(self.path, doc, mode=0o600)
            old = prev.get("credentials_ref")
            owned = old and (old == f"proxy:{key}" or str(old).startswith(f"proxy:{key}:")
                             or (key == "monacobet" and str(old).startswith("monacobet:")))
            if owned and old in secrets and old != cred_ref and not any(
                    b.get("credentials_ref") == old for b in doc["bookmakers"].values()):
                secrets.pop(old, None)
                _atomic_write_json(self.secrets_path, secrets, mode=0o600)
        return self.view_one(key)

    def test(self, bookmaker: str, payload: dict[str, Any] | None = None, *, timeout: float = proxy_probe.TIMEOUT) -> dict[str, Any]:
        key = str(bookmaker or "").strip().lower()
        with self._lock:
            prev = self._load_public()["bookmakers"].get(key) or {}
            self._check_revision(key, payload or {}, prev)
            saved = self.resolve(key)
            if payload or (not prev.get("enabled") and prev.get("host")):
                spec = self._candidate(key, payload or {}, prev, self._load_secrets(), testing=True)
            else:
                spec = saved
            persist = (saved.enabled and (payload or {}).get("enabled", True) is True
                       and spec.same_connection(saved) and spec.error in (None, saved.error))
        res = test_proxy_connection(spec, timeout=timeout, probe_fn=self._probe_fn)
        if persist:
            with self._lock:
                doc = self._load_public()
                entry = doc["bookmakers"].get(key)
                if entry == prev and self.resolve(key) == saved:
                    entry["last_test"] = res
                    _atomic_write_json(self.path, doc, mode=0o600)
        return {"bookmaker": key, "test": res, "config": self.view_one(key)}

    def view_one(self, bookmaker: str) -> dict[str, Any]:
        key = str(bookmaker or "").strip().lower()
        with self._lock:
            spec = self.resolve(key)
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
            "config_revision": self._config_revision(key, pub),
            "has_credentials": bool(pub.get("credentials_ref")),
            "has_address": bool(pub.get("host") and pub.get("port")),
            **({"protocol": "https"} if not pub else
               {"protocol": pub["protocol"]} if pub.get("protocol") in VALID_PROTOCOLS else {}),
            **({"revision": revision, "resume_allowed": bool(revision and revision != "unknown" and not spec.error)}
               if spec.private_route else {}),
            **({"effective_route": "explicit-direct" if pub.get("mode") == "direct"
                                   else "blocked:explicit_route_required"}
               if key == "tipsport" and not spec.enabled else {}),
            "bookmaker_name": _BOOK_NAMES.get(key, key.capitalize()),
            "updated_at": _safe_number(pub.get("updated_at")),
            "last_test": _safe_test(pub.get("last_test")),
            "active_restriction": ("ACCESS-STOP" if revision else None) if spec.private_route else (
                auth.active_restriction if auth else None),
            "proxy_authorization_kind": auth.proxy_authorization_kind if auth else None,
            "proxy_authorization_note": auth.proxy_authorization_note if auth else "",
            "socks5_supported": socks_available(),
        }

    def view_all(self, bookmakers: tuple[str, ...] = DEFAULT_BOOKMAKERS) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "socks5_supported": socks_available(),
            "bookmakers": [self.view_one(k) for k in bookmakers],
        }


def configured_proxy_file() -> str | None:
    """Resolve at point of use; recovery and request routing must see the same setting."""
    return os.environ.get(ENV_PROXIES_FILE)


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
    pf = proxies_file or configured_proxy_file()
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
        err = err or _credential_error(ps.mode, user, pwd)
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
            return 503, _failure(str(e))

    def _save(payload, q, _headers):
        if not isinstance(payload, dict):
            return 400, {"error": "json"}
        bk = str(payload.get("bookmaker") or q.get("bk") or "").strip().lower()
        if not bk:
            return 400, {"error": "bookmaker_required"}
        if bk not in DEFAULT_BOOKMAKERS:
            return 400, _failure("invalid_bookmaker_key")
        if payload.get("credentials_ref"):
            return 400, {"error": "invalid_proxy_reference"}
        try:
            rec = store.save(bk, payload)
            return 200, {"ok": True, "bookmaker": bk, "config": rec, "all": store.view_all()}
        except ProxyConfigError as e:
            return (409 if str(e) == "proxy_config_changed" else 400), _failure(str(e))
        except OSError:
            return 503, _failure("proxy_unavailable")

    def _test(payload, q, _headers):
        if not isinstance(payload, dict):
            return 400, {"error": "json"}
        bk = str(payload.get("bookmaker") or q.get("bk") or "").strip().lower()
        if not bk:
            return 400, {"error": "bookmaker_required"}
        if bk not in DEFAULT_BOOKMAKERS:
            return 400, _failure("invalid_bookmaker_key")
        if payload.get("credentials_ref"):
            return 400, {"error": "invalid_proxy_reference"}
        preview = payload if payload.keys() - {"bookmaker"} else None
        try:
            out = store.test(bk, preview)
        except ProxyConfigError as e:
            return (409 if str(e) == "proxy_config_changed" else 400), _failure(str(e))
        except OSError:
            return 503, _failure("proxy_unavailable")
        return 200, {"ok": bool(out["test"].get("ok")), **out}

    def _resume(payload, q, _headers):
        if not isinstance(payload, dict) or payload.get("bookmaker") != "monacobet" or payload.get("confirmed") is not True:
            return 400, {"error": "confirmation_required"}
        try:
            error = store._resume_error(payload.get("revision"))
        except ProxyConfigError as e:
            return 503, _failure(str(e))
        except OSError:
            return 503, _failure("proxy_unavailable")
        return (409, _failure(error)) if error else (200, {"ok": True})

    routes.add_post("/api/proxies/resume", _resume)
    routes.add_get("/api/proxies", _list)
    routes.add_post("/api/proxies/save", _save)
    routes.add_post("/api/proxies/test", _test)

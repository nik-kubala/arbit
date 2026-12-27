"""Centralizovaná operátorská konfigurácia bookmakerov (`surebet-bookmakers-config/1`, C7).

Prísne oddeľuje štyri vrstvy:
  1. Operátorská konfigurácia (`bookmakers.json` cez `SUREBET_BOOKMAKERS_CONFIG`).
  2. Dokumentované zdrojové oprávnenia a obmedzenia (`surebet/source_budgets.json` v repozitári).
  3. Tajomstvá (tokeny, proxy heslá – nikdy nie v `bookmakers.json`, len `credentials_ref`).
  4. Naučený runtime stav (`native_rate.json`, `<site>-state.json`, `sites.json`, `ACCESS-STOP`).

Spätná kompatibilita počas Vlny 0:
  Ak `SUREBET_BOOKMAKERS_CONFIG` nie je nastavené, loader pracuje v režime `legacy` a zachováva
  pôvodné správanie bez akéhokoľvek zásahu do nasadených služieb.
"""
from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .ingestion.registry import collector_mode
from .ingestion.freshness import (DEFAULT_REFRESH_TARGETS_SEC, LEGACY_MODE, PrematchFreshnessPolicy,
                                  VALID_MODES)

log = logging.getLogger(__name__)

SCHEMA = "surebet-bookmakers-config/1"
BUDGETS_SCHEMA = "surebet-source-budgets/1"
ENV_CONFIG_PATH = "SUREBET_BOOKMAKERS_CONFIG"
DEFAULT_BUDGETS_PATH = Path(__file__).with_name("source_budgets.json")

PROXY_MODES = ("direct", "http", "https", "socks5", "socks5h")
ALLOWED_TOP_KEYS = frozenset(("schema", "defaults", "bookmakers"))
ALLOWED_BOOK_KEYS = frozenset((
    "enabled", "mode", "desired_max_rps", "initial_rps", "workers",
    "background_reserve_share", "freshness", "adaptive_rate", "revalidation",
    "overlap_priority", "outage_alert", "srl_exclusion", "proxy", "capabilities_override",
))


class ConfigError(ValueError):
    """Neplatná centralizovaná konfigurácia – štart musí zlyhať fail-closed."""


def _num(val: Any, name: str, *, allow_none: bool = False, min_val: float | None = None,
         max_val: float | None = None) -> float | None:
    if val is None and allow_none:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ConfigError(f"{name}: očakávam konečné číslo, dostal som {val!r}")
    out = float(val)
    if min_val is not None and out < min_val:
        raise ConfigError(f"{name}: hodnota {out} < minimum {min_val}")
    if max_val is not None and out > max_val:
        raise ConfigError(f"{name}: hodnota {out} > maximum {max_val}")
    return out


def _int(val: Any, name: str, *, min_val: int | None = None, max_val: int | None = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{name}: očakávam celé číslo, dostal som {val!r}")
    if min_val is not None and val < min_val:
        raise ConfigError(f"{name}: hodnota {val} < minimum {min_val}")
    if max_val is not None and val > max_val:
        raise ConfigError(f"{name}: hodnota {val} > maximum {max_val}")
    return val


@dataclass(frozen=True)
class SourceAuthorization:
    key: str
    bookmaker: str
    migration_scope: str
    authorization_kind: str
    authorized_max_rps: float | None
    technical_max_rps: float | None
    legacy_operating_rps: float | None
    active_restriction: str | None = None
    authorization_note: str = ""
    proxy_authorization_kind: str | None = None
    proxy_authorization_note: str = ""

@dataclass(frozen=True, repr=False)
class ProxySpec:
    mode: str = "direct"
    host: str | None = None
    port: int | None = None
    credentials_ref: str | None = None
    remote_dns: bool = True
    tls_verify: bool = True
    connect_timeout_sec: float = 10.0
    pool_maxsize: int = 8
    telemetry_label: str = "direct"

    def __repr__(self):
        return f"ProxySpec({self.redacted_dict()!r})"

    def redacted_dict(self) -> dict[str, Any]:
        mode = self.mode if self.mode in PROXY_MODES else "invalid"
        return {
            "mode": mode,
            "host": None,
            "port": None,
            "credentials_ref": None,
            "remote_dns": self.remote_dns,
            "tls_verify": self.tls_verify,
            "connect_timeout_sec": self.connect_timeout_sec,
            "pool_maxsize": self.pool_maxsize,
            "telemetry_label": mode,
        }


@dataclass(frozen=True)
class BookmakerEffectiveConfig:
    """Vyhodnotená konfigurácia jedného bookmakera s 5-vrstvovým oddelením tempa."""

    key: str
    bookmaker: str
    enabled: bool
    mode: str
    authoritative_source: str                  # "bookmakers.json" | "legacy_fallback"
    source_authorization: SourceAuthorization
    operator_desired_max_rps: float | None
    technical_max_rps: float | None
    effective_ceiling_rps: float | None
    initial_rps: float | None
    workers: int
    background_reserve_share: float
    adaptive_window_sec: int
    adaptive_margin: float
    freshness: PrematchFreshnessPolicy
    revalidation_enabled: bool
    revalidation_deadline_ms: int
    revalidation_cooldown_sec: float
    revalidation_max_per_scan: int
    revalidation_hot_share: float
    overlap_enabled: bool
    overlap_ttl_sec: float
    srl_exclusion: bool
    outage_threshold_sec: float
    outage_repeat_sec: float
    outage_suppress_on_access_stop: bool
    outage_suppress_on_disabled: bool
    proxy: ProxySpec
    capabilities_override: Mapping[str, Any] = field(default_factory=dict)

    def as_redacted_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "bookmaker": self.bookmaker,
            "enabled": self.enabled,
            "mode": self.mode,
            "authoritative_source": self.authoritative_source,
            "rate": {
                "authorization_kind": self.source_authorization.authorization_kind,
                "authorized_max_rps": self.source_authorization.authorized_max_rps,
                "operator_desired_max_rps": self.operator_desired_max_rps,
                "technical_max_rps": self.technical_max_rps,
                "effective_ceiling_rps": self.effective_ceiling_rps,
                "initial_rps": self.initial_rps,
                "active_restriction": self.source_authorization.active_restriction,
                "window_sec": self.adaptive_window_sec,
                "margin": self.adaptive_margin,
            },
            "workers": self.workers,
            "background_reserve_share": self.background_reserve_share,
            "freshness": self.freshness.as_dict(),
            "revalidation": {
                "enabled": self.revalidation_enabled,
                "deadline_ms": self.revalidation_deadline_ms,
                "cooldown_sec": self.revalidation_cooldown_sec,
                "max_per_scan": self.revalidation_max_per_scan,
                "hot_share": self.revalidation_hot_share,
            },
            "overlap_priority": {
                "enabled": self.overlap_enabled,
                "ttl_sec": self.overlap_ttl_sec,
            },
            "srl_exclusion": self.srl_exclusion,
            "outage_alert": {
                "threshold_sec": self.outage_threshold_sec,
                "repeat_sec": self.outage_repeat_sec,
                "suppress_on_access_stop": self.outage_suppress_on_access_stop,
                "suppress_on_disabled": self.outage_suppress_on_disabled,
            },
            "proxy": self.proxy.redacted_dict(),
            "capabilities_override": dict(self.capabilities_override),
        }


def load_source_budgets(path: str | Path | None = None) -> dict[str, SourceAuthorization]:
    p = Path(path) if path is not None else DEFAULT_BUDGETS_PATH
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"{p}: nedá sa načítať source_budgets ({e})") from e
    if not isinstance(raw, Mapping) or raw.get("schema") != BUDGETS_SCHEMA:
        raise ConfigError(f"{p}: očakávam schému {BUDGETS_SCHEMA!r}")
    sources = raw.get("sources")
    if not isinstance(sources, Mapping):
        raise ConfigError(f"{p}: chýba objekt sources")
    out: dict[str, SourceAuthorization] = {}
    for key, row in sources.items():
        if not isinstance(row, Mapping):
            raise ConfigError(f"{p}: neplatný záznam pre {key!r}")
        out[str(key)] = SourceAuthorization(
            key=str(key),
            bookmaker=str(row["bookmaker"]),
            migration_scope=str(row.get("migration_scope") or "deferred"),
            authorization_kind=str(row.get("authorization_kind") or "documented_internal_budget"),
            authorized_max_rps=_num(row.get("authorized_max_rps"), f"sources.{key}.authorized_max_rps",
                                    allow_none=True, min_val=0.05),
            technical_max_rps=_num(row.get("technical_max_rps"), f"sources.{key}.technical_max_rps",
                                   allow_none=True, min_val=0.05),
            legacy_operating_rps=_num(row.get("legacy_operating_rps"), f"sources.{key}.legacy_operating_rps",
                                      allow_none=True, min_val=0.05),
            active_restriction=str(row["active_restriction"]) if row.get("active_restriction") else None,
            authorization_note=str(row.get("authorization_note") or ""),
            proxy_authorization_kind=(str(row["proxy_authorization_kind"])
                                      if row.get("proxy_authorization_kind") else None),
            proxy_authorization_note=str(row.get("proxy_authorization_note") or ""),
        )
    return out


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), Mapping):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _proxy_number(parse, value, field, lo, hi):
    try:
        return parse(value, field, min_val=lo, max_val=hi)
    except (ConfigError, OverflowError):
        # Numeric validators normally echo the input; proxy values are write-only.
        raise ConfigError(f"{field}: neplatná hodnota") from None


def _parse_proxy(raw: Mapping[str, Any] | None, path_label: str) -> ProxySpec:
    if not raw:
        return ProxySpec()
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{path_label}.proxy musí byť objekt")
    mode = str(raw.get("mode") or "direct")
    if mode not in PROXY_MODES:
        raise ConfigError(f"{path_label}.proxy.mode: neplatná hodnota")
    for forbidden in ("password", "username", "user", "pass", "url", "auth"):
        if forbidden in raw:
            raise ConfigError(f"{path_label}.proxy nesmie obsahovať {forbidden!r} – použi credentials_ref")
    host = raw.get("host")
    port = raw.get("port")
    if mode != "direct":
        if not isinstance(host, str) or not host.strip():
            raise ConfigError(f"{path_label}.proxy.host je povinný pre mode={mode!r}")
        port = _proxy_number(_int, port, f"{path_label}.proxy.port", 1, 65535)
    else:
        host = None
        port = None
    cref = raw.get("credentials_ref")
    if cref is not None and (not isinstance(cref, str) or not cref.strip()):
        raise ConfigError(f"{path_label}.proxy.credentials_ref musí byť neprázdny názov kľúča alebo null")
    return ProxySpec(
        mode=mode,
        host=host.strip() if isinstance(host, str) else None,
        port=port,
        credentials_ref=cref.strip() if isinstance(cref, str) else None,
        remote_dns=bool(raw.get("remote_dns", True)),
        tls_verify=bool(raw.get("tls_verify", True)),
        connect_timeout_sec=_proxy_number(_num, raw.get("connect_timeout_sec", 10.0),
                                          f"{path_label}.proxy.connect_timeout_sec", 0.5, 120.0),
        pool_maxsize=_proxy_number(_int, raw.get("pool_maxsize", 8), f"{path_label}.proxy.pool_maxsize", 1, 128),
        telemetry_label=str(raw.get("telemetry_label") or mode),
    )


def _compute_effective_ceiling(auth: SourceAuthorization, desired: float | None) -> float | None:
    bounds = [v for v in (auth.authorized_max_rps, desired, auth.technical_max_rps) if v is not None]
    return min(bounds) if bounds else None


def _build_freshness(raw: Mapping[str, Any]) -> PrematchFreshnessPolicy:
    mode = str(raw.get("prematch_policy_mode", raw.get("mode", LEGACY_MODE)))
    if mode not in VALID_MODES:
        raise ConfigError(f"freshness.prematch_policy_mode: neplatná hodnota {mode!r}")
    targets = dict(DEFAULT_REFRESH_TARGETS_SEC)
    if isinstance(raw.get("refresh_targets_sec"), Mapping):
        targets.update(raw["refresh_targets_sec"])
    elif isinstance(raw.get("refresh_target_sec"), Mapping):
        targets.update(raw["refresh_target_sec"])
    try:
        return PrematchFreshnessPolicy(
            mode=mode,
            candidate_ttl_sec=float(raw.get("candidate_ttl_sec", 300.0)),
            refresh_targets_sec=targets,
            publish_fresh_without_reval_sec=float(raw.get("publish_fresh_without_reval_sec", 15.0)),
            publish_max_age_sec=float(raw.get("publish_max_age_sec", 30.0)),
            high_profit_publish_max_age_sec=float(raw.get("high_profit_publish_max_age_sec", 15.0)),
            high_profit_threshold_pct=float(raw.get("high_profit_threshold_pct", 10.0)),
            refresh_timeout_ms=int(raw.get("refresh_timeout_ms", 4000)),
            favourite_disagreement_pp=float(raw.get("favourite_disagreement_pp", 20.0)),
        )
    except (TypeError, ValueError) as e:
        raise ConfigError(f"freshness: {e}") from e


@dataclass(frozen=True)
class BookmakerConfigSet:
    authoritative_source: str
    defaults_freshness: PrematchFreshnessPolicy
    bookmakers: Mapping[str, BookmakerEffectiveConfig]
    warnings: tuple[str, ...] = ()

    def get(self, key: str) -> BookmakerEffectiveConfig:
        if key not in self.bookmakers:
            raise KeyError(f"Neznámy bookmaker {key!r}")
        return self.bookmakers[key]

    def permits(self, key: str) -> bool:
        """Centrálna voľba je veto aj pre explicitný štart; legacy režim ostáva bez zmeny."""
        key = "tipsport" if key == "tipsport-live" else key
        book = self.bookmakers.get(key)
        return self.authoritative_source == "legacy_fallback" or (book is not None and book.enabled)

    def permits_adapter(self, key: str, *, remote: bool = False) -> bool:
        """Štart adaptéra vyžaduje rozpočet aj bez centrálneho súboru.

        Výnimka pre výslovne zvolený referenčný export platí iba pre čitateľa.
        Pasívny príjem telemetrie má vlastný životný cyklus a naďalej používa permits().
        """
        book = self.bookmakers.get(key)
        if book is None:
            return False
        restriction = book.source_authorization.active_restriction
        if restriction:
            return remote and self.authoritative_source == "legacy_fallback" and restriction == "reference_only"
        return book.enabled

    def disabled_keys(self) -> set[str]:
        return {key for key in self.bookmakers if not self.permits(key)}


def _check_enabled(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        return 2
    try:
        cfg = load_bookmaker_config(argv[0])
    except ConfigError as exc:
        print(exc)
        return 2
    if len(argv) == 2 and not cfg.permits(argv[1]):
        print(f"{argv[1]}: disabled (bookmakers.json)")
        return 1
    return 0


_DEPRECATED_RATE_ENVS = (
    "FORTUNA_INITIAL_RPS", "FORTUNA_ADAPTIVE_CEILING_RPS", "FORTUNA_HARD_MAX_RPS",
    "FORTUNA_PREMATCH_MAX_RPS", "TIPOS_INITIAL_RPS", "TIPOS_ADAPTIVE_CEILING_RPS", "TIPOS_HARD_MAX_RPS",
)


def cooperative_socket_configured() -> bool:
    """Opt-in pri vytvorení zdroja, bez načítania .env alebo sprístupnenia cesty adaptéru."""
    return os.path.isabs(os.environ.get("SUREBET_COOP_SOCKET", ""))


def load_bookmaker_config(path: str | Path | None = None, *,
                          budgets_path: str | Path | None = None,
                          env: Mapping[str, str] | None = None) -> BookmakerConfigSet:
    """Načíta centralizovanú konfiguráciu alebo vráti spätnokompatibilný legacy pohľad."""
    environ = os.environ if env is None else env
    budgets = load_source_budgets(budgets_path)
    cfg_path_raw = str(path) if path is not None else (environ.get(ENV_CONFIG_PATH) or "").strip()

    if not cfg_path_raw:
        # Legacy fallback režim: žiadna zmena správania, kým operátor nenastaví bookmakers.json.
        default_freshness = PrematchFreshnessPolicy(mode=LEGACY_MODE)
        books: dict[str, BookmakerEffectiveConfig] = {}
        for key, auth in budgets.items():
            eff = auth.legacy_operating_rps
            books[key] = BookmakerEffectiveConfig(
                key=key,
                bookmaker=auth.bookmaker,
                enabled=auth.active_restriction is None,
                mode=collector_mode(key),
                authoritative_source="legacy_fallback",
                source_authorization=auth,
                operator_desired_max_rps=eff,
                technical_max_rps=auth.technical_max_rps,
                effective_ceiling_rps=eff,
                initial_rps=eff,
                workers=2 if key == "fortuna" else 1,
                background_reserve_share=0.15,
                adaptive_window_sec=900,
                adaptive_margin=1.1 if key == "nike" else 1.0,
                freshness=default_freshness,
                revalidation_enabled=True,
                revalidation_deadline_ms=default_freshness.refresh_timeout_ms,
                revalidation_cooldown_sec=15.0,
                revalidation_max_per_scan=5,
                revalidation_hot_share=0.25,
                overlap_enabled=True,
                overlap_ttl_sec=180.0,
                srl_exclusion=True,
                outage_threshold_sec=600.0,
                outage_repeat_sec=3600.0,
                outage_suppress_on_access_stop=True,
                outage_suppress_on_disabled=True,
                proxy=ProxySpec(),
                capabilities_override={},
            )
        return BookmakerConfigSet(authoritative_source="legacy_fallback",
                                  defaults_freshness=default_freshness, bookmakers=books)

    cfg_path = Path(cfg_path_raw)
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"{cfg_path}: neplatný JSON ({e})") from e
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{cfg_path}: koreň musí byť objekt")
    unknown_top = set(raw.keys()) - ALLOWED_TOP_KEYS
    if unknown_top:
        raise ConfigError(f"{cfg_path}: neznáme koreňové kľúče {sorted(unknown_top)}")
    if raw.get("schema") != SCHEMA:
        raise ConfigError(f"{cfg_path}: očakávam schému {SCHEMA!r}, dostal som {raw.get('schema')!r}")

    defaults = raw.get("defaults") or {}
    books_raw = raw.get("bookmakers") or {}
    if not isinstance(defaults, Mapping) or not isinstance(books_raw, Mapping):
        raise ConfigError(f"{cfg_path}: defaults a bookmakers musia byť objekty")

    warnings: list[str] = []
    for dep_env in _DEPRECATED_RATE_ENVS:
        if environ.get(dep_env):
            msg = f"config_deprecated_env_ignored:{dep_env}"
            warnings.append(msg)
            log.warning("%s (používa sa autoritatívny %s)", msg, cfg_path)

    defaults_freshness = _build_freshness(defaults.get("freshness") or {})
    out_books: dict[str, BookmakerEffectiveConfig] = {}

    all_keys = sorted(set(budgets.keys()) | set(books_raw.keys()))
    for key in all_keys:
        if key not in budgets:
            raise ConfigError(f"{cfg_path}: bookmaker {key!r} chýba v source_budgets.json")
        auth = budgets[key]
        entry_raw = books_raw.get(key, {})
        if not isinstance(entry_raw, Mapping):
            raise ConfigError(f"{cfg_path}: bookmakers.{key} musí byť objekt")
        unknown_bk = set(entry_raw.keys()) - ALLOWED_BOOK_KEYS
        if unknown_bk:
            raise ConfigError(f"{cfg_path}: bookmakers.{key} neznáme kľúče {sorted(unknown_bk)}")

        merged = _deep_merge(defaults, entry_raw)
        freshness = _build_freshness(merged.get("freshness") or {})
        # Statické obmedzenie zdroja (429/403/reference) je nezávislé veto: explicitné enabled=true ho neprebije;
        # mení sa len pri zmene doloženého oprávnenia (revízia v Gite). Runtime STOP (ACCESS-STOP/401/403/407/
        # challenge) drží transportný marker súbor nezávisle od tohto záznamu a nie je dôvod ho sem zapisovať.
        explicit_enabled = entry_raw.get("enabled", key in books_raw)
        if not isinstance(explicit_enabled, bool):
            raise ConfigError(f"bookmakers.{key}.enabled musí byť boolean")
        enabled = explicit_enabled and auth.active_restriction is None
        mode = str(entry_raw.get("mode") or collector_mode(key))
        desired = _num(entry_raw.get("desired_max_rps", auth.legacy_operating_rps),
                       f"bookmakers.{key}.desired_max_rps", allow_none=True, min_val=0.05)
        eff_ceiling = _compute_effective_ceiling(auth, desired)
        init_raw = _num(entry_raw.get("initial_rps", auth.legacy_operating_rps),
                        f"bookmakers.{key}.initial_rps", allow_none=True, min_val=0.05)
        initial = min(init_raw, eff_ceiling) if (init_raw is not None and eff_ceiling is not None) else init_raw

        workers = _int(entry_raw.get("workers", 2 if key == "fortuna" else 1),
                       f"bookmakers.{key}.workers", min_val=1, max_val=32)
        bg_share = float(_num(merged.get("background_reserve_share",
                                         (merged.get("overlap_priority") or {}).get("background_reserve_share", 0.15)),
                              f"bookmakers.{key}.background_reserve_share", min_val=0.0, max_val=0.5))
        ad_raw = merged.get("adaptive_rate") or {}
        reval_raw = merged.get("revalidation") or {}
        ov_raw = merged.get("overlap_priority") or {}
        outage_raw = merged.get("outage_alert") or {}
        srl_raw = merged.get("srl_exclusion")
        srl_on = bool(srl_raw.get("enabled", True)) if isinstance(srl_raw, Mapping) else bool(True if srl_raw is None else srl_raw)
        proxy = _parse_proxy(merged.get("proxy"), f"bookmakers.{key}")
        caps_override = entry_raw.get("capabilities_override") or {}
        if not isinstance(caps_override, Mapping):
            raise ConfigError(f"bookmakers.{key}.capabilities_override musí byť objekt")

        out_books[key] = BookmakerEffectiveConfig(
            key=key,
            bookmaker=auth.bookmaker,
            enabled=enabled,
            mode=mode,
            authoritative_source="bookmakers.json",
            source_authorization=auth,
            operator_desired_max_rps=desired,
            technical_max_rps=auth.technical_max_rps,
            effective_ceiling_rps=eff_ceiling,
            initial_rps=initial,
            workers=workers,
            background_reserve_share=bg_share,
            adaptive_window_sec=_int(ad_raw.get("window_sec", 900), f"bookmakers.{key}.adaptive_rate.window_sec",
                                     min_val=60, max_val=3600),
            adaptive_margin=float(_num(ad_raw.get("margin", 1.1 if key == "nike" else 1.0),
                                       f"bookmakers.{key}.adaptive_rate.margin", min_val=1.0, max_val=5.0)),
            freshness=freshness,
            revalidation_enabled=bool(reval_raw.get("enabled", True)),
            revalidation_deadline_ms=_int(reval_raw.get("deadline_ms", freshness.refresh_timeout_ms),
                                          f"bookmakers.{key}.revalidation.deadline_ms", min_val=100, max_val=30000),
            revalidation_cooldown_sec=float(_num(reval_raw.get("cooldown_sec", 15.0),
                                                 f"bookmakers.{key}.revalidation.cooldown_sec", min_val=0.0, max_val=600.0)),
            revalidation_max_per_scan=_int(reval_raw.get("max_per_scan", 5),
                                           f"bookmakers.{key}.revalidation.max_per_scan", min_val=0, max_val=100),
            revalidation_hot_share=float(_num(reval_raw.get("hot_share", 0.25),
                                              f"bookmakers.{key}.revalidation.hot_share", min_val=0.0, max_val=0.5)),
            overlap_enabled=bool(ov_raw.get("enabled", True)),
            overlap_ttl_sec=float(_num(ov_raw.get("ttl_sec", 180.0),
                                       f"bookmakers.{key}.overlap_priority.ttl_sec", min_val=10.0, max_val=3600.0)),
            srl_exclusion=srl_on,
            outage_threshold_sec=float(_num(outage_raw.get("threshold_sec", 600.0),
                                            f"bookmakers.{key}.outage_alert.threshold_sec", min_val=60.0, max_val=86400.0)),
            outage_repeat_sec=float(_num(outage_raw.get("repeat_sec", 3600.0),
                                         f"bookmakers.{key}.outage_alert.repeat_sec", min_val=60.0, max_val=86400.0)),
            outage_suppress_on_access_stop=bool(outage_raw.get("suppress_on_access_stop", True)),
            outage_suppress_on_disabled=bool(outage_raw.get("suppress_on_disabled", True)),
            proxy=proxy,
            capabilities_override=dict(caps_override),
        )

    return BookmakerConfigSet(
        authoritative_source="bookmakers.json",
        defaults_freshness=defaults_freshness,
        bookmakers=out_books,
        warnings=tuple(warnings),
    )


if __name__ == "__main__":
    import sys

    sys.exit(_check_enabled(sys.argv[1:]))

"""Smart Telegram v2: politika alertov, validácia konfigurácie, DST okná a celoeurové vklady.

Čisto stdlib modul (Python 3.11+, bez `requests`), zdieľaný medzi `telegram_alerts.py`,
`telegram_digest.py` a `telegram_routes.py`.

Bezpečnostné invarianty:
- Žiadne tajné údaje (token, chat_id, heslá, bearer) v konfigurácii, súbore ani logoch.
- Atomický zápis `telegram_config.json` (`mkstemp` + `0o600` + `fsync` + `os.replace`).
- Presná racionálna/cent-floor matematika (`Fraction(Decimal(str(...)))`) zhodná s
  `WholeEuroAlloc.lean`, `allocation.py` a `telegram_calc.py` (`BUG-11` fix — žiadne
  float `+0.01 €` ilúzie).
- Časové okná v `Europe/Bratislava` sú bezpečné voči jarnému aj jesennému prechodu DST.
"""
from __future__ import annotations

import copy
import itertools
import json
import logging
import math
import os
import re
import tempfile
import threading
from datetime import datetime
from decimal import Decimal, ROUND_FLOOR
from fractions import Fraction
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .. import execution_policy, settlement_tiers
from ..ingestion import freshness

log = logging.getLogger("surebet.inspector.telegram_policy")

BRATISLAVA_TZ_NAME = "Europe/Bratislava"
BRATISLAVA_TZ = ZoneInfo(BRATISLAVA_TZ_NAME)

_HHMM_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")

# Kľúče/podreťazce, ktoré nesmú nikdy prejsť do perzistovanej konfigurácie ani API.
_SECRET_KEY_TOKENS = (
    "token",
    "chat_id",
    "chatid",
    "password",
    "passwd",
    "secret",
    "bearer",
    "api_key",
    "apikey",
    "credential",
    "cookie",
    "authorization",
    "private_key",
    "auth_key",
)

DEFAULT_TELEGRAM_CONFIG: dict[str, Any] = {
    "alerts_enabled": True,
    "quiet_hours_enabled": True,
    "active_hours_start": "08:00",
    "active_hours_end": "22:00",
    "two_leg_only": True,
    "block_high_risk_pairs": True,
    "blocked_pairs": ["Stake × Synottip"],
    "enforce_daily_limit": True,
    "min_ttl_sec": 5.0,
    "return_dedup_cooldown_sec": 3600,
    "roi_jump_delta_pct": 3.0,
    "manual_review": True,
    "digest_enabled": True,
    "digest_morning_enabled": True,
    "digest_morning_time": "08:05",
    "digest_evening_enabled": True,
    "digest_evening_time": "21:55",
}

_BOOL_KEYS = frozenset({
    "alerts_enabled",
    "quiet_hours_enabled",
    "two_leg_only",
    "block_high_risk_pairs",
    "enforce_daily_limit",
    "manual_review",
    "digest_enabled",
    "digest_morning_enabled",
    "digest_evening_enabled",
})

_TIME_KEYS = frozenset({
    "active_hours_start",
    "active_hours_end",
    "digest_morning_time",
    "digest_evening_time",
})

# Krátke názvy stávkoviek pre kompaktný Telegram výstup (poradie podania a odklad).
_SHORT_BOOK_LABELS: dict[str, str] = {
    "FortunaSK": "Fortuna",
    "NikeSK": "Niké",
    "Tipos": "Tipos",
    "TipsportSK": "Tipsport",
    "MonacoBetSK": "MonacoBet",
    "Synottip": "SYNOTtip",
    "Stake": "Stake",
}


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _is_secret_key(key: str) -> bool:
    low = key.strip().lower()
    return any(tok in low for tok in _SECRET_KEY_TOKENS)


def validate_telegram_config(raw: dict, *, base: dict | None = None) -> dict[str, Any]:
    """Fail-closed validácia konfigurácie Smart Telegram v2 (plnej aj čiastočného patchu)."""
    if not isinstance(raw, dict):
        raise ValueError("Konfigurácia Telegramu musí byť JSON objekt")

    for k in raw:
        if not isinstance(k, str) or not k.strip():
            raise ValueError("Neplatný názov kľúča konfigurácie")
        if _is_secret_key(k):
            raise ValueError("Tajné kľúče (token/chat_id/heslo) nie sú v konfigurácii povolené")
        if k not in DEFAULT_TELEGRAM_CONFIG:
            raise ValueError(f"Neznámy kľúč konfigurácie: {k}")

    merged = copy.deepcopy(DEFAULT_TELEGRAM_CONFIG)
    if base is not None:
        if not isinstance(base, dict):
            raise ValueError("Neplatná základná konfigurácia Telegramu")
        for bk, bv in base.items():
            if not isinstance(bk, str) or _is_secret_key(bk) or bk not in DEFAULT_TELEGRAM_CONFIG:
                raise ValueError(f"Neplatný kľúč základnej konfigurácie: {bk}")
            merged[bk] = copy.deepcopy(bv)
    for k, v in raw.items():
        merged[k] = copy.deepcopy(v)

    for key in _BOOL_KEYS:
        if type(merged[key]) is not bool:
            raise ValueError(f"Pole {key} musí byť typu bool")

    for key in _TIME_KEYS:
        val = merged[key]
        if not isinstance(val, str) or not _HHMM_RE.fullmatch(val):
            raise ValueError(f"Pole {key} musí mať formát HH:MM (00:00–23:59)")

    if merged["active_hours_start"] == merged["active_hours_end"]:
        raise ValueError("active_hours_start a active_hours_end musia byť rôzne")

    if (
        merged["digest_morning_enabled"]
        and merged["digest_evening_enabled"]
        and merged["digest_morning_time"] == merged["digest_evening_time"]
    ):
        raise ValueError("digest_morning_time a digest_evening_time musia byť rôzne")

    raw_blocked = merged["blocked_pairs"]
    if not isinstance(raw_blocked, list) or len(raw_blocked) > execution_policy.MAX_PAIR_RULES:
        raise ValueError("blocked_pairs musí byť zoznam párov stávkoviek")
    merged["blocked_pairs"] = sorted({execution_policy.normalize_pair(item) for item in raw_blocked})

    min_ttl = merged["min_ttl_sec"]
    if type(min_ttl) not in (int, float) or not math.isfinite(float(min_ttl)) or not 0.0 <= float(min_ttl) <= 60.0:
        raise ValueError("min_ttl_sec musí byť konečné číslo v rozsahu 0.0–60.0")
    merged["min_ttl_sec"] = round(float(min_ttl), 3)

    cooldown = merged["return_dedup_cooldown_sec"]
    if type(cooldown) is not int or not 0 <= cooldown <= 86400:
        raise ValueError("return_dedup_cooldown_sec musí byť celé číslo v rozsahu 0–86400")

    jump = merged["roi_jump_delta_pct"]
    if type(jump) not in (int, float) or not math.isfinite(float(jump)) or not 0.0 <= float(jump) <= 50.0:
        raise ValueError("roi_jump_delta_pct musí byť konečné číslo v rozsahu 0.0–50.0")
    merged["roi_jump_delta_pct"] = round(float(jump), 4)

    return merged


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tg_cfg_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        tmp_path.unlink(missing_ok=True)


class TelegramConfigStore:
    """Thread-safe atomické úložisko netajných nastavení Smart Telegram v2."""

    def __init__(self, path: Path | str, *, env_defaults: dict | None = None):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._defaults = (
            validate_telegram_config(env_defaults)
            if env_defaults is not None
            else copy.deepcopy(DEFAULT_TELEGRAM_CONFIG)
        )
        self._config = self._load_initial()

    def _load_initial(self) -> dict[str, Any]:
        if not self.path.exists():
            return copy.deepcopy(self._defaults)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("not_object")
            return validate_telegram_config(raw, base=self._defaults)
        except Exception as exc:  # noqa: BLE001
            log.warning("telegram_config.json sa nepodarilo načítať (%s) — použité bezpečné predvoľby",
                        type(exc).__name__)
            return copy.deepcopy(self._defaults)

    def defaults(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._defaults)

    def get(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._config)

    def update(self, patch: dict) -> dict[str, Any]:
        with self._lock:
            updated = validate_telegram_config(patch, base=self._config)
            _atomic_write_json(self.path, updated)
            self._config = updated
            return copy.deepcopy(self._config)


# ------------------------------------------------------------------ DST-safe Bratislava hodiny


def in_active_hours(
    now: float,
    start_hm: str = "08:00",
    end_hm: str = "22:00",
    *,
    tz_name: str = BRATISLAVA_TZ_NAME,
) -> tuple[bool, str]:
    """Vráti `(je_aktívne, 'HH:MM')` v danej časovej zóne (podporuje aj nočné okná a DST)."""
    tz = BRATISLAVA_TZ if tz_name == BRATISLAVA_TZ_NAME else ZoneInfo(tz_name)
    hm = datetime.fromtimestamp(float(now), tz).strftime("%H:%M")
    if start_hm < end_hm:
        return (start_hm <= hm < end_hm), hm
    return (hm >= start_hm or hm < end_hm), hm


def bratislava_date(now: float) -> str:
    """Lokálny dátum `YYYY-MM-DD` v `Europe/Bratislava`."""
    return datetime.fromtimestamp(float(now), BRATISLAVA_TZ).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ párové riziko & TTL brány


def _extract_bookmakers(legs) -> list[str]:
    out: list[str] = []
    for leg in legs or ():
        if isinstance(leg, dict):
            bk = str(leg.get("bookmaker") or "").strip()
            if bk:
                out.append(bk)
        elif isinstance(leg, str) and leg.strip():
            out.append(leg.strip())
    return out


def evaluate_pair_block(
    legs,
    tg_config: dict | None = None,
    *,
    exec_policy: dict | None = None,
) -> dict | None:
    """Vráti prvý blokovací záznam pre rizikový pár stávkoviek, alebo `None` ak je pár povolený.

    Rešpektuje `execution_policy.evaluate_pair_risk()` (bloky aj explicitné `allow` prepisy)
    a Telegram nastavenia `block_high_risk_pairs` + `blocked_pairs`. Pri neznámych
    syntetických názvoch (napr. `BookA`/`BookB` v jednotkových testoch) sa default
    `block_high_risk_pairs=True` opiera o `known_double_no_online_storno_pairs()` namiesto
    plošného blokovania neznámych reťazcov.
    """
    books = _extract_bookmakers(legs)
    if len(books) < 2:
        return None

    # 1. Explicitná exekučná politika vlastníka (owner-stake.json), ak je dostupná.
    overrides: dict[str, str] = {}
    if isinstance(exec_policy, dict):
        ep_blocks, _ep_warns = execution_policy.evaluate_pair_risk(books, exec_policy)
        if ep_blocks:
            return ep_blocks[0]
        raw_ov = exec_policy.get("pair_risk_overrides")
        if isinstance(raw_ov, dict):
            for raw_pair, raw_act in raw_ov.items():
                if isinstance(raw_pair, str) and raw_act in execution_policy.PAIR_OVERRIDE_ACTIONS:
                    try:
                        overrides[execution_policy.normalize_pair(raw_pair)] = raw_act
                    except ValueError:
                        continue

    # 2. Telegram bloky: explicitné `blocked_pairs` + známe páry bez online storna.
    cfg = tg_config if isinstance(tg_config, dict) else DEFAULT_TELEGRAM_CONFIG
    explicit_blocked: set[str] = set()
    for item in cfg.get("blocked_pairs") or ():
        if isinstance(item, str):
            try:
                explicit_blocked.add(execution_policy.normalize_pair(item))
            except ValueError:
                continue

    known_high_risk: set[str] = (
        set(execution_policy.known_double_no_online_storno_pairs())
        if cfg.get("block_high_risk_pairs", True)
        else set()
    )

    canon_books = sorted({execution_policy.canonical_bookmaker(bk) for bk in books})
    for a, b in itertools.combinations(canon_books, 2):
        pair = execution_policy.canonical_pair(a, b)
        if pair in explicit_blocked:
            return {
                "field": "telegram_pair_blocked",
                "severity": "block",
                "pair": pair,
                "books": [a, b],
                "source": "blocked_pairs",
            }
        if pair in known_high_risk and overrides.get(pair) != "allow":
            return {
                "field": "telegram_pair_high_risk",
                "severity": "block",
                "pair": pair,
                "books": [a, b],
                "source": "block_high_risk_pairs",
            }
    return None


def remaining_confirmation_sec(
    row: dict,
    now: float | None,
    policy=None,
) -> float | None:
    """Zostávajúca platnosť potvrdenia (s) v čase `now`; `None` ak sa nedá určiť."""
    if not isinstance(row, dict):
        return None
    if now is None:
        aw = row.get("actionable_window") if isinstance(row.get("actionable_window"), dict) else {}
        v = _num(aw.get("remaining_confirmation_sec"))
        if v is not None:
            return max(0.0, v)
        feas = row.get("feasibility") if isinstance(row.get("feasibility"), dict) else {}
        ver = feas.get("verification") if isinstance(feas.get("verification"), dict) else {}
        v = _num(ver.get("remaining_sec"))
        return max(0.0, v) if v is not None else None

    now_f = _num(now)
    if now_f is None:
        return None

    rv = row.get("revalidation") if isinstance(row.get("revalidation"), dict) else {}
    manual = rv.get("status") == "estimated"
    until = _num(row.get("manual_review_until")) if manual else _num(row.get("actionable_until"))
    deadlines: list[float] = []
    if until is not None:
        deadlines.append(until)
    ident_until = _num(row.get("identity_valid_until"))
    if ident_until is not None:
        deadlines.append(ident_until)

    profit = _num(rv.get("estimated_profit")) if manual else _num(rv.get("confirmed_profit"))
    if profit is None:
        alloc = rv.get("allocation") if (manual and isinstance(rv.get("allocation"), dict)) else row.get("allocation")
        if isinstance(alloc, dict):
            profit = _num(alloc.get("profit_pct"))

    pol = policy if policy is not None else freshness.PrematchFreshnessPolicy()
    try:
        limit = float(pol.publish_age_limit(profit))
    except Exception:  # noqa: BLE001
        limit = float(freshness.PrematchFreshnessPolicy().publish_age_limit(profit))

    completed = _num(rv.get("completed_at"))
    if completed is not None and completed > 0:
        deadlines.append(completed + limit)
    for rleg in rv.get("legs") or ():
        if isinstance(rleg, dict):
            cat = _num(rleg.get("confirmed_at"))
            if cat is not None and cat > 0:
                deadlines.append(cat + limit)

    if not deadlines:
        return None
    return min(deadlines) - now_f


# ------------------------------------------------------------------ Storno poradie & odklad


def short_book_label(bookmaker: str) -> str:
    try:
        canon = execution_policy.canonical_bookmaker(bookmaker)
    except ValueError:
        return str(bookmaker or "?")
    return _SHORT_BOOK_LABELS.get(canon, canon)


def storno_window_tag(bookmaker: str) -> str:
    """Oficiálny stručný popis storno okna z `execution_policy.BOOKMAKER_STORNO`."""
    try:
        canon = execution_policy.canonical_bookmaker(bookmaker)
    except ValueError:
        return "storno neoverené"
    info = execution_policy.BOOKMAKER_STORNO.get(canon)
    if not isinstance(info, dict):
        return "storno neoverené"
    if info.get("online_storno") is True:
        mins = info.get("window_minutes")
        if isinstance(mins, int) and mins > 0:
            return f"storno {mins}m"
        return "storno ≥30s"
    mode = info.get("mode")
    if mode == "phone_only":
        return "tel."
    if mode == "none":
        return "bez storna"
    return "storno neoverené"


def order_legs_by_storno(legs: list[dict] | tuple[dict, ...], storno_order: list[dict] | None = None) -> list[dict]:
    """Vráti zoznam krokov `{order, leg_index, bookmaker, short_label, storno_tag, rank, leg}`
    zoradený podľa oficiálnej storno hierarchie (`BOOKMAKER_STORNO` / `arb.recommend_storno_order`)."""
    raw_legs = list(legs or ())
    if not raw_legs:
        return []

    if isinstance(storno_order, list) and len(storno_order) == len(raw_legs):
        indices = [step.get("leg_index") for step in storno_order if isinstance(step, dict)]
        if len(indices) == len(raw_legs) and sorted(indices) == list(range(len(raw_legs))):
            out = []
            for pos, step in enumerate(storno_order):
                idx = int(step["leg_index"])
                leg = raw_legs[idx]
                bk = str(leg.get("bookmaker") or step.get("bookmaker") or "?")
                out.append({
                    "order": pos + 1,
                    "leg_index": idx,
                    "bookmaker": bk,
                    "short_label": short_book_label(bk),
                    "storno_tag": storno_window_tag(bk),
                    "rank": int(step.get("storno_rank", 99)),
                    "leg": leg,
                })
            return out

    indexed = []
    for idx, leg in enumerate(raw_legs):
        bk = str((leg or {}).get("bookmaker") or "?")
        try:
            canon = execution_policy.canonical_bookmaker(bk)
        except ValueError:
            canon = bk
        info = execution_policy.BOOKMAKER_STORNO.get(canon) or {}
        rank = int(info.get("rank", 99))
        indexed.append((rank, bk, idx, leg))
    indexed.sort(key=lambda t: (t[0], t[1], t[2]))
    return [
        {
            "order": pos + 1,
            "leg_index": idx,
            "bookmaker": bk,
            "short_label": short_book_label(bk),
            "storno_tag": storno_window_tag(bk),
            "rank": rank,
            "leg": leg,
        }
        for pos, (rank, bk, idx, leg) in enumerate(indexed)
    ]


def format_storno_sequence(ordered_steps: list[dict]) -> str:
    """Formát napr. `1. Fortuna (storno 10m) → 2. SYNOTtip (tel.)`."""
    return " → ".join(
        f"{step['order']}. {step['short_label']} ({step['storno_tag']})"
        for step in ordered_steps
    )


def format_postponement_windows(legs: list[dict] | tuple[dict, ...]) -> str:
    """Stručné porovnanie oficiálnych lehôt odkladu z `settlement_tiers._BOOKS` (napr. `Fortuna: D+1 vs Tipos: D+2`)."""
    seen: list[str] = []
    parts: list[str] = []
    for leg in legs or ():
        if not isinstance(leg, dict):
            continue
        bk = str(leg.get("bookmaker") or "").strip()
        if not bk:
            continue
        try:
            canon = execution_policy.canonical_bookmaker(bk)
        except ValueError:
            canon = bk
        if canon in seen:
            continue
        seen.append(canon)
        info = settlement_tiers._BOOKS.get(canon)
        if info is not None:
            _fam, window = info
            parts.append(f"{short_book_label(canon)}: {window or 'nejednoznačné'}")
    return " vs ".join(parts)


# ------------------------------------------------------------------ Presné celoeurové vklady (BUG-11 safe)


def _floor_cents_decimal(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        d = Decimal(str(value).strip().replace(",", "."))
    except Exception:  # noqa: BLE001
        return None
    if not d.is_finite() or d < 0:
        return None
    return int((d * 100).to_integral_value(rounding=ROUND_FLOOR))


def _price_fraction(price: Any) -> Fraction | None:
    if isinstance(price, bool) or price is None:
        return None
    if isinstance(price, float) and not math.isfinite(price):
        return None
    try:
        d = Decimal(str(price))
    except Exception:  # noqa: BLE001
        return None
    if not d.is_finite() or d <= 1:
        return None
    return Fraction(d)


def _eval_whole_euro_vector(
    euros: list[int],
    frac_prices: list[Fraction],
) -> tuple[list[int], int, int, Fraction]:
    """Presná centová podlaha (`(100 * e_i * num) // den`) zhodná s `WholeEuroAlloc.lean` & `BUG-11`."""
    total_cents = 100 * sum(euros)
    payouts_cents = [
        (100 * e * fp.numerator) // fp.denominator
        for e, fp in zip(euros, frac_prices)
    ]
    worst_payout_cents = min(payouts_cents)
    worst_net_cents = worst_payout_cents - total_cents
    roi_frac = Fraction(worst_net_cents * 100, total_cents) if total_cents > 0 else Fraction(0)
    return payouts_cents, worst_payout_cents, worst_net_cents, roi_frac


def format_cents_eur(cents: int, *, signed: bool = False) -> str:
    """Formát celočíselných centov bez float konverzie (`100 -> '1.00'`, `0 -> '+0.00'`)."""
    sign = ("-" if cents < 0 else "+") if signed else ("-" if cents < 0 else "")
    mag = abs(int(cents))
    return f"{sign}{mag // 100}.{mag % 100:02d}"


def format_roi_floor_pct(worst_net_cents: int, total_cents: int) -> str:
    """Konzervatívne zaokrúhlenie ROI % na 2 des. miesta nadol (`ROUND_FLOOR`) — nulová ilúzia zisku."""
    if total_cents <= 0:
        return "0.00"
    d = (Decimal(int(worst_net_cents) * 100) / Decimal(int(total_cents))).quantize(
        Decimal("0.01"),
        rounding=ROUND_FLOOR,
    )
    return format(d, "f")


def load_effective_exec_policy(exec_policy: dict | None = None) -> dict[str, Any]:
    """Načíta zjednotenú politiku z `owner-stake.json` (fallback: R18 predvoľba `25 € / 15 €`)."""
    if isinstance(exec_policy, dict):
        return dict(exec_policy)
    if os.environ.get("SUREBET_OWNER_STAKE_FILE"):
        try:
            loaded = execution_policy.policy()
            if isinstance(loaded, dict):
                return loaded
        except Exception as exc:  # noqa: BLE001
            log.warning("owner-stake.json sa nepodarilo načítať (%s) — použitý fallback 25 €/15 €",
                        type(exc).__name__)
    return {
        **copy.deepcopy(execution_policy.DEFAULTS),
        "stake": 25.0,
    }


def compute_whole_euro_plan(
    prices: list[float] | tuple[float, ...],
    exec_policy: dict | None = None,
) -> dict[str, Any] | None:
    """Vypočíta optimálne celoeurové vklady rešpektujúce `owner-stake.json` (`stake` / `leg_limit` / `daily_cap`).

    Hľadá cez `sum(e_i) <= total_cap_eur` a `1 <= e_i <= leg_cap_eur` (nikdy nevynucuje
    neparný súčet `25 €`, keď `12 + 12 = 24 €` dáva garantovaný zisk, pozri `WholeEuroAlloc.lean:551`).
    Všetky výplaty a čistý zisk používa presný `Fraction` + celočíselnú centovú podlahu (`BUG-11`).
    """
    n = len(prices or ())
    if n < 2 or n > 4:
        return None
    frac_prices = [_price_fraction(p) for p in prices]
    if any(fp is None for fp in frac_prices):
        return None
    fps: list[Fraction] = [fp for fp in frac_prices if fp is not None]

    pol = load_effective_exec_policy(exec_policy)
    stake_c = _floor_cents_decimal(pol.get("stake"))
    if stake_c is None or stake_c <= 0:
        stake_c = 2500
    dcap_c = _floor_cents_decimal(pol.get("daily_cap"))
    total_cap_c = min(stake_c, dcap_c) if (dcap_c is not None and dcap_c > 0) else stake_c
    total_cap_eur = total_cap_c // 100

    leg_c = _floor_cents_decimal(pol.get("leg_limit"))
    leg_cap_eur = (leg_c // 100) if (leg_c is not None and leg_c > 0) else total_cap_eur
    eff_leg_cap = min(leg_cap_eur, max(0, total_cap_eur - (n - 1)))

    if total_cap_eur < n or eff_leg_cap < 1:
        return {
            "feasible": False,
            "profitable": False,
            "total_cap_eur": total_cap_eur,
            "leg_cap_eur": leg_cap_eur,
            "stakes_eur": [],
            "total_eur": 0,
            "payouts_cents": [],
            "worst_payout_cents": 0,
            "worst_net_cents": 0,
            "worst_payout_str": "0.00",
            "worst_net_str": "+0.00",
            "roi_pct_str": "0.00",
        }

    def rank_key(euros: list[int], payouts: list[int], net: int, roi: Fraction) -> tuple:
        spread = max(payouts) - min(payouts)
        return (
            0 if net > 0 else 1,
            -net,
            -roi,
            sum(euros),
            spread,
            tuple(euros),
        )

    best_tuple: tuple | None = None
    best_data: tuple[list[int], list[int], int, int, Fraction] | None = None

    def consider(euros: list[int]) -> None:
        nonlocal best_tuple, best_data
        if len(euros) != n or any(e < 1 or e > leg_cap_eur for e in euros) or sum(euros) > total_cap_eur:
            return
        payouts, wp, wn, roi = _eval_whole_euro_vector(euros, fps)
        rk = rank_key(euros, payouts, wn, roi)
        if best_tuple is None or rk < best_tuple:
            best_tuple = rk
            best_data = (list(euros), payouts, wp, wn, roi)

    if n == 2:
        p0, p1 = fps[0], fps[1]
        ratio_01 = p0 / p1
        max_e0 = min(leg_cap_eur, total_cap_eur - 1)
        if max_e0 <= 500:
            e0_range = range(1, max_e0 + 1)
        else:
            inv_sum = Fraction(1, 1) / p0 + Fraction(1, 1) / p1
            opt0 = int((Fraction(total_cap_eur, 1) * (Fraction(1, 1) / p0) / inv_sum))
            lo = max(1, min(opt0, max_e0) - 250)
            hi = min(max_e0, max(1, opt0) + 250)
            e0_range = list(range(lo, hi + 1)) + [1, max_e0]
        for e0 in e0_range:
            rem = min(leg_cap_eur, total_cap_eur - e0)
            if rem < 1:
                continue
            target = e0 * ratio_01
            fl = target.numerator // target.denominator
            cl = -(-target.numerator // target.denominator)
            for cand in {1, rem, max(1, min(rem, fl)), max(1, min(rem, cl))}:
                consider([e0, cand])
    elif n == 3 and total_cap_eur <= 60:
        p0, p1, p2 = fps[0], fps[1], fps[2]
        p0_num, p0_den = p0.numerator, p0.denominator
        p1_num, p1_den = p1.numerator, p1.denominator
        p2_num100, p2_den = 100 * p2.numerator, p2.denominator
        max_e0 = min(leg_cap_eur, total_cap_eur - 2)
        for e0 in range(1, max_e0 + 1):
            pay0 = (100 * e0 * p0_num) // p0_den
            max_e1 = min(leg_cap_eur, total_cap_eur - e0 - 1)
            for e1 in range(1, max_e1 + 1):
                rem2 = min(leg_cap_eur, total_cap_eur - e0 - e1)
                if rem2 < 1:
                    continue
                pay1 = (100 * e1 * p1_num) // p1_den
                min_p01 = pay0 if pay0 <= pay1 else pay1
                # Najmenšie celé e2, kde floor(100*e2*p2) >= min_p01.
                e2_star = (min_p01 * p2_den + p2_num100 - 1) // p2_num100
                for cand2 in {
                    1,
                    rem2,
                    max(1, min(rem2, e2_star - 1)),
                    max(1, min(rem2, e2_star)),
                }:
                    consider([e0, e1, cand2])
    else:
        inv = [Fraction(1, 1) / fp for fp in fps]
        inv_sum = sum(inv)
        # Škáluj cieľový súčet tak, aby ani najväčšia noha neprekročila leg_cap_eur.
        max_share = max(w / inv_sum for w in inv)
        max_total_by_leg = int(Fraction(leg_cap_eur, 1) / max_share)
        target_total = min(total_cap_eur, max(n, max_total_by_leg))
        hi_scale = min(total_cap_eur, target_total + 4)
        lo_scale = max(n, target_total - 100)
        scale_candidates = set(range(lo_scale, hi_scale + 1)) | {n, total_cap_eur}
        for scale_total in sorted(scale_candidates):
            bases = [int((Fraction(scale_total, 1) * w) / inv_sum) for w in inv]
            options = [
                sorted({max(1, min(leg_cap_eur, b + d)) for d in (-1, 0, 1)})
                for b in bases
            ]
            for comb in itertools.product(*options):
                consider(list(comb))

    if best_data is None:
        return None
    euros, payouts, wp, wn, _roi = best_data
    total_eur = sum(euros)
    total_cents = 100 * total_eur
    return {
        "feasible": True,
        "profitable": wn > 0,
        "total_cap_eur": total_cap_eur,
        "leg_cap_eur": leg_cap_eur,
        "stakes_eur": euros,
        "total_eur": total_eur,
        "payouts_cents": payouts,
        "worst_payout_cents": wp,
        "worst_net_cents": wn,
        "worst_payout_str": format_cents_eur(wp, signed=False),
        "worst_net_str": format_cents_eur(wn, signed=True),
        "roi_pct_str": format_roi_floor_pct(wn, total_cents),
    }

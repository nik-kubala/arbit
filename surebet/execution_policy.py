"""Manual PREMATCH rules. Amounts in EUR, time in Europe/Bratislava."""
from __future__ import annotations

import copy
from itertools import combinations
import math
import re
import unicodedata

from .owner_stake import owner_record

LEGACY_DEFAULTS = dict(
    leg_limit=15,
    daily_limit=4,
    daily_cap=0,
    start="08:00",
    end="22:00",
    spacing=0,
    two_only=True,
)

OPTIONAL_DEFAULTS = dict(
    double_no_storno_action="warn",
    blocked_pairs=[],
    pair_risk_overrides={},
    latency_warn_soft_sec=10.0,
    latency_warn_hard_sec=15.0,
)

DEFAULTS = {**LEGACY_DEFAULTS, **OPTIONAL_DEFAULTS}

DOUBLE_NO_STORNO_ACTIONS = ("warn", "block")
PAIR_OVERRIDE_ACTIONS = ("warn", "block", "allow")
LATENCY_SOFT_MAX_SEC = 300.0
LATENCY_HARD_MAX_SEC = 600.0
MAX_PAIR_RULES = 200
SIM_BREAKEVEN_LATENCY_SEC = 19.0

# Online storno capabilities aligned with surebet/inspector/static/assisted.js.
# Only bookmakers with verified online cancellation have online_storno=True.
BOOKMAKER_STORNO: dict[str, dict] = {
    "FortunaSK": {"online_storno": True, "window_minutes": 10, "mode": "online", "rank": 1},
    "NikeSK": {"online_storno": True, "window_minutes": 5, "mode": "online", "rank": 2},
    "Tipos": {"online_storno": True, "window_minutes": 1, "mode": "online", "rank": 3},
    "TipsportSK": {"online_storno": True, "window_minutes": None, "mode": "online", "rank": 4},
    "MonacoBetSK": {"online_storno": True, "window_minutes": None, "mode": "online", "rank": 4},
    "Synottip": {"online_storno": False, "window_minutes": None, "mode": "phone_only", "rank": 5},
    "Stake": {"online_storno": False, "window_minutes": None, "mode": "none", "rank": 6},
}

_BOOKMAKER_ALIASES: dict[str, str] = {
    "fortuna": "FortunaSK",
    "fortunask": "FortunaSK",
    "fortuna_sk": "FortunaSK",
    "fortuna-sk": "FortunaSK",
    "fortuna sk": "FortunaSK",
    "nike": "NikeSK",
    "niké": "NikeSK",
    "nikesk": "NikeSK",
    "nike_sk": "NikeSK",
    "nike-sk": "NikeSK",
    "nike sk": "NikeSK",
    "tipos": "Tipos",
    "etipos": "Tipos",
    "tipos_sk": "Tipos",
    "tipos-sk": "Tipos",
    "tipsport": "TipsportSK",
    "tipsportsk": "TipsportSK",
    "tipsport_sk": "TipsportSK",
    "tipsport-sk": "TipsportSK",
    "tipsport sk": "TipsportSK",
    "monacobet": "MonacoBetSK",
    "monacobetsk": "MonacoBetSK",
    "monacobet_sk": "MonacoBetSK",
    "monacobet-sk": "MonacoBetSK",
    "synottip": "Synottip",
    "synot": "Synottip",
    "synottipsk": "Synottip",
    "synottip_sk": "Synottip",
    "synottip-sk": "Synottip",
    "synot tip": "Synottip",
    "stake": "Stake",
    "stakecom": "Stake",
    "stake.com": "Stake",
}

_PAIR_SPLIT_RE = re.compile(r"\s*(?:×|\||/)\s*|\s+[xX]\s+")
_STAKE_SYNOTTIP_PAIR = "Stake × Synottip"


def _default_rules() -> dict:
    return copy.deepcopy(DEFAULTS)


def _fold_bookmaker_key(name: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", name)
        if not unicodedata.combining(ch)
    ).lower()


def canonical_bookmaker(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError("Neplatný názov stávkovky")
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Neplatný názov stávkovky")
    return _BOOKMAKER_ALIASES.get(_fold_bookmaker_key(cleaned), cleaned)


def canonical_pair(a: str, b: str) -> str:
    ca, cb = canonical_bookmaker(a), canonical_bookmaker(b)
    if ca == cb:
        raise ValueError("Neplatný pár stávkoviek")
    first, second = sorted((ca, cb))
    return f"{first} × {second}"


def normalize_pair(pair: str) -> str:
    if not isinstance(pair, str):
        raise ValueError("Neplatný pár stávkoviek")
    parts = [part.strip() for part in _PAIR_SPLIT_RE.split(pair.strip()) if part.strip()]
    if len(parts) != 2:
        raise ValueError("Neplatný pár stávkoviek")
    return canonical_pair(parts[0], parts[1])


def has_online_storno(bookmaker: str, *, storno_map: dict | None = None) -> bool:
    if not isinstance(bookmaker, str) or not bookmaker.strip():
        return False
    table = BOOKMAKER_STORNO if storno_map is None else storno_map
    canon = canonical_bookmaker(bookmaker)
    info = table.get(canon)
    if info is None and storno_map is not None:
        info = table.get(bookmaker.strip())
    return bool(isinstance(info, dict) and info.get("online_storno") is True)


def _extract_canonical_books(books) -> list[str]:
    if isinstance(books, str):
        try:
            pair = normalize_pair(books)
        except ValueError:
            return []
        raw_items = [part.strip() for part in pair.split("×")]
    else:
        try:
            raw_items = list(books or ())
        except TypeError:
            return []
    canon: set[str] = set()
    for item in raw_items:
        if isinstance(item, dict):
            item = item.get("bookmaker")
        if isinstance(item, str) and item.strip():
            canon.add(canonical_bookmaker(item))
    return sorted(canon)


def is_double_no_online_storno(books, *, storno_map: dict | None = None) -> bool:
    """True if at least two distinct bookmakers lack verified online storno."""
    canon_books = _extract_canonical_books(books)
    if len(canon_books) < 2:
        return False
    no_online = [bk for bk in canon_books if not has_online_storno(bk, storno_map=storno_map)]
    return len(no_online) >= 2


def known_double_no_online_storno_pairs(*, storno_map: dict | None = None) -> list[str]:
    table = BOOKMAKER_STORNO if storno_map is None else storno_map
    no_online = sorted({
        canonical_bookmaker(bk)
        for bk, info in table.items()
        if isinstance(bk, str) and bk.strip() and not (isinstance(info, dict) and info.get("online_storno") is True)
    })
    return [canonical_pair(a, b) for a, b in combinations(no_online, 2)]


def _validate_nonneg_float(value, *, max_value: float, err: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= max_value or round(value, 2) != value:
        raise ValueError(err)
    return float(value)


def validate(rules: dict) -> dict:
    if (
        not isinstance(rules, dict)
        or not LEGACY_DEFAULTS.keys() <= rules.keys()
        or not rules.keys() <= DEFAULTS.keys()
        or type(rules["two_only"]) is not bool
    ):
        raise ValueError("Neplatné pravidlá")
    for key in ("start", "end"):
        if not isinstance(rules[key], str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", rules[key]):
            raise ValueError("Neplatný čas")
    if rules["start"] == rules["end"]:
        raise ValueError("Začiatok a koniec musia byť rôzne")
    for key, low, high in (("daily_limit", 1, 10000), ("spacing", 0, 1440)):
        if type(rules[key]) is not int or not low <= rules[key] <= high:
            raise ValueError("Neplatný počet alebo rozostup")
    for key in ("leg_limit", "daily_cap"):
        value = rules[key]
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or not 0 <= value <= 1_000_000
            or round(value, 2) != value
        ):
            raise ValueError("Neplatný limit vkladu")

    action = rules.get("double_no_storno_action", OPTIONAL_DEFAULTS["double_no_storno_action"])
    if not isinstance(action, str) or action not in DOUBLE_NO_STORNO_ACTIONS:
        raise ValueError("Neplatná akcia pre páry bez online storna")

    raw_blocked = rules.get("blocked_pairs", OPTIONAL_DEFAULTS["blocked_pairs"])
    if not isinstance(raw_blocked, list) or len(raw_blocked) > MAX_PAIR_RULES:
        raise ValueError("Neplatný zoznam blokovaných párov")
    blocked_pairs = sorted({normalize_pair(item) for item in raw_blocked})

    raw_overrides = rules.get("pair_risk_overrides", OPTIONAL_DEFAULTS["pair_risk_overrides"])
    if not isinstance(raw_overrides, dict) or len(raw_overrides) > MAX_PAIR_RULES:
        raise ValueError("Neplatné prepisy rizika párov")
    overrides: dict[str, str] = {}
    for raw_pair, raw_action in raw_overrides.items():
        pair_key = normalize_pair(raw_pair)
        if not isinstance(raw_action, str) or raw_action not in PAIR_OVERRIDE_ACTIONS:
            raise ValueError("Neplatná akcia prepisu rizika páru")
        if pair_key in overrides and overrides[pair_key] != raw_action:
            raise ValueError("Konfliktný prepis rizika páru")
        overrides[pair_key] = raw_action
    pair_risk_overrides = {k: overrides[k] for k in sorted(overrides)}

    soft_sec = _validate_nonneg_float(
        rules.get("latency_warn_soft_sec", OPTIONAL_DEFAULTS["latency_warn_soft_sec"]),
        max_value=LATENCY_SOFT_MAX_SEC,
        err="Neplatný prah oneskorenia",
    )
    hard_sec = _validate_nonneg_float(
        rules.get("latency_warn_hard_sec", OPTIONAL_DEFAULTS["latency_warn_hard_sec"]),
        max_value=LATENCY_HARD_MAX_SEC,
        err="Neplatný prah oneskorenia",
    )
    if soft_sec > 0 and hard_sec > 0 and hard_sec < soft_sec:
        raise ValueError("Tvrdý prah oneskorenia nesmie byť menší než mäkký prah")

    return {
        "leg_limit": rules["leg_limit"],
        "daily_limit": rules["daily_limit"],
        "daily_cap": rules["daily_cap"],
        "start": rules["start"],
        "end": rules["end"],
        "spacing": rules["spacing"],
        "two_only": rules["two_only"],
        "double_no_storno_action": action,
        "blocked_pairs": blocked_pairs,
        "pair_risk_overrides": pair_risk_overrides,
        "latency_warn_soft_sec": soft_sec,
        "latency_warn_hard_sec": hard_sec,
    }


def _double_no_storno_message(pair: str, *, blocked: bool) -> str:
    prefix = "Blokovaný" if blocked else "Rizikový"
    if pair == _STAKE_SYNOTTIP_PAIR:
        return (
            f"{prefix} pár {pair} bez overeného online storna na oboch stranách — "
            "pri zlyhaní 2. nohy hrozí nehedgovaná expozícia."
        )
    return (
        f"{prefix} pár {pair} bez overeného online storna ani na jednej strane — "
        "pri zlyhaní 2. nohy hrozí nehedgovaná expozícia."
    )


def evaluate_pair_risk(
    books,
    policy_dict: dict | None = None,
    *,
    storno_map: dict | None = None,
) -> tuple[list[dict], list[dict]]:
    """Evaluate pair-level risk rules; returns (blocks, warnings)."""
    canon_books = _extract_canonical_books(books)
    if len(canon_books) < 2:
        return [], []
    p = policy_dict if isinstance(policy_dict, dict) else {}
    global_action = p.get("double_no_storno_action", OPTIONAL_DEFAULTS["double_no_storno_action"])
    if global_action not in DOUBLE_NO_STORNO_ACTIONS:
        global_action = OPTIONAL_DEFAULTS["double_no_storno_action"]

    blocked_set: set[str] = set()
    raw_blocked = p.get("blocked_pairs")
    if isinstance(raw_blocked, (list, tuple, set)):
        for item in raw_blocked:
            if isinstance(item, str):
                try:
                    blocked_set.add(normalize_pair(item))
                except ValueError:
                    continue

    overrides: dict[str, str] = {}
    raw_overrides = p.get("pair_risk_overrides")
    if isinstance(raw_overrides, dict):
        for raw_pair, raw_action in raw_overrides.items():
            if isinstance(raw_pair, str) and raw_action in PAIR_OVERRIDE_ACTIONS:
                try:
                    overrides[normalize_pair(raw_pair)] = raw_action
                except ValueError:
                    continue

    blocks: list[dict] = []
    warnings: list[dict] = []
    for a, b in combinations(canon_books, 2):
        pair = canonical_pair(a, b)
        is_dbl = is_double_no_online_storno((a, b), storno_map=storno_map)
        in_blocked = pair in blocked_set
        override = overrides.get(pair)

        if in_blocked or override == "block":
            if is_dbl and global_action == "block" and override is None:
                blocks.append({
                    "field": "policy_pair_double_no_storno_block",
                    "severity": "block",
                    "pair": pair,
                    "books": [a, b],
                    "double_no_online_storno": True,
                    "explicitly_blocked": in_blocked,
                    "message": _double_no_storno_message(pair, blocked=True),
                })
            else:
                blocks.append({
                    "field": "policy_pair_blocked",
                    "severity": "block",
                    "pair": pair,
                    "books": [a, b],
                    "double_no_online_storno": is_dbl,
                    "source": "blocked_pairs" if in_blocked else "pair_risk_override",
                    "message": (
                        _double_no_storno_message(pair, blocked=True)
                        if is_dbl
                        else f"Pár {pair} je blokovaný v pravidlách exekúcie."
                    ),
                })
            continue

        if override == "allow":
            continue

        if override == "warn":
            if is_dbl:
                warnings.append({
                    "field": "policy_pair_double_no_storno_warn",
                    "severity": "warn",
                    "pair": pair,
                    "books": [a, b],
                    "double_no_online_storno": True,
                    "source": "pair_risk_override",
                    "message": _double_no_storno_message(pair, blocked=False),
                })
            else:
                warnings.append({
                    "field": "policy_pair_warn",
                    "severity": "warn",
                    "pair": pair,
                    "books": [a, b],
                    "double_no_online_storno": False,
                    "source": "pair_risk_override",
                    "message": f"Upozornenie pre pár {pair} podľa vlastného pravidla pair_risk_overrides.",
                })
            continue

        if is_dbl:
            if global_action == "block":
                blocks.append({
                    "field": "policy_pair_double_no_storno_block",
                    "severity": "block",
                    "pair": pair,
                    "books": [a, b],
                    "double_no_online_storno": True,
                    "explicitly_blocked": False,
                    "message": _double_no_storno_message(pair, blocked=True),
                })
            else:
                warnings.append({
                    "field": "policy_pair_double_no_storno_warn",
                    "severity": "warn",
                    "pair": pair,
                    "books": [a, b],
                    "double_no_online_storno": True,
                    "message": _double_no_storno_message(pair, blocked=False),
                })

    return blocks, warnings


def _cutoff_number(value, default: float) -> float:
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return float(value)
    return float(default)


def _round_half_up(val: float) -> int:
    """Round non-negative float half-up (10.5 -> 11), matching JS Math.round."""
    return int(math.floor(float(val) + 0.5))


def _format_age_sk(age_sec: float) -> str:
    """Format a non-negative age in seconds cleanly (e.g. '11 s', '1 m 30 s', '1 d')."""
    total = _round_half_up(float(age_sec))
    if total < 60:
        return f"{total} s"
    if total < 3600:
        minutes, rem = divmod(total, 60)
        return f"{minutes} m" if rem == 0 else f"{minutes} m {rem} s"
    if total < 86400:
        hours, rem = divmod(total, 3600)
        minutes = rem // 60
        return f"{hours} h" if minutes == 0 else f"{hours} h {minutes} m"
    days, rem = divmod(total, 86400)
    hours = rem // 3600
    return f"{days} d" if hours == 0 else f"{days} d {hours} h"


def _format_threshold_sk(sec: float) -> str:
    if sec >= 60.0 and abs(sec - round(sec)) < 1e-9 and int(round(sec)) % 60 == 0:
        return f"{int(round(sec)) // 60} m"
    if abs(sec - round(sec)) < 1e-9:
        return f"{int(round(sec))} s"
    return f"{sec:g}".replace(".", ",") + " s"


_PASSIVE_AGE_KINDS = frozenset({"passive", "catalog", "passive_catalog"})


def evaluate_latency_cutoff(
    age_sec: float | None,
    policy_dict: dict | None = None,
    *,
    age_kind: str = "confirmed",
) -> list[dict]:
    """Evaluate post-revalidation confirmation age against soft (10s) and hard (15s) cutoffs.

    Passive catalog quote age (`age_kind="passive"` / `"catalog"`) NEVER triggers
    a post-revalidation reaction-window alarm.
    """
    if isinstance(age_kind, str) and age_kind.strip().lower() in _PASSIVE_AGE_KINDS:
        return []
    if type(age_sec) not in (int, float) or not math.isfinite(age_sec) or age_sec < 0:
        return []
    age_val = float(age_sec)
    p = policy_dict if isinstance(policy_dict, dict) else {}
    soft = _cutoff_number(p.get("latency_warn_soft_sec"), OPTIONAL_DEFAULTS["latency_warn_soft_sec"])
    hard = _cutoff_number(p.get("latency_warn_hard_sec"), OPTIONAL_DEFAULTS["latency_warn_hard_sec"])
    rounded_age = _round_half_up(age_val)
    age_lbl = _format_age_sk(age_val)

    if hard > 0 and age_val > hard:
        hard_lbl = _format_threshold_sk(hard)
        paren = f"{age_lbl} > {hard_lbl}" if rounded_age > hard else f"> {hard_lbl}"
        return [{
            "field": "policy_latency_hard_warn",
            "severity": "hard_warn",
            "age_kind": "confirmed",
            "age_sec": round(age_val, 2),
            "age_label": age_lbl,
            "threshold_sec": hard,
            "soft_threshold_sec": soft,
            "breakeven_sim_sec": SIM_BREAKEVEN_LATENCY_SEC,
            "message": (
                f"Potvrdenie vypršalo ({paren}) — "
                "nutná nová kontrola kurzu pred podaním."
            ),
        }]
    if soft > 0 and age_val > soft:
        soft_lbl = _format_threshold_sk(soft)
        soft_msg = (
            f"Potvrdené pred {age_lbl} · spomaľuje sa (> {soft_lbl}) — "
            "sledujte zmenu kurzu alebo znova overte."
            if rounded_age > soft
            else f"Potvrdené · spomaľuje sa (> {soft_lbl}) — "
            "sledujte zmenu kurzu alebo znova overte."
        )
        return [{
            "field": "policy_latency_soft_warn",
            "severity": "warn",
            "age_kind": "confirmed",
            "age_sec": round(age_val, 2),
            "age_label": age_lbl,
            "threshold_sec": soft,
            "hard_threshold_sec": hard,
            "breakeven_sim_sec": SIM_BREAKEVEN_LATENCY_SEC,
            "message": soft_msg,
        }]
    return []


PRESET_ORDER = ("default", "conservative", "balanced")

PRESETS: dict[str, dict] = {
    "default": {
        "id": "default",
        "label": "Predvolený (R16 základ)",
        "description": "Pôvodné pravidlá vlastníka R16: max. 4 tikety/deň, bez rozostupu, varovanie pri pároch bez online storna.",
        "evidence_note": (
            "Kalibrovaná 30-dňová simulácia (nie garancia live zisku): "
            "40,6 naplnených/30d, očak. čisté ROI +1,93 %, očak. P/L +14,58 €, "
            "max DD 28,95 €, nehedgovaná expozícia 6,67 %. Predvolený vklad 25 € sa nemení."
        ),
        "rules": validate({
            **LEGACY_DEFAULTS,
            "double_no_storno_action": "warn",
            "blocked_pairs": [],
            "pair_risk_overrides": {},
            "latency_warn_soft_sec": 10.0,
            "latency_warn_hard_sec": 15.0,
        }),
    },
    "conservative": {
        "id": "conservative",
        "label": "Konzervatívny",
        "description": "4 tikety/deň, 15 min rozostup, blokovanie párov bez online storna vrátane Stake × Synottip.",
        "evidence_note": (
            "Kalibrovaná 30-dňová simulácia (nie garancia live zisku): "
            "d=4 + 15 min rozostup dosiahol +16,07 € očak. P/L, zachytenie ROI 0,749 a max DD 13,16 €; "
            "Stake × Synottip vykazoval -2,70 % očak. ROI v R16 a 28,6–50,0 % nehedgovanú expozíciu."
        ),
        "rules": validate({
            **LEGACY_DEFAULTS,
            "daily_limit": 4,
            "spacing": 15,
            "double_no_storno_action": "block",
            "blocked_pairs": [_STAKE_SYNOTTIP_PAIR],
            "pair_risk_overrides": {},
            "latency_warn_soft_sec": 10.0,
            "latency_warn_hard_sec": 15.0,
        }),
    },
    "balanced": {
        "id": "balanced",
        "label": "Vyvážený",
        "description": "8 tiketov/deň so 45 min rozostupom proti zhlukom tiketov; varovanie pri pároch bez online storna.",
        "evidence_note": (
            "Kalibrovaná 30-dňová simulácia (nie garancia live zisku): "
            "d=8 + 45 min rozostup prekonal d=8 bez rozostupu (+32,78 € vs +26,95 € očak. P/L, "
            "4,91 % vs 7,52 % nehedgovaných, max DD 21,81 € vs 32,36 €)."
        ),
        "rules": validate({
            **LEGACY_DEFAULTS,
            "daily_limit": 8,
            "spacing": 45,
            "double_no_storno_action": "warn",
            "blocked_pairs": [],
            "pair_risk_overrides": {},
            "latency_warn_soft_sec": 10.0,
            "latency_warn_hard_sec": 15.0,
        }),
    },
}


def presets_payload() -> dict:
    """Return read-only UI metadata for presets, storno capabilities and defaults."""
    return {
        "presets": [copy.deepcopy(PRESETS[pid]) for pid in PRESET_ORDER],
        "double_no_storno_pairs": known_double_no_online_storno_pairs(),
        "bookmaker_storno": copy.deepcopy(BOOKMAKER_STORNO),
        "defaults": _default_rules(),
    }


def apply_preset(preset_id: str, current: dict | None = None) -> dict:
    """Return a fresh editable copy of a named preset without mutating current or stake."""
    if not isinstance(preset_id, str) or preset_id not in PRESETS:
        raise ValueError("Neznámy profil pravidiel")
    if current is not None and not isinstance(current, dict):
        raise ValueError("Neplatné pravidlá")
    applied = copy.deepcopy(PRESETS[preset_id]["rules"])
    if isinstance(current, dict) and "stake" in current:
        applied["stake"] = current["stake"]
    return applied


def policy() -> dict:
    record = owner_record()
    stake = record.get("total_stake")
    if type(stake) not in (int, float) or not math.isfinite(stake) or not 1 <= stake <= 1_000_000:
        raise ValueError("Neplatný spoločný vklad")
    raw_execution = record["execution"] if "execution" in record else _default_rules()
    return dict(validate(raw_execution), stake=stake)


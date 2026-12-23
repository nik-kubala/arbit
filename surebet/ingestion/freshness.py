"""Jednotná PREMATCH politika čerstvosti (`PrematchFreshnessPolicy`) a dôveryhodnosť potvrdení.

Oddeľuje tri rôzne pojmy:
  1. Candidate freshness TTL (300 s v režime `unified_300s`, inak pôvodný `legacy` limit adaptéra) –
     maximálny vek trhu na vstup do generovania kandidátov.
  2. Refresh targets (<< 300 s, konfigurovateľné kapacitne závislé ciele plánovača podľa horizontu).
  3. Publication verification freshness (predvolene 15 s bez extra požiadavky, max. 30 s pre verifikovanú
     publikáciu, 15 s pre neobvykle ziskové kandidáty) + povinná čerstvá revalidácia pri cenovej anomálii
     (napr. nezhoda favorita >= 20 p. b.) bez skratky `fresh_enough`.

LIVE politika čerstvosti je zámerne mimo rozsahu tejto vrstvy.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from .contract import CLOCK_AHEAD_SEC

LEGACY_MODE = "legacy"
UNIFIED_300S_MODE = "unified_300s"
VALID_MODES = (LEGACY_MODE, UNIFIED_300S_MODE)

# Pilot-only fresh_enough target; the global 15 s policy is unchanged.
PILOT_STALE_LEG_SEC = 2.0

DEFAULT_REFRESH_TARGETS_SEC: dict[str, float] = {
    "lt_1h": 30.0,
    "h1_6": 60.0,
    "h6_24": 120.0,
    "gt_24h": 180.0,
    "unmatched_bg": 240.0,
}


def _is_finite_num(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _finite_pos(value: float, name: str) -> float:
    if not _is_finite_num(value) or value <= 0:
        raise ValueError(f"{name} musí byť kladné konečné číslo, je {value!r}")
    return float(value)


@dataclass(frozen=True)
class PrematchFreshnessPolicy:
    """Autoritatívna PREMATCH politika čerstvosti.

    Predvolený `mode="legacy"` zachováva existujúce správanie v produkcii aj počas Vlny 0.
    Aktivácia `mode="unified_300s"` prepne kandidátske TTL na jednotných `candidate_ttl_sec` (300 s).
    """

    mode: str = LEGACY_MODE
    candidate_ttl_sec: float = 300.0
    refresh_targets_sec: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_REFRESH_TARGETS_SEC))
    publish_fresh_without_reval_sec: float = 15.0
    publish_max_age_sec: float = 30.0
    high_profit_publish_max_age_sec: float = 15.0
    high_profit_threshold_pct: float = 10.0
    high_roi_review_threshold_pct: float = 20.0
    refresh_timeout_ms: int = 4000
    favourite_disagreement_pp: float = 20.0
    clock_ahead_sec: float = CLOCK_AHEAD_SEC

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"Neznámy režim čerstvosti {self.mode!r} (povolené: {VALID_MODES})")
        _finite_pos(self.candidate_ttl_sec, "candidate_ttl_sec")
        _finite_pos(self.publish_fresh_without_reval_sec, "publish_fresh_without_reval_sec")
        _finite_pos(self.publish_max_age_sec, "publish_max_age_sec")
        _finite_pos(self.high_profit_publish_max_age_sec, "high_profit_publish_max_age_sec")
        _finite_pos(self.high_profit_threshold_pct, "high_profit_threshold_pct")
        _finite_pos(self.high_roi_review_threshold_pct, "high_roi_review_threshold_pct")
        _finite_pos(self.favourite_disagreement_pp, "favourite_disagreement_pp")
        _finite_pos(self.clock_ahead_sec, "clock_ahead_sec")
        if isinstance(self.refresh_timeout_ms, bool) or not isinstance(self.refresh_timeout_ms, int) or self.refresh_timeout_ms <= 0:
            raise ValueError(f"refresh_timeout_ms musí byť kladné celé číslo, je {self.refresh_timeout_ms!r}")
        if self.publish_fresh_without_reval_sec > self.publish_max_age_sec:
            raise ValueError("publish_fresh_without_reval_sec nesmie presiahnuť publish_max_age_sec")
        if self.high_profit_publish_max_age_sec > self.publish_max_age_sec:
            raise ValueError("high_profit_publish_max_age_sec nesmie presiahnuť publish_max_age_sec")
        if self.publish_max_age_sec > self.candidate_ttl_sec:
            raise ValueError("publish_max_age_sec nesmie presiahnuť candidate_ttl_sec")
        targets = dict(DEFAULT_REFRESH_TARGETS_SEC)
        for key, val in self.refresh_targets_sec.items():
            targets[str(key)] = _finite_pos(val, f"refresh_targets_sec[{key!r}]")
        object.__setattr__(self, "refresh_targets_sec", targets)

    def effective_candidate_max_age(self, legacy_max_age: float) -> float:
        """Efektívne PREMATCH TTL pre kandidátov: v `legacy` pôvodné, v `unified_300s` jednotných 300 s."""
        if self.mode == UNIFIED_300S_MODE:
            return self.candidate_ttl_sec
        return _finite_pos(legacy_max_age, "legacy_max_age")

    def horizon_bucket(self, start_ts: float | None, now: float) -> str:
        if start_ts is None or not _is_finite_num(start_ts) or not _is_finite_num(now):
            return "gt_24h"
        lead = float(start_ts) - float(now)
        if lead <= 3600.0:
            return "lt_1h"
        if lead <= 6 * 3600.0:
            return "h1_6"
        if lead <= 24 * 3600.0:
            return "h6_24"
        return "gt_24h"

    def refresh_target_for(self, start_ts: float | None, now: float, *, matched: bool = True) -> float:
        bucket = self.horizon_bucket(start_ts, now)
        base = self.refresh_targets_sec.get(bucket, 180.0)
        if not matched:
            return max(base, self.refresh_targets_sec.get("unmatched_bg", 240.0))
        return base

    def publish_age_limit(self, profit_pct: float | None = None) -> float:
        if profit_pct is not None and _is_finite_num(profit_pct) and float(profit_pct) >= self.high_profit_threshold_pct:
            return self.high_profit_publish_max_age_sec
        return self.publish_max_age_sec

    def requires_fresh_confirmation(self, age_sec: float | None, *, force_fresh: bool = False,
                                    anomaly_reasons: Sequence[str] = (),
                                    profit_pct: float | None = None) -> bool:
        """Určí, či je nutná nová sieťová revalidácia.

        Anomálna príležitosť (`anomaly_reasons`) alebo explicitný príznak `force_fresh=True`
        **vždy** vyžadujú nové potvrdenie zo zdroja – skratka `fresh_enough` ich nesmie obísť.
        """
        if force_fresh or bool(anomaly_reasons):
            return True
        if age_sec is None or not _is_finite_num(age_sec):
            return True
        age = float(age_sec)
        if age < -self.clock_ahead_sec:
            return True
        limit = min(self.publish_fresh_without_reval_sec, self.publish_age_limit(profit_pct))
        return age > limit

    def check_publish_freshness(self, age_sec: float | None, *, trusted_confirmation: bool,
                                profit_pct: float | None = None) -> tuple[bool, str | None]:
        """Kontrola čerstvosti pre verifikovanú publikáciu.

        Päťminútový kurz (TTL 300 s) nikdy nie je automaticky bezpečný na publikáciu; vyžaduje
        dôveryhodný per-market `confirmed_at` a vek v rámci `publish_age_limit`.
        """
        if not trusted_confirmation:
            return False, "untrusted_confirmation"
        if age_sec is None or not _is_finite_num(age_sec):
            return False, "missing_confirmed_at"
        age = float(age_sec)
        if age < -self.clock_ahead_sec:
            return False, "clock_ahead"
        if age > self.publish_age_limit(profit_pct):
            return False, "publish_stale"
        return True, None

    def favourite_disagreement_is_anomaly(self, prob_diff: float) -> bool:
        """True, ak rozdiel porovnateľných no-vig pravdepodobností dosiahol prah anomálie (default 0.20)."""
        if not _is_finite_num(prob_diff):
            return False
        return abs(float(prob_diff)) >= (self.favourite_disagreement_pp / 100.0)

    def requires_high_roi_review(self, profit_pct: float | None) -> bool:
        """True, ak ROI dosahuje prah pre automatickú revíziu a dodatočnú revalidáciu (default 20 %).

        Oddelené od `high_profit_threshold_pct` (10 % prísnejšia čerstvosť) aj od
        `favourite_disagreement_pp` (20 p.b. rozdiel implicitnej pravdepodobnosti).
        """
        return (
            profit_pct is not None
            and _is_finite_num(profit_pct)
            and float(profit_pct) >= self.high_roi_review_threshold_pct
        )

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "candidate_ttl_sec": self.candidate_ttl_sec,
            "refresh_targets_sec": dict(self.refresh_targets_sec),
            "publish_fresh_without_reval_sec": self.publish_fresh_without_reval_sec,
            "publish_max_age_sec": self.publish_max_age_sec,
            "high_profit_publish_max_age_sec": self.high_profit_publish_max_age_sec,
            "high_profit_threshold_pct": self.high_profit_threshold_pct,
            "high_roi_review_threshold_pct": self.high_roi_review_threshold_pct,
            "refresh_timeout_ms": self.refresh_timeout_ms,
            "favourite_disagreement_pp": self.favourite_disagreement_pp,
            "clock_ahead_sec": self.clock_ahead_sec,
        }


DEFAULT_PREMATCH_POLICY = PrematchFreshnessPolicy()

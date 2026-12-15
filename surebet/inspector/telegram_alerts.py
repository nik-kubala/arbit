"""Telegram alerty pre PREMATCH príležitosti inšpektora (R7/W7, ručná kontrola R9).

Brána je dvojvrstvová a fail-closed: autoritatívny `Lane.view()` plus `alertable()`
tu — explicitný `live is False`, settlement/identity osi, čerstvosť citácií podľa
`PrematchFreshnessPolicy`, ceny/stake výlučne z alokácie. Overená cesta (R7)
vyžaduje actionable + confirmed revalidation + guarantee_safe alokáciu. Ručná
cesta (R9, default; `manual_review=False` / env `TELEGRAM_MANUAL_REVIEW` ju vypne)
pripúšťa estimated revalidation s preliminary alokáciou, keď je aspoň jedna os
(pravidlá alebo diagnostická identita so skóre) neoverená — nikdy obe overené,
nikdy incompatible/neznáme, vždy s `manual_review_until` a čerstvými repricovanými
cenami. Token výlučne z prostredia; arb.py token nikdy nečíta (injekcia z
produkčného `__main__`), bez env úplná no-op bez siete aj vlákien. Opakovaný alert
v rámci 60 min cooldownu vyžaduje nové potvrdenie každej nohy aj pri ručnom odhade. ROI
stúplo oproti poslednému doručenému alertu aspoň o `TELEGRAM_ROI_JUMP_DELTA_PCT`
(default +3,0 pb; neplatná hodnota = jumpy vypnuté) — hlavička `📈 ZVÝŠENIE ROI`.
Anonymné countery doručenia/gate zamietnutí: `TelegramAlerter.stats_snapshot()`.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import math
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

from ..ingestion import freshness
from ..notifier import SPORT_NAMES, market_label

log = logging.getLogger("surebet.inspector.telegram_alerts")

ARB_URL = "http://127.0.0.1:18790/#/arb"
BETTRACKER_URL = "http://127.0.0.1:18790/operator/bettracker/"
COOLDOWN_SEC = 3600.0
FAIL_COOLDOWN_SEC = 60.0
MAX_DEDUP = 2000
ROI_JUMP_DEFAULT_DELTA = 3.0  # +pb; env TELEGRAM_ROI_JUMP_DELTA_PCT, neplatná = 0.0 (vypnuté)
_ROI_JUMP_EPS = 1e-9


def _roi_jump_delta_env() -> float:
    """Env delta (+pb); chýba = default 3.0, neplatná/<=0 = 0.0 (jumpy vypnuté, fail-closed)."""
    raw = os.environ.get("TELEGRAM_ROI_JUMP_DELTA_PCT")
    if raw is None or not str(raw).strip():
        return ROI_JUMP_DEFAULT_DELTA
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) and v > 0 else 0.0


def alertable_roi(row: dict) -> float | None:
    """ROI z prepočtu po obnove, nikdy z pôvodnej detekcie."""
    rv = row.get("revalidation") if isinstance(row.get("revalidation"), dict) else {}
    if rv.get("status") == "estimated":
        return _num(rv.get("estimated_profit"))
    if rv.get("status") != "confirmed":
        return None
    v = _num(rv.get("confirmed_profit"))
    if v is None:
        alloc = row.get("allocation") if isinstance(row.get("allocation"), dict) else {}
        v = _num(alloc.get("profit_pct"))
    return v


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(float(v)) else None


def _leg_key(l, fk):
    return (l.get("bookmaker"), l.get(fk) or l.get("fixture"), l.get("market_id"), l.get("selection_id"))


def _manual_axes(row) -> tuple[bool, bool] | None:
    """(pravidlá_overené, identita_overená) podľa producentových polí; None = os neznáma."""
    st, ss = row.get("settlement"), row.get("settlement_status")
    tiers = row.get("settlement_tiers")
    if not isinstance(tiers, dict) or tiers.get("completed") not in ("verified", "unverified") \
            or tiers.get("postponement") not in ("verified", "different", "unverified"):
        return None
    if st == "verified" and ss == "compatible":
        if tiers["completed"] != "verified" or tiers["postponement"] != "verified":
            return None
        rules = True
    elif ss == "unknown" and st in ("unverified", "unknown"):
        rules = False
    else:
        return None
    if (row.get("identity_verified") is True and row.get("identity_provisional") in (False, None)
            and row.get("klass") == "confirmed"):
        ident = True
    elif (row.get("identity_verified") is False and row.get("identity_provisional") is True
            and row.get("klass") == "provisional"):
        ident = False
    else:
        return None
    return rules, ident



def alertable(row: dict, now: float, policy=None, *, manual_review: bool = True) -> bool:
    """True len pre čerstvú akčnú PREMATCH príležitosť v čase `now` (pozri _alertable_reason)."""
    return _alertable_reason(row, now, policy, manual_review=manual_review) is None

def _alertable_reason(row: dict, now: float, policy=None, *, manual_review: bool = True) -> str | None:
    """None = alertovateľné; inak presný dôvod zamietnutia (pre countery)."""
    if not isinstance(row, dict) or row.get("live") is not False or row.get("state") != "active":
        return "no_row"
    reval = row.get("revalidation") if isinstance(row.get("revalidation"), dict) else None
    if not reval:
        return "no_row"
    axes = _manual_axes(row)
    if axes is None:
        return "manual_axes"
    rules_ok, ident_ok = axes
    manual = bool(manual_review) and reval.get("status") == "estimated" \
        and row.get("actionable") is not True and not (rules_ok and ident_ok)
    if reval.get("status") == "estimated":
        if not manual:
            return "unconfirmed_proof"
        if reval.get("guarantee_verified") is not False or reval.get("quotes_fresh") is not True:
            return "unconfirmed_proof"
        mu = _num(row.get("manual_review_until"))
        if mu is None or mu <= now:
            return "manual_identity_window"
        if ident_ok:
            iu = _num(row.get("identity_valid_until"))
            if iu is None or iu <= now:
                return "identity_window"
        else:
            sc = _num((row.get("match_confidence") or {}).get("score")) \
                if isinstance(row.get("match_confidence"), dict) else None
            if sc is None or sc < 0 or sc >= 100 or row.get("identity_valid_until") is not None:
                return "manual_identity_score"
        alloc_src = reval.get("allocation") if isinstance(reval.get("allocation"), dict) else None
        if not isinstance(alloc_src, dict) or alloc_src.get("valid") is not True \
                or alloc_src.get("preliminary") is not True or alloc_src.get("guarantee_safe") is not False \
                or not alloc_src.get("payout_basis") or alloc_src.get("payout_basis") == "legs_only" \
                or not alloc_src.get("states"):
            return "alloc_invalid_manual"
        profit = _num(reval.get("estimated_profit"))
        if profit is None or profit <= 0 or _num(alloc_src.get("profit_pct")) is None \
                or abs(profit - float(alloc_src.get("profit_pct"))) >= 0.01:
            return "profit_invalid"
    else:
        if row.get("actionable") is not True or not (rules_ok and ident_ok) \
                or row.get("identity_provisional"):
            return "not_verified_actionable"
        iu = _num(row.get("identity_valid_until"))
        if iu is None or iu <= now:
            return "identity_window"
        if reval.get("status") != "confirmed" \
                or reval.get("guarantee_verified") is not True or reval.get("quotes_fresh") is not True:
            return "unconfirmed_proof"
        alloc_src = row.get("allocation") if isinstance(row.get("allocation"), dict) else None
        if not alloc_src or alloc_src.get("valid") is not True or alloc_src.get("guarantee_safe") is not True \
                or alloc_src.get("preliminary"):
            return "alloc_invalid"
        profit = _num(reval.get("confirmed_profit"))
        if profit is None:
            profit = _num(alloc_src.get("profit_pct"))
        if profit is None or profit <= 0:
            return "profit_invalid"
    until = _num(row.get("manual_review_until")) if manual else _num(row.get("actionable_until"))
    if until is None or until <= now:
        return "window_expired"
    ev = row.get("event") if isinstance(row.get("event"), dict) else {}
    if ev.get("live") is not False:
        return "live_event"
    start = _num(ev.get("start"))
    if start is None or start <= now:                  # neznámy/začatý štart = nie alertovať
        return "event_started"
    req_at, completed = _num(reval.get("requested_at")), _num(reval.get("completed_at"))
    if req_at is None or completed is None or completed < req_at:
        return "reval_timing"
    # Vyžadujeme zhodu epizódy aj po čakaní na odoslanie.
    ep_raw = _num(row.get("active_since"))
    if ep_raw is None:
        ep_raw = _num(row.get("first_seen"))
    if ep_raw is None or ep_raw <= 0:
        return "episode_mismatch"
    policy = policy or freshness.PrematchFreshnessPolicy()
    try:
        ahead = float(getattr(policy, "clock_ahead_sec", 5.0))
    except Exception:
        return "policy_error"
    episode_start = ep_raw - ahead
    ep_tag = _num(reval.get("episode_since"))
    if ep_tag != ep_raw:
        return "episode_mismatch"
    if completed < episode_start:
        return "proof_before_episode"
    legs = row.get("legs") or ()
    rlegs, alegs = reval.get("legs") or (), alloc_src.get("legs") or ()
    if len(legs) < 2 or len(rlegs) != len(legs) or len(alegs) != len(legs):
        return "legs_invalid"
    # Ceny/stake viazané VÝLUČNE na alokáciu (Lane.view ich už zlúčila do riadku;
    # tu overujem bijekciu row↔reval↔alloc a zhody cien, stake len z alokácie).
    rmap = {_leg_key(l, "fixture_id"): l for l in rlegs}
    amap = {_leg_key(l, "fixture"): l for l in alegs}
    if len(rmap) != len(rlegs) or len(amap) != len(alegs) \
            or len({_leg_key(l, "fixture") for l in legs}) != len(legs):
        return "legs_invalid"
    try:
        limit = float(policy.publish_age_limit(profit))
        high_roi = bool(policy.requires_high_roi_review(profit))
    except Exception:
        return "policy_error"
    if completed > now + ahead or now - completed > limit:
        return "proof_age"
    if not (str(ev.get("home") or "").strip() and str(ev.get("away") or "").strip()):
        return "event_names"
    for leg in legs:
        if not all(leg.get(f) for f in ("bookmaker", "fixture", "market_id", "selection_id")):
            return "leg_identity"
        key = _leg_key(leg, "fixture")
        rl, al = rmap.get(key), amap.get(key)
        if rl is None or al is None:
            return "leg_identity"
        price = _num(al.get("price"))
        stake = _num(al.get("stake"))
        if price is None or price <= 1.0 or stake is None or stake <= 0:
            return "stake_invalid"
        if _num(rl.get("price")) != price or _num(leg.get("price")) != price:
            return "price_mismatch"
        if not manual and _num(leg.get("stake")) != stake:   # riadok musí niesť alokačné hodnoty
            return "stake_invalid"
        cat = _num(rl.get("confirmed_at"))
        if cat is None or cat <= 0 or cat > now + ahead or now - cat > limit:
            return "cat_expired"
        if cat < episode_start:
            return "proof_before_episode"
        # pending_recheck (detekčná anomália, napr. ROI>=10%) je povolená LEN s
        # force_fresh revalidáciou a potvrdením každej nohy až po požiadavke.
        # Rovnaké brány platia pre repricovaný odhad (10 % prísnejší limit cez
        # publish_age_limit, 20 % vyžaduje potvrdenie až po požiadavke).
        if row.get("pending_recheck") and (reval.get("force_fresh") is not True or cat < req_at):
            return "high_roi_unconfirmed"
        if high_roi and (cat < req_at or cat <= ep_raw):
            return "high_roi_unconfirmed"
        upd = _num(rl.get("quote_updated_at"))
        # Starý immutable kurz s čerstvým confirmed_at je v poriadku: rozhoduje
        # confirmed_at (vyžadovaný vyššie); quote_updated_at len sanity (nie budúcnosť).
        if upd is not None and (upd <= 0 or upd > now + ahead):
            return "cat_expired"
    return None


def _when(ts) -> str:
    f = _num(ts)
    return datetime.fromtimestamp(f, ZoneInfo("Europe/Bratislava")).strftime("%d. %m. %H:%M:%S %Z") if f else "?"


def _leg_line(leg: dict, alloc_leg: dict | None = None) -> str:
    sel = leg.get("selection_name") or leg.get("outcome") or "?"
    mkt = leg.get("market_name") or ""
    bits = ([str(leg["event_name"])] if leg.get("event_name") else []) + [str(sel)]
    if mkt and mkt != sel:
        bits.append(str(mkt))
    price = _num((alloc_leg or {}).get("price")) if alloc_leg else _num(leg.get("price"))
    stake = _num((alloc_leg or {}).get("stake")) if alloc_leg else _num(leg.get("stake"))
    return (f"▪️ <b>{html.escape(str(leg.get('bookmaker') or '?'))}</b>: "
            + html.escape(" · ".join(bits))
            + f" → <b>{price:.2f}</b> · vklad <code>{stake:.2f}</code> €")


def _alert_alloc(row: dict) -> dict:
    rv = row.get("revalidation") if isinstance(row.get("revalidation"), dict) else {}
    if rv.get("status") == "estimated" and isinstance(rv.get("allocation"), dict):
        return rv["allocation"]
    return row.get("allocation") if isinstance(row.get("allocation"), dict) else {}


def _manual_flags(row: dict) -> tuple[bool, bool]:
    """(pravidlá neoverené, identita neoverená) pre hlavičku a istotu správy."""
    axes = _manual_axes(row)
    if axes is None:
        return False, False
    rules_ok, ident_ok = axes
    return not rules_ok, not ident_ok


def format_alert(row: dict, *, roi_from: float | None = None) -> str:
    e = html.escape
    ev = row.get("event") if isinstance(row.get("event"), dict) else {}
    rv = row.get("revalidation") if isinstance(row.get("revalidation"), dict) else {}
    alloc = _alert_alloc(row)
    manual = rv.get("status") == "estimated"
    rules_warn, ident_warn = _manual_flags(row) if manual else (False, False)
    profit = _num(rv.get("estimated_profit")) if manual else _num(rv.get("confirmed_profit"))
    if profit is None:
        profit = _num(alloc.get("profit_pct")) or 0.0
    sport = SPORT_NAMES.get(ev.get("sport") or "", str(ev.get("sport") or "Šport").title())
    total = _num(alloc.get("total_stake"))
    amap = {_leg_key(l, "fixture"): l for l in (alloc.get("legs") or ())}
    if roi_from is not None:
        head = [f"📈 ZVÝŠENIE ROI: +{float(roi_from):.2f} % → +{profit:.2f} %"]
    else:
        head = []
    if manual:
        if rules_warn:
            head.append("⚠️ <b>RUČNÁ KONTROLA PRAVIDIEL</b>")
        if ident_warn:
            head.append("⚠️ <b>RUČNÁ KONTROLA ZÁPASU</b>")
    elif roi_from is None:
        head.append("✅ <b>PLNE OVERENÁ ARBITRÁŽ</b>")
    tiers = row.get("settlement_tiers") or {}
    head.append({"verified": "✅ Pravidlá dohraného zápasu zhodné",
                 "incompatible": "⛔ Nekompatibilné pravidlá dohraného zápasu"}
                .get(tiers.get("completed"), "⚠️ Neoverené pravidlá dohraného zápasu"))
    head.append({"verified": "✅ Odklad a prerušenie: zhodné pravidlá",
                 "different": "⚠️ Rozdiel pri odložení alebo prerušení zápasu"}
                .get(tiers.get("postponement"), "⚠️ Odklad a prerušenie: neoverené pravidlá"))
    lines = [
        *head,
        f"<b>Odhad bez garancie:</b> {profit:.2f} %" if manual else f"<b>Zisk:</b> {profit:.2f} %",
        f"<b>Šport:</b> {e(sport)}" + (f" · {e(str(ev['league']))}" if ev.get("league") else ""),
        f"<b>Zápas:</b> {e(str(ev.get('home') or '?'))} – {e(str(ev.get('away') or '?'))}",
        f"<b>Začiatok:</b> {_when(ev.get('start'))}",
        f"<b>Trh:</b> {e(market_label(str(row.get('market') or row.get('label') or '?')))}",
        "",
        *(_leg_line(l, amap.get(_leg_key(l, "fixture"))) for l in (row.get("legs") or ())),
        "",
    ]
    if total is not None:
        lines.append(f"Vklad spolu: <code>{total:.2f}</code> €")
    if ident_warn:
        sc = _num((row.get("match_confidence") or {}).get("score")) \
            if isinstance(row.get("match_confidence"), dict) else None
        if sc is not None:
            lines.append(f"<b>Istota zápasu:</b> {sc:.0f} %")
    until = _num(row.get("manual_review_until")) if manual else _num(row.get("actionable_until"))
    if until:
        lines.append(f"Platné do: {_when(until)}")
    lines.append(f'<a href="{ARB_URL}">Otvoriť v Inspectore</a> · <a href="{BETTRACKER_URL}">BetTracker</a>')
    return "\n".join(lines)


def _dedup_key(row: dict) -> tuple:
    """Len identita príležitosti — natívne ID nôh, bez epizódy/ceny/ROI/display mien."""
    legs = tuple(sorted(
        (str(l.get("bookmaker") or ""), str(l.get("fixture") or ""),
         str(l.get("market_id") or ""), str(l.get("selection_id") or ""))
        for l in (row.get("legs") or ())))
    return (str(row.get("key") or ""), legs)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class TelegramAlerter:
    """Odosielanie bez tokenu = tichá no-op. Pozadie: jediný worker (žiadne unbounded vlákna)."""

    def __init__(self, token: str, chat_id: str, *, clock=time.time, opener=None,
                 cooldown_sec: float = COOLDOWN_SEC, background: bool = True,
                 manual_review: bool | None = None, policy=None,
                 roi_jump_delta: float | None = None):
        self._policy = policy
        self._token, self._chat = str(token or "").strip(), str(chat_id or "").strip()
        self._clock, self._cooldown = clock, max(1.0, float(cooldown_sec))
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self._background = bool(background)
        if manual_review is None:
            manual_review = os.environ.get("TELEGRAM_MANUAL_REVIEW", "").strip().lower() \
                not in ("0", "false", "no", "off")
        self.manual_review = bool(manual_review)
        if roi_jump_delta is None:
            roi_jump_delta = _roi_jump_delta_env()
        try:
            _d = float(roi_jump_delta)
        except (TypeError, ValueError):
            _d = 0.0
        self.roi_jump_delta = _d if math.isfinite(_d) and _d > 0 else 0.0
        self._lock = threading.Lock()
        self._sent: dict[tuple, float] = {}          # len úspešné doručenia (1 h)
        self._last_roi: dict[tuple, float] = {}      # ROI (%) posledného úspešného alertu
        self._last_proof: dict[tuple, float] = {}    # completed_at proofu posledného úspešného alertu
        self._failed: dict[tuple, float] = {}        # HTTP chyby (krátky cooldown)
        self._active: set[tuple] = set()             # rozpracované kľúče (inflight)
        self._stats = {"attempted": 0, "successes": 0, "http_errors": 0, "errors": 0, "cooldown": 0}
        self._gate_rejections: dict[str, int] = {}
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tg-alert") \
            if self._background and self.enabled else None
        self._inflight = threading.Semaphore(4)       # 1 bežiaci + max 3 čakajúci; ďalšie odmietneme

    @classmethod
    def from_env(cls, **kw) -> "TelegramAlerter":
        return cls(os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", ""), **kw)

    @property
    def enabled(self) -> bool:
        return bool(self._token.strip() and self._chat.strip())

    def _record_gate(self, reason: str) -> None:
        with self._lock:
            self._gate_rejections[reason] = self._gate_rejections.get(reason, 0) + 1

    def _record_cooldown(self, reason: str) -> None:
        with self._lock:
            self._stats["cooldown"] += 1
            self._gate_rejections[reason] = self._gate_rejections.get(reason, 0) + 1

    def _record_attempt(self, kind: str) -> None:
        with self._lock:
            self._stats["attempted"] += 1
            self._stats[kind] += 1

    def stats_snapshot(self) -> dict:
        """Anonymná thread-safe kópia counterov (žiadne tokeny/chat ID/kľúče riadkov)."""
        with self._lock:
            return {**self._stats, "gate_rejections": dict(self._gate_rejections)}

    def _claim(self, key: tuple, now: float, *, jump: float | None = None) -> bool:
        """Rezervuj len rozpracovanie; do _sent patrí až úspešné doručenie.

        `jump` = ROI (%) posledného úspešného alertu, ktorého prekročenie o
        `roi_jump_delta` obchádza 60 min cooldown až po novom potvrdení
        všetkých nôh; None = normálny claim."""
        with self._lock:
            if key in self._active:
                self._stats["cooldown"] += 1
                self._gate_rejections["inflight"] = self._gate_rejections.get("inflight", 0) + 1
                return False
            sent = self._sent.get(key)
            if sent is not None and now - sent < self._cooldown and jump is None:
                self._stats["cooldown"] += 1
                self._gate_rejections["cooldown"] = self._gate_rejections.get("cooldown", 0) + 1
                return False
            failed = self._failed.get(key)
            if failed is not None and now - failed < FAIL_COOLDOWN_SEC:
                self._stats["cooldown"] += 1
                self._gate_rejections["fail_cooldown"] = \
                    self._gate_rejections.get("fail_cooldown", 0) + 1
                return False
            # jump-bypass 60 min cooldownu schválený volajúcim (jump is not None)
            self._active.add(key)
            return True

    def _release(self, key: tuple, *, success: bool, now: float,
                 roi: float | None = None, proof_completed: float | None = None) -> None:
        with self._lock:
            self._active.discard(key)
            if success:
                self._sent[key] = now
                self._failed.pop(key, None)
                self._last_roi.pop(key, None)
                self._last_proof.pop(key, None)
                if roi is not None and proof_completed is not None:
                    self._last_roi[key] = roi
                    self._last_proof[key] = proof_completed
                if len(self._sent) > MAX_DEDUP:
                    for k, _ in sorted(self._sent.items(), key=lambda kv: kv[1])[:len(self._sent) - MAX_DEDUP]:
                        self._sent.pop(k, None)
                        self._last_roi.pop(k, None)
                        self._last_proof.pop(k, None)
            if len(self._failed) > MAX_DEDUP:
                self._failed.pop(next(iter(self._failed)))
    def _jump_verdict(self, row: dict, key: tuple, *, last_roi, last_proof) -> str | None:
        """None = jump povolený; inak presný dôvod zamietnutia bypassu."""
        if self.roi_jump_delta <= 0:
            return "roi_jump_disabled"
        rv = row.get("revalidation") if isinstance(row.get("revalidation"), dict) else {}
        if rv["status"] == "estimated":
            alloc = rv["allocation"]
            budget = _num(row.get("budget"))
            if (budget is None or budget <= 0 or _num(alloc.get("total_stake")) != budget
                    or abs(math.fsum(leg["stake"] for leg in alloc["legs"]) - budget) > 1e-6):
                return "stake_invalid"
        cur = alertable_roi(row)
        if cur is None or last_roi is None or cur - last_roi < self.roi_jump_delta - _ROI_JUMP_EPS:
            return "roi_jump_below_threshold"
        proof = _num(rv.get("completed_at"))
        if proof is None or last_proof is None or proof <= last_proof:
            return "roi_jump_replayed_proof"
        with self._lock:
            sent = self._sent.get(key)
        if sent is None or any(leg['confirmed_at'] <= sent for leg in rv['legs']):
            return 'roi_jump_reused_leg'
        return None


    def notify(self, row=None, fresh_row=None, refresh=None, *, episode=None) -> bool:
        """Rýchla brána teraz + finálny refresh vo worker-i tesne pred HTTP.

        `episode` je epizóda zachytená volajúcim POD _lock pred jeho uvoľnením;
        _deliver odmietne čerstvý riadok z inej epizódy (vrátane None)."""
        if not self.enabled:
            return False
        try:
            now = float(self._clock())
            first = fresh_row if isinstance(fresh_row, dict) else row
            if not isinstance(first, dict):
                self._record_gate("no_row")
                return False
            reason = _alertable_reason(first, now, self._policy, manual_review=self.manual_review)
            if reason is not None:
                self._record_gate(reason)
                return False
            key = _dedup_key(first)
            if episode is None:
                episode = _num(first.get("active_since")) or _num(first.get("first_seen"))
            with self._lock:
                in_cooldown = key in self._sent and now - self._sent[key] < self._cooldown
                last_roi = self._last_roi.get(key)
                last_proof = self._last_proof.get(key)
            jump = None
            if in_cooldown:
                verdict = self._jump_verdict(first, key, last_roi=last_roi, last_proof=last_proof)
                if verdict is not None:
                    self._record_cooldown(verdict)
                    return False
                jump = last_roi
            if not self._claim(key, now, jump=jump):
                return False
            if not self._background:
                return self._deliver(first, key, refresh, episode)
            pool = self._pool
            if pool is None or not self._inflight.acquire(blocking=False):
                self._release(key, success=False, now=now)   # backlog odmietnutie = žiadny claim
                self._record_gate("backlog_full")
                return False
            try:
                pool.submit(self._deliver, first, key, refresh, episode)
            except Exception:
                self._inflight.release()
                self._release(key, success=False, now=now)
                self._record_gate("submit_error")
                return False
            return True
        except Exception as ex:
            log.warning("Telegram alert zlyhal: %s", type(ex).__name__)
            self._record_gate("notify_error")
            return False

    def _deliver(self, row, key, refresh=None, episode=None):
        success = False
        delivered_roi = None
        delivered_proof = None
        try:
            fresh = refresh(row["key"]) if refresh is not None else row
            ep_fresh = (_num(fresh.get("active_since")) or _num(fresh.get("first_seen"))) \
                if isinstance(fresh, dict) else None
            if not isinstance(fresh, dict) or ep_fresh is None or episode is None or ep_fresh != episode:
                self._record_gate("episode_mismatch")
                return False
            if _dedup_key(fresh) != key:
                self._record_gate("leg_identity")
                return False
            reason = _alertable_reason(fresh, float(self._clock()), self._policy,
                                       manual_review=self.manual_review)
            if reason is not None:
                self._record_gate(reason)
                return False
            with self._lock:
                in_cooldown = key in self._sent and \
                    float(self._clock()) - self._sent[key] < self._cooldown
                last_roi = self._last_roi.get(key)
                last_proof = self._last_proof.get(key)
            roi_from = None
            if in_cooldown:
                verdict = self._jump_verdict(fresh, key, last_roi=last_roi, last_proof=last_proof)
                if verdict is not None:
                    self._record_cooldown(verdict)
                    return False
                roi_from = last_roi
            delivered_roi = alertable_roi(fresh)
            rv = fresh.get("revalidation") if isinstance(fresh.get("revalidation"), dict) else {}
            delivered_proof = _num(rv.get("completed_at"))
            kind, ok = self._post(format_alert(fresh, roi_from=roi_from))
            self._record_attempt(kind)
            success = ok
            if not success:
                with self._lock:
                    self._failed[key] = float(self._clock())   # krátky cooldown proti hammeringu
            return success
        except Exception as ex:
            log.warning("Telegram alert zlyhal: %s", type(ex).__name__)
            self._record_gate("deliver_error")
            return False
        finally:
            self._release(key, success=success, now=float(self._clock()),
                          roi=delivered_roi, proof_completed=delivered_proof)
            if self._background:
                self._inflight.release()

    def _post(self, text: str) -> tuple[str, bool]:
        try:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{self._token}/sendMessage",
                data=json.dumps({"chat_id": self._chat, "text": text[:4000],
                                 "parse_mode": "HTML", "disable_web_page_preview": True}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            opener = getattr(self._opener, "open", self._opener)
            with opener(req, timeout=10) as r:
                body = json.loads(r.read().decode() or "{}")
            ok = bool(body.get("ok"))
            return ("successes", True) if ok else ("http_errors", False)
        except urllib.error.HTTPError as ex:            # HTTP status chyba (napr. 500/429)
            log.warning("Telegram odoslanie zlyhalo: %s", type(ex).__name__)
            return "http_errors", False
        except Exception as ex:                          # typ chyby, nikdy URL/token/text výnimky
            log.warning("Telegram odoslanie zlyhalo: %s", type(ex).__name__)
            return "errors", False

    def send_test(self) -> bool:
        """Jedna neškodná testovacia správa pre vlastníka (CLI --test); do counterov sa neráta."""
        if not self.enabled:
            return False
        _kind, ok = self._post(
            "🧪 <b>Test</b> – Telegram alerty Inspectora sú pripravené.\n"
            f'<a href="{ARB_URL}">Otvoriť v Inspectore</a> · <a href="{BETTRACKER_URL}">BetTracker</a>')
        return ok

    def close(self, *, wait: bool = False) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=not wait)


def main(argv=None, *, opener=None) -> int:
    p = argparse.ArgumentParser(prog="telegram_alerts")
    p.add_argument("--test", action="store_true",
                   help="pošli jednu neškodnú testovaciu správu do chatu z prostredia")
    a = p.parse_args(argv)
    if not a.test:
        p.print_usage()
        print("telegram_alerts: --test je povinné (žiadny iný režim tento modul nemá)")
        return 2
    alerter = TelegramAlerter.from_env(opener=opener, background=False)
    if not alerter.enabled:
        print("Chýba TELEGRAM_BOT_TOKEN alebo TELEGRAM_CHAT_ID v prostredí — nič sa neodoslalo.")
        return 1
    ok = alerter.send_test()
    print("Testovacia správa odoslaná." if ok else "Testovaciu správu sa nepodarilo odoslať.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

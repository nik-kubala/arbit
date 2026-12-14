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
produkčného `__main__`), bez env úplná no-op bez siete aj vlákien.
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


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(float(v)) else None


def _leg_key(l, fk):
    return (l.get("bookmaker"), l.get(fk) or l.get("fixture"), l.get("market_id"), l.get("selection_id"))


def _manual_axes(row) -> tuple[bool, bool] | None:
    """(pravidlá_overené, identita_overená) podľa producentových polí; None = os neznáma."""
    st, ss = row.get("settlement"), row.get("settlement_status")
    if st == "verified" and ss == "compatible":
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
    """True len pre čerstvú akčnú PREMATCH príležitosť v čase `now`.

    Overená cesta: actionable + identity/settlement verified + confirmed guarantee.
    Ručná cesta (`manual_review`, default True): estimated revalidation s čerstvými
    repricovanými cenami a `manual_review_until`; varovanie pre každú neoverenú os.
    Ak sú obe overené, vyžaduje sa confirmed garancia."""
    if not isinstance(row, dict) or row.get("live") is not False or row.get("state") != "active":
        return False
    reval = row.get("revalidation") if isinstance(row.get("revalidation"), dict) else None
    if not reval:
        return False
    axes = _manual_axes(row)
    if axes is None:
        return False
    rules_ok, ident_ok = axes
    manual = bool(manual_review) and reval.get("status") == "estimated" \
        and row.get("actionable") is not True and not (rules_ok and ident_ok)
    if reval.get("status") == "estimated":
        if not manual:
            return False
        if reval.get("guarantee_verified") is not False or reval.get("quotes_fresh") is not True:
            return False
        mu = _num(row.get("manual_review_until"))
        if mu is None or mu <= now:
            return False
        if ident_ok:
            iu = _num(row.get("identity_valid_until"))
            if iu is None or iu <= now:
                return False
        else:
            sc = _num((row.get("match_confidence") or {}).get("score")) \
                if isinstance(row.get("match_confidence"), dict) else None
            if sc is None or sc < 0 or sc >= 100 or row.get("identity_valid_until") is not None:
                return False
        alloc_src = reval.get("allocation") if isinstance(reval.get("allocation"), dict) else None
        if not isinstance(alloc_src, dict) or alloc_src.get("valid") is not True \
                or alloc_src.get("preliminary") is not True or alloc_src.get("guarantee_safe") is not False \
                or not alloc_src.get("payout_basis") or alloc_src.get("payout_basis") == "legs_only" \
                or not alloc_src.get("states"):
            return False
        profit = _num(reval.get("estimated_profit"))
        if profit is None or profit <= 0 or _num(alloc_src.get("profit_pct")) is None \
                or abs(profit - float(alloc_src.get("profit_pct"))) >= 0.01:
            return False
    else:
        if row.get("actionable") is not True or not (rules_ok and ident_ok) \
                or row.get("identity_provisional"):
            return False
        iu = _num(row.get("identity_valid_until"))
        if iu is None or iu <= now:
            return False
        if reval.get("status") != "confirmed" \
                or reval.get("guarantee_verified") is not True or reval.get("quotes_fresh") is not True:
            return False
        alloc_src = row.get("allocation") if isinstance(row.get("allocation"), dict) else None
        if not alloc_src or alloc_src.get("valid") is not True or alloc_src.get("guarantee_safe") is not True \
                or alloc_src.get("preliminary"):
            return False
        profit = _num(reval.get("confirmed_profit"))
        if profit is None:
            profit = _num(alloc_src.get("profit_pct"))
        if profit is None or profit <= 0:
            return False
    until = _num(row.get("manual_review_until")) if manual else _num(row.get("actionable_until"))
    if until is None or until <= now:
        return False
    ev = row.get("event") if isinstance(row.get("event"), dict) else {}
    if ev.get("live") is not False:
        return False
    start = _num(ev.get("start"))
    if start is None or start <= now:                  # neznámy/začatý štart = nie alertovať
        return False
    req_at, completed = _num(reval.get("requested_at")), _num(reval.get("completed_at"))
    if req_at is None or completed is None or completed < req_at:
        return False
    # Vyžadujeme zhodu epizódy aj po čakaní na odoslanie.
    ep_raw = _num(row.get("active_since"))
    if ep_raw is None:
        ep_raw = _num(row.get("first_seen"))
    if ep_raw is None or ep_raw <= 0:
        return False
    policy = policy or freshness.PrematchFreshnessPolicy()
    try:
        ahead = float(getattr(policy, "clock_ahead_sec", 5.0))
    except Exception:
        return False
    episode_start = ep_raw - ahead
    ep_tag = _num(reval.get("episode_since"))
    if ep_tag != ep_raw:
        return False
    if completed < episode_start:
        return False
    legs = row.get("legs") or ()
    rlegs, alegs = reval.get("legs") or (), alloc_src.get("legs") or ()
    if len(legs) < 2 or len(rlegs) != len(legs) or len(alegs) != len(legs):
        return False
    # Ceny/stake viazané VÝLUČNE na alokáciu (Lane.view ich už zlúčila do riadku;
    # tu overujem bijekciu row↔reval↔alloc a zhody cien, stake len z alokácie).
    rmap = {_leg_key(l, "fixture_id"): l for l in rlegs}
    amap = {_leg_key(l, "fixture"): l for l in alegs}
    if len(rmap) != len(rlegs) or len(amap) != len(alegs) \
            or len({_leg_key(l, "fixture") for l in legs}) != len(legs):
        return False
    try:
        limit = float(policy.publish_age_limit(profit))
        high_roi = bool(policy.requires_high_roi_review(profit))
    except Exception:
        return False
    if completed > now + ahead or now - completed > limit:
        return False
    if not (str(ev.get("home") or "").strip() and str(ev.get("away") or "").strip()):
        return False
    for leg in legs:
        if not all(leg.get(f) for f in ("bookmaker", "fixture", "market_id", "selection_id")):
            return False
        key = _leg_key(leg, "fixture")
        rl, al = rmap.get(key), amap.get(key)
        if rl is None or al is None:
            return False
        price = _num(al.get("price"))
        stake = _num(al.get("stake"))
        if price is None or price <= 1.0 or stake is None or stake <= 0:
            return False
        if _num(rl.get("price")) != price or _num(leg.get("price")) != price:
            return False
        if not manual and _num(leg.get("stake")) != stake:   # riadok musí niesť alokačné hodnoty
            return False
        cat = _num(rl.get("confirmed_at"))
        if cat is None or cat <= 0 or cat > now + ahead or now - cat > limit:
            return False
        if cat < episode_start:
            return False
        # pending_recheck (detekčná anomália, napr. ROI>=10%) je povolená LEN s
        # force_fresh revalidáciou a potvrdením každej nohy až po požiadavke.
        # Rovnaké brány platia pre repricovaný odhad (10 % prísnejší limit cez
        # publish_age_limit, 20 % vyžaduje potvrdenie až po požiadavke).
        if row.get("pending_recheck") and (reval.get("force_fresh") is not True or cat < req_at):
            return False
        if high_roi and cat < req_at:                 # >=20 % ROI: potvrdenie až po požiadavke
            return False
        upd = _num(rl.get("quote_updated_at"))
        # Starý immutable kurz s čerstvým confirmed_at je v poriadku: rozhoduje
        # confirmed_at (vyžadovaný vyššie); quote_updated_at len sanity (nie budúcnosť).
        if upd is not None and (upd <= 0 or upd > now + ahead):
            return False
    return True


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


def format_alert(row: dict) -> str:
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
    if rules_warn or ident_warn:
        head = []
        if rules_warn:
            head.append("⚠️ <b>RUČNÁ KONTROLA PRAVIDIEL</b>")
        if ident_warn:
            head.append("⚠️ <b>RUČNÁ KONTROLA ZÁPASU</b>")
    else:
        head = ["✅ <b>PLNE OVERENÁ ARBITRÁŽ</b>"]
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
                 manual_review: bool | None = None, policy=None):
        self._policy = policy
        self._token, self._chat = str(token or "").strip(), str(chat_id or "").strip()
        self._clock, self._cooldown = clock, max(1.0, float(cooldown_sec))
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self._background = bool(background)
        if manual_review is None:
            manual_review = os.environ.get("TELEGRAM_MANUAL_REVIEW", "").strip().lower() \
                not in ("0", "false", "no", "off")
        self.manual_review = bool(manual_review)
        self._lock = threading.Lock()
        self._sent: dict[tuple, float] = {}          # len úspešné doručenia (1 h)
        self._failed: dict[tuple, float] = {}        # HTTP chyby (krátky cooldown)
        self._active: set[tuple] = set()             # rozpracované kľúče (inflight)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tg-alert") \
            if self._background and self.enabled else None
        self._inflight = threading.Semaphore(4)       # 1 bežiaci + max 3 čakajúci; ďalšie odmietneme

    @classmethod
    def from_env(cls, **kw) -> "TelegramAlerter":
        return cls(os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", ""), **kw)

    @property
    def enabled(self) -> bool:
        return bool(self._token.strip() and self._chat.strip())

    def _claim(self, key: tuple, now: float) -> bool:
        """Rezervuj len rozpracovanie; do _sent patrí až úspešné doručenie."""
        with self._lock:
            if key in self._active:
                return False
            sent = self._sent.get(key)
            if sent is not None and now - sent < self._cooldown:
                return False
            failed = self._failed.get(key)
            if failed is not None and now - failed < FAIL_COOLDOWN_SEC:
                return False
            self._active.add(key)
            return True

    def _release(self, key: tuple, *, success: bool, now: float) -> None:
        with self._lock:
            self._active.discard(key)
            if success:
                self._sent[key] = now
                self._failed.pop(key, None)
                if len(self._sent) > MAX_DEDUP:
                    for k, _ in sorted(self._sent.items(), key=lambda kv: kv[1])[:len(self._sent) - MAX_DEDUP]:
                        self._sent.pop(k, None)
            if len(self._failed) > MAX_DEDUP:
                self._failed.pop(next(iter(self._failed)))

    def notify(self, row=None, fresh_row=None, refresh=None, *, episode=None) -> bool:
        """Rýchla brána teraz + finálny refresh vo worker-i tesne pred HTTP.

        `episode` je epizóda zachytená volajúcim POD _lock pred jeho uvoľnením;
        _deliver odmietne čerstvý riadok z inej epizódy (vrátane None)."""
        if not self.enabled:
            return False
        try:
            now = float(self._clock())
            first = fresh_row if isinstance(fresh_row, dict) else row
            if not isinstance(first, dict) or not alertable(first, now, self._policy, manual_review=self.manual_review):
                return False
            key = _dedup_key(first)
            if episode is None:
                episode = _num(first.get("active_since")) or _num(first.get("first_seen"))
            if not self._claim(key, now):
                return False
            if not self._background:
                return self._deliver(first, key, refresh, episode)
            pool = self._pool
            if pool is None or not self._inflight.acquire(blocking=False):
                self._release(key, success=False, now=now)   # backlog odmietnutie = žiadny claim
                return False
            try:
                pool.submit(self._deliver, first, key, refresh, episode)
            except Exception:
                self._inflight.release()
                self._release(key, success=False, now=now)
                return False
            return True
        except Exception as ex:
            log.warning("Telegram alert zlyhal: %s", type(ex).__name__)
            return False

    def _deliver(self, row, key, refresh=None, episode=None):
        success = False
        try:
            fresh = refresh(row["key"]) if refresh is not None else row
            ep_fresh = (_num(fresh.get("active_since")) or _num(fresh.get("first_seen"))) \
                if isinstance(fresh, dict) else None
            if not isinstance(fresh, dict) or ep_fresh is None or episode is None or ep_fresh != episode:
                return False
            if _dedup_key(fresh) != key or not alertable(fresh, float(self._clock()), self._policy, manual_review=self.manual_review):
                return False
            success = self._post(format_alert(fresh))
            if not success:
                with self._lock:
                    self._failed[key] = float(self._clock())   # krátky cooldown proti hammeringu
            return success
        except Exception as ex:
            log.warning("Telegram alert zlyhal: %s", type(ex).__name__)
            return False
        finally:
            self._release(key, success=success, now=float(self._clock()))
            if self._background:
                self._inflight.release()

    def _post(self, text: str) -> bool:
        try:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{self._token}/sendMessage",
                data=json.dumps({"chat_id": self._chat, "text": text[:4000],
                                 "parse_mode": "HTML", "disable_web_page_preview": True}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            opener = getattr(self._opener, "open", self._opener)
            with opener(req, timeout=10) as r:
                body = json.loads(r.read().decode() or "{}")
            return bool(body.get("ok"))
        except Exception as ex:                          # typ chyby, nikdy URL/token/text výnimky
            log.warning("Telegram odoslanie zlyhalo: %s", type(ex).__name__)
            return False

    def send_test(self) -> bool:
        """Jedna neškodná testovacia správa pre vlastníka (CLI --test)."""
        return bool(self.enabled) and self._post(
            "🧪 <b>Test</b> – Telegram alerty Inspectora sú pripravené.\n"
            f'<a href="{ARB_URL}">Otvoriť v Inspectore</a> · <a href="{BETTRACKER_URL}">BetTracker</a>')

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

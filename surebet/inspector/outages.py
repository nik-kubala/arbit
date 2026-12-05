"""Centralizované výpadkové notifikácie v Inspectore (C12 – iba Inspector, žiadny Telegram).

Využíva existujúcu telemetriu `Hub.sources()` a `Hub.ops_view()`, nevytvára druhý monitoring.
- Kanonické prevádzkové stavy pre každú stávkovku:
  `HEALTHY`, `DEGRADED`, `STALE`, `BACKOFF`, `BLOCKED`, `ACCESS_STOP`, `DISABLED`.
- Rozlišuje prázdnu platnú ponuku (`HEALTHY` s `usable=True, fixtures=0`) od skutočného výpadku (`STALE`).
- Prah pre upozornenie na neočakávaný výpadok: predvolene 10 minút (`600 s`).
- Trvalé stavy `ACCESS_STOP` a `DISABLED` sa zobrazujú jasne bez opakovaného spamovania duplicitnými alertmi.
- Deduplikácia incidentov + notifikácia o obnovení (`recovered`) s celkovým trvaním výpadku.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

STATE_HEALTHY = "HEALTHY"
STATE_DEGRADED = "DEGRADED"
STATE_STALE = "STALE"
STATE_BACKOFF = "BACKOFF"
STATE_BLOCKED = "BLOCKED"
STATE_ACCESS_STOP = "ACCESS_STOP"
STATE_DISABLED = "DISABLED"

DEFAULT_OUTAGE_THRESHOLD_SEC = 600.0        # dohodnutý 10-minútový prah
PERSISTENT_STATES = frozenset({STATE_ACCESS_STOP, STATE_DISABLED})
IMMEDIATE_ALERT_STATES = frozenset({STATE_BLOCKED, STATE_ACCESS_STOP})


def _classify_bookmaker(bookmaker: str, sources: list[dict[str, Any]], ops_row: dict[str, Any] | None,
                        now: float) -> tuple[str, str]:
    """Odvodí kanonický prevádzkový stav a zrozumiteľný dôvod z existujúcej telemetrie Hub/Ops."""
    # 1. Skontroluj ops (HTTP/CDP status, ACCESS-STOP, pause_reason, disabled)
    if isinstance(ops_row, dict):
        lifecycle = ops_row.get("lifecycle") or {}
        if lifecycle.get("phase") == "incomplete":
            return STATE_STALE, "STOP nepotvrdený: " + str(lifecycle.get("detail") or "zdroje sa nepodarilo zavrieť")
        if ops_row.get("gateway_state") and any(s.get("source") != ops_row.get("source") for s in sources):
            # Stav jednej karty nevypína ostatné prúdy tej istej knihy.
            ops_row = {}
        reason = str(ops_row.get("pause_reason") or ops_row.get("reason") or ops_row.get("last_error") or "")
        low = reason.lower()
        gateway_state = ops_row.get("gateway_state")
        if gateway_state == "disabled":
            return STATE_DISABLED, reason or "zber je zámerne vypnutý"
        if gateway_state in ("denied", "auth_required", "challenge"):
            return STATE_BLOCKED, reason or gateway_state
        if gateway_state == "rate_limited":
            return STATE_BACKOFF, reason or gateway_state
        if ops_row.get("access_stopped") or "access-stop" in low or "access_stop" in low:
            return STATE_ACCESS_STOP, reason or "ACCESS-STOP aktívny (vyžaduje ručné overenie)"
        if ops_row.get("disabled") is True:
            return STATE_DISABLED, reason or "zber je zámerne vypnutý"
        if ops_row.get("terminal") or ops_row.get("blocked") or "blocked" in low or "challenge" in low or "403" in low or "401" in low:
            return STATE_BLOCKED, reason or "zdroj odmietol prístup (BLOCKED)"
        paused_until = ops_row.get("paused_until")
        if isinstance(paused_until, (int, float)) and paused_until > now:
            return STATE_BACKOFF, reason or f"backoff do +{int(paused_until - now)} s"

    if not sources:
        return STATE_STALE, "žiadny registrovaný zdroj alebo tok dát"

    # 2. Vyhodnoť streamy z Hub.sources()
    any_usable = False
    reasons: list[str] = []
    for s in sources:
        state = str(s.get("state") or "").lower()
        why = "; ".join(str(w) for w in (s.get("why") or ()) if w)
        low_why = why.lower()
        if "access-stop" in low_why or "access_stop" in low_why:
            return STATE_ACCESS_STOP, why
        if "disabled" in low_why or "vypnut" in low_why:
            return STATE_DISABLED, why
        if "blocked" in low_why or "403" in low_why or "401" in low_why or "challenge" in low_why:
            return STATE_BLOCKED, why
        if "429" in low_why or "backoff" in low_why or "paused" in low_why:
            reasons.append(why or "backoff")
        if s.get("available") or s.get("usable"):
            any_usable = True
        elif why:
            reasons.append(why)
        elif state and state not in ("ready", "ok", "healthy"):
            reasons.append(f"stav={state}")

    if any_usable:
        # Pozor: usable=True aj pri fixtures==0 znamená prázdnu legitímnu ponuku, NIE výpadok!
        if reasons:
            return STATE_DEGRADED, "; ".join(dict.fromkeys(reasons))
        return STATE_HEALTHY, "zber v poriadku"

    joined = "; ".join(dict.fromkeys(reasons)) if reasons else "zdroj nemá čerstvé použiteľné dáta"
    low_joined = joined.lower()
    if "429" in low_joined or "backoff" in low_joined or "paused" in low_joined:
        return STATE_BACKOFF, joined
    return STATE_STALE, joined


class OutageMonitor:
    """Centralizovaný stavový automat výpadkov pre Inspector (deduplikácia + obnova + persistencia)."""

    def __init__(
        self,
        hub,
        *,
        clock: Callable[[], float] = time.time,
        threshold_sec: float = DEFAULT_OUTAGE_THRESHOLD_SEC,
        state_path: str | Path | None = None,
        max_history: int = 100,
    ):
        self.hub = hub
        self._clock = clock
        self.threshold_sec = max(1.0, float(threshold_sec))
        self.state_path = Path(state_path) if state_path is not None else None
        self.max_history = max(10, int(max_history))
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}
        self._active: dict[str, dict[str, Any]] = {}
        self._notifications: list[dict[str, Any]] = []
        self._seq = 0
        self._load()

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        self._seq = int(raw.get("seq") or 0)
        if isinstance(raw.get("active"), dict):
            self._active = dict(raw["active"])
        if isinstance(raw.get("notifications"), list):
            self._notifications = list(raw["notifications"])[-self.max_history:]

    def _save_locked(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=self.state_path.name + ".", suffix=".tmp", dir=str(self.state_path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(
                    {"seq": self._seq, "active": self._active, "notifications": self._notifications[-self.max_history:]},
                    f, ensure_ascii=False, indent=2,
                )
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def _next_id_locked(self, bookmaker: str) -> str:
        self._seq += 1
        return f"outage-{bookmaker.lower()}-{self._seq}"

    def evaluate(self, *, now: float | None = None,
                 sources_override: list[dict[str, Any]] | None = None,
                 ops_override: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        """Vyhodnotí aktuálny stav všetkých stávkoviek z Hub/Ops a aktualizuje incidenty/notifikácie."""
        t = self._clock() if now is None else float(now)
        raw_sources = sources_override if sources_override is not None else self._hub_sources(t)
        raw_ops = ops_override if ops_override is not None else self._hub_ops()

        by_bk: dict[str, list[dict[str, Any]]] = {}
        for s in raw_sources:
            bk = str(s.get("bookmaker") or s.get("name") or "").strip()
            if bk:
                by_bk.setdefault(bk, []).append(s)
        for bk in raw_ops:
            by_bk.setdefault(bk, [])

        dirty = False
        with self._lock:
            for bk, src_list in sorted(by_bk.items()):
                ops_row = raw_ops.get(bk) or raw_ops.get(bk.lower())
                state, reason = _classify_bookmaker(bk, src_list, ops_row, t)
                prev_state = self._states.get(bk)
                since = prev_state["since"] if (prev_state and prev_state["state"] == state) else t
                self._states[bk] = {
                    "bookmaker": bk,
                    "state": state,
                    "reason": reason,
                    "since": since,
                    "duration_sec": round(max(0.0, t - since), 1),
                    "updated_at": t,
                }
                active = self._active.get(bk)

                if state == STATE_HEALTHY:
                    if active is not None:
                        dur = round(max(0.0, t - float(active["started_at"])), 1)
                        was_alerted = bool(active.get("alerted"))
                        del self._active[bk]
                        dirty = True
                        if was_alerted:
                            self._notifications.append({
                                "id": self._next_id_locked(bk),
                                "incident_id": active["incident_id"],
                                "kind": "recovery",
                                "bookmaker": bk,
                                "state": STATE_HEALTHY,
                                "previous_state": active["state"],
                                "started_at": active["started_at"],
                                "recovered_at": t,
                                "duration_sec": dur,
                                "reason": f"obnovené po {int(dur)} s (predtým: {active['reason']})",
                                "persistent": False,
                                "acknowledged": False,
                            })
                            self._notifications = self._notifications[-self.max_history:]
                    continue

                # Nestabilný / zastavený stav
                if active is None or active["state"] != state:
                    # Ak ide o prechod do rovnakého trvalého ACCESS_STOP, nevytváraj nový incident
                    if active is not None and active["state"] == state and state in PERSISTENT_STATES:
                        active["reason"] = reason
                        active["duration_sec"] = round(max(0.0, t - float(active["started_at"])), 1)
                        continue
                    inc_id = self._next_id_locked(bk)
                    active = {
                        "incident_id": inc_id,
                        "bookmaker": bk,
                        "state": state,
                        "started_at": since,
                        "duration_sec": round(max(0.0, t - since), 1),
                        "reason": reason,
                        "persistent": state in PERSISTENT_STATES,
                        "alerted": False,
                        "alerted_at": None,
                        "acknowledged": False,
                    }
                    self._active[bk] = active
                    dirty = True
                else:
                    active["reason"] = reason
                    active["duration_sec"] = round(max(0.0, t - float(active["started_at"])), 1)

                # Rozhodnutie o vystavení notifikácie (presne raz za incident – deduplikácia)
                if not active["alerted"]:
                    should_alert = (
                        state in IMMEDIATE_ALERT_STATES
                        or (state not in PERSISTENT_STATES and (t - float(active["started_at"])) >= self.threshold_sec)
                    )
                    if should_alert:
                        active["alerted"] = True
                        active["alerted_at"] = t
                        self._notifications.append({
                            "id": self._next_id_locked(bk),
                            "incident_id": active["incident_id"],
                            "kind": "persistent_restriction" if state in PERSISTENT_STATES else "outage",
                            "bookmaker": bk,
                            "state": state,
                            "started_at": active["started_at"],
                            "alerted_at": t,
                            "recovered_at": None,
                            "duration_sec": active["duration_sec"],
                            "reason": active["reason"],
                            "persistent": active["persistent"],
                            "acknowledged": False,
                        })
                        self._notifications = self._notifications[-self.max_history:]
                        dirty = True

            if dirty:
                self._save_locked()

            return self._snapshot_locked(t)

    def acknowledge(self, notification_id: str) -> bool:
        nid = str(notification_id or "").strip()
        with self._lock:
            changed = False
            for n in self._notifications:
                if n.get("id") == nid or n.get("incident_id") == nid:
                    n["acknowledged"] = True
                    changed = True
            for inc in self._active.values():
                if inc.get("incident_id") == nid:
                    inc["acknowledged"] = True
                    changed = True
            if changed:
                self._save_locked()
            return changed

    def _snapshot_locked(self, now: float) -> dict[str, Any]:
        active_list = []
        for inc in sorted(self._active.values(), key=lambda x: x["bookmaker"]):
            row = dict(inc)
            row["duration_sec"] = round(max(0.0, now - float(inc["started_at"])), 1)
            active_list.append(row)
        unacked = [n for n in self._notifications if not n.get("acknowledged")]
        return {
            "threshold_sec": self.threshold_sec,
            "telegram_enabled": False,
            "at": now,
            "bookmakers": [dict(v) for v in sorted(self._states.values(), key=lambda x: x["bookmaker"])],
            "active_incidents": active_list,
            "active_alerts": [x for x in active_list if x.get("alerted")],
            "notifications": list(reversed(self._notifications[-30:])),
            "unacknowledged_count": len(unacked),
        }

    def _hub_sources(self, now: float) -> list[dict[str, Any]]:
        if self.hub is None:
            return []
        return [
            {"bookmaker": view.bookmaker, "source": view.source, "usable": view.usable,
             "state": view.state, "why": view.reasons}
            for view in self.hub.sources(now)
        ]

    def _hub_ops(self) -> dict[str, dict[str, Any]]:
        if self.hub is None:
            return {}
        out: dict[str, dict[str, Any]] = {}
        try:
            view = self.hub.ops_view() if hasattr(self.hub, "ops_view") else {}
            if isinstance(view, dict):
                # Pred prvou snímkou neexistuje dráha; stav vlastní priamo stránka v CDP bráne.
                for row in view.get("collectors") or ():
                    if not (isinstance(row, dict) and row.get("reachable") and row.get("site")
                            and row.get("bookmaker") and not row.get("aux")):
                        continue
                    out[str(row["bookmaker"])] = {"gateway_state": row.get("state"),
                                                  "source": (row.get("source") or {}).get("name"),
                                                  "lifecycle": row.get("lifecycle"),
                                                  "reason": row.get("reason")}
                # Hub.ops_view vracia {"endpoints": [...]} alebo {"sources": {...}}
                for ep in view.get("endpoints") or ():
                    if not isinstance(ep, dict):
                        continue
                    raw = ep.get("status") if isinstance(ep.get("status"), dict) else ep
                    for src_key, src_val in (raw.get("sources") or {}).items():
                        if isinstance(src_val, dict):
                            bk = str(src_val.get("bookmaker") or src_key.split(":")[0])
                            out[bk] = src_val
                    if ep.get("bookmaker") and isinstance(raw, dict):
                        out[str(ep["bookmaker"])] = raw
                for row in view.get("ops") or ():
                    if isinstance(row, dict) and isinstance(row.get("data"), dict):
                        nm = str(row.get("name") or "").strip()
                        if nm:
                            out[nm] = row["data"]
                for k, v in (view.get("sources") or {}).items():
                    if isinstance(v, dict):
                        out[str(v.get("bookmaker") or k)] = v
        except Exception:
            pass
        return out


def register_outage_routes(routes, monitor: OutageMonitor) -> None:
    """Registruje Inspector HTTP API pre výpadkové notifikácie (`/api/outages`, `/api/outages/ack`)."""

    def _get(q, _headers):
        return 200, monitor.evaluate()

    def _ack(payload, q, _headers):
        if not isinstance(payload, dict):
            return 400, {"error": "json"}
        nid = str(payload.get("id") or payload.get("incident_id") or "").strip()
        if not nid:
            return 400, {"error": "id_required"}
        ok = monitor.acknowledge(nid)
        return (200 if ok else 404), {"ok": ok, "outages": monitor.evaluate()}

    routes.add_get("/api/outages", _get)
    routes.add_post("/api/outages/ack", _ack)

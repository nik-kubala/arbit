"""Local wire health classification. A reason can veto, never grant access."""
import re
from dataclasses import dataclass

from ..ingestion.contract import Health
from ..ingestion.transport.rate import PAUSE_ID
from .schema import MAX_PAUSE, number

READY = frozenset(("connected", "healthy", "ok", "degraded"))
TEMPORARY = frozenset(("syncing", "stale", "silent", "disconnected", "gap", "backoff"))
# Gateway markers, native ACCESS-STOP and HTTP denial codes can also occur
# alongside an apparently non-terminal state. Never forward the source text.
_DENIAL = re.compile(
    r"^\s*(?:blocked|stopped|terminal|denied(?:_\d+)?|disabled|prístup odmietnutý|blokované|"
    r"challenge|captcha|rate_limited|auth(?:entication)?_required|unauthorized|forbidden|"
    r"401|403|407|429)\s*(?::|$)|"
    r"(?<!\w)(?:access[-_ ]stop|http[ _-]*(?:401|403|407|429))(?!\w)", re.IGNORECASE)


def public_state(health, *, gap=False, silent=False):
    if (type(health.usable) is not bool or type(health.state) is not str
            or not isinstance(health.reasons, (tuple, list))
            or any(type(r) is not str or _DENIAL.search(r) for r in health.reasons)):
        return "stopped"
    state = health.state.lower()
    if (not health.usable and state in ("paused", "recovering", "reconnecting", "lost")
            and tuple(health.reasons) == (f"{state}: nike_lifecycle {state}: epizóda nepotvrdzuje čerstvé kurzy",)):
        return "backoff" if state == "paused" else "stale"
    if state == "backoff":
        return "stopped" if health.usable else "backoff"
    if state not in TEMPORARY and (state not in READY or not health.usable):
        return "stopped"  # includes the deliberately ambiguous legacy "unusable"
    if gap:
        return "gap"
    return "silent" if silent else state


@dataclass(frozen=True, slots=True)
class TransportPause(Health):
    """Local producer evidence. Only the explicit sidecar projection serializes it."""
    scope: str = ""
    started: float = 0.
    until: float = 0.
    generation: str | None = None

    def evidence(self):
        if (self.scope in ("local", "pair", "clear") and number(self.started) and number(self.until)
                and 0 < self.started < self.until <= self.started + MAX_PAUSE):
            return self.scope, str(self.started), str(self.until)
        return ()


def nike_pause(health, state, captured):
    """Called only for the Gateway's generation-checked 'paused' verdict."""
    status, blocked = state.get("last_status"), state.get("blocked_for")
    if status in (401, 403, 407, 429, "redirect", "challenge") or (number(blocked) and blocked > 0):
        return TransportPause(False, health.state, health.reasons, health.ttl, "stop")
    rate = state.get("adaptive_rate")
    if (not isinstance(rate, dict) or type(status) is not int
            or not (status in (-1, 0, 200, 404) or 500 <= status <= 599)):
        return health
    change = rate.get("last_adjustment")
    hard, until = rate.get("hard_max_rps"), rate.get("backoff_until")
    if (not isinstance(change, dict) or change.get("reason") not in ("latency", "transient_errors", "retry_after")
            or not number(hard) or hard <= 0 or not number(blocked) or blocked != 0
            or not number(captured) or not number(change.get("at")) or not number(until)
            or not change["at"] <= captured <= until):
        return health
    return TransportPause(False, health.state, health.reasons, health.ttl, "pair", change["at"], until)


def project_health(health, usable, ttl, *, gap, pauses):
    state = public_state(health, gap=gap, silent=health.usable and not usable)
    evidence = ()
    if pauses and isinstance(health, TransportPause):
        bound = (health.generation,) if pauses == 2 and identified(health.generation) else ()
        if state == "backoff":
            if health.scope == "stop":
                state = "stopped"
            else:
                if not gap and health.scope in ("local", "pair"):
                    evidence = health.evidence()
                if bound:
                    evidence = (evidence or ("hold",)) + bound
        elif bound and state in READY | {"stale", "syncing"} and not gap and health.scope == "clear":
            evidence = health.evidence()
            evidence = evidence and evidence + bound
    return Health(usable, state, evidence, ttl)


def identified(value):
    return type(value) is str and PAUSE_ID.fullmatch(value) is not None


def generation(health):
    """Identity of the reported pause. Its absence is never a match for a known one."""
    last = health.reasons[-1] if health.reasons else None
    return last if identified(last) else None


def _timed(health):
    reasons = health.reasons
    return len(reasons) == 3 or (len(reasons) == 4 and identified(reasons[3]))


def clear_evidence(book, health):
    """Explicit producer proof that a Fortuna transport pause has ended.

    The start may be a restored deadline; the worker bounds the proof's own age.
    """
    if (book != "fortuna"
            or not ((health.state in READY | {"syncing"} and health.usable)
                    or (health.state == "stale" and not health.usable))
            or not _timed(health) or health.reasons[0] != "clear"):
        return None
    try:
        started, until = float(health.reasons[1]), float(health.reasons[2])
    except ValueError:
        return None
    if number(started) and number(until) and 0 < started < until <= started + MAX_PAUSE:
        return started, until


def pause_evidence(book, health):
    """Reject ambiguous reports; the stream TTL is unrelated to a transport wait."""
    if health.usable or health.state != "backoff" or not _timed(health):
        return None
    scope, start, end = health.reasons[:3]
    if scope != "pair" and not (scope == "local" and book == "fortuna"):
        return None
    try:
        started, until = float(start), float(end)
    except ValueError:
        return None
    if number(started) and number(until) and 0 < started < until <= started + MAX_PAUSE:
        return scope, started, until

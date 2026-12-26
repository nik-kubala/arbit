"""Local wire health classification. A reason can veto, never grant access."""
import re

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

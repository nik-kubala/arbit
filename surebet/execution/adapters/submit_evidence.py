"""Passive network evidence for one LIVE submit. It may only turn a result into UNCERTAIN.

The answer formats come from an older external bot, never from a captured answer of ours:
selector status is ``provisional``. A missing, unknown or ambiguous answer changes nothing.
Bodies stay in memory for parsing only; the audit gets the state, the ID match and nothing else.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from functools import wraps
import base64
import json
import re
import time
from typing import Any, Optional
from urllib.parse import urlsplit

from .base import AdapterSubmitStatus, AnomalyCode
from .driver import ActiveCdpClient, ActiveCdpPageDriver

ACCEPTED, REJECTED, WAITING = "accepted", "rejected", "waiting"
MIXED = "mixed"  # Accepted and rejected at once, or two submits that differ: no page result can be trusted.
SETTLE_S = 2.0  # Only spent when the page and the network disagree: the final answer may be on its way.
_MAX_BODIES = 40
_NIKE_SUBMIT = re.compile(r"/betslip/submit(?:/([0-9a-f-]{36}))?(?:/|$)")
_NIKE_STATES = {"Submitting": WAITING, "AwaitingBookmakerDecision": WAITING, "AwaitingClientDecision": WAITING,
                "Accepted": ACCEPTED, "Rejected": REJECTED}
_FORTUNA_SUBMIT = re.compile(r"/betslips/(?:.*/)?submit/?$")
_FORTUNA_STATES = {"PENDING": WAITING, "REJECTED": REJECTED, "DECLINED": REJECTED, "CANCELLED": REJECTED,
                   "CANCELED": REJECTED, "EXPIRED": REJECTED}
_HOSTS = {"NikeSK": "nike.sk", "FortunaSK": "ifortuna.sk"}


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _nike(path: str, body: Mapping[str, Any]) -> tuple[Optional[str], Optional[str]]:
    in_path = _NIKE_SUBMIT.search(path)
    in_body = _map(body.get("evaluatedBetslipData")).get("betslipId")
    ids = {i for i in (in_path and in_path[1], in_body) if isinstance(i, str) and i}
    state = _map(_map(body.get("submission")).get("status")).get("type")
    return (ids.pop() if len(ids) == 1 else None), _NIKE_STATES.get(state) if isinstance(state, str) else None


def _fortuna(path: str, body: Mapping[str, Any]) -> tuple[Optional[str], Optional[str]]:
    status_id = body.get("overaskStatusId")
    numbers = body.get("betslipNumbers")
    if isinstance(numbers, list) and numbers:
        state = ACCEPTED
    else:  # "ACCEPTED" without a ticket number is not a ticket: unknown.
        state = _FORTUNA_STATES.get(str(body.get("overaskStatus")).upper())
    return (str(status_id) if isinstance(status_id, (str, int)) and status_id != "" else None), state


def latest_state(bookmaker: str, answers: list[tuple[str, Mapping[str, Any]]]) -> tuple[Optional[str], Optional[bool]]:
    """``(state, id_match)`` of our submit from ``(url path, body)`` in arrival order."""
    parse = _nike if bookmaker == "NikeSK" else _fortuna
    parsed = [parse(path, body) for path, body in answers]
    if not parsed:
        return None, None
    latest: dict[str, Optional[str]] = {}
    seen: set[Optional[str]] = set()
    for submit_id, state in parsed:
        if submit_id:  # Without an ID an answer cannot be attributed, so it cannot cancel one that can.
            latest[submit_id] = state or latest.get(submit_id)  # Only a newer known state replaces an older one.
            seen.add(state)
    states = {state for state in latest.values() if state}
    # Arrival order does not prove which verdict is final, so two verdicts clash whatever came between or after.
    mixed = len(states) > 1 or {ACCEPTED, REJECTED} <= seen
    return (MIXED if mixed else next(iter(states), None)), len(latest) == 1


class SubmitEvidence:
    def __init__(self, bookmaker: str, client: ActiveCdpClient, session_id: Optional[str]) -> None:
        self._bookmaker, self._client, self._session = bookmaker, client, session_id
        # Request ID -> (URL path, CDP command ID or None while the body loads), in the order answers arrived.
        self._answers: dict[str, tuple[str, Optional[int]]] = {}

    def observe(self, event: Mapping[str, Any]) -> None:
        params = _map(event.get("params"))
        request = params.get("requestId")
        if event.get("sessionId") != self._session or not isinstance(request, str):
            return
        if event.get("method") == "Network.responseReceived":
            response = _map(params.get("response"))
            url = urlsplit(str(response.get("url") or ""))
            host, own = (url.hostname or ""), _HOSTS[self._bookmaker]
            wanted = (_NIKE_SUBMIT.search(url.path) if self._bookmaker == "NikeSK"
                      else _FORTUNA_SUBMIT.search(url.path) or "overask" in url.path.lower())
            status = response.get("status")
            if (wanted and (host == own or host.endswith("." + own)) and isinstance(status, int)
                    and 200 <= status < 300
                    and sum(command is None for _, command in self._answers.values()) < _MAX_BODIES):
                self._answers.setdefault(request, (url.path, None))
        elif event.get("method") == "Network.loadingFinished":
            path, command = self._answers.get(request, (None, None))
            if path is not None and command is None:
                self._answers[request] = (path, self._client.post_unawaited(
                    "Network.getResponseBody", {"requestId": request}, session_id=self._session))

    def outstanding(self) -> bool:
        return any(command is None or self._client.unawaited_reply(command) is None
                   for _, command in self._answers.values())

    def state(self) -> tuple[Optional[str], Optional[bool]]:
        answers = []
        for path, command in self._answers.values():
            reply = {} if command is None else self._client.unawaited_reply(command) or {}
            try:
                raw = reply["body"]
                body = json.loads(base64.b64decode(raw) if reply.get("base64Encoded") else raw)
            except (KeyError, TypeError, ValueError):
                body = None
            answers.append((path, _map(body)))
        return latest_state(self._bookmaker, answers)


def _contradicts(status: AdapterSubmitStatus, state: Optional[str]) -> bool:
    if status in (AdapterSubmitStatus.ACCEPTED, AdapterSubmitStatus.CAPPED):
        return state in (REJECTED, WAITING, MIXED)
    return status == AdapterSubmitStatus.REJECTED and state in (ACCEPTED, WAITING, MIXED)


def with_submit_evidence(submit):
    """Wrap a LIVE ``submit_leg``. DRY-RUN never reaches a submit, so it is left alone."""

    @wraps(submit)
    def wrapped(self, prepared_leg, *, dry_run=True, **kwargs):
        driver = self._driver
        client = getattr(driver, "_client", None)
        if dry_run is not False or not isinstance(driver, ActiveCdpPageDriver) or not isinstance(client, ActiveCdpClient):
            return submit(self, prepared_leg, dry_run=dry_run, **kwargs)
        evidence = SubmitEvidence(self.bookmaker, client, driver._session_id)
        client.observer = evidence.observe
        try:
            result = submit(self, prepared_leg, dry_run=dry_run, **kwargs)
            if result.status not in (AdapterSubmitStatus.ACCEPTED, AdapterSubmitStatus.CAPPED, AdapterSubmitStatus.REJECTED):
                return result
            state = id_match = None
            try:
                state, id_match = evidence.state()
                deadline = time.monotonic() + SETTLE_S
                doubt = _contradicts(result.status, state)
                while doubt and time.monotonic() < deadline and not client.is_broken:
                    time.sleep(0.1)
                    # An ordinary command receives whatever arrived meanwhile, without cutting a frame in half.
                    client.send("Runtime.evaluate", {"expression": "1"}, session_id=driver._session_id)
                    state, id_match = evidence.state()
                    doubt = evidence.outstanding() or _contradicts(result.status, state)
            except Exception:  # noqa: BLE001 - evidence must never break the path after the click.
                pass  # ``state`` keeps the last answer read, so a contradiction already seen is not lost.
            veto = _contradicts(result.status, state)
            seq = result.audit_step_seq
            try:
                seq = self._record_audit(
                    audit=self._resolve_audit(kwargs.get("audit")), leg=kwargs.get("leg"),
                    state="SUBMIT_UNCERTAIN" if veto else "SUBMIT_EVIDENCE", action="read_receipt",
                    ticket_id=result.ticket_id, outcome="uncertain" if veto else "network_evidence",
                    error_code=AnomalyCode.UNCERTAIN.value if veto else None,
                    error="network_contradicts_page" if veto else None,
                    meta={"network_state": state, "network_id_match": id_match, "network_status": "provisional",
                          "page_status": result.status.value},
                ) or seq
            except Exception:  # noqa: BLE001
                pass
            if not veto:
                return result
            return replace(
                result, status=AdapterSubmitStatus.UNCERTAIN, anomaly_code=AnomalyCode.UNCERTAIN,
                reason=f"network_contradicts_page:{result.status.value.lower()}:{state}", audit_step_seq=seq,
            )
        finally:
            client.stop_observing()

    return wrapped

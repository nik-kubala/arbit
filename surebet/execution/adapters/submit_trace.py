"""Bounded, value-free audit. Never store page text, URLs, response keys or values."""
import json
import math
import time
from contextlib import suppress
from dataclasses import dataclass, fields

from ..storno import PILOT_V2_STORNO_RESERVE_S

# No approved measurement for response, decision and both cancellation
# presses yet. Never accept this value from a request, a page or a quote.
APPROVED_STORNO_RESERVE_S: float | None = None


def storno_reserve(*, pilot_v2=False):
    if pilot_v2 is True:
        return PILOT_V2_STORNO_RESERVE_S
    if not _positive(APPROVED_STORNO_RESERVE_S):
        raise ValueError("press_deadline_missing")
    return APPROVED_STORNO_RESERVE_S


class PressClock:
    """Local budget across preparation, journal writes, SQL, RPC and both legs."""

    def __init__(self, clock):
        self.clock = clock
        self.mono = time.monotonic()
        self.wall = self.effective = clock()

    def check(self, deadline, floor):
        started = time.monotonic()
        now = self.clock()
        end = time.monotonic()
        if (not _positive(now, self.wall, floor, deadline) or now < max(self.wall, floor)
                or not self.mono <= started <= end):
            raise ValueError("press_clock_regressed")
        self.effective = max(now, self.effective + (started - self.mono))
        self.mono, self.wall = started, now
        if self.effective + (end - started) >= deadline:
            raise ValueError("press_deadline_expired")
        return now


_DOM = r"""(() => {
 const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility==='visible';
 const count = s => Array.from(document.querySelectorAll(s)).filter(visible).length;
 const controls = Array.from(document.querySelectorAll('button,a,[role=button]')).filter(visible);
 const cancel = /storno|zrušiť tiket|cancel bet/i;
 return {slip:count(%s), receipt:count(%s), dialogs:count('[role=dialog],dialog'),
   confirmation:/tiket (bol )?(úspešne )?(prijatý|podaný)|stávka prijatá/i.test(document.body.innerText),
   cancelText:cancel.test(document.body.innerText), cancelButton:controls.some(e=>cancel.test(e.innerText))};
})()"""


def shape(value, depth=0):
    if depth >= 3:
        return 'nested'
    if isinstance(value, dict):
        return {'object': [shape(v, depth+1) for v in list(value.values())[:6]]}
    if isinstance(value, list):
        return {'array': [shape(v, depth+1) for v in value[:2]]}
    return type(value).__name__


def _positive(*values):
    try:
        return all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in values)
    except OverflowError:
        return False


@dataclass(frozen=True, slots=True)
class PressDeadline:
    """press_deadline/v1, UTC seconds. Only the producer knows all binding limits.

    The engine computes these from the original reservation in execution order.
    Validate schema/leg and exact fields across RPC, and supply a fresh proof
    (both selections, policy, amounts, accounts, approval, journal and barrier)
    and an independent local STOP check. Never transfer monotonic timestamps.
    """
    leg: int
    d1_at: float | None
    d2_at: float | None
    press_deadline_at: float
    journal_max_at: float
    schema: str = "press_deadline/v1"

    def __post_init__(self):
        if (type(self.schema) is not str or self.schema != "press_deadline/v1"
                or type(self.leg) is not int or self.leg not in (1, 2)):
            raise ValueError("schema_invalid")
        if not _positive(self.press_deadline_at, self.journal_max_at):
            raise ValueError("press_deadline_missing")
        if self.leg == 1:
            if self.d1_at is not None or self.d2_at is not None:
                raise ValueError("schema_invalid")
        elif not _positive(self.d1_at, self.d2_at) or not self.press_deadline_at <= self.d2_at < self.d1_at:
            raise ValueError("press_deadline_missing")

    @classmethod
    def from_wire(cls, row, *, leg):
        """The RPC decoder must reject duplicate keys before constructing a dict."""
        if (type(row) is not dict or row.keys() != {f.name for f in fields(cls)}
                or type(leg) is not int or row["leg"] != leg):
            raise ValueError("schema_invalid")
        try:
            return cls(**row)
        except ValueError:
            raise ValueError("schema_invalid") from None

    @classmethod
    def first(cls, *, plan_at, preparation_at, start1_at, start2_at, publication_at,
              price_at, identity_at, journal_max_at, other_at=(), pilot_v2=False):
        """Fold any further binding limits (e.g. approval expiry) into the v1 minimum."""
        external = (publication_at, price_at, identity_at)
        if pilot_v2 is True:
            external = tuple(t for t in external if t is not None)
        limits = plan_at, preparation_at, start1_at, start2_at, *external
        if type(other_at) is not tuple or not _positive(*limits, *other_at):
            raise ValueError("press_deadline_missing")
        if pilot_v2 is True:
            limits += (min(plan_at, preparation_at, start1_at) - PILOT_V2_STORNO_RESERVE_S,)
        return cls(1, None, None, min(*limits, *other_at), journal_max_at)

    @classmethod
    def second(cls, *, plan_at, preparation_at, start1_at, start2_at, publication_at,
               price_at, identity_at, journal_max_at, ticket_storno_deadline_at, accepted_at,
               window_s, storno_activated, reserve_s, confirmed2_at, prior_storno_at, other_at=(), pilot_v2=False):
        """Earlier storno bounds constrain D1; extra press limits constrain D2 only."""
        external = (publication_at, price_at, identity_at)
        if pilot_v2 is True:
            external = tuple(t for t in external if t is not None)
        if (storno_activated is not True or type(prior_storno_at) is not tuple
                or type(other_at) is not tuple
                or not _positive(plan_at, preparation_at, start1_at, start2_at, *external,
                                 ticket_storno_deadline_at, accepted_at,
                                 window_s, reserve_s, confirmed2_at, *prior_storno_at, *other_at)
                or pilot_v2 is True and reserve_s < PILOT_V2_STORNO_RESERVE_S
                or confirmed2_at < accepted_at):
            raise ValueError("press_deadline_missing")
        # Check the source timestamp here; v1 carries only the resulting limits.
        now = time.time()
        if not _positive(now) or confirmed2_at > now:
            raise ValueError("press_clock_regressed")
        d1 = min(plan_at, preparation_at, ticket_storno_deadline_at,
                 accepted_at + window_s, start1_at, *prior_storno_at)
        d2 = min(d1 - reserve_s, start2_at, *external, *other_at)
        if pilot_v2 is not True:
            d2 = min(d2, confirmed2_at + 15)
        if d2 <= confirmed2_at:
            raise ValueError("press_deadline_expired")
        return cls(2, d1, d2, d2, journal_max_at)


class SubmitTrace:
    def __init__(self, proof, deadline, *, stopped=None):
        self.contract = deadline if type(deadline) is PressDeadline else None
        self.deadline = self.contract.press_deadline_at if self.contract else deadline
        self.proof = proof
        self.stopped = stopped
        self.start = time.monotonic()
        self._mono = self.start
        self._wall = time.time()
        self.reason_code = None
        self.press = None
        self._attempted = self._authorized = False
        self.authorized_until = 0.0
        if not _positive(self.deadline):
            self.deny("press_deadline_missing")
        elif (not _positive(self._wall) or not math.isfinite(self.start)
              or (self.contract and self._wall < self.contract.journal_max_at)):
            # A clock that catches up before authorization must not restore the lost budget.
            self.deny("press_clock_regressed")
        else:
            self.authorized_until = self.start + (self.deadline - self._wall)
        self.events = []
        self.pending = {}
        self.client = None
        self.sample = iter((1, 3, 6))
        self.due = next(self.sample)

    def mark(self, kind, **data):
        event = dict(ms=int((time.monotonic()-self.start)*1000), kind=kind, **data)
        self.events.append(event)
        return event

    def begin(self, button, selectors):
        from .driver import ActiveCdpElement
        if not isinstance(button, ActiveCdpElement):
            raise ValueError('unsupported_submit_target')
        self.driver = button._driver
        self.session = self.driver._session_id
        self.client = self.driver._client
        self.previous = self.client.observer
        self.client.observer = self.observe
        self.expression = _DOM % tuple(json.dumps(','.join(group) or ':not(*)') for group in
                                       (selectors.betslip_wrapper, selectors.ticket_receipt))
        self.snapshot('pre_submit')
        button.submit_trace = self

    def deny(self, code):
        self.reason_code = self.reason_code or code
        self._authorized = False
        return False

    def _sample(self):
        # Anchor the remaining wall budget *before* reading UTC. A delayed
        # read, a frozen wall clock or a later correction cannot add time.
        started = time.monotonic()
        now = time.time()
        mono = time.monotonic()
        if (not _positive(now) or not math.isfinite(mono) or not self._mono <= started <= mono
                or now < self._wall or (self.contract and now < self.contract.journal_max_at)):
            return self.deny("press_clock_regressed")
        self._mono, self._wall = mono, now
        self.authorized_until = min(self.authorized_until, started + (self.deadline - now))
        if now >= self.deadline or mono >= self.authorized_until:
            return self.deny("press_deadline_expired")
        return True

    def authorize(self):
        if self.reason_code or self._attempted:
            return self.deny("press_stopped")
        self._attempted = True
        try:
            started = time.monotonic()
            if not math.isfinite(started) or started < self._mono:
                return self.deny("press_clock_regressed")
            self._mono = started
            self.authorized_until = min(self.authorized_until, started + 0.5)
            if self.contract and not self._sample():
                return False
            if self.proof() is not True:
                return self.deny("press_stopped")
            if self.contract and not self._sample():
                return False
        except Exception:
            return self.deny("press_stopped")
        self._authorized = True
        return True

    def before_press(self):
        if self.press is not None or not self._authorized:
            return self.deny("press_stopped")
        self._authorized = False
        try:
            # Scalar deadlines survive for historical trace consumers only.
            # The physical driver requires v1, even for the first leg.
            if (self.contract or self.stopped is not None) and (
                    not callable(self.stopped) or self.stopped() is not False):
                return self.deny("press_stopped")
            if self.reason_code or not self._sample():
                return False
        except Exception:
            return self.deny("press_stopped")
        self.press = self._mono
        self.events.append(dict(ms=int((self.press-self.start)*1000), kind="submit_press", at=self._wall))
        return True

    def observe(self, msg):
        if self.previous:
            self.previous(msg)
        if msg.get('sessionId') != self.session or len(self.events) >= 50:
            return
        params = msg.get('params', {})
        method = msg.get('method')
        if method in ('Page.frameNavigated', 'Page.navigatedWithinDocument'):
            self.mark('navigation')
        if method == 'Network.responseReceived' and params.get('type') in ('XHR','Fetch'):
            response = params['response']
            e = self.mark(params['type'], status=int(response['status']))
            if 'json' in response.get('mimeType','').lower() and len(self.pending) < 8:
                self.pending[params['requestId']] = (e, None)
        if method == 'Network.loadingFinished' and params.get('requestId') in self.pending:
            rid = params['requestId']
            if 0 < params.get('encodedDataLength',0) <= 65536:
                self.pending[rid] = self.pending[rid][0], self.client.post_unawaited(
                    'Network.getResponseBody', {'requestId': rid}, session_id=self.session)

    def snapshot(self, kind):
        try:
            data = self.driver._send('Runtime.evaluate', {'expression': self.expression, 'returnByValue': True},
                                     timeout=1)['result']['value']
            self.mark(kind, **{k:v for k,v in data.items() if k in
                ('slip','receipt','dialogs','confirmation','cancelText','cancelButton') and type(v) in (bool,int)})
        except Exception:
            self.mark('snapshot_unavailable')

    def poll(self):
        if self.press and time.monotonic()-self.press >= self.due:
            self.snapshot('post_submit')
            self.due = next(self.sample, float('inf'))

    def finish(self):
        if self.client:
            try:
                # Never delay hedging to wait for another sample after a terminal receipt.
                self.snapshot('terminal')
                for event, req in self.pending.values():
                    if req is not None:
                        with suppress(Exception):
                            body = self.client.unawaited_reply(req) or {}
                            if not body.get('base64Encoded') and len(body['body']) <= 131072:
                                event['shape'] = shape(json.loads(body['body']))
                        if self.client._unawaited:
                            self.client._unawaited.pop(req, None)
            finally:
                self.client.observer = self.previous
        elif self.press is None:
            self.mark('no_press')
        return self.events

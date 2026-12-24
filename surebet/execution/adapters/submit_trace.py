"""Bounded, value-free audit. Never store page text, URLs, response keys or values."""
import json
import time
from contextlib import suppress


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


class SubmitTrace:
    def __init__(self, proof, deadline):
        self.deadline = deadline
        self.proof = proof
        self.start = time.monotonic()
        self.press = None
        self.authorized_until = 0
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

    def authorize(self):
        started = time.monotonic()
        try:
            if self.proof() is not True:
                return False
        except Exception:
            return False
        self.authorized_until = started + 0.5
        return True

    def before_press(self):
        now = time.time()
        if self.press is not None or not now < self.deadline or time.monotonic() >= self.authorized_until:
            return False
        self.press = time.monotonic()
        self.mark('submit_press', at=now)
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
        else:
            self.mark('no_press')
        return self.events

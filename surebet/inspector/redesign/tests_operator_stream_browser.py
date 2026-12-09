"""Opt-in Chromium smoke: direct operator origin, real Inspector feed/stream and disposable history."""
import argparse
import json
import socket
import time
from contextlib import contextmanager, ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from .. import server
from ..history import History
from ..hub import Hub
from ..tracker import Tracker

BOOK = 'BookA'
MODULE = Path(__file__).with_name('static') / 'operator_stream.js'


@contextmanager
def surface(directory):
    with ExitStack() as stack:
        hub = Hub([], {}, history_dir=directory)
        stack.callback(hub.close)
        lane = hub.lane(BOOK)
        # Only the operator shell/allowlist is supplied by the test. The API handlers are unmodified.
        stack.enter_context(patch.object(server, 'OPERATOR_PAGE', '<body data-operator-origin="__OPERATOR_ORIGIN__"><main></main>'))
        stack.enter_context(patch.dict(server.OPERATOR_FILES, {'/operator/operator_stream.js': (MODULE, 'text/javascript')}))
        stack.enter_context(patch.object(server, 'SSE_CATCHUP', 3))
        stack.enter_context(patch.object(server, 'SSE_WAIT_SEC', 0.1))
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        origin = f'http://127.0.0.1:{port}'
        srv = stack.enter_context(server.make_server(hub, None, port=port, operator_origin=origin))
        handler = srv.RequestHandlerClass
        get = handler.do_GET
        wire, sockets = [], []

        def record(req):
            u = urlsplit(req.path)
            if u.path in ('/api/stream', '/api/feed'):
                wire.append({'path': u.path, 'query': dict((k, v[0]) for k, v in parse_qs(u.query).items()),
                             'last_id': req.headers.get('Last-Event-ID')})
                if u.path == '/api/stream':
                    sockets.append(req.connection)
            get(req)

        handler.do_GET = record
        thread = Thread(target=srv.serve_forever)
        thread.start()
        stack.callback(thread.join)
        stack.callback(srv.shutdown)

        def emit(n):
            tr = lane.tracker
            with tr.lock:
                for _ in range(n):
                    tr._emit('price_up', time.time(), BOOK, 'prematch')
                tr.lock.notify_all()
            return tr.seq

        def rotate():
            lane.history.close()
            lane.history = History(str(Path(directory) / 'new.sqlite'))
            lane.tracker = Tracker(lane.history)
            return lane.tracker.epoch

        yield origin, lane, wire, sockets, emit, rotate


def run(chrome, output):
    from playwright.sync_api import expect, sync_playwright

    with TemporaryDirectory() as td, surface(td) as (origin, lane, wire, sockets, emit, rotate), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome)
        page = browser.new_page()
        page.set_default_timeout(10000)
        page.goto(origin + '/operator')
        page.evaluate('''async () => {
          const {mountOperatorStream} = await import('/operator/operator_stream.js');
          window.mount = (origin=location.origin) => {
            window.stopStream = mountOperatorStream(document.querySelector('main'), {bookmaker:'BookA', inspectorOrigin:origin});
          };
          const Native = window.EventSource;
          window.sources = [];
          window.peak = 0;
          window.EventSource = class extends Native {constructor(...args) {
            super(...args); sources.push(this);
            peak = Math.max(peak, sources.filter(s => s.readyState !== Native.CLOSED).length);
          }};
        }''')
        page.evaluate("mount('https://untrusted.invalid')")
        expect(page.get_by_role('status')).to_contain_text('iba v operátorskom')
        page.evaluate("history.replaceState(null,'','/preview'); mount()")
        expect(page.get_by_role('status')).to_contain_text('iba v operátorskom')
        assert not wire
        start = emit(1)
        epoch = lane.tracker.epoch
        page.evaluate("history.replaceState(null,'','/operator'); mount()")
        status = page.get_by_role('status')
        note = page.get_by_role('note')
        items = page.locator('main li')
        expect(status).to_contain_text('Živý kanál')
        assert [x['path'] for x in wire] == ['/api/feed', '/api/stream']
        assert wire[-1]['query'] == {'bk': BOOK, 'epoch': epoch, 'after': str(start)}
        emit(1)
        expect(items).to_have_text(['#2 · price_up'])
        sockets[-1].shutdown(socket.SHUT_RDWR)  # real socket loss; leave the native EventSource alive
        emit(2)
        expect(items).to_have_text(['#4 · price_up', '#3 · price_up', '#2 · price_up'], timeout=12000)
        assert wire[-1]['last_id'] == '2' and wire[-1]['query']['after'] == '1'
        sockets[-1].shutdown(socket.SHUT_RDWR)
        emit(6)
        expect(items.first).to_have_text('#10 · price_up', timeout=12000)
        expect(note).to_contain_text('Medzera v histórii: #5 – #7')
        new_epoch = rotate()
        sockets[-1].shutdown(socket.SHUT_RDWR)
        expect(note).to_contain_text('Nová epocha', timeout=12000)
        expect(status).to_contain_text('Živý kanál')
        emit(1)
        expect(items).to_have_text(['#1 · price_up'])
        assert wire[-1]['query']['epoch'] == new_epoch and wire[-1]['query']['after'] == '0'
        output.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(output / 'new-epoch.png'))
        page.evaluate('mount()')
        expect(status).to_contain_text('Živý kanál')
        assert wire[-1]['query']['after'] == '1' and wire[-1]['last_id'] is None
        assert sum(r['path'] == '/api/feed' for r in wire) == 1
        assert page.evaluate('sources.filter(s => s.readyState !== EventSource.CLOSED).length') == 1
        assert page.evaluate('peak') == 1
        page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        assert page.evaluate('sources.every(s => s.readyState === EventSource.CLOSED)')
        assert page.locator('main section').count() == 0
        report = {'chrome': browser.version, 'wire': wire, 'gap': [5, 7], 'peak_live_sources': 1, 'all_closed_after_pagehide': True}
        (output / 'evidence.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report))
        browser.close()


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--chrome', required=True)
    ap.add_argument('--out-dir', required=True, type=Path)
    args = ap.parse_args()
    run(args.chrome, args.out_dir)

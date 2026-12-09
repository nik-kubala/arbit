"""Localhost-only Chromium regression for the legacy banner and its reusable mount."""
import argparse
import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from .outages import OutageMonitor, register_outage_routes
from .server import RouteRegistry, make_server


@contextmanager
def surface(state, *, legacy):
    monitor = OutageMonitor(None, state_path=state, max_history=10)
    routes = RouteRegistry()
    register_outage_routes(routes, monitor)
    target = 'outage-bar' if legacy else 'admin-incidents'
    html = f'<!doctype html><meta charset=utf-8><div id="{target}"></div><script src="/proxy.js"></script>'
    routes.add_get('/api/test-surface', lambda *_: (200, html.encode(), 'text/html; charset=utf-8', {}))
    with make_server(None, None, port=0, routes=routes) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield monitor, f'http://127.0.0.1:{server.server_port}/api/test-surface'
        finally:
            server.shutdown()
            thread.join()


def run(chrome, output):
    from playwright.sync_api import expect, sync_playwright

    def stop(monitor, access=True):
        data = monitor.evaluate(sources_override=[], ops_override={'tipos': {'access_stopped': access, 'blocked': True}})
        return data['active_alerts'][0]['incident_id']

    def click(page, incident_id):
        with page.expect_response(lambda r: r.request.method == 'POST') as pending:
            page.locator('[data-outage-ack]').click()
        response = pending.value
        assert urlsplit(response.url).path == '/api/outages/ack'
        assert response.request.post_data_json == {'incident_id': incident_id}
        return response.status

    @contextmanager
    def held_snapshot(page):
        # Delay delivery of one real localhost response, not the snapshot taken by the monitor.
        page.evaluate("""async () => {
          const original = window.fetch;
          let captured;
          const ready = new Promise(resolve => { captured = resolve; });
          const gate = new Promise(resolve => { window.releaseSnapshot = resolve; });
          window.fetch = async (...args) => {
            window.fetch = original;
            const response = await original(...args);
            await response.clone().text();
            captured();
            await gate;
            return response;
          };
          window.delayed = loadOutageBanner(document.querySelector('#admin-incidents'));
          await ready;
        }""")
        try:
            yield
        finally:
            page.evaluate("releaseSnapshot(); window.delayed")

    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        state = Path(tmp) / 'outages.json'
        browser = pw.chromium.launch(executable_path=chrome)
        page = browser.new_page()
        page.set_default_timeout(3000)
        page.clock.install()
        with surface(state, legacy=False) as (monitor, url):
            stale = stop(monitor)
            page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url.rsplit('/', 2)[0] + '/') else route.abort())
            page.goto(url)
            page.evaluate("window.unmount = window.mountOutageBanner(document.querySelector('#admin-incidents')); void 0")
            expect(page.locator('[data-outage-ack]')).to_have_attribute('data-outage-ack', stale)
            # The tab holds a real ID which drops out of bounded history; never mark the source healthy.
            for i in range(12):
                current = stop(monitor, access=bool(i % 2))
            assert current != stale
            assert click(page, stale) == 404
            expect(page.get_by_role('alert')).to_contain_text('404')
            assert not monitor.evaluate()['active_alerts'][0]['acknowledged']
            page.screenshot(path=str(output / 'ack-404.png'))
            page.clock.fast_forward(10_000)
            expect(page.locator('[data-outage-ack]')).to_have_attribute('data-outage-ack', current)
            with held_snapshot(page):
                page.evaluate("window.unmount()")
                stop(monitor, access=False)
                current = stop(monitor)
                page.evaluate("window.unmount = mountOutageBanner(document.querySelector('#admin-incidents')); void 0")
                expect(page.locator('[data-outage-ack]')).to_have_attribute('data-outage-ack', current)
            remount_kept_id = page.locator('[data-outage-ack]').get_attribute('data-outage-ack') == current
            page.evaluate("loadOutageBanner(document.querySelector('#admin-incidents'))")
            with held_snapshot(page):
                assert click(page, current) == 200
                expect(page.locator('[data-outage-ack]')).to_have_count(0)
            ack_kept = page.locator('[data-outage-ack]').count() == 0
            assert remount_kept_id and ack_kept, (remount_kept_id, ack_kept)
            expect(page.locator('#admin-incidents')).to_contain_text('ACCESS-STOP')
            expect(page.locator('#admin-incidents')).to_contain_text('Potvrdené')
            page.evaluate("window.unmount()")
        # New server and monitor; only the disposable state file survives.
        with surface(state, legacy=True) as (restarted, url):
            page.goto(url)
            expect(page.locator('#outage-bar')).to_contain_text('ACCESS-STOP')
            expect(page.locator('#outage-bar')).to_contain_text('Potvrdené')
            expect(page.locator('#outage-bar button')).to_have_count(0)
            active, = restarted.evaluate()['active_alerts']
            assert (active['incident_id'], active['acknowledged'], active['state']) == (current, True, 'ACCESS_STOP')
            page.screenshot(path=str(output / 'ack-restarted.png'))
        report = json.dumps({'chromium': browser.version, 'stale_id': stale, 'stale_status': 404,
                             'stale_get_after_remount_discarded': remount_kept_id, 'stale_get_after_ack_discarded': ack_kept,
                             'incident_id': current, 'status': 200, 'after_restart': active}, ensure_ascii=False)
        (output / 'ack-result.json').write_text(report + '\n', encoding='utf-8')
        print(report)
        browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', required=True)
    parser.add_argument('--out-dir', required=True, type=Path)
    args = parser.parse_args()
    run(args.chrome, args.out_dir)

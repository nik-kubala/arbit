"""Voliteľný Chromium E2E dashboardu; výhradne localhost, Playwright >= 1.48.

python -m surebet.fortuna_validation.e2e_browser
"""
from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from waitress import create_server

from .web import create_app


def run() -> None:
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix='fortuna-browser-e2e-') as directory:
        app = create_app(storage=Path(directory))
        server = create_server(app, host='127.0.0.1', port=0, threads=4)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.effective_port}'
        errors: list[str] = []
        forbidden: list[str] = []
        try:
            with sync_playwright() as runtime:
                browser = runtime.chromium.launch()
                try:
                    context = browser.new_context(viewport={'width': 1280, 'height': 900})

                    def local_only(route):
                        if urlsplit(route.request.url).hostname != '127.0.0.1':
                            forbidden.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route('**/*', local_only)
                    page = context.new_page()
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(base, wait_until='domcontentloaded')
                    page.wait_for_selector('#match-list .pick')
                    page.locator('#match-search').fill('1xn-014')
                    page.wait_for_function("() => document.querySelectorAll('#match-list .pick').length === 1")
                    page.locator('#match-list .pick').click()
                    page.wait_for_function("() => document.querySelectorAll('#market-list .market').length === 80")
                    stats = page.locator('#detail-stats').inner_text()
                    assert '1706' in stats and '2796' in stats
                    assert 'dáta sú, čas neznámy' in stats and 'LOCAL_HAR' in stats
                    assert '7302' not in stats and 'Chyby parsera' in stats
                    page.locator('#market-last').click()
                    page.wait_for_function("() => document.querySelectorAll('#market-list .market').length === 26")
                    assert '1681–1706' in page.locator('#market-page-info').inner_text()
                    page.locator('#market-first').click()
                    page.wait_for_function("() => document.querySelectorAll('#market-list .market').length === 80")
                    market_id = page.locator('#market-list .market').first.get_attribute('data-mid')
                    page.locator('#market-search').fill(market_id)
                    page.wait_for_function("() => document.querySelectorAll('#market-list .market').length === 1")
                    page.locator('#market-search').fill('')
                    page.locator('#detail-compare').click()
                    page.wait_for_function("() => document.querySelector('#compare-status').innerText.includes('INCONCLUSIVE')")
                    assert 'LOCAL_HAR' in page.locator('#compare-reference-badge').inner_text()
                    page.locator('#detail-verify').click()
                    page.wait_for_function("() => document.querySelector('#detail-verify-status').innerText.includes('INCONCLUSIVE')")
                    page.locator('#nav-tests').click()
                    assert page.locator('#test-cards .test-card').count() == 8
                    page.locator('#nav-vysledky').click()
                    page.wait_for_selector('#results-list .issue')
                    assert 'INCONCLUSIVE' in page.locator('#results-list').inner_text()
                    with page.expect_download() as download:
                        page.locator('#export-json').click()
                    target = Path(directory) / 'export.json'
                    download.value.save_as(target)
                    exported = json.loads(target.read_text())
                    assert exported['runs'][0]['markets'] == 1706
                    page.locator('#nav-metriky').click()
                    # Hraničná percentuálna hodnota je už percento, nie zlomok 0..1.
                    def small_coverage(route):
                        response = route.fetch()
                        state = response.json()
                        state['metrics']['coverage_rates']['fresh_detail_coverage'] = {
                            'numerator': 1, 'denominator': 200, 'percent': 0.5,
                            'scope': 'explicitný numerický boundary test'}
                        route.fulfill(response=response, json=state)

                    page.route('**/api/state', small_coverage)
                    page.reload(wait_until='domcontentloaded')
                    page.locator('#nav-metriky').click()
                    page.wait_for_function("() => document.querySelector('#metrics-cards').innerText.includes('0,5 %')")
                    metrics = page.locator('#metrics-sections').inner_text()
                    assert '38 s' not in metrics, 'Počty športov nesmú mať časovú jednotku'
                    page.set_viewport_size({'width': 375, 'height': 812})
                    page.locator('#nav-zapasy').click()
                    page.locator('#match-search').fill('1xn-014')
                    page.wait_for_function("() => document.querySelectorAll('#match-list .pick').length === 1")
                    page.locator('#match-list .pick').click()
                    page.wait_for_function("() => document.querySelectorAll('#market-list .market').length === 80")
                    assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth'), 'Mobilný detail preteká'
                    assert not forbidden, forbidden
                    assert not errors, errors
                    print('Dashboard Chromium E2E: PASS; 1706/2796, paging/search/Compare/run/results/export, '
                          '0.5 % coverage, desktop 1280 + mobile 375, bez JS chýb a externej siete')
                finally:
                    browser.close()
        finally:
            app.config['VALIDATION_RUNNER'].close()
            server.trigger.pull_trigger(server.close)
            thread.join(timeout=5)
            assert not thread.is_alive(), 'Waitress sa nezastavil'
            server.task_dispatcher.shutdown()


if __name__ == '__main__':
    run()

"""Flask API oddelené od produkčného surebet panela a stavových súborov."""
from __future__ import annotations

import csv
import io
import json
import secrets
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, render_template, request

from .reference import sanitize
from .runner import TESTS, ValidationRunner
from .source import ValidationSource
from .browser_source import BrowserController


def create_app(*, storage: Path | None = None, source=None) -> Flask:
    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
    app.config['VALIDATION_TOKEN'] = secrets.token_urlsafe(32)
    storage = Path(storage) if storage is not None else Path(tempfile.gettempdir()) / 'surebet-fortuna-validation'
    source = source or ValidationSource(storage=storage)
    source.load_offline()
    runner = ValidationRunner(source, storage)
    browser = BrowserController(storage / 'browser')
    runner.browser = browser
    app.config['BROWSER_CONTROLLER'] = browser
    app.config.update(VALIDATION_RUNNER=runner, VALIDATION_SOURCE=source, VALIDATION_STORAGE=storage)
    observed: dict[str, dict] = {}
    observed_lock = threading.RLock()

    def selected_source():
        return browser.source if browser.selected else source

    @app.before_request
    def local_only():
        try:
            host = urlsplit('http://' + request.host).hostname
        except ValueError:
            host = None
        # Aj DNS rebinding a cross-site POST sú odmietnuté; samotný loopback bind nestačí.
        if host not in ('127.0.0.1', 'localhost') or request.remote_addr not in (None, '127.0.0.1', '::1'):
            return jsonify(error='Dashboard je dostupný iba z localhost.'), 403
        if request.path in ('/api/browser/control', '/api/browser/ingest'):
            origin = request.headers.get('Origin')
            if request.method == 'OPTIONS':
                allowed = {'content-type', 'x-fortuna-token'}
                requested = {s.strip().lower() for s in request.headers.get('Access-Control-Request-Headers', '').split(',') if s.strip()}
                if (origin != f'chrome-extension://{browser.extension_id}' or not browser.extension_id
                        or request.headers.get('Access-Control-Request-Method') != 'POST'
                        or not requested <= allowed):
                    return jsonify(error='Nespárovaný preflight.'), 403
                return Response(status=204)
            if not browser.authorized(request.headers.get('X-Fortuna-Token', ''), origin):
                return jsonify(error='Nespárované rozšírenie alebo neplatný token.'), 403
            return None
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            token = request.headers.get('X-Validation-Token', '')
            if not secrets.compare_digest(token, app.config['VALIDATION_TOKEN']):
                return jsonify(error='Chýba lokálny validačný token; obnovte dashboard.'), 403
            origin = request.headers.get('Origin')
            if origin and origin != request.host_url.rstrip('/'):
                return jsonify(error='Cudzí Origin nie je povolený.'), 403

    @app.after_request
    def security_headers(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        if (request.path in ('/api/browser/control', '/api/browser/ingest')
                and browser.extension_id
                and request.headers.get('Origin') == f'chrome-extension://{browser.extension_id}'):
            response.headers['Access-Control-Allow-Origin'] = request.headers['Origin']
            response.headers['Access-Control-Allow-Headers'] = 'Content-Type, X-Fortuna-Token'
            response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
            response.headers['Vary'] = 'Origin'
        return response

    @app.errorhandler(413)
    def oversized(_error):
        return jsonify(error='Import je väčší než 16 MiB. Použite samotnú detailnú odpoveď namiesto celého HAR.'), 413

    @app.get('/')
    def dashboard():
        return render_template('dashboard.html', csrf_token=app.config['VALIDATION_TOKEN'])

    @app.get('/api/state')
    def state():
        runs = runner.list_runs()
        current = selected_source()
        metrics = current.metrics()
        browser_state = browser.status()
        active = next((run for run in runs if run['status'] == 'RUNNING'), None)
        return jsonify(mode='BROWSER' if browser.selected else active['mode'] if active else 'OFFLINE',
                       catalog=current.catalog(), metrics=metrics, matches=current.matches(), runs=runs,
                       browser=browser_state, tests=[{'id': key, 'name': name} for key, name in TESTS],
                       revision=runner.revision + browser.revision,
                       connection=metrics.get('connection',
                       {'rest': 'OFFLINE', 'ws': 'OFFLINE', 'message': 'Historické HAR; žiadne online spojenie.'}))

    def get_bundle(fid):
        bundle = selected_source().get(fid)
        if bundle is not None and 'markets' in bundle.get('normalization', {}):
            normalization = bundle['normalization']
            bundle['normalization'] = normalization['markets']
            bundle['normalization_diagnostics'] = normalization.get('diagnostics', {})
        return bundle

    def bundle_with_changes(fid):
        bundle = get_bundle(fid)
        if bundle is None:
            return None
        current = {m['id']: m for m in bundle['markets']}
        changes = []
        with observed_lock:
            previous = observed.get(fid)
            if previous is not None:
                for mid in previous.keys() - current.keys():
                    changes.append({'type': 'REMOVED_MARKET', 'market_id': mid, 'name': previous[mid]['name'], 'at': time.time()})
                for mid, market in current.items():
                    old = previous.get(mid)
                    if old is None:
                        changes.append({'type': 'NEW_MARKET', 'market_id': mid, 'name': market['name'], 'at': time.time()})
                        continue
                    old_outcomes = {o['id']: o for o in old['outcomes']}
                    for outcome in market['outcomes']:
                        before = old_outcomes.get(outcome['id'])
                        if before is None:
                            continue
                        base = {'market_id': mid, 'outcome_id': outcome['id'], 'name': market['name'],
                                'old_odds': before.get('odds'), 'new_odds': outcome.get('odds'), 'at': time.time()}
                        if before.get('odds') != outcome.get('odds'):
                            a, b = before.get('odds'), outcome.get('odds')
                            changes.append({**base, 'type': 'ODDS_UP' if a is not None and b is not None and b > a else 'ODDS_DOWN'})
                        if before.get('display_type') != outcome.get('display_type'):
                            changes.append({**base, 'type': 'SUSPENDED' if outcome.get('display_type') == 'SUSPENDED' else 'STATUS_CHANGED',
                                            'old_status': before.get('display_type'), 'new_status': outcome.get('display_type')})
            observed[fid] = current
        bundle['changes'] = changes
        return bundle

    @app.get('/api/matches/<path:fid>')
    def match_detail(fid):
        bundle = bundle_with_changes(fid)
        return jsonify(sanitize(bundle)) if bundle is not None else (jsonify(error='Neznámy zápas'), 404)

    @app.get('/api/matches/<path:fid>/markets')
    def market_page(fid):
        bundle = get_bundle(fid)
        if bundle is None:
            return jsonify(error='Neznámy zápas'), 404
        try:
            offset, limit = int(request.args.get('offset', 0)), int(request.args.get('limit', 80))
            if offset < 0 or not 1 <= limit <= 200:
                raise ValueError
        except ValueError:
            return jsonify(error='offset ≥ 0; limit 1–200.'), 400
        query = request.args.get('q', '').casefold()
        status = request.args.get('status', '').upper()
        normalized = request.args.get('normalized', '')
        group = request.args.get('group', '')
        normalization = bundle.get('normalization', {})
        items = []
        for market in bundle['markets']:
            if query and query not in json.dumps(market, ensure_ascii=False).casefold():
                continue
            if status and status not in ('ALL', 'ANY') and not any(o.get('display_type') == status for o in market['outcomes']):
                continue
            mapping = normalization.get(market['id'], {})
            supported = market.get('normalized', mapping.get('normalized', False))
            if normalized in ('true', '1', 'yes', 'normalized') and not supported:
                continue
            if normalized in ('false', '0', 'no', 'raw') and supported:
                continue
            if group and group not in (market.get('market_type_id'), market.get('synthetic_group_key')):
                continue
            items.append({**market, 'normalization': mapping})
        return jsonify(sanitize({'items': items[offset:offset + limit], 'total': len(items), 'offset': offset, 'limit': limit}))

    @app.post('/api/runs')
    def start_run():
        try:
            return jsonify(runner.start(request.get_json(silent=True))), 202
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409

    @app.get('/api/runs/compare')
    def compare_runs():
        ids = request.args.get('ids', '').split(',')
        values = [runner.get_run(rid) for rid in ids if rid]
        return jsonify(runs=[r for r in values if r is not None])

    @app.get('/api/runs/<run_id>')
    def run_detail(run_id):
        value = runner.get_run(run_id)
        return jsonify(value) if value else (jsonify(error='Neznámy beh'), 404)

    @app.post('/api/runs/<run_id>/stop')
    def stop_run(run_id):
        return (jsonify(stopping=True) if runner.stop(run_id) else (jsonify(error='Neznámy beh'), 404))

    @app.post('/api/reference')
    def upload_reference():
        value = request.get_json(silent=True)
        if not isinstance(value, dict) or not isinstance(value.get('fixture_id'), str):
            return jsonify(error='Chýba fixture_id a payload.'), 400
        if selected_source().get(value['fixture_id']) is None:
            return jsonify(error='Neznámy zápas'), 404
        try:
            reference = runner.import_reference(value['fixture_id'], value.get('payload'))
            return jsonify(reference=reference, verification=reference['source'])
        except (ValueError, TypeError, KeyError) as exc:
            return jsonify(error=str(exc)), 400

    @app.get('/api/compare/<path:fid>')
    def compare_match(fid):
        try:
            return jsonify(sanitize(runner.compare(fid)))
        except KeyError:
            return jsonify(error='Neznámy zápas'), 404

    @app.get('/api/results')
    def results():
        items = runner.results(request.args.get('run_id'), request.args.get('errors_only') in ('true', '1'))
        if browser.selected and request.args.get('run_id') in (None, '', browser.run_id):
            items.extend(browser_results(errors_only=request.args.get('errors_only') in ('true', '1')))
        return jsonify(items=items)

    @app.get('/api/export')
    def export():
        run_id = request.args.get('run_id')
        rows = runner.results(run_id)
        if browser.selected and run_id in (None, '', browser.run_id):
            rows.extend(browser_results())
        rows = sanitize(rows)
        format_name = request.args.get('format', 'json')
        if format_name == 'json':
            runs = [runner.get_run(r['id']) for r in runner.list_runs() if not run_id or r['id'] == run_id]
            exported = {'runs': runs, 'issues': rows}
            if browser.selected and run_id in (None, '', browser.run_id):
                exported['browser'] = browser.status()
            body = json.dumps(sanitize(exported), ensure_ascii=False, allow_nan=False, indent=2)
            mime = 'application/json'
        elif format_name == 'csv':
            columns = ['run_id', 'type', 'severity', 'status', 'sport', 'tournament', 'match', 'fixture_id',
                       'market_id', 'outcome_id', 'expected', 'actual', 'absolute_difference', 'actual_at',
                       'reference_at', 'reference_source', 'link', 'raw']
            output = io.StringIO(newline='')
            writer = csv.DictWriter(output, fieldnames=columns, extrasaction='ignore')
            writer.writeheader()
            for row in rows:
                cells = {}
                for key in columns:
                    cell = row.get(key)
                    cell = json.dumps(cell, ensure_ascii=False) if isinstance(cell, (dict, list)) else str(cell) if cell is not None else ''
                    cells[key] = "'" + cell if cell.startswith(('=', '+', '-', '@', '\t', '\r', '\n')) else cell
                writer.writerow(cells)
            body, mime = output.getvalue(), 'text/csv'
        else:
            return jsonify(error='Podporovaný export: json alebo csv.'), 400
        return Response(body, mimetype=mime, headers={'Content-Disposition': f'attachment; filename="fortuna-validation.{format_name}"'})

    def browser_results(*, errors_only=False):
        values = [{**item, 'run_id': browser.run_id} for item in browser.source.validation_results()]
        for error in browser.status()['issues']:
            fid = error.get('fixture_id')
            bundle = browser.source.get(fid) if fid else {}
            bundle = bundle or {}
            kind = error.get('kind')
            failure = kind in ('PARSE_ERROR', 'protocol')
            category = ('PARSE_ERROR' if failure else
                        'REFERENCE_UNAVAILABLE' if kind in ('ws', 'rest') else 'INCOMPLETE_SNAPSHOT')
            values.append({
                'run_id': browser.run_id, 'type': category,
                'severity': 'error' if failure else 'warning', 'status': 'FAIL' if failure else 'INCONCLUSIVE',
                'fixture_id': fid, 'market_id': error.get('market_id'), 'outcome_id': error.get('outcome_id'),
                'sport': bundle.get('sport_name'), 'tournament': bundle.get('league'),
                'match': bundle.get('fixture', {}).get('name'), 'expected': 'Súvislý potvrdený zber',
                'actual': error.get('message', error.get('code')), 'absolute_difference': None,
                'actual_at': error.get('at'), 'reference_at': None, 'reference_source': 'UNVERIFIED',
                'link': bundle.get('link'), 'raw': error, 'reason': error.get('code'),
            })
        return [item for item in values if not errors_only or item.get('status') == 'FAIL']

    @app.post('/api/browser/pair')
    def pair_browser():
        value = request.get_json(silent=True)
        try:
            host_port = request.host.rsplit(':', 1)[-1]
            if ':' in request.host and host_port.isdecimal() and 1 <= int(host_port) <= 65535:
                browser.receiver_url = f'http://127.0.0.1:{int(host_port)}'
            return jsonify(browser.pair(value.get('extension_id') if isinstance(value, dict) else None))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409

    @app.post('/api/browser/start')
    def start_browser():
        try:
            if runner.worker is not None and runner.worker.is_alive():
                return jsonify(error='Najprv zastavte bežiaci validačný test.'), 409
            return jsonify(browser.start(request.get_json(silent=True)))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409

    @app.post('/api/browser/stop')
    def stop_browser():
        return jsonify(browser.stop())

    @app.get('/api/browser/status')
    def browser_status():
        return jsonify(browser.status())

    @app.route('/api/browser/control', methods=['POST', 'OPTIONS'])
    def browser_control():
        return jsonify(browser.control(request.args.get('targets_revision'), report=request.args))

    @app.route('/api/browser/ingest', methods=['POST', 'OPTIONS'])
    def browser_ingest():
        try:
            return jsonify(browser.ingest(request.get_json(silent=True)))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409

    @app.post('/api/browser/scanner-export')
    def browser_scanner_export():
        value = request.get_json(silent=True)
        if (not isinstance(value, dict) or value.get('confirmed') is not True
                or not isinstance(value.get('enabled'), bool)):
            return jsonify(error='Vyžaduje confirmed=true a enabled=true/false; produkčný scanner sa nespúšťa.'), 400
        if value['enabled'] and not browser.active:
            return jsonify(error='Browser zber nie je aktívny.'), 409
        with browser.lock:
            browser.scanner_export_enabled = value['enabled']
            browser.revision += 1
        return jsonify(browser.status())

    @app.get('/odds/v1/sources')
    @app.get('/odds/v1/changes')
    def scanner_odds():
        status, data = browser.odds(request.path, request.args.to_dict())
        return jsonify(data), status

    return app

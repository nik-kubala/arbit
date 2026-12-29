"""Dve HTTP spojenia, jedna kniha, rôzne príležitosti a hraničné dôkazy."""
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

from . import tests_betproof as feed
from .bettracker import register_bettracker_routes
from .bettracker_test_server import _guard
from .redesign.bettracker_store import BetError, Ledger
from .server import RouteRegistry
from .tests_bettracker_flow import Flow
from .tests_bettracker_http import CREDS, ORIGIN, call, body_of, running, write_auth


def refused(fn, code):
    try:
        fn()
    except BetError as exc:
        assert exc.code == code, (exc.code, exc.extra)
        return
    raise AssertionError(code)


def account(f, i):
    return next(a for a in f.co.read('overview', {})['accounts'] if a['id'] == f.accounts[i])


def reserve_cmd(f, stakes):
    f.op = None
    f.op = f.act('select', **f.selection)['op']
    f.act('quote', accounts=f.accounts, budget_minor=sum(stakes), stakes_minor=stakes, order=[0, 1])
    plan, = f.detail()['plans']
    assert plan['allocation']['stakes_minor'] == stakes
    return f.cmd('reserve', rev=plan['rev'], consent_hash=plan['consent_hash'])


def http_race(f):
    for i, aid in enumerate(f.accounts):
        now = f.clock.us()
        ev = dict(type='account_statement', reference='deposit'+str(i), at_us=now)
        f.act('cash', account=aid, kind='deposit', amount_minor=40000, effective_us=now, evidence=ev)
        f.act('reconcile', account=aid, statement_minor=50000, observed_us=now, reason='výpis', evidence=ev)
    f.refresh(1)  # Prijatie po výpise; oba návrhy rezervácie musia byť prípustné.
    now = f.clock.us()
    f.act('record_external', account=f.accounts[0], submission='accepted',
          snapshot=dict(sport='tennis', home='X', away='Y', event_id='other', canonical_market='other'),
          native=dict(bookmaker='Tipos', outcome='home', description='výpis', source='prematch',
                      fixture='ext', market_id='m', selection_id='s'),
          details=dict(external_id='R320', accepted_minor=32000, accepted_odds='2.2',
                       accepted_us=now, evidence=f.evidence('R320')))
    f.co.command(reserve_cmd(f, [3000, 3300]))
    assert account(f, 0)['max_minor'] == 15000

    # Oba dôkazy musia byť súčasne platné, inak by zamietnutie nič nehovorilo o súbehu.
    scans, arbs, selections = [], {}, []
    for key in ('match-a', 'match-b'):
        sel = dict(feed.make_selection(f.clock), key=key)
        for leg in sel['legs']:
            leg[2] += key
        scans.append(dict(feed.make_scanner_row(f.clock, sel), key=key, canonical_id=key))
        row, proof = feed.make_inspector_row(f.clock, sel, event=dict(id=key))
        arbs[key] = feed.FakeArb(f.clock, dict(row, key=key), dict(proof, key=key, opp_key=key))
        selections.append(sel)
    feed.write_scanner(f.path, scans, f.clock)
    f.arb.state = lambda: dict(arbs['match-a'].state(), opportunities=[
        a.state()['opportunities'][0] for a in arbs.values()])
    f.arb.revalidate_opportunity = lambda key, force: arbs[key].revalidate_opportunity(key, force=force)
    commands = []
    for f.selection in selections:
        commands.append(reserve_cmd(f, [10000, 11000]))
    both = threading.Barrier(2, timeout=5)

    def prove(key, force):
        proof = arbs[key].revalidate_opportunity(key, force=force)
        both.wait()
        return proof

    f.arb.revalidate_opportunity = prove
    auth = f.base / 'auth'
    write_auth(auth)
    routes = RouteRegistry()
    register_bettracker_routes(routes, f.co, ORIGIN, auth)

    def post(cmd):
        status, _, data = call(port, 'POST', '/api/bettracker/v2/command', cmd,
                               {**CREDS, 'Origin': ORIGIN, 'Content-Type': 'application/json'})
        return status, body_of(data)

    with running(routes, f.base) as port, ThreadPoolExecutor(2) as pool:
        results = list(pool.map(post, commands))
        assert sorted(s for s, _ in results) == [200, 409], results
        winner, loser = (0, 1) if results[0][0] == 200 else (1, 0)
        assert results[loser][1]['error'] == 'stale_version', results[loser]
        ok = commands[winner]
        assert post(ok)[1]['duplicate'] is True
        assert post(dict(ok, data=dict(ok['data'], rev=99)))[0] == 409
        assert post(dict(ok, mode='AUTO'))[0] == 400
        status, _, page = call(port, 'GET', '/api/bettracker/v2/operations?limit=1', headers=CREDS)
        assert status == 200 and body_of(page)['next_cursor'], page
        seq = body_of(page)['as_of_seq']
        status, _, page = call(port, 'GET', f'/api/bettracker/v2/tickets?as_of_seq={seq}', headers=CREDS)
        assert status == 200 and body_of(page)['as_of_seq'] == seq, page
    # Po obnovení účtov, aj z novej inštancie pred uvoľnením nikdy neotvorených rezerv.
    f.co.store.close()
    f.co.store = Ledger(f.db, now=f.clock.us, backup_dir=f.backups)
    a = account(f, 0)
    assert (a['cash'], a['held'], a['open_cost'], a['max_minor']) == (18000, 13000, 32000, 5000), a
    assert account(f, 1)['held'] == 14300
    f.co.recover(f.clock.us(), startup=True)
    assert account(f, 0)['held'] == account(f, 1)['held'] == 0


def stale_account(f):
    cmd = reserve_cmd(f, [3000, 3300])
    cmd['expected']['accounts'][f.accounts[1]] -= 1
    refused(lambda: f.co.command(cmd), 'stale_version')
    assert all(account(f, i)['held'] == 0 for i in (0, 1))


def stale_denial(f):
    f.reserve()
    before = f.detail()
    cmd = f.cmd('prepare', 0, method='guest')
    cmd['expected']['accounts'][f.accounts[1]] -= 1
    f.path.unlink()
    refused(lambda: f.co.command(cmd), 'stale_version')
    assert f.detail() == before


def stop_during_proof(f):
    cmd = reserve_cmd(f, [3000, 3300])
    real = f.arb.revalidate_opportunity

    def stop(key, force):
        proof = real(key, force=force)
        f.act('stop', reason='kontrola')
        return proof

    f.arb.revalidate_opportunity = stop
    refused(lambda: f.co.command(cmd), 'stale_version')
    assert f.co.read('overview', {})['stopped']
    assert all(account(f, i)['held'] == 0 for i in (0, 1))


def grant_revoked(f):
    cmd = reserve_cmd(f, [3000, 3300])
    status, denied = _guard()
    denied['sources']['tipos']['grant'] = False
    f.co.guard = iter([_guard(), (status, denied)]).__next__
    refused(lambda: f.co.command(cmd), 'not_actionable')
    assert all(account(f, i)['held'] == 0 for i in (0, 1))


def expired_prepare(f):
    f.reserve()
    prep = f.act('prepare', 0, method='guest')
    f.clock.advance(900)
    verdict = f.act('prepared', 0, prepare_id=prep['prepare_id'], observed_odds='2.2', selection_checked=True)
    assert not verdict['prepared']
    t = f.detail()['tickets'][0]
    assert t['submission'] == 'prepare_failed' and t['hold_minor'] == 4760


def run():
    for test in (http_race, stale_account, stale_denial, stop_during_proof, grant_revoked, expired_prepare):
        with tempfile.TemporaryDirectory() as tmp:
            f = Flow(tmp)
            try:
                test(f)
            finally:
                f.co.close()


if __name__ == '__main__':
    run()

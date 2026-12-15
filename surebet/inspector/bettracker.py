"""Manuálny koordinátor. Nikdy neotvára prehliadač ani nepodáva tiket."""
import logging
import math
import threading

from ..server.collection_ops import BOOKS
from . import betproof
from .allocation import allocate
from .redesign import bettracker_recovery as recovery
from .redesign.bettracker_commands import AUTHORITY
from .redesign.bettracker_guided import risk, block
from .redesign.bettracker_journal import Transaction, conflict, unavailable
from .redesign.bettracker_store import BetError
from .redesign.bettracker_views import operation


def register_bettracker_routes(routes, coordinator, operator_origin, auth_file) -> None:
    from . import bettracker_http as http
    make_get, post, preflight = http.handlers(coordinator, operator_origin, auth_file)
    for resource in ('overview', 'operations', 'tickets', 'report', 'audit', 'command', 'daily'):
        routes.add_get(f'{http.PREFIX}/{resource}', make_get(resource))
    routes.add_post(f'{http.PREFIX}/command', post, raw_body=True,
                    max_bytes=http.MAX_BODY, preflight=preflight)


def _gate(handler, books):
    try:
        status, response = handler()
        guard, sources = response['guard'], response['sources']
        if status != 200 or not isinstance(sources, dict):
            raise unavailable()
        if guard['state'] != 'active' or guard['approved'] is not True:
            block('guard')
        generations = {}
        for book in books:
            keys = [k for k, s in sources.items() if s['bookmaker'] == book]
            if len(keys) != 1 or BOOKS.get(keys[0]) != book:
                raise unavailable()
            key = keys[0]
            s = sources[key]
            if (s['enabled'] is not True or s['running'] is not True or s['paused'] is not False
                    or s['restriction'] or s.get('grant') is False or s['health']['ingesting'] is not True):
                block(key)
            gen = s.get('generation')
            if key in ('nike', 'stake') and (s['grant'] is not True or type(gen) is not int or gen < 0):
                block(key)
            generations[key] = gen
        return generations
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as e:
        raise unavailable() from e


class Coordinator:
    def __init__(self, store, arb, scanner_state_path, guard, now):
        self.store, self.arb, self.path = store, arb, scanner_state_path
        self.guard, self.now = guard, now
        self.closing = threading.Event()
        self.maintenance = threading.Thread(target=self._maintain, name='bettracker')

    def start(self):
        self.recover(self.store.now(), startup=True)
        self.maintenance.start()

    def recover(self, now_us: int, *, startup: bool) -> None:
        with self.store.locked() as db:
            self.store.daily_backup(now_us)
            with self.store.locked(write=True):
                recovery.recover(db, now_us, startup)

    def _maintain(self):
        while not self.closing.wait(5):
            try:
                self.recover(self.store.now(), startup=False)
            except Exception as e:
                logging.error('BetTracker: kontrola zlyhala (%s)', type(e).__name__)

    def close(self):
        self.closing.set()
        if self.maintenance.is_alive():
            self.maintenance.join()
        self.store.close()

    def read(self, resource, filters):
        return self.store.read(resource, filters)

    def command(self, command, *, authorize=None):
        if self.closing.is_set():
            raise unavailable()
        if authorize:
            authorize()
        digest, result = self.store.lookup('owner', command)
        if result is not None:
            return result
        action, data = command['action'], command['data']
        proof = dict(request=digest, op=data.get('op'), authorize=authorize)
        if action in AUTHORITY:
            self.recover(self.store.now(), startup=False)
            with self.store.locked() as db:
                tx = Transaction(db, 'owner', command, self.store.now())
                tx.preflight(data)
                conflict(not tx.get('control', 1)['stopped'], 'stale_version')
                if not self.store.backed_up(tx.now):
                    block('backup')
                op = operation(db, tx.op, tx.now) if tx.op else None
                if op:
                    conflict(action in op['allowed_actions'])
            try:
                self._prove(proof, op, action, data)
            except betproof.BetproofError as exc:
                proof['error'] = BetError(exc.code, exc.status, exc.message, reasons=[{'field': exc.message}])
            except BetError as exc:
                proof['error'] = exc
            except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
                logging.warning('BetTracker: dôkaz nedostupný (%s)', type(exc).__name__)
                proof['error'] = unavailable()
        return self.store.apply('owner', command, proof=proof)

    def _prove(self, proof, op, action, data):
        selection, tickets = data, []
        if op:
            snap, tickets = op['snapshot'], op['tickets']
            selection = dict(key=op['key'], inspector_since=op['inspector_since'], legs=snap['fields'],
                             scanner_first_seen=op['scanner_first_seen'], snapshot=snap)
            if op['approved_plan']:
                selection['sequence'] = op['plans'][0]['sequence']
        books = [leg[0] for leg in selection['legs']]
        generations = _gate(self.guard, books)
        proof.update(betproof.prove(self.arb, self.path, selection, tickets, self.now))
        proof.update(path=self.path, broker=generations)
        threshold = self.arb.revalidator.min_profit_pct
        if type(threshold) not in (int, float) or not math.isfinite(threshold):
            raise unavailable()
        proof['minimum'] = threshold
        if action == 'quote':
            with self.store.locked() as db:
                accounts, rules, history = risk(db, self.store.now(), op['id'], proof, data)
                _budget = rules['cap_minor']
                if not data.get('stakes_minor'):
                    # Pre-allocator capy na skutočnej solving ceste (nie až post-filter):
                    # bez ručných stakes obmedziť allocate budget + per-account max na policy limity,
                    # inak asymetrický split (napr. 15/622 pri 1.45) nikdy nevznikne variantom.
                    try:
                        from .redesign.bettracker_policy import policy_active, _load_policy, _eur_cents, _minor_to_cents, _placed_and_turnover
                        if policy_active():
                            _pol = _load_policy() or {}
                            _caps = []
                            for _a in accounts:
                                if _a.get('currency') == 'EUR':
                                    _leg = _eur_cents(_pol.get('leg_limit'))
                                    _mx = _a.get('max_minor')
                                    if _leg and isinstance(_mx, int):
                                        _scale = _a.get('scale', 2)
                                        _cap_minor = _leg if _scale == 2 else int(_leg * (10 ** (_scale - 2)))
                                        _a['max_minor'] = min(_mx, _cap_minor)
                            _stake = _eur_cents(_pol.get('stake'))
                            if _stake:
                                _budget = min(_budget, _stake)
                            _dcap = _eur_cents(_pol.get('daily_cap'))
                            if _dcap:
                                _placed, _turn, _lt = _placed_and_turnover(db, self.store.now(), exclude_op=op['id'])
                                _rem = _dcap - _turn
                                if _rem < _budget:
                                    _budget = max(0, _rem)
                    except BetError:
                        raise
                    except Exception:
                        logging.warning('BetTracker: policy preallocator zlyhal')
                        raise unavailable()
            proof['allocation'] = allocate(proof['row'], accounts, _budget, self.store.now(),
                min_profit_pct=threshold, deadline_us=proof['deadline_us'], stakes_minor=data.get('stakes_minor'),
                order=data.get('order'), history=history)
        if generations != _gate(self.guard, books) or self.arb.revalidator.min_profit_pct != threshold:
            block('generation')

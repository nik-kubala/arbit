"""Uzavretý slovník príkazov vlastníka; serverové dôkazy nikdy neprídu z JSON."""
import hashlib
import math
import re
import uuid
from decimal import Decimal

from .bettracker_store import BetError, _json

AUTHORITY = {'select', 'quote', 'reserve', 'prepare', 'ready', 'continuation', 'intent'}
ACCOUNT = {'account', 'account_status', 'policy', 'cash', 'adjust', 'reconcile'}
FACT = {'submitted', 'accept', 'reject', 'unknown', 'not_submitted', 'record_external',
        'decision', 'credit', 'correct', 'legacy_confirm', 'legacy_exclude'}
_DATA = {
    'account': 'book alias currency scale', 'policy': 'account rules',
    'account_status': 'account status reason evidence',
    'cash': 'account kind amount_minor effective_us evidence',
    'reconcile': 'account statement_minor observed_us evidence reason',
    'adjust': 'account difference_minor review reason evidence',
    'select': 'key inspector_since legs', 'quote': 'op accounts budget_minor stakes_minor? order?',
    'reserve': 'op rev consent_hash', 'continuation': 'op', 'prepare': 'op ticket method',
    'prepared': 'op ticket prepare_id observed_odds selection_checked',
    'prepare_failed': 'op ticket prepare_id reason', 'ready': 'op consent_hash checks',
    'check': 'ticket account odds stake_minor identity_checked',
    'intent': 'op ticket consent_hash continuation_hash? declared_minor declared_odds',
    'submitted': 'op ticket submitted_us attempted_minor?',
    'accept': 'op ticket external_id accepted_minor accepted_odds accepted_us submitted_us? attempted_minor? evidence',
    'reject': 'op ticket reason effective_us attempted_minor? evidence',
    'not_submitted': 'op ticket reason effective_us evidence',
    'unknown': 'op ticket reason effective_us evidence attempted_minor? observed? upper_minor?',
    'record_external': 'account op? ticket? parent? snapshot native submission details',
    'decision': 'op ticket result decided_us cost_minor evidence reopens_seq? debited_us? debit_minor?',
    'credit': 'op ticket decision_seq cost_minor gross_minor fee_minor credited_us evidence',
    'correct': 'target_seq reason replacement evidence', 'resolve_review': 'review reason evidence',
    'legacy_confirm': 'ticket accept decisions credits', 'legacy_exclude': 'ticket reason evidence',
    'close': 'op', 'stop': 'reason', 'resume': 'reason',
    'evidence': 'type reference at_us sha256?',
    'snapshot': 'sport home away canonical_market start? competition? event_id?',
    'native': ('bookmaker outcome description source? fixture? market_id? selection_id? trace? '
               'market_name? event_name? selection_name? period? unit? line? orientation? conditions?'),
    'observed': 'external_id? accepted_minor? accepted_odds? accepted_us? submitted_us?',
}
_ACTIONS = AUTHORITY | ACCOUNT | FACT | {'prepared', 'prepare_failed', 'resolve_review', 'stop', 'resume', 'close'}
_IDS = {'op', 'ticket', 'account', 'prepare_id', 'parent', 'review'}
MAX_INT = 2**53 - 1
DOCUMENT_TYPES = ('operator_receipt', 'account_history', 'account_statement', 'support', 'legacy')
_SENSITIVE = re.compile(r'(?i)://|www\.|[<>\x00-\x1f\x7f]|(?:authorization|cookie|token|password|sessionid)\s*[:=]|bearer\s+|\b[\da-f]{64}\b')


def require(ok):
    if not ok:
        raise BetError('invalid_request', 400, 'Neplatný príkaz alebo údaj.')


def check_id(value):
    require(isinstance(value, str) and re.fullmatch('[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}', value))


def integer(value, minimum=0, maximum=MAX_INT):
    require(type(value) is int and minimum <= value <= maximum)


def _text(value):
    require(type(value) is str and 0 < len(value) <= 512 and value.strip() == value and not _SENSITIVE.search(value))


def _fields(data, spec):
    require(type(data) is dict)
    keys = spec.split()
    require({k for k in keys if not k.endswith('?')} <= data.keys() <= {k.rstrip('?') for k in keys})


def _legs(legs):
    require(type(legs) is list and 2 <= len(legs) <= 4)
    for leg in legs:
        require(type(leg) is list and len(leg) == 12)
        for i, v in enumerate(leg):
            if i == 6:
                require(type(v) in (float, int) and 1 < v <= MAX_INT and math.isfinite(v))
            elif i == 10 and type(v) in (int, float):
                require(0 < v <= MAX_INT)
            elif i < 6 or v not in (None, ''):
                _text(v)


def validate_data(action, data, now, *, nested=False):
    spec = _DATA[action]
    if nested:
        spec = spec.removeprefix('op ticket ')
        if action == 'credit':
            spec = spec.replace('decision_seq', 'decision_index')
    _fields(data, spec)
    for k, v in data.items():
        if k in _IDS:
            check_id(v)
        elif k.endswith('_us'):
            integer(v, 1, now)
        elif k.endswith('_minor') and k != 'stakes_minor':
            if k in ('statement_minor', 'difference_minor'):
                integer(v, -MAX_INT)
            else:
                integer(v, 0 if k in ('fee_minor', 'gross_minor', 'debit_minor') else 1)
        elif k.endswith('odds'):
            require(isinstance(v, str) and len(v) <= 25 and re.fullmatch(r'[1-9][0-9]*(?:\.[0-9]*[1-9])?', v) and Decimal(v) > 1)
        elif k in ('consent_hash', 'continuation_hash', 'sha256'):
            require(isinstance(v, str) and re.fullmatch('[0-9a-f]{64}', v))
        elif k in ('scale', 'decision_index', 'rev') or k.endswith('_seq'):
            integer(v, 0 if k in ('scale', 'decision_index') else 1)
        elif k in ('evidence', 'accept', 'native', 'snapshot', 'observed'):
            validate_data(k, v, now, nested=True)
        elif k in ('order', 'accounts', 'stakes_minor', 'checks', 'decisions', 'credits'):
            require(type(v) is list)
            if k not in ('decisions', 'credits'):
                require(2 <= len(v) <= 4)
            for item in v:
                if k == 'accounts':
                    check_id(item)
                elif k in ('order', 'stakes_minor'):
                    integer(item, 0 if k == 'order' else 1)
                else:
                    validate_data(k[:-1], item, now, nested=True)
        elif k in ('rules', 'replacement', 'details'):
            require(type(v) is dict and v)
        elif k.endswith('_checked'):
            require(v is True)
        elif k == 'legs':
            _legs(v)
        elif k == 'inspector_since':
            require(type(v) in (float, int) and 0 < v <= now / 1e6)
        elif k == 'start' and type(v) in (float, int):
            require(0 < v <= MAX_INT)
        else:
            _text(v)
    if action == 'evidence':
        require(data['type'] in DOCUMENT_TYPES + ('operator_attestation', 'helper_observation'))
    elif action == 'decision':
        require(len(data.keys() & {'reopens_seq', 'debit_minor', 'debited_us'}) in (0, 3))
    elif action == 'record_external':
        sub = {'accepted': 'accept', 'rejected': 'reject', 'unknown': 'unknown'}.get(data['submission'])
        require(sub and ('op' in data) == ('ticket' in data) and not ('op' in data and 'parent' in data))
        validate_data(sub, data['details'], now, nested=True)
    elif action == 'prepare':
        require(data['method'] in ('manual', 'guest'))


def digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def validate(actor, command, now):
    if actor != 'owner':
        raise BetError('forbidden', 403, 'Neoprávnený prístup.')
    _fields(command, 'request_id action confirmed expected data')
    check_id(command['request_id'])
    action, expected = command['action'], command['expected']
    require(type(action) is str and action in _ACTIONS and command['confirmed'] is True)
    _fields(expected, 'control op? ticket? accounts?')
    for name, value in expected.items():
        if name != 'accounts':
            integer(value)
            continue
        require(type(value) is dict)
        for key, version in value.items():
            check_id(key)
            integer(version)
    validate_data(action, command['data'], now)
    try:
        return digest(['/api/bettracker/v2/command', actor, command])
    except (TypeError, ValueError, RecursionError):
        require(False)

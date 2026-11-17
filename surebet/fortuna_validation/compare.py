"""ID-based porovnanie shared bundle (scraper) proti nezávislej referencii.

Porovnáva sa výhradne podľa ID (žiadne približné párovanie názvov). Deterministické
chyby (duplicity, strata položiek, identita/sémantika trhu, parser issues) sú FAIL;
rozdiely citlivé na čas (kurzy, status, názvy) sú pri asynchrónnych alebo časovo
neznámych snímkach INCONCLUSIVE – nikdy sa nevyrába falošný PASS.
"""
from __future__ import annotations

import math
import time
from typing import Any

from .reference import (REFERENCE_SOURCES, clean_text, market_line, nonempty_str, odds_value, outcome_handicap,
                        outcome_line, sanitize)

ISSUE_TYPES = ('MISSING_MATCH', 'MISSING_MARKET', 'MISSING_OUTCOME', 'WRONG_ODDS', 'WRONG_STATUS', 'WRONG_MAPPING',
               'DUPLICATE', 'STALE', 'INCOMPLETE_SNAPSHOT', 'PARSE_ERROR', 'REFERENCE_UNAVAILABLE')
ISSUE_KEYS = ('type', 'severity', 'status', 'fixture_id', 'sport', 'tournament', 'match', 'market_id', 'outcome_id',
              'expected', 'actual', 'absolute_difference', 'actual_at', 'reference_at', 'reference_source', 'link',
              'raw')
ISSUE_EXTRA_KEYS = ('field', 'reason')
STATUSES = ('FAIL', 'INCONCLUSIVE')
MAX_ISSUES = 2500
_RAW_LIMITS = {'max_depth': 5, 'max_items': 20, 'max_string': 300}
_SEVERITY_RANK = {'error': 0, 'warning': 1, 'info': 2}
_DOM_DERIVED_REASON = ('referencia nesie zobrazený DOM text, nie surové API dáta – odvodená hodnota sa v ňom '
                       'nedá overiť ako chyba parsera')


def _number(value: Any) -> float | None:
    """Konečné číslo (nie bool), inak None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _limit(value: Any, name: str) -> float:
    number = _number(value)
    if number is None or number < 0:
        raise ValueError(f'{name}: očakávam konečné číslo >= 0')
    return number


def _list(value: Any) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


def _text(value: Any) -> str:
    """Textová hodnota, chýbajúca = prázdny reťazec (rovnaká sémantika ako parser pri menách)."""
    return value if isinstance(value, str) else ''


def _safe(value: Any, *, deep: bool = False) -> Any:
    """JSON-safe kópia bez citlivých hodnôt a bez non-finite čísel."""
    if deep:
        return sanitize(value, max_depth=8, max_items=60, max_string=800)
    return sanitize(value, **_RAW_LIMITS)


def _same(left: Any, right: Any) -> bool:
    return _safe(left) == _safe(right)


def _json_text(value: Any) -> str:
    return str(_safe(value, deep=True))[:200]


class _Context:
    """Zdieľané údaje pre tvorbu issues (jeden zápas)."""

    def __init__(self, actual: Any, reference: Any, tolerance: float, max_age: float, now: float):
        bundle = actual if isinstance(actual, dict) else {}
        fixture = bundle.get('fixture') if isinstance(bundle.get('fixture'), dict) else {}
        reference = reference if isinstance(reference, dict) else None
        self.bundle = bundle
        self.fixture = fixture
        self.reference = reference
        self.tolerance = tolerance
        self.max_age = max_age
        self.now = now
        self.fixture_id = nonempty_str(bundle.get('id')) or (nonempty_str(reference.get('fixture_id'))
                                                             if reference else None)
        self.sport = nonempty_str(bundle.get('sport_name'))
        self.tournament = nonempty_str(bundle.get('league')) or nonempty_str(bundle.get('category_name'))
        self.match = nonempty_str(fixture.get('name'))
        self.link = nonempty_str(bundle.get('link'))
        self.bundle_at = (_number(bundle.get('detail_at')) or _number(bundle.get('overview_at'))
                          or _number(bundle.get('ws_at')))
        self.reference_at = _number(reference.get('captured_at')) if reference else None
        self.reference_source = None
        if reference is not None:
            source = nonempty_str(reference.get('source'))
            self.reference_source = source if source in REFERENCE_SOURCES else None
        self.complete = bool(bundle.get('complete_detail'))
        self.issues: list[dict] = []
        self.skipped = 0

    def add(self, kind: str, status: str, *, severity: str | None = None, field: str | None = None,
            reason: str | None = None, expected: Any = None, actual: Any = None, market_id: str | None = None,
            outcome_id: str | None = None, difference: float | None = None, actual_at: float | None = None,
            raw: Any = None) -> None:
        if len(self.issues) >= MAX_ISSUES:
            self.skipped += 1
            return
        if status == 'FAIL':
            severity = 'error'
        elif severity is None:
            severity = 'warning'
        if status == 'INCONCLUSIVE' and not reason:
            reason = 'rozdiel sa nedá rozhodnúť (chýbajúce alebo časovo neisté metadáta)'
        self.issues.append({
            'type': kind, 'severity': severity, 'status': status, 'fixture_id': self.fixture_id,
            'sport': self.sport, 'tournament': self.tournament, 'match': self.match, 'market_id': market_id,
            'outcome_id': outcome_id, 'expected': _safe(expected, deep=True), 'actual': _safe(actual, deep=True),
            'absolute_difference': None if difference is None else round(float(difference), 6),
            'actual_at': actual_at if actual_at is not None else self.bundle_at,
            'reference_at': self.reference_at, 'reference_source': self.reference_source, 'link': self.link,
            'field': field, 'reason': reason, 'raw': _safe(raw) if raw is not None else None})

    def sorted(self) -> list[dict]:
        issues = sorted(self.issues, key=lambda issue: (_SEVERITY_RANK[issue['severity']], issue['type'],
                                                        issue['market_id'] or '', issue['outcome_id'] or '',
                                                        issue['field'] or '', _json_text(issue['expected'])))
        if self.skipped:
            issues.append(self._truncated_issue())
        return issues

    def _truncated_issue(self) -> dict:
        marker = _Context({}, None, self.tolerance, self.max_age, self.now)
        marker.fixture_id, marker.sport, marker.tournament, marker.match = (self.fixture_id, self.sport,
                                                                           self.tournament, self.match)
        marker.link, marker.bundle_at = self.link, self.bundle_at
        marker.reference_at, marker.reference_source = self.reference_at, self.reference_source
        marker.add('INCOMPLETE_SNAPSHOT', 'INCONCLUSIVE', field='issues', expected=f'≤ {MAX_ISSUES} issues',
                   actual=self.skipped, reason='výpis issues bol skrátený – zúžte rozsah (max_matches/fixture_ids)')
        return marker.issues[0]


def _time_state(actual_at: float | None, reference_at: float | None, tolerance: float) -> tuple[str, float | None]:
    """'sync' = rozhodnuteľné rozdiely, 'async' = mimo tolerancie, 'unknown' = chýbajúci čas."""
    if actual_at is None or reference_at is None:
        return 'unknown', None
    delta = abs(actual_at - reference_at)
    return ('sync' if delta <= tolerance else 'async'), delta


def _reason(state: str, delta: float | None, tolerance: float) -> str | None:
    if state == 'async':
        return f'asynchrónne snímky (Δ={delta:.3f}s > tolerancia {tolerance:g}s) – rozdiel sa nedá pripísať parseru'
    if state == 'unknown':
        return 'neznámy čas actual alebo referencie – rozdiel sa nedá rozhodnúť'
    return None


def _verdict(state: str, delta: float | None, tolerance: float, *, identity: bool = False,
             ambiguous: bool = False, incomplete: bool = False) -> tuple[str, str | None]:
    """(status, reason) pre rozdiel citlivý na čas; identita a neúplnosť majú vlastné pravidlá."""
    if identity:
        return 'FAIL', 'identita/sémantika trhu sa nemení v čase – rozdiel je chyba mapovania'
    if ambiguous:
        return 'INCONCLUSIVE', 'referencia má duplicitné ID – nedá sa určiť správna hodnota'
    if incomplete:
        return 'INCONCLUSIVE', 'actual nemá úplný detail (len overview) – chýbajúce položky sa nedajú rozhodnúť'
    if state == 'sync':
        return 'FAIL', None
    return 'INCONCLUSIVE', _reason(state, delta, tolerance)

def _ref_value(source: Any, canonical: str, *aliases: str) -> Any:
    values = source if isinstance(source, dict) else {}
    for key in (canonical,) + aliases:
        if key in values:
            return values[key]
    return None


def _ref_captured(source: Any) -> set | None:
    """Množina surových kľúčov, ktoré referencia naozaj zachytila (None = neznáme)."""
    values = source if isinstance(source, dict) else {}
    stored = values.get('captured')
    return {str(key) for key in stored} if isinstance(stored, list) else None


def _observed(source: dict, captured: set | None, key: str) -> bool:
    """Videla referencia tento surový kľúč? Neznáme metadáta sa neporovnávajú."""
    if captured is not None:
        return key in captured
    return source.get(key) is not None


def _ref_odds(outcome: dict) -> tuple[float | None, Any]:
    """(normalizovaná cena > 1.0, surová hodnota) z referencie."""
    if 'oddsValue' in outcome:
        return _number(outcome.get('oddsValue')), outcome.get('odds')
    raw = outcome.get('odds', outcome.get('raw_odds'))
    return odds_value(raw), raw


def _ref_name(market: dict) -> str:
    """Očistený názov z referencie (kanonická nameClean alebo už očistené modelové meno)."""
    if 'nameClean' in market:
        return _text(market.get('nameClean'))
    return clean_text(market.get('name')) or ''


def _ref_raw_name(market: dict) -> str:
    """Surový názov z referencie, ak ho referencia nesie (modelový tvar má raw_name)."""
    if 'nameClean' in market:
        return _text(market.get('name'))
    return _text(market.get('raw_name'))


def _ref_long_name(outcome: dict) -> str | None:
    if 'longNameClean' in outcome:
        return outcome.get('longNameClean')
    return clean_text(outcome.get('long_name'))


def _display_only(market: dict) -> bool:
    """DOM referencia nesie zobrazený text, nie surové API meno (rawName sa neporovnáva)."""
    extra = market.get('extra') if isinstance(market.get('extra'), dict) else {}
    return bool(extra.get('display_name_only'))


def compare_snapshot(actual: Any, reference: Any, *, now: Any = None, tolerance_sec: Any = 3,
                     max_age_sec: Any = 120) -> list[dict]:
    """ID-based porovnanie bundle (actual) proti explicitne označenej referencii.

    `now` je referenčný čas pre stálosť: explicitná hodnota (napr. čas snímky pri replayi)
    potláča dnešnú stálosť historického HAR; None = teraz (dashboard/LIVE).
    """
    tolerance = _limit(tolerance_sec, 'tolerance_sec')
    max_age = _limit(max_age_sec, 'max_age_sec')
    moment = time.time() if now is None else _limit(now, 'now')
    reference = reference if isinstance(reference, dict) else None
    context = _Context(actual, reference, tolerance, max_age, moment)
    if reference is None:
        context.add('REFERENCE_UNAVAILABLE', 'INCONCLUSIVE', expected='referenčná snímka s doloženým zdrojom', actual=None,
                    reason='referencia nebola importovaná ani zachytená (WEB_UI/INDEPENDENT_REST/BROWSER_REST/LOCAL_HAR/MANUAL) – porovnanie nie je možné')
        return context.sorted()
    if not isinstance(reference.get('markets'), list):
        context.add('REFERENCE_UNAVAILABLE', 'INCONCLUSIVE', expected='kanonická referencia s trhmi',
                    actual=type(reference).__name__,
                    reason='neznáma štruktúra referencie (očakávam snapshot z reference_snapshot/import_reference)',
                    raw=reference)
        return context.sorted()
    if reference.get('errors'):
        kinds: dict[str, int] = {}
        for error in reference['errors']:
            kind = str(error.get('kind') or 'error') if isinstance(error, dict) else 'error'
            kinds[kind] = kinds.get(kind, 0) + 1
        context.add('REFERENCE_UNAVAILABLE', 'INCONCLUSIVE', expected='referencia bez chýb projekcie',
                    actual={'error_count': len(reference['errors']), 'kinds': kinds},
                    reason='referencia má chyby projekcie – surové dáta sa nedajú úplne párovať podľa ID',
                    raw=list(reference['errors'])[:5])
    if reference.get('warnings'):
        warnings = [str(item) for item in reference['warnings']][:10]
        context.add('INCOMPLETE_SNAPSHOT', 'INCONCLUSIVE', field='reference', expected='úplná referencia',
                    actual=warnings, reason='referencia je čiastočná (DOM/lazy-load nemôže dokázať všetky trhy)',
                    raw=warnings)
    ref_markets = [market for market in reference['markets'] if isinstance(market, dict)]
    if not ref_markets:
        context.add('REFERENCE_UNAVAILABLE', 'INCONCLUSIVE', expected='referencia s trhmi', actual=0,
                    reason='referencia neobsahuje žiadny trh', raw=reference.get('errors'))
        return context.sorted()
    if not context.bundle:
        context.add('MISSING_MATCH', 'INCONCLUSIVE', expected='bundle actual snímky', actual=None,
                    reason='actual snímka nie je k dispozícii (zápas sa nenašiel)')
        return context.sorted()
    ref_fixture_id = nonempty_str(reference.get('fixture_id'))
    if ref_fixture_id and context.fixture_id and ref_fixture_id != context.fixture_id:
        context.add('MISSING_MATCH', 'FAIL', expected=ref_fixture_id, actual=context.fixture_id,
                    reason='referencia patrí inému zápasu – párovanie podľa ID nemá význam')
        return context.sorted()
    explicit_now = now is not None
    bundle_issues = context.bundle.get('issues') if isinstance(context.bundle.get('issues'), dict) else {}
    notes = [str(item) for item in _list(bundle_issues.get('notes'))[:5]]
    stale_reason = nonempty_str(bundle_issues.get('stale_reason'))
    if context.reference_at is not None and moment - context.reference_at > max_age:
        context.add('STALE', 'INCONCLUSIVE', field='reference', expected=f'≤ {max_age:g}s',
                    actual=round(moment - context.reference_at, 3),
                    reason=('importovaná referencia LOCAL_HAR nie je dôkaz aktuálnej ponuky'
                            if context.reference_source == 'LOCAL_HAR' else 'referencia je staršia než max_age_sec'),
                    raw={'notes': notes} if notes else None)
    if reference.get('stale') is True and not explicit_now:
        context.add('STALE', 'INCONCLUSIVE', field='reference', expected='referencia nie je označená ako stale',
                    actual=True, reason='referencia je označená stale – nie je dôkaz aktuálnej ponuky')
    age_stale = context.bundle_at is not None and moment - context.bundle_at > max_age
    flag_stale = context.bundle.get('stale') is True and not explicit_now
    if age_stale or flag_stale:
        reasons = []
        if flag_stale:
            reasons.append('actual snímka je označená stale=True (prerušené spojenie / nepotvrdená kontinuita)')
        if age_stale:
            reasons.append(f'actual snímka je staršia než max_age_sec ({max_age:g}s)'
                           + (' – historická snímka' if context.bundle.get('stale') else ''))
        if stale_reason:
            reasons.append(f'dôvod: {stale_reason}')
        context.add('STALE', 'INCONCLUSIVE', field='actual', expected=f'≤ {max_age:g}s a stale=False',
                    actual=round(moment - context.bundle_at, 3) if context.bundle_at is not None else True,
                    reason='; '.join(reasons), raw={'notes': notes} if notes else None)
    if context.reference_at is not None and context.reference_at - moment > tolerance:
        context.add('STALE', 'INCONCLUSIVE', field='reference', expected=f'≤ +{tolerance:g}s voči now',
                    actual=round(context.reference_at - moment, 3),
                    reason='čas referencie je v budúcnosti voči zvolenému now – nekonzistentné hodiny/čas snímky')
    if context.bundle_at is not None and context.bundle_at - moment > tolerance:
        context.add('STALE', 'INCONCLUSIVE', field='actual', expected=f'≤ +{tolerance:g}s voči now',
                    actual=round(context.bundle_at - moment, 3),
                    reason='čas actual snímky je v budúcnosti voči zvolenému now – nekonzistentné hodiny/čas snímky')
    _bundle_checks(context)
    if not context.complete:
        context.add('INCOMPLETE_SNAPSHOT', 'INCONCLUSIVE', field='actual', expected='úplný detail',
                    actual={'complete_detail': context.bundle.get('complete_detail'),
                            'detail_at': context.bundle.get('detail_at')},
                    reason='actual nemá úplný detail (overview) – chýbajúce trhy/výsledky sa nedajú rozhodnúť',
                    raw={'notes': notes} if notes else None)
    markets = [market for market in _list(context.bundle.get('markets')) if isinstance(market, dict)]
    idless = [market for market in markets if nonempty_str(market.get('id')) is None]
    if idless:
        context.add('PARSE_ERROR', 'FAIL', field='id', expected='trh s id', actual=len(idless),
                    reason='bundle obsahuje trh bez id – párovanie podľa ID nie je možné', raw=idless[:3])
    if not markets:
        if context.complete:
            state, delta = _time_state(context.bundle_at, context.reference_at, tolerance)
            status, reason = _verdict(state, delta, tolerance)
            context.add('MISSING_MATCH', status, expected=f'{len(ref_markets)} trhov v referencii', actual=0,
                        reason=reason, raw={'reference_markets': len(ref_markets)})
        return context.sorted()
    _fixture_checks(context, reference)
    _market_checks(context, reference, ref_markets)
    return context.sorted()


def _bundle_checks(context: _Context) -> None:
    bundle_issues = context.bundle.get('issues')
    if not isinstance(bundle_issues, dict):
        context.add('INCOMPLETE_SNAPSHOT', 'INCONCLUSIVE', field='issues', expected='issues parsera', actual=None,
                    reason='bundle nemá issues – chyby parsera sa nedajú vylúčiť')
        return
    parser = bundle_issues.get('parser')
    parser = parser if isinstance(parser, dict) else bundle_issues      # plochý tvar z contractu aj vnorený 'parser'
    names = ('invalid_markets', 'invalid_outcomes', 'invalid_odds', 'invalid_fixtures')
    counts = {name: parser.get(name) for name in names}
    notes = [str(item) for item in _list(bundle_issues.get('notes'))[:5]]
    if any(name not in parser for name in names):
        context.add('INCOMPLETE_SNAPSHOT', 'INCONCLUSIVE', field='issues', expected='počítadlá parser issues',
                    actual={'parser': counts, 'keys': sorted(str(key) for key in parser)[:12]},
                    reason='bundle nemá počítadlá parser issues – chyby parsera sa nedajú vylúčiť',
                    raw=notes or None)
    counters = {name: parser.get(name) for name in names
                if isinstance(parser.get(name), int) and not isinstance(parser.get(name), bool)
                and parser.get(name) > 0}
    if not counters:
        return
    evidence = {'counts': counts, 'display_types': parser.get('display_types'),
                'samples': [str(item) for item in _list(parser.get('samples'))[:5]], 'notes': notes}
    dropped = sorted(name for name in counters if name != 'invalid_odds')
    if dropped:
        context.add('PARSE_ERROR', 'FAIL', field=dropped[0], expected={name: 0 for name in names}, actual=counts,
                    reason='parser zahodil položky (' + ', '.join(f'{name}={counters[name]}' for name in dropped) + ')',
                    raw=evidence)
    if counters.get('invalid_odds'):
        context.add('PARSE_ERROR', 'INCONCLUSIVE', field='invalid_odds', expected={'invalid_odds': 0},
                    actual={'invalid_odds': counters['invalid_odds']},
                    reason='OPEN výsledky bez platnej ceny: surové odds zostávajú v raw_odds, engine ich drží ako None '
                           '(žiadna strata položiek)',
                    raw=evidence)


def _fixture_checks(context: _Context, reference: dict) -> None:
    ref_fixture = reference.get('fixture') if isinstance(reference.get('fixture'), dict) else None
    if not ref_fixture:
        return
    actual_fixture = context.fixture
    state, delta = _time_state(context.bundle_at, context.reference_at, context.tolerance)
    ref_name = ref_fixture.get('name')
    actual_name = actual_fixture.get('name')
    if isinstance(ref_name, str) and isinstance(actual_name, str) and clean_text(ref_name) != _text(actual_name):
        status, reason = _verdict(state, delta, context.tolerance)
        context.add('WRONG_MAPPING', status, field='fixture.name', expected=clean_text(ref_name), actual=actual_name,
                    reason=reason or 'názov zápasu sa nezhoduje s nezávislou referenciou',
                    raw={'reference': ref_name, 'actual': actual_name})
    ref_start = _number(ref_fixture.get('startDatetime')) if 'startDatetime' in ref_fixture else None
    if ref_start is None:
        ref_start = _number(ref_fixture.get('start_ms'))
    actual_start = _number(actual_fixture.get('start_ms'))
    if actual_start is None:
        actual_start = _number(actual_fixture.get('startDatetime'))
    if ref_start is not None and actual_start is not None and abs(ref_start - actual_start) > 1000:
        context.add('WRONG_MAPPING', 'INCONCLUSIVE', severity='info', field='startDatetime', expected=ref_start,
                    actual=actual_start, difference=abs(ref_start - actual_start),
                    reason='začiatok zápasu sa môže zmeniť (preloženie) – nedá sa rozhodnúť ako chyba parsera')
    ref_parts = [item for item in _list(ref_fixture.get('participants')) if isinstance(item, dict)]
    actual_parts = [item for item in _list(actual_fixture.get('participants')) if isinstance(item, dict)]
    if not ref_parts or not actual_parts:
        return
    ref_ids = {nonempty_str(item.get('id')) for item in ref_parts}
    if None not in ref_ids:
        actual_by_id = {nonempty_str(item.get('id')): item for item in actual_parts if nonempty_str(item.get('id'))}
        for item in ref_parts:
            participant_id = nonempty_str(item.get('id'))
            counterpart = actual_by_id.get(participant_id)
            if counterpart is None:
                context.add('WRONG_MAPPING', 'INCONCLUSIVE', field='participants', expected=participant_id,
                            actual='chýba', reason='účastník referencie nie je v actual fixture – orientácia sa nedá overiť',
                            raw={'reference': item})
                continue
            reference_type, actual_type = item.get('type'), counterpart.get('type')
            if reference_type is not None and actual_type is not None and reference_type != actual_type:
                context.add('WRONG_MAPPING', 'FAIL', field='participant.type', expected=item.get('type'),
                            actual=counterpart.get('type'),
                            reason=f'orientácia účastníka {participant_id} je v actual iná (identita sa nemení v čase)')
            if isinstance(item.get('name'), str) and isinstance(counterpart.get('name'), str) \
                    and clean_text(item['name']) != _text(counterpart['name']):
                status, reason = _verdict(state, delta, context.tolerance)
                context.add('WRONG_MAPPING', status, field='participant.name', expected=clean_text(item['name']),
                            actual=counterpart.get('name'), reason=reason or 'meno účastníka sa nezhoduje s referenciou')
        return
    actual_by_name: dict[str, dict] = {}
    for item in actual_parts:
        if isinstance(item.get('name'), str):
            actual_by_name.setdefault(clean_text(item['name']), item)
    for item in ref_parts:
        if not isinstance(item.get('name'), str):
            continue
        counterpart = actual_by_name.get(clean_text(item['name']))
        if counterpart is None:
            context.add('WRONG_MAPPING', 'INCONCLUSIVE', field='participants', expected=clean_text(item['name']),
                        actual='chýba', reason='účastník podľa presného mena nie je v actual fixture', raw={'reference': item})
        elif (item.get('type') is not None and counterpart.get('type') is not None
              and item.get('type') != counterpart.get('type')):
            context.add('WRONG_MAPPING', 'FAIL', field='participant.type', expected=item.get('type'),
                        actual=counterpart.get('type'),
                        reason='orientácia podľa presných mien: rovnaké meno má v actual inú stranu')


def _push_note(expected: float | None, actual: float | None) -> str | None:
    whole = [value for value in (expected, actual) if value is not None and float(value).is_integer()]
    if whole:
        return f'celá čiara {whole[0]:g} (push/refund) – normalizácia nesmie ticho meniť líniu'
    return None


def _market_summary(market: dict) -> dict:
    return {'id': market.get('id'), 'name': market.get('name'), 'marketTypeId': market.get('marketTypeId'),
            'kind': market.get('kind'), 'outcomes': len(_list(market.get('outcomes'))),
            'captured': _list(market.get('captured'))[:20]}


def _market_checks(context: _Context, reference: dict, ref_markets: list[dict]) -> None:
    actual_markets = [market for market in _list(context.bundle.get('markets')) if isinstance(market, dict)]
    actual_by_id: dict[str, dict] = {}
    duplicates: dict[str, list[dict]] = {}
    for market in actual_markets:
        market_id = nonempty_str(market.get('id'))
        if market_id is None:
            continue
        if market_id in actual_by_id:
            duplicates.setdefault(market_id, [actual_by_id[market_id]]).append(market)
        else:
            actual_by_id[market_id] = market
    for market_id in sorted(duplicates):
        context.add('DUPLICATE', 'FAIL', expected='jedno ID trhu', actual=f'{len(duplicates[market_id])}× {market_id}',
                    market_id=market_id, reason='dva trhy s rovnakým ID v actual bundle – nie je jasné, ktorý platí',
                    raw=duplicates[market_id][:2])
    owners: dict[str, list[str]] = {}
    for market in actual_markets:
        market_id = nonempty_str(market.get('id'))
        for outcome in _list(market.get('outcomes')):
            if isinstance(outcome, dict):
                outcome_id = nonempty_str(outcome.get('id'))
                if outcome_id is not None:
                    owners.setdefault(outcome_id, []).append(market_id)
    for outcome_id in sorted(owners):
        market_ids = owners[outcome_id]
        if len(market_ids) > 1:
            context.add('DUPLICATE', 'FAIL', expected='jedno ID výsledku v jednom trhu',
                        actual=f'{len(market_ids)}× v trhoch {market_ids[:5]}', market_id=market_ids[0],
                        outcome_id=outcome_id, reason='výsledok s rovnakým ID je vo viacerých trhoch actual bundle',
                        raw={'markets': market_ids[:5]})
    ref_by_id: dict[str, dict] = {}
    ref_duplicates: dict[str, list[dict]] = {}
    idless_reference: list[dict] = []
    for market in ref_markets:
        market_id = nonempty_str(market.get('id'))
        if market_id is None:
            idless_reference.append(market)
            continue
        if market_id in ref_by_id:
            ref_duplicates.setdefault(market_id, [ref_by_id[market_id]]).append(market)
        else:
            ref_by_id[market_id] = market
    for market_id in sorted(ref_duplicates):
        context.add('DUPLICATE', 'INCONCLUSIVE', field='reference', expected='jedno ID trhu',
                    actual=f'{len(ref_duplicates[market_id])}× {market_id}', market_id=market_id,
                    reason='referencia má duplicitné ID trhu – hodnoty sa nedajú rozhodnúť',
                    raw=ref_duplicates[market_id][:2])
    for market in idless_reference[:20]:
        context.add('MISSING_MARKET', 'INCONCLUSIVE', severity='info', field='id', expected='ID trhu v referencii',
                    actual=None,
                    reason='referencia nemá ID trhu – párovanie podľa ID (bez hádania názvov) nie je možné',
                    raw={'name': market.get('name'), 'outcomes': len(_list(market.get('outcomes'))) })
    for market_id in sorted(ref_by_id):
        market = ref_by_id[market_id]
        actual_market = actual_by_id.get(market_id)
        if actual_market is None:
            state, delta = _time_state(context.bundle_at, context.reference_at, context.tolerance)
            status, reason = _verdict(state, delta, context.tolerance, ambiguous=market_id in ref_duplicates,
                                      incomplete=not context.complete)
            context.add('MISSING_MARKET', status, market_id=market_id,
                        expected=f'trh v actual ({len(_list(market.get("outcomes")))} výsledkov)', actual='chýba',
                        reason=reason, raw={'reference': _market_summary(market)})
            continue
        if market_id in ref_duplicates:
            context.add('WRONG_MAPPING', 'INCONCLUSIVE', field='reference', market_id=market_id,
                        expected='jednoznačná referencia', actual=f'{len(ref_duplicates[market_id])}×',
                        reason='referencia má pre toto ID viac trhov – porovnanie hodnôt nie je jednoznačné')
            continue
        _compare_market(context, actual_market, market)
    for market_id in sorted(actual_by_id):
        if market_id in ref_by_id or market_id in ref_duplicates or market_id in duplicates:
            continue
        market = actual_by_id[market_id]
        context.add('MISSING_MARKET', 'INCONCLUSIVE', severity='info', field='id', market_id=market_id,
                    expected='trh v referencii', actual='chýba v referencii',
                    reason='referencia tento trh nezachytáva (iná vzorka/endpoint) – nedá sa overiť',
                    raw={'actual': {'source': market.get('source'), 'endpoint': market.get('endpoint'),
                                    'name': market.get('name'),
                                    'outcomes': len(_list(market.get('outcomes')))}})


_IDENTITY_FIELDS = (('marketTypeId', 'market_type_id', 'marketTypeId'),
                    ('syntheticGroupKey', 'synthetic_group_key', 'syntheticGroupKey'),
                    ('variant', 'variant', 'variant'))
_TIME_FIELDS = (('kind', 'kind', 'kind'), ('marketTypeNameClean', 'market_type_name', 'marketTypeName'))


def _compare_market(context: _Context, actual_market: dict, ref_market: dict) -> None:
    market_id = nonempty_str(ref_market.get('id')) or nonempty_str(actual_market.get('id'))
    market_at = _number(actual_market.get('received_at')) or context.bundle_at
    state, delta = _time_state(market_at, context.reference_at, context.tolerance)
    captured = _ref_captured(ref_market)
    known = (lambda key: _observed(ref_market, captured, key))
    display_only = _display_only(ref_market)
    reference_fixture = nonempty_str(ref_market.get('fixtureId'))
    actual_fixture = nonempty_str(actual_market.get('fixture_id'))
    if reference_fixture and reference_fixture != actual_fixture:
        context.add('WRONG_MAPPING', 'FAIL', field='fixtureId', market_id=market_id, expected=reference_fixture,
                    actual=actual_fixture, reason='trh referencie patrí inému zápasu než trh v actual')
    for ref_key, actual_key, field in _IDENTITY_FIELDS:
        if not known(ref_key):
            continue
        expected, value = ref_market.get(ref_key), actual_market.get(actual_key)
        if expected is None and value is None:
            continue
        if expected != value:
            context.add('WRONG_MAPPING', 'FAIL', field=field, market_id=market_id, expected=expected, actual=value,
                        reason=f'{field} definuje trh a nemení sa v čase – rozdiel je chyba mapovania')
    for ref_key, actual_key, field in _TIME_FIELDS:
        if not known(ref_key):
            continue
        expected, value = ref_market.get(ref_key), actual_market.get(actual_key)
        if expected is None and value is None:
            continue
        if expected != value:
            status, reason = _verdict(state, delta, context.tolerance)
            context.add('WRONG_MAPPING', status, field=field, market_id=market_id, expected=expected, actual=value,
                        reason=reason or f'{field} sa nezhoduje s nezávislou referenciou')
    if known('specifiers'):
        expected, value = ref_market.get('specifiers'), actual_market.get('specifiers')
        if not _same(expected, value):
            context.add('WRONG_MAPPING', 'FAIL', field='specifiers', market_id=market_id, expected=expected,
                        actual=value, reason='specifiers definujú trh – rozdiel je chyba mapovania',
                        raw={'reference': expected, 'actual': value})
    if known('name'):
        expected, value = _ref_name(ref_market), _text(actual_market.get('name'))
        if expected != value:
            status, reason = _verdict(state, delta, context.tolerance)
            if display_only:
                status, reason = 'INCONCLUSIVE', 'referencia nesie zobrazený DOM text, nie surové API meno'
            context.add('WRONG_MAPPING', status, field='name', market_id=market_id, expected=expected, actual=value,
                        reason=reason or 'názov trhu sa nezhoduje s referenciou',
                        raw={'reference': ref_market.get('name'), 'actual': actual_market.get('name')})
        if not display_only and 'nameClean' in ref_market:
            expected_raw, value_raw = _ref_raw_name(ref_market), _text(actual_market.get('raw_name'))
            if expected_raw != value_raw:
                status, reason = _verdict(state, delta, context.tolerance)
                context.add('WRONG_MAPPING', status, field='rawName', market_id=market_id, expected=expected_raw,
                            actual=value_raw, reason=reason or 'surové meno trhu sa nezhoduje s referenciou')
        expected_line = _number(ref_market.get('line'))
        if expected_line is None:
            expected_line = market_line(_ref_name(ref_market))
        value_line = _number((actual_market.get('params') or {}).get('line'))
        if expected_line != value_line:
            if display_only:
                status, reason = 'INCONCLUSIVE', _DOM_DERIVED_REASON
            else:
                status, reason = 'FAIL', (_push_note(expected_line, value_line)
                                          or 'čiara trhu sa nezhoduje s referenciou')
            context.add('WRONG_MAPPING', status, field='line', market_id=market_id, expected=expected_line,
                        actual=value_line,
                        difference=None if None in (expected_line, value_line) else abs(expected_line - value_line),
                        reason=reason,
                        raw={'reference': {'name': ref_market.get('name'), 'line': expected_line},
                             'actual': {'name': actual_market.get('name'), 'params': actual_market.get('params')}})
    _outcome_checks(context, actual_market, ref_market, market_id, state, delta, context.tolerance, display_only)


def _outcome_checks(context: _Context, actual_market: dict, ref_market: dict, market_id: str | None,
                    state: str, delta: float | None, tolerance: float, display_only: bool) -> None:
    ref_outcomes = [item for item in _list(ref_market.get('outcomes')) if isinstance(item, dict)]
    actual_outcomes = [item for item in _list(actual_market.get('outcomes')) if isinstance(item, dict)]
    actual_by_id: dict[str, dict] = {}
    for outcome in actual_outcomes:
        outcome_id = nonempty_str(outcome.get('id'))
        if outcome_id is None:
            context.add('PARSE_ERROR', 'FAIL', field='outcome.id', market_id=market_id, expected='výsledok s id',
                        actual=None, reason='bundle obsahuje výsledok bez id – párovanie podľa ID nie je možné',
                        raw=outcome)
            continue
        if outcome_id in actual_by_id:
            context.add('DUPLICATE', 'FAIL', field='outcome.id', market_id=market_id, outcome_id=outcome_id,
                        expected='jedno ID výsledku v trhu', actual='viac výskytov',
                        reason='duplicitné ID výsledku v jednom trhu')
            continue
        actual_by_id[outcome_id] = outcome
    ref_by_id: dict[str, dict] = {}
    ref_duplicates: set[str] = set()
    for outcome in ref_outcomes:
        outcome_id = nonempty_str(outcome.get('id'))
        if outcome_id is None:
            context.add('MISSING_OUTCOME', 'INCONCLUSIVE', severity='info', field='id', market_id=market_id,
                        expected='ID výsledku v referencii', actual=None,
                        reason='referencia nemá ID výsledku – párovanie podľa ID (bez hádania názvov) nie je možné',
                        raw={'name': outcome.get('name'), 'odds': outcome.get('odds')})
            continue
        if outcome_id in ref_by_id:
            ref_duplicates.add(outcome_id)
            continue
        ref_by_id[outcome_id] = outcome
    for outcome_id in sorted(ref_duplicates):
        context.add('DUPLICATE', 'INCONCLUSIVE', field='reference.outcome', market_id=market_id,
                    outcome_id=outcome_id, expected='jedno ID výsledku', actual='viac výskytov',
                    reason='referencia má duplicitné ID výsledku – hodnoty sa nedajú rozhodnúť')
    for outcome_id in sorted(ref_by_id):
        reference = ref_by_id[outcome_id]
        actual = actual_by_id.get(outcome_id)
        if actual is None:
            status, reason = _verdict(state, delta, tolerance, ambiguous=outcome_id in ref_duplicates,
                                      incomplete=not context.complete)
            context.add('MISSING_OUTCOME', status, market_id=market_id, outcome_id=outcome_id,
                        expected={'name': reference.get('name'), 'odds': reference.get('odds')}, actual='chýba',
                        reason=reason, raw={'reference': reference})
            continue
        if outcome_id in ref_duplicates:
            context.add('WRONG_MAPPING', 'INCONCLUSIVE', field='reference.outcome', market_id=market_id,
                        outcome_id=outcome_id, expected='jednoznačná referencia', actual='viac výskytov',
                        reason='referencia má pre toto ID výsledku viac záznamov – porovnanie nie je jednoznačné')
            continue
        _compare_outcome(context, actual, reference, market_id, outcome_id, state, delta, tolerance, display_only)
    for outcome_id in sorted(actual_by_id):
        if outcome_id in ref_by_id or outcome_id in ref_duplicates:
            continue
        outcome = actual_by_id[outcome_id]
        context.add('MISSING_OUTCOME', 'INCONCLUSIVE', severity='info', field='id', market_id=market_id,
                    outcome_id=outcome_id, expected='výsledok v referencii', actual='chýba v referencii',
                    reason='referencia tento výsledok nezachytáva – nedá sa overiť',
                    raw={'actual': {'name': outcome.get('name'), 'odds': outcome.get('odds'),
                                    'display_type': outcome.get('display_type')}})


def _compare_outcome(context: _Context, actual: dict, reference: dict, market_id: str | None, outcome_id: str,
                     state: str, delta: float | None, tolerance: float, display_only: bool) -> None:
    captured = _ref_captured(reference)
    known = (lambda key: _observed(reference, captured, key))
    if known('odds'):
        expected, expected_raw = _ref_odds(reference)
        value = _number(actual.get('odds'))
        if expected != value:
            same_raw = _same(expected_raw, actual.get('raw_odds'))
            if same_raw and value is None:
                status, reason = 'FAIL', ('surové odds v actual sú rovnaké ako v referencii, ale normalizovaná cena je None '
                                          '– parser stratil platný kurz')
            elif same_raw:
                status, reason = 'FAIL', 'surové odds sú rovnaké ako v referencii – rozdiel vznikol v parseri'
            else:
                status, reason = _verdict(state, delta, tolerance)
                reason = reason or 'kurz sa nezhoduje s nezávislou referenciou'
            context.add('WRONG_ODDS', status, market_id=market_id, outcome_id=outcome_id, expected=expected,
                        actual=value, difference=None if None in (expected, value) else abs(expected - value),
                        reason=reason,
                        raw={'reference': {'odds': expected_raw, 'oddsValue': expected},
                             'actual': {'odds': actual.get('odds'), 'raw_odds': actual.get('raw_odds')}})
    if known('displayType'):
        expected, value = nonempty_str(reference.get('displayType')), nonempty_str(actual.get('display_type'))
        if expected != value:
            status, reason = _verdict(state, delta, tolerance)
            context.add('WRONG_STATUS', status, market_id=market_id, outcome_id=outcome_id, expected=expected,
                        actual=value, reason=reason or 'status výsledku sa nezhoduje s referenciou',
                        raw={'reference': {'displayType': reference.get('displayType')},
                             'actual': {'display_type': actual.get('display_type')}})
    if known('longName'):
        expected, value = _ref_long_name(reference), actual.get('long_name')
        if expected != value:
            status, reason = _verdict(state, delta, tolerance)
            context.add('WRONG_MAPPING', status, field='outcome.longName', market_id=market_id,
                        outcome_id=outcome_id, expected=expected, actual=value,
                        reason=reason or 'longName sa nezhoduje s referenciou')
    if known('name'):
        expected, value = _ref_name(reference), _text(actual.get('name'))
        if expected != value:
            status, reason = ('INCONCLUSIVE', 'referencia nesie zobrazený DOM text, nie surové API meno') \
                if display_only else _verdict(state, delta, tolerance)
            context.add('WRONG_MAPPING', status, field='outcome.name', market_id=market_id, outcome_id=outcome_id,
                        expected=expected, actual=value, reason=reason or 'názov výsledku sa nezhoduje s referenciou',
                        raw={'reference': reference.get('name'), 'actual': actual.get('name')})
        if not display_only and 'nameClean' in reference:
            expected_raw, value_raw = _ref_raw_name(reference), _text(actual.get('raw_name'))
            if expected_raw != value_raw:
                status, reason = _verdict(state, delta, tolerance)
                context.add('WRONG_MAPPING', status, field='outcome.rawName', market_id=market_id,
                            outcome_id=outcome_id, expected=expected_raw, actual=value_raw,
                            reason=reason or 'surové meno výsledku sa nezhoduje s referenciou')
        expected_line = _number(reference.get('line'))
        if expected_line is None:
            expected_line = outcome_line(_ref_name(reference))
        value_line = _number((actual.get('params') or {}).get('line'))
        if expected_line != value_line:
            if display_only:
                status, reason = 'INCONCLUSIVE', _DOM_DERIVED_REASON
            else:
                status, reason = 'FAIL', (_push_note(expected_line, value_line)
                                          or 'čiara výsledku sa nezhoduje s referenciou')
            context.add('WRONG_MAPPING', status, field='outcome.line', market_id=market_id, outcome_id=outcome_id,
                        expected=expected_line, actual=value_line,
                        difference=None if None in (expected_line, value_line) else abs(expected_line - value_line),
                        reason=reason)
        expected_handicap = _number(reference.get('handicap'))
        if expected_handicap is None:
            expected_handicap = outcome_handicap(_ref_name(reference))
        value_handicap = _number((actual.get('params') or {}).get('handicap'))
        if expected_handicap != value_handicap:
            if display_only:
                status, reason = 'INCONCLUSIVE', _DOM_DERIVED_REASON
            else:
                status, reason = 'FAIL', (_push_note(expected_handicap, value_handicap)
                                          or 'handicap výsledku sa nezhoduje')
            context.add('WRONG_MAPPING', status, field='outcome.handicap', market_id=market_id,
                        outcome_id=outcome_id, expected=expected_handicap, actual=value_handicap,
                        difference=None if None in (expected_handicap, value_handicap)
                        else abs(expected_handicap - value_handicap),
                        reason=reason)
    if known('marketId'):
        expected, value = nonempty_str(reference.get('marketId')), nonempty_str(actual.get('market_id'))
        if expected is None:
            # Surové marketId referencie je null/prázdne: parser Fortuny má zdokumentovaný fallback na obaľujúci
            # trh (parse.parse_outcome), takže actual smie niesť práve ID tohto trhu – iné ID je chyba mapovania.
            if value != market_id:
                context.add('WRONG_MAPPING', 'FAIL', field='outcome.marketId', market_id=market_id,
                            outcome_id=outcome_id, expected=None, actual=value,
                            reason='referencia nemá explicitné marketId výsledku – actual musí použiť obaľujúci trh '
                                   '(zdokumentovaný fallback parsera), nie iné ID')
        elif expected != value:
            context.add('WRONG_MAPPING', 'FAIL', field='outcome.marketId', market_id=market_id,
                        outcome_id=outcome_id, expected=expected, actual=value,
                        reason='výsledok je priradený inému trhu než hovorí referencia (surové marketId)')
    if known('optionTypeId'):
        expected, value = nonempty_str(reference.get('optionTypeId')), nonempty_str(actual.get('option_type_id'))
        if expected != value:
            context.add('WRONG_MAPPING', 'FAIL', field='outcome.optionTypeId', market_id=market_id,
                        outcome_id=outcome_id, expected=expected, actual=value,
                        reason='optionTypeId sa pre rovnaký výsledok nemení – rozdiel je chyba mapovania')
    if known('specifiers'):
        expected, value = reference.get('specifiers'), actual.get('specifiers')
        if not _same(expected, value):
            context.add('WRONG_MAPPING', 'FAIL', field='outcome.specifiers', market_id=market_id,
                        outcome_id=outcome_id, expected=expected, actual=value,
                        reason='specifiers výsledku definujú trh – rozdiel je chyba mapovania')

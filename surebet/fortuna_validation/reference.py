"""Nezávislá surová projekcia referencií Fortuny.

Tento modul NIKDY nevolá parser ani model scrapera (``surebet.fortuna.parse``/``model``);
surové odpovede REST/HAR premieta vlastnými pravidlami, aby porovnanie odhalilo chyby
scrapera namiesto toho, aby ich zopakovalo. Textové normalizácie (NBSP/medzery, číslo
kurzu) sú tu znovu implementované ako zdokumentovaná špecifikácia formátu Fortuny.

Zdroje referencie:
    WEB_UI            – DOM zachytený prehliadačom (browser_compare), dôkaz o zobrazení
    INDEPENDENT_REST  – priamy nezávislý REST fetch počas LIVE behu
    BROWSER_REST      – tá istá natívna REST odpoveď vs parser; NIE je nový fetch ani WEB_UI
    LOCAL_HAR         – importovaný lokálny HAR; NIE je dôkaz aktuálnej ponuky
    MANUAL            – ručný import bez overeného pôvodu (nikdy sa neoznačí ako WEB_UI)
"""
from __future__ import annotations

import base64
import json
import math
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REFERENCE_SOURCES = ('WEB_UI', 'INDEPENDENT_REST', 'BROWSER_REST', 'LOCAL_HAR', 'MANUAL')
SNAPSHOT_KEYS = ('fixture_id', 'source', 'captured_at', 'fixture', 'markets', 'errors')
CANONICAL_MARKET_KEYS = ('id', 'fixtureId', 'marketTypeId', 'marketTypeName', 'marketTypeNameClean', 'name',
                         'nameClean', 'kind', 'variant', 'specifiers', 'syntheticGroupKey', 'overview', 'order',
                         'line', 'outcomes', 'captured', 'extra')
CANONICAL_OUTCOME_KEYS = ('id', 'marketId', 'name', 'nameClean', 'longName', 'longNameClean', 'odds', 'oddsValue',
                          'previousOdds', 'displayType', 'optionTypeId', 'specifiers', 'rowOrder', 'columnOrder',
                          'badges', 'line', 'handicap', 'captured', 'extra')

MAX_DEPTH = 48
MAX_ITEMS = 500000
MAX_STRING = 50000
MAX_ERRORS = 50
REMOVED = '<removed>'

RAW_MARKET_KEYS = frozenset({'id', 'fixtureId', 'marketTypeId', 'marketTypeName', 'marketTypeDesc', 'chips',
                             'tournamentStageIds', 'kind', 'variant', 'specifiers', 'order', 'supportGroup',
                             'supportGroupEx', 'syntheticGroupKey', 'stakeSplit', 'orderByFirstOdds', 'overview',
                             'outcomes', 'features'})
RAW_OUTCOME_KEYS = frozenset({'id', 'marketId', 'name', 'longName', 'odds', 'previousOdds', 'order', 'displayType',
                              'specifiers', 'badges', 'optionTypeId'})
_DERIVED_MARKET_KEYS = frozenset({'nameClean', 'marketTypeNameClean', 'line', 'captured', 'extra'})
_DERIVED_OUTCOME_KEYS = frozenset({'nameClean', 'longNameClean', 'oddsValue', 'line', 'handicap', 'rowOrder',
                                   'columnOrder', 'captured', 'extra'})

# Zdokumentovaná gramatika názvov Fortuny (rovnaké vzory ako v scrapery, ale nezávislá kópia).
_WS = re.compile(r'\s+')
_NUM = r'[+-]?\d+(?:[.,]\d+)?'
_TRAIL = re.compile(rf'({_NUM})\s*$')
_OVER_UNDER = re.compile(rf'^(Viac|Menej) ako ({_NUM})$', re.I)
_SIDE_HCP = re.compile(rf'^(1|2|X|0)\s*\(?\s*([+-]\d+(?:[.,]\d+)?)\s*\)?$')
_RESULT_TOTAL = re.compile(rf'^(1|2|X|0)\s*/\s*([+-])\s*({_NUM})$')

_SENSITIVE_KEYS = frozenset({
    'cookie', 'cookies', 'setcookie', 'setcookies', 'authorization', 'auth', 'proxyauthorization', 'token', 'tokens',
    'accesstoken', 'refreshtoken', 'idtoken', 'bearertoken', 'authtoken', 'apitoken', 'jsessionid', 'sessionid',
    'session', 'sid', 'password', 'passwd', 'pwd', 'secret', 'clientsecret', 'apikey', 'apikeyid', 'xapikey',
    'csrftoken', 'csrf', 'xsrf', 'jwt', 'signature', 'sig', 'credential', 'credentials', 'privatekey',
    'username', 'user', 'username', 'email', 'phone', 'telegramtoken', 'webhook', 'webhooktoken',
    'chatid', 'requestheaders',
})
_SENSITIVE_QUERY = frozenset({'token', 'access_token', 'refresh_token', 'id_token', 'apikey', 'api_key', 'key', 'auth',
                              'authorization', 'signature', 'sig', 'password', 'jsessionid', 'session', 'sessionid',
                              'user', 'username', 'email', 'secret', 'code'})
_URL = re.compile(r'^(?:https?|wss?)://', re.I)
_TOKEN_SHAPES = ((re.compile(r'(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{4,}'), REMOVED),
                 (re.compile(r'\b[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b'), REMOVED),
                 (re.compile(r'(?i)user-name:[0-9a-f-]{36}'), REMOVED),
                 (re.compile(r'(?i)\b(token|access_token|refresh_token|id_token|apikey|api_key|apikeyid|password|'
                             r'passwd|secret|authorization|cookie|set-cookie|jsessionid|sessionid|session|signature|'
                             r'sig)=([^\s&;,"\']+)'), r'\1=' + REMOVED))

# Serializované tvary citlivých párov v textoch (repr z Issues.note, JSON v hlavičkách/chybách).
_SERIALIZED_KEY = r'[A-Za-z0-9_.\-]{2,64}'
_SERIALIZED_QUOTED = r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\''
_SERIALIZED_VALUE = rf'{_SERIALIZED_QUOTED}|[^,;}}\]>\s]+'
_SERIALIZED_PAIRS = (
    # {'token': 'SECRET'}, {"Cookie": "session=SECRET"} aj escapované \"token\": \"SECRET\"
    re.compile(rf'(?P<kq>\\?["\'])(?P<key>{_SERIALIZED_KEY})(?P=kq)(?P<sep>\s*[:=]\s*)(?P<value>{_SERIALIZED_VALUE})'),
    # token='SECRET' / token="SECRET" (nekvótovaný kľúč, hodnota v úvodzovkách)
    re.compile(rf'\b(?P<key>{_SERIALIZED_KEY})(?P<sep>\s*=\s*)(?P<value>{_SERIALIZED_QUOTED})'),
)


def _redact_serialized_pairs(text: str) -> str:
    """Rediguje citlivé páry kľúč/hodnota zapísané v texte ako repr/JSON; kľúč a tvar hodnoty zostávajú."""
    def replace(match: re.Match) -> str:
        key = re.sub(r'[^a-z0-9]', '', match.group('key').lower())
        if key not in _SENSITIVE_KEYS:
            return match.group(0)
        value = match.group('value')
        quote = value[0] if value[:1] in ('"', "'") else ''
        key_quote = match.groupdict().get('kq') or ''
        return f'{key_quote}{match.group("key")}{key_quote}{match.group("sep")}{quote}{REMOVED}{quote}'

    for pattern in _SERIALIZED_PAIRS:
        text = pattern.sub(replace, text)
    return text


def _plain_string(value: str, limit: int) -> str:
    text = value if len(value) <= limit else value[:limit] + '<…>'
    if _URL.match(text):
        text = _sanitize_url(text)
    for pattern, replacement in _TOKEN_SHAPES:
        text = pattern.sub(replacement, text)
    text = _redact_serialized_pairs(text)
    return text if len(text) <= limit + 3 else text[:limit] + '<…>'


def _sanitize_url(text: str) -> str:
    parts = urlsplit(text)
    query = parse_qsl(parts.query, keep_blank_values=True)
    pairs = [(name, REMOVED if name.lower() in _SENSITIVE_QUERY else value) for name, value in query]
    netloc = parts.netloc
    if parts.username or parts.password:
        host = parts.hostname or ''
        netloc = host + (f':{parts.port}' if parts.port else '')
    if pairs == query and netloc == parts.netloc:
        return text
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(pairs, doseq=True), parts.fragment))


def _json_scalar(value: Any, limit: int) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return _plain_string(value, limit) if isinstance(value, str) else value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, bytes):
        return _plain_string(value.decode('utf-8', errors='replace'), limit)
    return _plain_string(str(value), limit)


def sanitize(value: Any, *, max_depth: int = MAX_DEPTH, max_items: int = MAX_ITEMS,
             max_string: int = MAX_STRING) -> Any:
    """Rekurzívna kópia bez citlivých kľúčov/hodnôt a s citlivými query parametrami.

    Vstup sa nikdy nemenení; výsledok je JSON-safe (non-finite float -> None, bytes -> text,
    tuple/set -> list, cudzie objekty -> text) a ohraničený (hĺbka, počet položiek, dĺžka
    reťazcov). Používa sa na surové dôkazy v issues, na uložené referencie aj na HAR import.
    """
    return _sanitize(value, 0, max_depth=min(int(max_depth), MAX_DEPTH), max_items=max(1, int(max_items)),
                     max_string=max(1, int(max_string)))


def _sanitize(value: Any, depth: int, *, max_depth: int, max_items: int, max_string: int) -> Any:
    if depth >= max_depth:
        return '<max-depth>'
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items:
                out['__truncated__'] = len(value) - max_items
                break
            name = key if isinstance(key, str) else str(key)
            if re.sub(r'[^a-z0-9]', '', name.lower()) in _SENSITIVE_KEYS:
                out[name] = REMOVED
            else:
                out[name] = _sanitize(item, depth + 1, max_depth=max_depth, max_items=max_items,
                                      max_string=max_string)
        return out
    if isinstance(value, (list, tuple)):
        items = list(value)
        out = [_sanitize(item, depth + 1, max_depth=max_depth, max_items=max_items, max_string=max_string)
               for item in items[:max_items]]
        if len(items) > max_items:
            out.append(f'<{len(items) - max_items} more items skipped>')
        return out
    if isinstance(value, (set, frozenset)):
        items = [_json_scalar(item, max_string) for item in value]
        return sorted(items, key=repr)[:max_items]
    return _json_scalar(value, max_string)


def _clean(text: Any) -> str:
    """NBSP a viacnásobné medzery -> jedna medzera, strip (zdokumentované správanie scrapera)."""
    if text is None:
        return ''
    value = str(text)
    cleaned = _WS.sub(' ', value.replace('\xa0', ' ')).strip()
    return value if cleaned == value else cleaned


def clean_text(value: Any) -> str | None:
    """Očistený text pre reťazec, inak None (prítomnosť/neznámosť sa nemení)."""
    return _clean(value) if isinstance(value, str) else None


def nonempty_str(value: Any) -> str | None:
    """Neprázdny reťazec, inak None (rovnaká sémantika ako `_str`/`_pooled` scrapera)."""
    return value if isinstance(value, str) and value else None


def int_value(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def text_number(value: Any) -> float | None:
    """Číslo z textu ('5.5' aj '5,5'), inak None (rovnaká sémantika ako `number`)."""
    try:
        return float(str(value).replace(',', '.'))
    except (TypeError, ValueError):
        return None


def odds_value(value: Any) -> float | None:
    """Platný kurz > 1.0, inak None (bool/nečíslo/<= 1.0 = žiadna cena; rovnaká sémantika ako `parse_odds`)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 1.0 else None


def market_line(name: Any) -> float | None:
    """Čiara na konci názvu trhu ('... 5.5'), inak None."""
    if not isinstance(name, str):
        return None
    match = _TRAIL.search(name)
    return text_number(match.group(1)) if match else None


def outcome_line(name: Any) -> float | None:
    """Čiara výsledku over/under alebo výsledku s čiarkou ('Viac ako 5.5', '1/+2.5'), inak None."""
    if not isinstance(name, str):
        return None
    if match := _OVER_UNDER.match(name):
        return text_number(match.group(2))
    if match := _RESULT_TOTAL.match(name):
        return text_number(match.group(3))
    return None


def outcome_handicap(name: Any) -> float | None:
    """Handicap zo stranového názvu ('1 (-1.5)'), inak None."""
    if not isinstance(name, str):
        return None
    match = _SIDE_HCP.match(name)
    return text_number(match.group(2)) if match else None


def _json_value(value: Any, depth: int = 0) -> Any:
    """JSON-normalizovaná hodnota (tuple/set -> list, cudzie objekty -> text), bez maskovania."""
    if depth > 24:
        return '<max-depth>'
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='replace')
    if isinstance(value, (list, tuple)):
        return [_json_value(item, depth + 1) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_json_value(item, depth + 1) for item in value), key=repr)
    if isinstance(value, dict):
        return {(key if isinstance(key, str) else str(key)): _json_value(item, depth + 1)
                for key, item in value.items()}
    return str(value)


def _captured_keys(raw: dict, derived: frozenset) -> list[str]:
    stored = raw.get('captured')
    if isinstance(stored, list):
        return sorted({str(key) for key in stored})
    return sorted({str(key) for key in raw if key not in derived})


def _timestamp(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError('captured_at: očakávam číslo sekúnd alebo None')
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('captured_at: musí byť konečné číslo')
    return number


def _error(kind: str, detail: str, raw: Any = None) -> dict:
    return {'kind': kind, 'detail': detail, 'raw': sanitize(raw, max_depth=6, max_items=30, max_string=300)}


def _bounded_errors(errors: list) -> list:
    out = []
    for item in errors:
        if len(out) >= MAX_ERRORS:
            out.append(_error('truncated', f'ďalších {len(errors) - MAX_ERRORS} chýb vynechaných', None))
            break
        if isinstance(item, dict):
            out.append({'kind': str(item.get('kind') or 'error'), 'detail': str(item.get('detail') or ''),
                        'raw': sanitize(item.get('raw'), max_depth=6, max_items=30, max_string=300)})
        else:
            out.append(_error('error', str(item), None))
    return out


def canonical_outcome(raw: Any, market_id: str | None = None, errors: list | None = None) -> dict:
    """Surový výsledok -> kanonický záznam (raw kľúče + lokálne odvodené hodnoty)."""
    raw = raw if isinstance(raw, dict) else {}
    name = raw.get('name') if isinstance(raw.get('name'), str) else None
    long_name = raw.get('longName') if isinstance(raw.get('longName'), str) else None
    cleaned_name = _clean(name) if name is not None else ''
    cleaned_long = _clean(long_name) if long_name is not None else None
    own_market = nonempty_str(raw.get('marketId'))
    order = raw.get('order') if isinstance(raw.get('order'), dict) else {}
    row = order['rowOrder'] if 'rowOrder' in order else raw.get('rowOrder')
    column = order['columnOrder'] if 'columnOrder' in order else raw.get('columnOrder')
    canonical_shape = isinstance(raw.get('captured'), list) and 'nameClean' in raw
    unknown = dict(raw.get('extra') or {}) if canonical_shape and isinstance(raw.get('extra'), dict) else \
        {key: value for key, value in raw.items() if key not in RAW_OUTCOME_KEYS and key not in _DERIVED_OUTCOME_KEYS}
    outcome_id = nonempty_str(raw.get('id'))
    if outcome_id is None and errors is not None:
        errors.append(_error('missing_id', 'výsledok bez použiteľného id – nedá sa párovať podľa ID',
                             {'marketId': market_id, 'name': name}))
    return {'id': outcome_id, 'marketId': own_market or None, 'name': name, 'nameClean': cleaned_name,
            'longName': long_name, 'longNameClean': cleaned_long, 'odds': _json_value(raw.get('odds')),
            'oddsValue': odds_value(raw.get('odds')), 'previousOdds': _json_value(raw.get('previousOdds')),
            'displayType': nonempty_str(raw.get('displayType')), 'optionTypeId': nonempty_str(raw.get('optionTypeId')),
            'specifiers': _json_value(raw.get('specifiers')), 'rowOrder': int_value(row),
            'columnOrder': int_value(column),
            'badges': _json_value(raw.get('badges')) or [], 'line': outcome_line(cleaned_name),
            'handicap': outcome_handicap(cleaned_name), 'captured': _captured_keys(raw, _DERIVED_OUTCOME_KEYS),
            'extra': sanitize(unknown)}


def canonical_market(raw: Any, errors: list | None = None) -> dict:
    """Surový trh -> kanonický záznam; nikdy nedopĺňa chýbajúce ID ani metadáta."""
    raw = raw if isinstance(raw, dict) else {}
    name = raw.get('name') if isinstance(raw.get('name'), str) else None
    type_name = raw.get('marketTypeName') if isinstance(raw.get('marketTypeName'), str) else None
    cleaned_name = _clean(name) if name is not None else ''
    canonical_shape = isinstance(raw.get('captured'), list) and 'nameClean' in raw
    unknown = dict(raw.get('extra') or {}) if canonical_shape and isinstance(raw.get('extra'), dict) else \
        {key: value for key, value in raw.items() if key not in RAW_MARKET_KEYS and key not in _DERIVED_MARKET_KEYS}
    market_id = nonempty_str(raw.get('id'))
    markets_errors = errors if errors is not None else []
    if market_id is None:
        markets_errors.append(_error('missing_id', 'trh bez použiteľného id – nedá sa párať podľa ID',
                                     {'fixtureId': raw.get('fixtureId'), 'name': name}))
    outcomes = []
    items = raw.get('outcomes')
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                markets_errors.append(_error('invalid_item', 'výsledok nie je objekt', item))
                continue
            outcomes.append(canonical_outcome(item, market_id, markets_errors))
    elif items is None:
        # Neznáma kolekcia (chýbajúce/None) != pozorovaná prázdnota: explicitný [] zostáva platný.
        markets_errors.append(_error('missing_outcomes', 'trh referencie nemá zoznam outcomes – neznámy stav '
                                     '(chýbajúce/None ≠ prázdne)', {'marketId': market_id}))
    else:
        markets_errors.append(_error('invalid_item', 'zoznam outcomes nie je list', {'marketId': market_id}))
    return {'id': market_id, 'fixtureId': nonempty_str(raw.get('fixtureId')),
            'marketTypeId': nonempty_str(raw.get('marketTypeId')), 'marketTypeName': type_name,
            'marketTypeNameClean': clean_text(type_name), 'name': name, 'nameClean': cleaned_name,
            'kind': nonempty_str(raw.get('kind')), 'variant': nonempty_str(raw.get('variant')),
            'specifiers': _json_value(raw.get('specifiers')), 'syntheticGroupKey': nonempty_str(raw.get('syntheticGroupKey')),
            'overview': raw.get('overview') if isinstance(raw.get('overview'), bool) else None,
            'order': int_value(raw.get('order')), 'line': market_line(cleaned_name), 'outcomes': outcomes,
            'captured': _captured_keys(raw, _DERIVED_MARKET_KEYS), 'extra': sanitize(unknown)}


def _select_mapping(value: dict, fixture_id: str, errors: list) -> list | None:
    items = value.get(fixture_id)
    if isinstance(items, list):
        return items
    errors.append(_error('fixture_not_in_mapping', f'referencia neobsahuje fixture {fixture_id}; kľúče: '
                         + ', '.join(sorted(str(key) for key in value)[:10]), None))
    return None


def _raw_items(raw: Any, fixture_id: str, errors: list) -> tuple[list | None, dict | None]:
    """Vráti (zoznam surových trhov, fixture z obálky). Podporuje list, obálku, mapping a HAR."""
    if isinstance(raw, list):
        return raw, None
    if isinstance(raw, dict):
        if isinstance(raw.get('log'), dict) and isinstance(raw['log'].get('entries'), list):
            try:
                body, _captured, fixture = _har_candidate(raw, fixture_id)
            except ValueError as exc:
                errors.append(_error('har_ambiguous', str(exc), None))
                return None, None
            return _raw_items(body, fixture_id, errors)[0], fixture
        if 'markets' in raw:
            body = raw.get('markets')
            fixture = raw.get('fixture') if isinstance(raw.get('fixture'), dict) else None
            if isinstance(body, list):
                return body, fixture
            if isinstance(body, dict):
                return _select_mapping(body, fixture_id, errors), fixture
            errors.append(_error('unknown_shape', "'markets' nie je list ani objekt s trhmi", None))
            return None, fixture
        if raw and all(isinstance(value, list) for value in raw.values()):
            return _select_mapping(raw, fixture_id, errors), None
        if 'outcomes' in raw:
            return [raw], None
        errors.append(_error('unknown_shape', 'surové dáta nemajú zoznam trhov ani obálku', None))
        return None, None
    if raw is None:
        errors.append(_error('missing_raw', 'surové dáta referencie chýbajú', None))
        return None, None
    errors.append(_error('invalid_raw', f'surové dáta nemajú podporovaný tvar ({type(raw).__name__})', None))
    return None, None


def _iso_seconds(text: str) -> float:
    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError(f'HAR: nečitateľný čas {text!r}') from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _response_body(entry: dict) -> Any:
    content = entry.get('response', {}).get('content') if isinstance(entry.get('response'), dict) else None
    text = content.get('text') if isinstance(content, dict) else None
    if not isinstance(text, str) or not text:
        return None
    if content.get('encoding') == 'base64':
        try:
            text = base64.b64decode(text).decode('utf-8')
        except (ValueError, UnicodeDecodeError):
            return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _body_mentions(body: Any, fixture_id: str) -> bool:
    if isinstance(body, list):
        return any(isinstance(item, dict) and item.get('fixtureId') == fixture_id for item in body)
    if isinstance(body, dict):
        if fixture_id in body and isinstance(body[fixture_id], list):
            return True
        fixture = body.get('fixture') if isinstance(body.get('fixture'), dict) else None
        if fixture is not None and fixture.get('id') == fixture_id:
            return True
        markets = body.get('markets')
        return _body_mentions(markets, fixture_id) if markets is not None else False
    return False


def _har_candidate(value: dict, fixture_id: str) -> tuple[Any, float, dict | None]:
    """Jediná jednoznačná odpoveď HAR pre fixture; inak ValueError (nič sa nevymýšľa)."""
    found = []
    for entry in value['log']['entries']:
        if not isinstance(entry, dict) or (entry.get('response') or {}).get('status') != 200:
            continue
        body = _response_body(entry)
        if body is None or not _body_mentions(body, fixture_id):
            continue
        started = entry.get('startedDateTime')
        if not isinstance(started, str) or not started:
            raise ValueError('HAR: záznam pre fixture nemá startedDateTime – čas sa nedá zachovať')
        captured = _iso_seconds(started)
        elapsed = entry.get('time')
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and math.isfinite(elapsed):
            captured += elapsed / 1000.0
        fixture = None
        if isinstance(body, dict) and isinstance(body.get('fixture'), dict):
            fixture = body['fixture']
        found.append((body, round(captured, 3), fixture))
    if not found:
        raise ValueError(f'HAR: žiadna odpoveď so stavom 200 pre fixture {fixture_id}')
    if len(found) > 1:
        raise ValueError(f'HAR: {len(found)} odpovedí pre fixture {fixture_id} – import je nejednoznačný')
    return found[0]


def reference_snapshot(raw: Any, source: str, captured_at: Any, fixture_id: str, fixture: dict | None = None) -> dict:
    """Nezávislá projekcia surových dát na porovnanie podľa ID.

    `raw` je surová odpoveď (list trhov, mapping fixture -> trhy, obálka s 'markets', HAR log)
    alebo už kanonické trhy tohto modulu. `source` musí byť z REFERENCE_SOURCES.
    """
    if not isinstance(source, str) or source not in REFERENCE_SOURCES:
        raise ValueError(f'source: očakávam jeden z {REFERENCE_SOURCES}')
    if not isinstance(fixture_id, str) or not fixture_id:
        raise ValueError('fixture_id: očakávam neprázdny reťazec')
    moment = _timestamp(captured_at)
    errors: list = []
    items, envelope_fixture = _raw_items(raw, fixture_id, errors)
    markets = []
    for item in items or []:
        if not isinstance(item, dict):
            errors.append(_error('invalid_item', 'trh nie je objekt', item))
            continue
        own_fixture = nonempty_str(item.get('fixtureId'))
        if own_fixture is not None and own_fixture != fixture_id:
            errors.append(_error('foreign_fixture', f'trh patrí inému zápasu ({own_fixture})',
                                 {'id': nonempty_str(item.get('id')), 'fixtureId': own_fixture}))
            continue
        markets.append(canonical_market(item, errors))
    if not markets and not errors:
        errors.append(_error('empty_raw', 'surové dáta neobsahujú žiadny trh', None))
    chosen = fixture if fixture is not None else envelope_fixture
    return {'fixture_id': fixture_id, 'source': source, 'captured_at': moment,
            'fixture': sanitize(chosen) if isinstance(chosen, dict) else None, 'markets': markets,
            'errors': _bounded_errors(errors)}


def _import_times(envelope: dict) -> float | None:
    values = set()
    for key in ('captured_at', 'capture_time', 'capturedAt', 'reference_at'):
        if envelope.get(key) is not None:
            values.add(_timestamp(envelope[key]))
    if len(values) > 1:
        raise ValueError(f'import: rozporuplné časy zachytenia {sorted(values)} – nedá sa zvoliť jeden')
    return values.pop() if values else None


def _has_provenance(envelope: dict) -> bool:
    provenance = envelope.get('provenance')
    return isinstance(provenance, dict) and nonempty_str(provenance.get('capture')) is not None


def import_reference(value: Any, fixture_id: str) -> dict:
    """Import surového JSON/detail obálky/HAR alebo už hotovej referencie.

    Zachováva pôvodné časy; pri nejednoznačnosti (viac HAR odpovedí, rozporné časy, iné
    fixture_id) vyhodí ValueError namiesto vymyslenia času. Bez uvedeného pôvodu je referencia
    MANUAL (nikdy WEB_UI) a bez času zostáva captured_at None (porovnanie bude INCONCLUSIVE).
    """
    if not isinstance(fixture_id, str) or not fixture_id:
        raise ValueError('fixture_id: očakávam neprázdny reťazec')
    if isinstance(value, list):
        envelope: dict = {'markets': value}
    elif isinstance(value, dict):
        envelope = value
    else:
        raise ValueError('import: očakávam objekt alebo zoznam surových trhov')
    if isinstance(envelope.get('log'), dict) and isinstance(envelope['log'].get('entries'), list):
        body, captured, fixture = _har_candidate(envelope, fixture_id)
        return reference_snapshot(body, 'LOCAL_HAR', captured, fixture_id, fixture=fixture)
    declared = envelope.get('source', envelope.get('reference_source'))
    if declared is None:
        declared = 'MANUAL'
    elif not isinstance(declared, str) or declared not in REFERENCE_SOURCES:
        raise ValueError(f'import: neznámy zdroj {declared!r}; podporované: {REFERENCE_SOURCES}')
    declared_fixture = envelope.get('fixture_id', envelope.get('fixtureId'))
    if isinstance(declared_fixture, str) and declared_fixture and declared_fixture != fixture_id:
        raise ValueError(f'import: fixture_id {declared_fixture!r} nezodpovedá {fixture_id!r}')
    captured = _import_times(envelope)
    if 'markets' in envelope:
        body = envelope['markets']
    elif 'raw' in envelope:
        body = envelope['raw']
    else:
        raise ValueError("import: chýba 'markets' alebo 'raw' so surovými trhmi")
    notes: list = []
    if captured is None:
        notes.append(_error('capture_time_unknown', 'čas zachytenia nie je uvedený – porovnanie bude INCONCLUSIVE',
                            None))
    if declared == 'WEB_UI' and not _has_provenance(envelope):
        notes.append(_error('web_ui_unverified', 'zdroj WEB_UI bez dôkazu o zachytení prehliadačom (provenance)',
                            None))
    snapshot = reference_snapshot(body, declared, captured, fixture_id, fixture=envelope.get('fixture'))
    if not snapshot['markets']:
        raise ValueError(f'import: pre fixture {fixture_id} sa nenašli žiadne trhy – skontrolujte payload')
    existing = [item for item in (envelope.get('errors') or []) if isinstance(item, dict)]
    snapshot['errors'] = _bounded_errors(notes + existing + snapshot['errors'])
    provenance = envelope.get('provenance')
    if isinstance(provenance, dict):
        snapshot['provenance'] = sanitize(provenance)
    warnings = envelope.get('warnings')
    if isinstance(warnings, list):
        snapshot['warnings'] = [str(item) for item in warnings][:20]
    return snapshot

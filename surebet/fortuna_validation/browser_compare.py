"""Voliteľné zachytenie zobrazeného DOM ako nezávislej referencie (WEB_UI).

Bez Playwrightu zostáva plne funkčný offline režim: HTML → DOM referencia a ručný/HAR/raw
import patrí do reference.import_reference. Tento modul NIKDY neobsahuje predvolené
selektory Fortuny – operátor ich musí výslovne zadať (Fortuna DOM nie je overený) a
zachytáva sa len to, čo je zobrazené (innerText), bez prihlásenia, stávok a obchádzania
 ochrany. Reálna stránka sa nikdy neotvára automaticky: API vyžaduje allow_online=True a
CLI --allow-online.

CLI príklady:
    python -m surebet.fortuna_validation.browser_compare --dry-run --selectors dom.json --fixture-id ufo:mtch:X
    python -m surebet.fortuna_validation.browser_compare --html ulozena.html --selectors dom.json \
        --fixture-id ufo:mtch:X --out reference.json
    python -m surebet.fortuna_validation.browser_compare --import har.json --fixture-id ufo:mtch:X --out reference.json
    python -m surebet.fortuna_validation.browser_compare --url http://127.0.0.1:8769/ --selectors dom.json \
        --fixture-id ufo:mtch:demo --allow-online --max-requests 50 --out reference.json

Online režim je read-only (GET/HEAD), ohraničený (--max-requests ≤ 200, predvolene 100) a zastaví sa na
HTTP 403/429; allowlist hostov (ifortuna.sk, loopback mock alebo --allow-host výnimka) sa overuje pri
KAŽDEJ požiadavke, nielen na úvodnej navigácii. WebSocket spojenia sa blokujú ešte pred navigáciou
(handler ich zavrie a nikdy sa nepripojí k serveru – read-only klient nič neposiela); bez podpory
route_web_socket (Playwright < 1.48) sa zachytenie nespustí.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import re
import sys
import time
from dataclasses import dataclass, fields
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .reference import REFERENCE_SOURCES, import_reference, nonempty_str, reference_snapshot, sanitize

SELECTOR_FIELDS = ('market', 'market_name', 'outcome', 'outcome_name', 'outcome_odds', 'market_id_attr',
                   'market_type_id_attr', 'market_kind_attr', 'outcome_id_attr', 'outcome_display_attr',
                   'outcome_status', 'outcome_status_attr', 'fixture_name', 'participant_home', 'participant_away')
REQUIRED_SELECTOR_FIELDS = ('market', 'market_name', 'outcome', 'outcome_name', 'outcome_odds')
DOM_MARKET_KEYS = ('market_id', 'market_type_id', 'market_kind', 'market_name', 'outcomes')
DOM_OUTCOME_KEYS = ('id', 'name', 'odds', 'display', 'status_text')
DOM_WARNING_COMPLETENESS = 'DOM zachytáva len vykreslený/načítaný obsah; úplnosť trhov sa nedá dokázať.'
DOM_WARNING_SELECTORS = 'selektory sú konfigurované operátorom; DOM Fortuny nie je overený (žiadne predvolené selektory).'
DEFAULT_MAX_REQUESTS = 100
MAX_REQUEST_CEILING = 200
CLI_WARNING_TERMS = ('Čítanie je read-only: len GET/HEAD, žiadne prihlásenie, stávky ani obchádzanie ochrany. '
                     'HTTP 403/429 zachytenie zastaví, počet požiadaviek je ohraničený (--max-requests ≤ '
                     f'{MAX_REQUEST_CEILING}). Povolená je len oficiálna Fortuna adresa (ifortuna.sk), loopback mock, '
                     'alebo výslovná výnimka --allow-host; allowlist sa overuje pri každej požiadavke. WebSocket '
                     'spojenia sa blokujú pred navigáciou (nič sa neposiela). Podmienky používania stránky si overte '
                     'sami; automatické otváranie reálnej stránky je vypnuté (vyžaduje --allow-online).\n\n'
                     'Lokálny mock END-TO-END (bez Fortuny):\n'
                     '  1) pripravte HTML s trhmi a spustite: python -m http.server 8769 --bind 127.0.0.1\n'
                     '  2) python -m surebet.fortuna_validation.browser_compare --url http://127.0.0.1:8769/ \\\n'
                     '       --selectors dom.json --fixture-id ufo:mtch:demo --allow-online --max-requests 50 --out dom.json\n'
                     '  3) referenciu nahrajte na dashboard (POST /api/reference) a porovnajte.')



@dataclass(frozen=True)
class BrowserSelectors:
    """Výslovná konfigurácia selektorov; povinné sú len tie, ktoré nesú trh/výsledok/kurz."""

    market: str
    market_name: str
    outcome: str
    outcome_name: str
    outcome_odds: str
    market_id_attr: str | None = None
    market_type_id_attr: str | None = None
    market_kind_attr: str | None = None
    outcome_id_attr: str | None = None
    outcome_display_attr: str | None = None
    outcome_status: str | None = None
    outcome_status_attr: str | None = None
    fixture_name: str | None = None
    participant_home: str | None = None
    participant_away: str | None = None

    @classmethod
    def from_mapping(cls, mapping: Any) -> 'BrowserSelectors':
        if not isinstance(mapping, dict):
            raise ValueError('selektory: očakávam objekt JSON s kľúčmi ' + ', '.join(SELECTOR_FIELDS))
        unknown = sorted(str(key) for key in mapping if key not in SELECTOR_FIELDS)
        if unknown:
            raise ValueError('selektory: neznáme kľúče ' + ', '.join(unknown)
                             + '; povolené: ' + ', '.join(SELECTOR_FIELDS))
        missing = [name for name in REQUIRED_SELECTOR_FIELDS if nonempty_str(mapping.get(name)) is None]
        if missing:
            raise ValueError('selektory: chýbajú povinné položky ' + ', '.join(missing))
        values = {}
        for field in fields(cls):
            value = mapping.get(field.name)
            values[field.name] = value if field.name in REQUIRED_SELECTOR_FIELDS else nonempty_str(value)
        return cls(**values)

    def as_dict(self) -> dict:
        return {field.name: getattr(self, field.name) for field in fields(self)}


def as_selectors(value: Any) -> BrowserSelectors:
    return value if isinstance(value, BrowserSelectors) else BrowserSelectors.from_mapping(value)


def playwright_available() -> bool:
    return importlib.util.find_spec('playwright') is not None


ALLOWED_HOST_SUFFIXES = ('ifortuna.sk',)
LOOPBACK_HOSTS = frozenset({'localhost', '127.0.0.1', '::1', '0.0.0.0'})
READ_ONLY_METHODS = frozenset({'GET', 'HEAD'})
STOP_STATUSES = frozenset({403, 429})
WS_BLOCKED_REASON = ('WebSocket sa neposiela: spojenie bolo zablokované pred navigáciou (read-only guard; handler sa '
                     'nikdy nepripája k serveru)')
WS_HOST_RECORD_LIMIT = 20


def host_allowed(url: str, *, allow_hosts: tuple = ()) -> bool:
    """Povolený je oficiálny Fortuna host (aj subdomény) alebo loopback mock, prípadne výslovná výnimka."""
    host = (urlsplit(url).hostname or '').lower() if isinstance(url, str) else ''
    if not host:
        return False
    if host in LOOPBACK_HOSTS:
        return True
    suffixes = tuple(str(item).lower().strip().lstrip('.') for item in ALLOWED_HOST_SUFFIXES)
    extra = tuple(str(item).lower().strip().lstrip('.') for item in allow_hosts if str(item).strip())
    return any(host == suffix or host.endswith('.' + suffix) for suffix in suffixes + extra)


class CaptureGuard:
    """Read-only politika pre Playwright zachytenie: GET/HEAD, allowlist hostov, cap requestov, stop na 403/429.

    Overuje KAŽDÚ požiadavku (nielen úvodnú navigáciu). WebSocket spojenia sa blokujú pred navigáciou:
    handler ich vždy zavrie a nikdy nevolá connect_to_server, takže read-only klient nič neposiela.
    """

    def __init__(self, *, max_requests: int = DEFAULT_MAX_REQUESTS, allow_hosts: tuple = (),
                 stop_statuses: frozenset = STOP_STATUSES):
        if isinstance(max_requests, bool) or not isinstance(max_requests, int) \
                or not 1 <= max_requests <= MAX_REQUEST_CEILING:
            raise ValueError(f'max_requests: celé číslo 1–{MAX_REQUEST_CEILING} (konzervatívny limit požiadaviek)')
        self.max_requests = max_requests
        self.allow_hosts = tuple(allow_hosts)
        self.stop_statuses = frozenset(stop_statuses)
        self.requests = 0
        self.stopped: str | None = None
        self.blocked_websockets = 0
        self.blocked_websocket_hosts: list[str] = []

    def check_request(self, method: Any, url: Any = None) -> str | None:
        """None = požiadavka sa smie poslať; inak dôvod zastavenia (požiadavka sa neposiela).

        Host allowlist platí na každú požiadavku, nielen na úvodnú navigáciu; adresa bez povoleného
        hosta (aj None/prázdna) je odmietnutá – nič sa nehádá a nič sa neposiela.
        """
        if self.stopped:
            return self.stopped
        verb = str(method or '').upper()
        if verb not in READ_ONLY_METHODS:
            self.stopped = f'zachytenie zastavené: metóda {verb} nie je read-only (povolené len GET/HEAD)'
            return self.stopped
        if not host_allowed(url, allow_hosts=self.allow_hosts):
            host = (urlsplit(url).hostname or '') if isinstance(url, str) else ''
            self.stopped = (f'zachytenie zastavené: host {host or "?"!r} nie je povolený (oficiálna Fortuna adresa '
                            'ifortuna.sk, loopback mock alebo výslovná výnimka --allow-host)')
            return self.stopped
        if self.requests >= self.max_requests:
            self.stopped = f'zachytenie zastavené: dosiahnutý limit max_requests={self.max_requests}'
            return self.stopped
        self.requests += 1
        return None

    def check_response(self, status: Any) -> str | None:
        if self.stopped:
            return self.stopped
        if isinstance(status, int) and not isinstance(status, bool) and status in self.stop_statuses:
            self.stopped = f'zachytenie zastavené: HTTP {status} – 403/429 trvalo zastavuje beh, rešpektujte limity stránky'
            return self.stopped
        return None

    def check_websocket(self, url: Any = None) -> str | None:
        """WS sa nikdy neposiela: zaznamená pokus (len host, nikdy celú URL) a vráti dôvod blokovania."""
        host = (urlsplit(url).hostname or '') if isinstance(url, str) else ''
        self.blocked_websockets += 1
        if len(self.blocked_websocket_hosts) < WS_HOST_RECORD_LIMIT:
            self.blocked_websocket_hosts.append(host or '?')
        return self.stopped or WS_BLOCKED_REASON

    def guard_websocket(self, websocket: Any) -> str | None:
        """Zablokuje WS spojenie: bez connect_to_server a bez správ; čo sa nedá zavrieť, zastaví beh."""
        reason = self.check_websocket(getattr(websocket, 'url', None))
        close = getattr(websocket, 'close', None)
        if not callable(close):
            self.stopped = self.stopped or ('zachytenie zastavené: WebSocket sa nedá zavrieť, read-only záruka '
                                            'sa nedá dodržať')
            return self.stopped
        try:
            close()
        except Exception as exc:
            self.stopped = self.stopped or (f'zachytenie zastavené: WebSocket sa nepodarilo zavrieť '
                                            f'({sanitize(str(exc))})')
        return self.stopped or reason

    def ensure_running(self) -> None:
        if self.stopped:
            raise RuntimeError(self.stopped)


def install_guard(context: Any, guard: CaptureGuard) -> None:
    """Napojí guard na Playwright kontext ešte pred navigáciou.

    Bez podpory route_web_socket (Playwright < 1.48) sa zachytenie nespustí: WS sa nedá zablokovať
    a read-only klient nesmie posielať WS správy (žiadny tichý fallback).
    """
    if not callable(getattr(context, 'route_web_socket', None)):
        raise RuntimeError('Playwright nepodporuje route_web_socket (vyžaduje sa ≥ 1.48): WebSocket sa nedá '
                           'zablokovať pred navigáciou, read-only zachytenie sa nespúšťa')

    def route_handler(route):
        request = route.request
        if guard.check_request(getattr(request, 'method', None), getattr(request, 'url', None)):
            route.abort()
            return
        route.continue_()

    def response_handler(response):
        guard.check_response(getattr(response, 'status', None))

    def websocket_handler(websocket):
        guard.guard_websocket(websocket)

    context.route('**/*', route_handler)
    context.on('response', response_handler)
    context.route_web_socket('**/*', websocket_handler)


class _Node:
    __slots__ = ('tag', 'attrs', 'children', 'texts', 'parent')

    def __init__(self, tag: str, attrs: dict, parent: 'Any'):
        self.tag, self.attrs, self.children, self.texts, self.parent = tag, attrs, [], [], parent

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get('class') or '').split())


class _Dom(HTMLParser):
    """Minimálny DOM strom (bez JS) pre offline HTML referenciu."""

    _VOID = frozenset({'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param',
                       'source', 'track', 'wbr'})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node('#document', {}, None)
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag.lower(), {name.lower(): (value or '') for name, value in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag.lower() not in self._VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = _Node(tag.lower(), {name.lower(): (value or '') for name, value in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        if data.strip():
            self.stack[-1].texts.append(data)


def _node_text(node: _Node) -> str:
    parts = list(node.texts)
    for child in node.children:
        parts.append(_node_text(child))
    return re.sub(r'\s+', ' ', ' '.join(part for part in parts if part)).strip()


def _descendants(node: _Node):
    for child in node.children:
        yield child
        yield from _descendants(child)


def _parse_selector(selector: str) -> tuple[str | None, str | None, set[str], dict[str, str | None]]:
    """Jednoduchý selektor pre offline HTML: tag, .class, #id, [attr], [attr=value] (bez kombinátorov)."""
    if not isinstance(selector, str) or not selector.strip():
        raise ValueError('selektor: očakávam neprázdny reťazec')
    text = selector.strip()
    tag = None
    id_value = None
    classes: set[str] = set()
    attrs: dict[str, str | None] = {}
    index = 0
    match = re.match(r'[A-Za-z][\w-]*', text)
    if match:
        tag = match.group(0).lower()
        index = match.end()
    while index < len(text):
        char = text[index]
        if char in '.#':
            part = re.match(r'[\w-]+', text[index + 1:])
            if not part:
                raise ValueError(f'selektor {selector!r}: neplatný {"#id" if char == "#" else ".class"}')
            if char == '#':
                id_value = part.group(0)
            else:
                classes.add(part.group(0))
            index += 1 + part.end()
        elif char == '[':
            end = text.find(']', index)
            if end < 0:
                raise ValueError(f'selektor {selector!r}: neuzavretý atribút')
            body = text[index + 1:end].strip()
            if '=' in body:
                name, _, value = body.partition('=')
                attrs[name.strip().lower()] = value.strip().strip('\'"')
            else:
                attrs[body.lower()] = None
            index = end + 1
        else:
            raise ValueError(f'selektor {selector!r}: offline HTML cesta podporuje len jednoduché selektory '
                             '(tag, .class, #id, [attr], [attr=value]); kombinátory a pseudotriedy patria Playwright ceste')
    if tag is None and id_value is None and not classes and not attrs:
        raise ValueError(f'selektor {selector!r}: nerozumiem mu')
    return tag, id_value, classes, attrs


def _matches(node: _Node, parsed) -> bool:
    tag, id_value, classes, attrs = parsed
    if tag is not None and node.tag != tag:
        return False
    if id_value is not None and node.attrs.get('id') != id_value:
        return False
    if classes and not classes <= node.classes:
        return False
    for name, value in attrs.items():
        if name not in node.attrs:
            return False
        if value is not None and node.attrs.get(name) != value:
            return False
    return True


def _select(root: _Node, selector: str) -> list[_Node]:
    parsed = _parse_selector(selector)
    return [node for node in _descendants(root) if _matches(node, parsed)]


def _first_text(node: _Node, selector: str | None) -> str | None:
    if not selector:
        return None
    for candidate in _select(node, selector):
        text = _node_text(candidate)
        if text:
            return text
    return None


def _attr(node: _Node, name: str | None) -> str | None:
    if not name:
        return None
    value = node.attrs.get(name.lower())
    return value if isinstance(value, str) and value.strip() else None


def rows_from_html(html: str, selectors: Any, *, max_markets: int | None = None) -> dict:
    """Z uloženého HTML vytiahne riadky DOM referencie (viditeľný text, bez JS a bez siete)."""
    selectors = as_selectors(selectors)
    if not isinstance(html, str) or not html.strip():
        raise ValueError('html: očakávam neprázdny reťazec')
    dom = _Dom()
    dom.feed(html)
    markets = _select(dom.root, selectors.market)
    warnings: list[str] = []
    if max_markets is not None and max_markets >= 0 and len(markets) > max_markets:
        warnings.append(f'limit max_markets={max_markets} dosiahnutý; DOM mohol obsahovať ďalšie trhy')
        markets = markets[:max_markets]
    rows = []
    for node in markets:
        outcomes = []
        for outcome in _select(node, selectors.outcome):
            outcomes.append({'id': _attr(outcome, selectors.outcome_id_attr),
                             'name': _first_text(outcome, selectors.outcome_name),
                             'odds': _first_text(outcome, selectors.outcome_odds),
                             'display': _attr(outcome, selectors.outcome_display_attr),
                             'status_text': _attr(outcome, selectors.outcome_status_attr)
                                              or _first_text(outcome, selectors.outcome_status)})
        rows.append({'market_id': _attr(node, selectors.market_id_attr),
                     'market_type_id': _attr(node, selectors.market_type_id_attr),
                     'market_kind': _attr(node, selectors.market_kind_attr),
                     'market_name': _first_text(node, selectors.market_name),
                     'outcomes': outcomes})
    fixture_name = _first_text(dom.root, selectors.fixture_name)
    participants = {}
    for key, selector in (('home', selectors.participant_home), ('away', selectors.participant_away)):
        if selector:
            name = _first_text(dom.root, selector)
            if name:
                participants[key] = name
    return {'rows': rows, 'fixture_name': fixture_name, 'participants': participants, 'warnings': warnings}


def odds_from_text(value: Any) -> float | None:
    """Kurz z textu DOM ('2,50' -> 2.5); nečitateľný text -> None (nič sa nevymýšľa)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) and number > 1.0 else None
    if not isinstance(value, str):
        return None
    text = re.sub(r'[^0-9.,+-]', '', value.replace('\xa0', ' ').replace(' ', ''))
    if ',' in text:
        text = text.replace(',', '.')
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) and number > 1.0 else None


def snapshot_from_rows(rows: Any, *, fixture_id: str, selectors: Any = None, captured_at: Any = None,
                       url: str | None = None, source: str = 'WEB_UI', max_markets: int | None = None,
                       status_map: dict | None = None, warnings: list | None = None,
                       fixture_name: str | None = None, participants: dict | None = None,
                       capture_kind: str = 'dom-rows') -> dict:
    """Z riadkov DOM (Playwright alebo offline HTML) vytvorí nezávislú WEB_UI referenciu.

    Chýbajúce ID sa nehádajú: trh/výsledok bez ID sa uloží bez id a projekcia pridá chybu;
    porovnanie ho nechá INCONCLUSIVE (nikdy nepáruje podľa názvu). Neznámy čas zachytenia
    (captured_at=None) zostáva None – nič sa nedopĺňa; reálny čas dodáva capture_url v čase extrakcie.
    Provenance URL sa sanitizuje (bez tokenov a credentials).
    """
    if source not in REFERENCE_SOURCES:
        raise ValueError(f'source: očakávam jeden z {REFERENCE_SOURCES}')
    if not isinstance(fixture_id, str) or not fixture_id:
        raise ValueError('fixture_id: očakávam neprázdny reťazec')
    if not isinstance(rows, list):
        raise ValueError('rows: očakávam zoznam riadkov trhov')
    selectors = as_selectors(selectors) if selectors is not None else None
    status_map = {str(key): str(value) for key, value in (status_map or {}).items()}
    moment = captured_at       # neznámy čas zostáva None; reálny čas dodáva capture_url v čase extrakcie
    notes = [str(item) for item in warnings or []]
    if source == 'WEB_UI':
        for note in (DOM_WARNING_COMPLETENESS, DOM_WARNING_SELECTORS):
            if note not in notes:
                notes.append(note)
    limit = max_markets if isinstance(max_markets, int) and not isinstance(max_markets, bool) and max_markets >= 0 \
        else None
    raw_markets: list[dict] = []
    dropped = 0
    for row in rows:
        if limit is not None and len(raw_markets) >= limit:
            notes.append(f'limit max_markets={limit} dosiahnutý; DOM mohol obsahovať ďalšie trhy')
            break
        if not isinstance(row, dict):
            dropped += 1
            continue
        name = row.get('market_name')
        if not isinstance(name, str) or not name.strip():
            dropped += 1
            continue
        market: dict = {'name': name.strip(), 'display_name_only': True, 'outcomes': []}
        for key, source_key in (('id', 'market_id'), ('marketTypeId', 'market_type_id'), ('kind', 'market_kind')):
            value = nonempty_str(row.get(source_key))
            if value is not None:
                market[key] = value
        for outcome in row.get('outcomes') or []:
            if not isinstance(outcome, dict):
                continue
            item: dict = {}
            value = nonempty_str(outcome.get('id'))
            if value is not None:
                item['id'] = value
            outcome_name = outcome.get('name')
            if isinstance(outcome_name, str) and outcome_name.strip():
                item['name'] = outcome_name.strip()
            odds_text = outcome.get('odds')
            parsed = odds_from_text(odds_text)
            if parsed is not None:
                item['odds'] = parsed
            if isinstance(odds_text, str) and odds_text.strip():
                item['oddsText'] = odds_text.strip()
            display = nonempty_str(outcome.get('display'))
            status_text = nonempty_str(outcome.get('status_text'))
            if display is None and status_text is not None:
                display = nonempty_str(status_map.get(status_text))
                if display is None:
                    item['statusText'] = status_text
            if display is not None:
                item['displayType'] = display
            if any(key in item for key in ('id', 'name', 'odds', 'displayType')):
                market['outcomes'].append(item)
        if not market['outcomes']:
            dropped += 1
            continue
        raw_markets.append(market)
    if dropped:
        notes.append(f'{dropped} DOM riadkov sa nedalo použiť (chýba názov trhu alebo výsledky)')
    fixture = None
    observed_participants = []
    for key in ('home', 'away'):
        value = nonempty_str((participants or {}).get(key))
        if value is not None:
            observed_participants.append({'name': value, 'type': key.upper()})
    if fixture_name or observed_participants:
        fixture = {'id': fixture_id, 'name': fixture_name, 'participants': observed_participants, 'source': 'DOM'}
    snapshot = reference_snapshot(raw_markets, source=source, captured_at=moment, fixture_id=fixture_id,
                                 fixture=fixture)
    snapshot['warnings'] = notes
    snapshot['provenance'] = {'capture': capture_kind, 'url': sanitize(nonempty_str(url)), 'captured_at': moment,
                              'selectors': selectors.as_dict() if selectors else None,
                              'market_limit': max_markets, 'source': source}
    return snapshot


def capture_dom(html: str, selectors: Any, *, fixture_id: str, captured_at: Any = None, url: str | None = None,
                max_markets: int | None = None, status_map: dict | None = None) -> dict:
    """Offline DOM referencia z uloženého HTML (bez Playwrightu aj bez siete)."""
    selectors = as_selectors(selectors)
    extracted = rows_from_html(html, selectors, max_markets=max_markets)
    return snapshot_from_rows(extracted['rows'], fixture_id=fixture_id, selectors=selectors,
                              captured_at=captured_at, url=url, status_map=status_map,
                              warnings=extracted['warnings'], fixture_name=extracted['fixture_name'],
                              participants=extracted['participants'], capture_kind='html')


EXTRACT_JS = """(cfg) => {
  const text = (el) => (el ? (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim() : null);
  const attr = (el, name) => (name && el.getAttribute ? el.getAttribute(name) : null);
  const find = (root, selector) => (selector ? root.querySelector(selector) : null);
  const rows = [];
  for (const market of Array.from(document.querySelectorAll(cfg.market))) {
    const outcomes = [];
    for (const outcome of Array.from(market.querySelectorAll(cfg.outcome))) {
      outcomes.push({
        id: attr(outcome, cfg.outcome_id_attr),
        name: text(find(outcome, cfg.outcome_name)),
        odds: text(find(outcome, cfg.outcome_odds)),
        display: attr(outcome, cfg.outcome_display_attr),
        status_text: attr(outcome, cfg.outcome_status_attr) || text(find(outcome, cfg.outcome_status)),
      });
    }
    rows.push({
      market_id: attr(market, cfg.market_id_attr),
      market_type_id: attr(market, cfg.market_type_id_attr),
      market_kind: attr(market, cfg.market_kind_attr),
      market_name: text(find(market, cfg.market_name)),
      outcomes,
    });
  }
  return rows;
}"""


def capture_url(url: str, *, selectors: Any, fixture_id: str, allow_online: bool = False, captured_at: Any = None,
                max_markets: int | None = None, max_scrolls: int = 6, settle_ms: int = 250, timeout_ms: int = 20000,
                headless: bool = True, status_map: dict | None = None, user_agent: str | None = None,
                max_requests: int = DEFAULT_MAX_REQUESTS, allow_hosts: tuple = ()) -> dict:
    """Read-only zachytenie zobrazenej DOM cez Playwright; vyžaduje výslovné allow_online=True.

    Povolená je len oficiálna Fortuna adresa (alebo loopback mock / výslovná výnimka --allow-host).
    Allowlist platí na každú požiadavku (nielen na úvodnú navigáciu). Všetky požiadavky musia byť GET/HEAD
    (POST sa aboruje), počet je ohraničený (max_requests ≤ 200, predvolene 100) a HTTP 403/429 zachytenie
    okamžite zastaví. WebSocket spojenia sa blokujú pred navigáciou (handler ich zavrie a nikdy sa
    nepripája k serveru, takže sa neposielajú žiadne WS správy); vyžaduje sa Playwright ≥ 1.48 s
    route_web_socket. Bez prihlásenia, stávok a obchádzania ochrany; scroll je ohraničený (max_scrolls)
    a `captured_at` vzniká až v čase extrakcie DOM.
    """
    if not isinstance(url, str) or not re.match(r'^https?://', url, re.I):
        raise ValueError('url: očakávam http(s) URL')
    if not host_allowed(url, allow_hosts=allow_hosts):
        raise ValueError('url: povolený je len oficiálny Fortuna host (ifortuna.sk), loopback mock alebo '
                         f'výslovná výnimka; {urlsplit(url).hostname!r} je odmietnutý')
    if allow_online is not True:
        raise RuntimeError('capture_url vyžaduje allow_online=True (CLI --allow-online); '
                           'počas vývoja sa reálna stránka neotvára automaticky')
    selectors = as_selectors(selectors)
    guard = CaptureGuard(max_requests=max_requests, allow_hosts=allow_hosts)
    if not playwright_available():
        raise RuntimeError('Playwright nie je nainštalovaný: pip install playwright && playwright install chromium')
    from playwright.sync_api import sync_playwright
    notes = [DOM_WARNING_COMPLETENESS, DOM_WARNING_SELECTORS,
             f'read-only guard: GET/HEAD, len povolené hosty, max_requests={guard.max_requests}, '
             'stop na HTTP 403/429, WebSocket blokovaný pred navigáciou (nič sa neposiela)']
    steps = 0
    rows: list = []
    moment = None
    try:
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(headless=headless)
            try:
                context = browser.new_context(user_agent=user_agent)      # bez prihlásenia a bez uloženého stavu
                install_guard(context, guard)
                page = context.new_page()
                page.goto(url, wait_until='domcontentloaded', timeout=timeout_ms)
                guard.ensure_running()
                previous = -1
                stable = 0
                budget = max(0, int(max_scrolls))
                while steps < budget:
                    count = page.locator(selectors.market).count()
                    if count == previous:
                        stable += 1
                        if stable >= 2:
                            break
                    else:
                        stable = 0
                    previous = count
                    page.mouse.wheel(0, 1500)
                    page.wait_for_timeout(max(0, int(settle_ms)))
                    steps += 1
                    guard.ensure_running()
                guard.ensure_running()
                moment = time.time() if captured_at is None else captured_at   # čas extrakcie, nie čas pred goto
                rows = page.evaluate(EXTRACT_JS, selectors.as_dict())
                guard.ensure_running()
            finally:
                browser.close()
    except RuntimeError:
        raise
    except Exception as exc:      # Playwright chyby (timeout, navigácia) -> jasná RuntimeError pre CLI
        raise RuntimeError(f'Playwright zachytenie zlyhalo: {sanitize(str(exc))}') from exc
    if guard.blocked_websockets:
        notes.append(f'WebSocket spojenia zablokované pred navigáciou: {guard.blocked_websockets} '
                     '(read-only guard; handler sa nikdy nepripája k serveru)')
    notes.append(f'lazyload: kroky scrollu {steps}, nájdených trhov {len(rows) if isinstance(rows, list) else 0}; '
                 'zachytáva sa len viditeľný DOM, úplnosť sa nedá dokázať')
    return snapshot_from_rows(rows, fixture_id=fixture_id, selectors=selectors, captured_at=moment, url=url,
                              max_markets=max_markets, status_map=status_map, warnings=notes,
                              capture_kind='playwright-dom')


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding='utf-8'))


def main(argv: list[str] | None = None) -> int:
    """CLI: offline DOM referencia, Playwright zachytenie (len s --allow-online) alebo raw/HAR import."""
    parser = argparse.ArgumentParser(
        prog='python -m surebet.fortuna_validation.browser_compare',
        description='Nezávislá DOM referencia (WEB_UI) alebo raw/HAR import; read-only, bez predvolených selektorov Fortuny.',
        epilog=CLI_WARNING_TERMS)
    parser.add_argument('--fixture-id', required=True, help='ID zápasu, ktorému referencia patrí')
    parser.add_argument('--selectors', help='JSON súbor so selektormi (market, market_name, outcome, outcome_name, outcome_odds, ...)')
    parser.add_argument('--url', help='http(s) adresa na read-only zachytenie (Fortuna host alebo loopback mock)')
    parser.add_argument('--allow-online', action='store_true', help='výslovný súhlas s otvorením stránky')
    parser.add_argument('--allow-host', action='append', default=[],
                        help='ďalší povolený host (napr. mock.test); opakujte pre viac hodnôt')
    parser.add_argument('--max-requests', type=int, default=DEFAULT_MAX_REQUESTS,
                        help=f'limit požiadaviek počas zachytenia (1–{MAX_REQUEST_CEILING}, predvolene {DEFAULT_MAX_REQUESTS})')
    parser.add_argument('--html', help='uložené HTML pre offline DOM referenciu')
    parser.add_argument('--import', dest='import_path', help='raw JSON/detail obálka/HAR alebo hotová referencia')
    parser.add_argument('--out', help='kam zapísať JSON referenciu (inak stdout)')
    parser.add_argument('--max-markets', type=int, default=None)
    parser.add_argument('--max-scrolls', type=int, default=6)
    parser.add_argument('--settle-ms', type=int, default=250)
    parser.add_argument('--timeout-ms', type=int, default=20000)
    parser.add_argument('--captured-at', type=float, default=None)
    parser.add_argument('--status-map', help='JSON súbor text -> displayType (napr. {"Otvorené": "OPEN"})')
    parser.add_argument('--headed', action='store_true', help='viditeľné okno prehliadača (inak headless)')
    parser.add_argument('--dry-run', action='store_true', help='len overí konfiguráciu, nič neotvára')
    args = parser.parse_args(argv)
    try:
        selectors = BrowserSelectors.from_mapping(_load_json(args.selectors)) if args.selectors else None
        status_map = _load_json(args.status_map) if args.status_map else None
        if args.dry_run:
            guard = CaptureGuard(max_requests=args.max_requests, allow_hosts=tuple(args.allow_host))
            allowed = host_allowed(args.url, allow_hosts=guard.allow_hosts) if args.url else None
            summary = {'dry_run': True, 'fixture_id': args.fixture_id, 'max_markets': args.max_markets,
                       'max_requests': guard.max_requests, 'host_allowed': allowed,
                       'would_open': sanitize(args.url) if args.url and allowed and args.allow_online else None}
            if selectors is not None:
                summary['selectors'] = selectors.as_dict()
            if args.import_path:
                summary['source'] = 'LOCAL_HAR/MANUAL import'
            elif args.html:
                summary['source'] = 'WEB_UI (offline HTML)'
            elif args.url:
                summary['source'] = ('WEB_UI (Playwright)' if args.allow_online
                                     else 'REFUSED (chýba --allow-online)')
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        if args.import_path:
            snapshot = import_reference(_load_json(args.import_path), args.fixture_id)
        elif args.html:
            if selectors is None:
                raise ValueError('--html vyžaduje --selectors')
            snapshot = capture_dom(Path(args.html).read_text(encoding='utf-8'), selectors,
                                   fixture_id=args.fixture_id, captured_at=args.captured_at,
                                   max_markets=args.max_markets, status_map=status_map)
        elif args.url:
            if selectors is None:
                raise ValueError('--url vyžaduje --selectors')
            snapshot = capture_url(args.url, selectors=selectors, fixture_id=args.fixture_id,
                                   allow_online=args.allow_online, captured_at=args.captured_at,
                                   max_markets=args.max_markets, max_scrolls=args.max_scrolls,
                                   settle_ms=args.settle_ms, timeout_ms=args.timeout_ms,
                                   headless=not args.headed, status_map=status_map,
                                   max_requests=args.max_requests, allow_hosts=tuple(args.allow_host))
        else:
            raise ValueError('zadajte --url, --html alebo --import (alebo --dry-run)')
        text = json.dumps(sanitize(snapshot), ensure_ascii=False, allow_nan=False, indent=2)
        if args.out:
            Path(args.out).write_text(text + '\n', encoding='utf-8')
        else:
            print(text)
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print(f'CHYBA: {sanitize(str(exc))}', file=sys.stderr)
        return 2

if __name__ == '__main__':
    raise SystemExit(main())

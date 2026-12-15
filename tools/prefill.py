"""Mac-only: isolated guest picks or observation in a dedicated local profile."""
import stat
import http.client
import json
import sys
import os
import re
import socket
import subprocess
import tempfile
import time
import unicodedata
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock, Thread, get_ident
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from surebet.inspector.betproof import BetproofError, FIELDS, checked_row
try:
    from surebet.inspector.prefill_support import MATRIX_VERSION as SUPPORT_MATRIX_VERSION
except Exception:
    SUPPORT_MATRIX_VERSION = '2026-12-15.1'

HELPER_VERSION = '1.0.0'
ORIGIN = 'http://127.0.0.1:18790'
HOST = '127.0.0.1:18791'
PICK = Path(__file__).with_suffix('.js').read_text(encoding='utf-8')
HUD = Path(__file__).with_name('prefill_hud.js').read_text(encoding='utf-8')
_STATIC = Path(__file__).resolve().parents[1] / 'surebet/inspector/static'
CALCULATOR = '\n'.join((_STATIC / name).read_text(encoding='utf-8') for name in ('execution.js', 'assisted.js'))
BUSY = Lock()
_GUEST_WINDOWS_LOCK = Lock()
_GUEST_WINDOWS_OPEN = 0
# Allow the other legs of the opportunity, but never stack windows for one bookmaker.
GUEST = ('Stake', 'TipsportSK')
MATCH_SPORTS = {'soccer': 'Futbal', 'basketball': 'Basketbal', 'handball': 'Hádzaná', 'icehockey': 'Hokej'}
HOME = {'FortunaSK': 'https://www.ifortuna.sk/', 'NikeSK': 'https://www.nike.sk/tipovanie',
        'Tipos': 'https://tipkurz.etipos.sk/', 'Synottip': 'https://sport.synottip.sk/',
        'Stake': 'https://stake.com/', 'TipsportSK': 'https://www.tipsport.sk/'}
WINDOWS = {book: Lock() for book in HOME}
_PAIR_LAUNCH_TIMEOUT = 30.0
_ACTIVE_PROXY_FAILED: ContextVar[Event | None] = ContextVar('_active_proxy_failed', default=None)
_RELAYS_LOCK = Lock()
_THREAD_RELAYS: dict[int, set] = {}


def _split_teams(event_name):
    return event_name.replace(' – ', ' - ').split(' - ')


TIPSPORT_TZ = ZoneInfo('Europe/Bratislava')
_tipsport_clock = time.time
_TIPSPORT_REL_DAYS = {'včera': -1, 'dnes': 0, 'zajtra': 1, 'pozajtra': 2}
_TIPSPORT_WEEKDAY_RE = (
    r'(?:(?:po|ut|st|št|pi|so|ne|pondelok|utorok|streda|štvrtok|piatok|sobota|nedeľa)[.,]?\s+)?'
)
_TIPSPORT_DATE_RE = (
    r'(?P<rel>včera|dnes|zajtra|pozajtra)'
    r'|(?:' + _TIPSPORT_WEEKDAY_RE
    + r'(?P<day>\d{1,2})\.\s*(?P<month>\d{1,2})\.(?:\s*(?P<year>\d{4}|\d{2})(?!\d|\s*:))?)'
)
_TIPSPORT_SEP_RE = r'(?:\s*[|•·,/]\s*|\s+)'
_TIPSPORT_TIME_RE = r'(?P<hour>\d{1,2}):(?P<minute>\d{2})'
_TIPSPORT_KICKOFF_RE = re.compile(
    r'^\s*(?:' + _TIPSPORT_DATE_RE + r')' + _TIPSPORT_SEP_RE + _TIPSPORT_TIME_RE + r'(?=$|[\s|•·,–—-])',
    re.IGNORECASE,
)
_TIPSPORT_EXTRA_KICKOFF_RE = re.compile(
    r'(?<!\d)\d{1,2}:\d{2}(?!\d)|\b(?:včera|dnes|zajtra|pozajtra)\b|(?<!\d)\d{1,2}\.\s*\d{1,2}\.',
    re.IGNORECASE,
)
_TIPSPORT_LIVE_RE = re.compile(
    r'(?:^|[\s|•·,])(?:live|práve\s+sa\s+hrá)(?:$|[\s|•·,])',
    re.IGNORECASE,
)
_HAS_ALNUM_RE = re.compile(r'[^\W_]', re.UNICODE)
_YOUTH_TAG_RE = re.compile(r'\bU(?:1[5-9]|2[0-3])\b', re.IGNORECASE)

_TIPSPORT_SEARCH_JS = r"""([searchInput, spec]) => {
  const norm = s => (s || '').normalize('NFC').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
  const visible = el => {
    if (!el || el.nodeType !== 1) return false;
    if (el.closest('[inert],[hidden],[aria-disabled="true"],.disabled,:disabled')) return false;
    if (typeof el.checkVisibility === 'function' &&
        !el.checkVisibility({visibilityProperty: true, opacityProperty: true})) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const unsafeClick = el => {
    if (!el || el.nodeType !== 1) return true;
    if (el.matches('input,textarea,select,[type="submit"],[data-harness-trap]') ||
        el.closest('[data-harness-trap],[type="submit"],[inert],[hidden],[aria-disabled="true"],.disabled,:disabled')) {
      return true;
    }
    const btn = el.closest('button');
    if (btn) {
      const t = (btn.getAttribute('type') || '').toLowerCase();
      if (t === 'submit' || btn.hasAttribute('form') || (btn.closest('form') && t !== 'button')) {
        return true;
      }
    }
    return false;
  };
  const SECTION_RE = /^(?:udalosti|súťaže|športy|live)\s*\(\s*\d+\s*\)$/i;
  const EVENTS_RE = /^udalosti\s*\(\s*\d+\s*\)$/i;
  const hasEventsHeading = root => [...root.querySelectorAll('*')].some(
    el => visible(el) && EVENTS_RE.test(norm(el.innerText))
  );
  const isPageShell = el => !el || el === document.body || el === document.documentElement ||
    el.id === 'root' || el.id === 'app' || el.id === '__next' ||
    (!!el.querySelector('main') && !el.matches('[role="dialog"],[aria-modal="true"],dialog'));

  let scopes = [];
  if (searchInput && visible(searchInput)) {
    for (let n = searchInput.parentElement; n && n !== document.body; n = n.parentElement) {
      if (n.matches('[role="dialog"],[aria-modal="true"],dialog')) { scopes = [n]; break; }
    }
    if (!scopes.length) {
      for (let n = searchInput.parentElement; n && !isPageShell(n); n = n.parentElement) {
        if (hasEventsHeading(n)) { scopes = [n]; break; }
      }
    }
  }
  if (!scopes.length) {
    const dialogs = [...document.querySelectorAll('[role="dialog"],[aria-modal="true"],dialog')]
      .filter(d => visible(d) && (hasEventsHeading(d) || (searchInput && d.contains(searchInput))));
    if (dialogs.length === 1) scopes = dialogs;
  }
  if (!scopes.length) {
    const legacy = [...document.querySelectorAll('[class*="SearchSuggestions-styled__SuggestionItem"]')]
      .filter(visible);
    if (legacy.length) scopes = legacy;
  }
  if (!scopes.length) {
    const allHeadings = [...document.querySelectorAll('*')].filter(
      el => visible(el) && EVENTS_RE.test(norm(el.innerText))
    );
    const headings = allHeadings.filter(h => !allHeadings.some(o => o !== h && h.contains(o)));
    if (headings.length === 1) {
      let box = headings[0].parentElement;
      while (box && !isPageShell(box) && norm(box.innerText) === norm(headings[0].innerText)) {
        box = box.parentElement;
      }
      if (box && !isPageShell(box)) scopes = [box];
    }
  }
  if (!scopes.length && searchInput && visible(searchInput)) {
    for (let n = searchInput.parentElement; n && !isPageShell(n); n = n.parentElement) {
      if (n.matches('[class*="search" i],[class*="suggest" i],[class*="modal" i],[role="combobox"],[role="search"]') ||
          n.querySelector('[role="listbox"]')) {
        scopes = [n];
        break;
      }
    }
  }
  if (!scopes.length) return {candidates: [], targets: []};

  const home = norm(spec.home);
  const away = norm(spec.away);
  const hasBothTeams = el => {
    const t = norm(el.innerText);
    const i = t.indexOf(home);
    if (i >= 0 && t.indexOf(away, i + home.length) >= 0) return true;
    const j = t.indexOf(away);
    return j >= 0 && t.indexOf(home, j + away.length) >= 0;
  };
  const containsSectionHeader = el => [...el.querySelectorAll('*')].some(
    c => visible(c) && SECTION_RE.test(norm(c.innerText))
  );

  const titleEls = [];
  for (const scope of scopes) {
    const pool = [scope, ...scope.querySelectorAll('*')].filter(el =>
      visible(el) && !el.matches('input,textarea,select,script,style,svg,svg *') &&
      !el.closest('[data-harness-trap]') && hasBothTeams(el)
    );
    for (const el of pool) {
      if (!pool.some(other => other !== el && el.contains(other))) {
        titleEls.push(el);
      }
    }
  }

  const KICKOFF_HINT = /(?:včera|dnes|zajtra|pozajtra|\d{1,2}\.\s*\d{1,2}\.|\b\d{1,2}:\d{2}\b|\blive\b)/i;
  const TIME_HINT = /\b\d{1,2}:\d{2}\b/;
  const LIST_ITEM_SEL = 'li,[role="option"],[role="listitem"],[class*="SuggestionItem"]';
  const ROW_SEL = 'a[href],button,[role="option"],[role="listitem"],[role="button"],[role="link"],li,[class*="SuggestionItem"]';
  const canClimbTo = (parent, scope) => {
    if (!parent || parent === document.body || parent === document.documentElement) return false;
    if (scope && !scope.contains(parent)) return false;
    if (isPageShell(parent)) return false;
    if (searchInput && parent.contains(searchInput)) return false;
    if (containsSectionHeader(parent)) return false;
    if (titleEls.filter(t => parent.contains(t)).length > 1) return false;
    const matchLinks = [...parent.querySelectorAll('a[href*="/kurzy/zapas/"],a[href*="/live/zapas/"]')].filter(visible);
    if (matchLinks.length > 1) return false;
    const visKids = [...parent.children].filter(visible);
    if (visKids.filter(c => TIME_HINT.test(norm(c.innerText))).length > 1) return false;
    if (visKids.filter(c => c.matches(LIST_ITEM_SEL)).length > 1) return false;
    return true;
  };

  const rows = [];
  const seenRows = new Set();
  for (const titleEl of titleEls) {
    const scope = scopes.find(s => s.contains(titleEl));
    let row = titleEl;
    const semAncestor = titleEl.closest(ROW_SEL);
    const validSem = semAncestor && semAncestor !== titleEl && canClimbTo(semAncestor, scope) ? semAncestor : null;
    while (canClimbTo(row.parentElement, scope)) {
      const parent = row.parentElement;
      const curHasMeta = KICKOFF_HINT.test(norm(row.innerText));
      const parHasMeta = KICKOFF_HINT.test(norm(parent.innerText));
      const curIsSemantic = row.matches(ROW_SEL);
      if (curHasMeta) {
        if (curIsSemantic) break;
        if (validSem && validSem.contains(parent)) {
          row = parent;
          continue;
        }
        if (!parent.matches(ROW_SEL)) break;
      } else if (curIsSemantic && !parHasMeta && !parent.matches('a[href],[class*="SuggestionItem"]')) {
        break;
      }
      row = parent;
    }
    if (seenRows.has(row)) continue;
    seenRows.add(row);
    rows.push({row, titleEl});
  }

  const finalRows = rows.filter(item =>
    !rows.some(other => other !== item && item.row.contains(other.row))
  );

  const resolveClickTarget = (row, titleEl) => {
    const pick = el => {
      if (!el || !visible(el) || unsafeClick(el)) return null;
      if (getComputedStyle(el).pointerEvents === 'none') return null;
      return el;
    };
    const titleLink = titleEl.closest('a[href]');
    if (titleLink && row.contains(titleLink) && pick(titleLink)) return titleLink;
    if (row.matches('a[href]') && pick(row)) return row;
    const matchLinks = [...row.querySelectorAll('a[href*="/kurzy/zapas/"]')].filter(pick);
    if (matchLinks.length === 1) return matchLinks[0];
    const titleInteractive = titleEl.closest('[role="link"],[role="button"],button[type="button"]');
    if (titleInteractive && row.contains(titleInteractive) && pick(titleInteractive)) return titleInteractive;
    if (row.matches('[role="link"],[role="button"],button[type="button"]') && pick(row)) return row;
    if (pick(titleEl)) return titleEl;
    return pick(row);
  };

  const candidates = [];
  const targets = [];
  for (const {row, titleEl} of finalRows) {
    const target = resolveClickTarget(row, titleEl);
    if (!target) continue;
    let href = null;
    if (target.matches('a[href]')) {
      href = target.getAttribute('href');
    } else {
      const links = [...row.querySelectorAll('a[href]')].filter(visible);
      if (links.length === 1) href = links[0].getAttribute('href');
    }
    let rawLines = (row.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    if (rawLines.length === 1 && titleEl !== row) {
      const t = norm(titleEl.innerText);
      const r = norm(rawLines[0]);
      if (t && r.length > t.length && r.startsWith(t)) {
        rawLines = [t, r.slice(t.length).trim()];
      }
    }
    candidates.push({lines: rawLines, href});
    targets.push(target);
  }
  return {candidates, targets};
}"""


def _norm_text(text):
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFC', text).replace('\u00a0', ' ')).strip()


def _norm_event_title(text):
    return re.sub(r'\s+[-–—−]\s+', ' - ', _norm_text(text))


def _parse_tipsport_kickoff(subtitle, now_dt):
    """Parse Slovak Tipsport search subtitle kickoff date + HH:MM in Europe/Bratislava.

    Returns (date, hour, minute) on an unambiguous prematch kickoff, or None if
    missing, live, malformed, or containing multiple kickoffs.
    """
    text = _norm_text(subtitle)
    if not text or _TIPSPORT_LIVE_RE.search(text):
        return None
    match = _TIPSPORT_KICKOFF_RE.match(text)
    if not match:
        return None
    rest = text[match.end():]
    if _TIPSPORT_EXTRA_KICKOFF_RE.search(rest):
        return None
    hour, minute = int(match.group('hour')), int(match.group('minute'))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    today = now_dt.date()
    rel = match.group('rel')
    if rel:
        return today + timedelta(days=_TIPSPORT_REL_DAYS[rel.lower()]), hour, minute
    day, month = int(match.group('day')), int(match.group('month'))
    year_str = match.group('year')
    if year_str is not None:
        year = int(year_str) + 2000 if len(year_str) == 2 else int(year_str)
        try:
            return date(year, month, day), hour, minute
        except ValueError:
            return None
    for year in (today.year, today.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate >= today:
            return candidate, hour, minute
    return None


def _extract_tipsport_title_and_subtitle(lines, expected_title):
    """Match exact event title against row lines and return (matched, subtitle)."""
    clean = [t for t in (_norm_text(x) for x in lines) if t]
    while clean and not _HAS_ALNUM_RE.search(clean[0]):
        clean.pop(0)
    if not clean:
        return False, ''
    for k in range(1, len(clean) + 1):
        prefix = _norm_event_title(' '.join(clean[:k]))
        if prefix == expected_title:
            return True, ' '.join(clean[k:])
        if len(prefix) >= len(expected_title):
            break
    first = _norm_event_title(clean[0])
    if first.startswith(expected_title) and len(first) > len(expected_title):
        tail = first[len(expected_title):]
        if tail[0].isspace():
            rest = ' '.join([tail.strip(), *clean[1:]]).strip()
            if rest and _TIPSPORT_KICKOFF_RE.match(rest):
                return True, rest
    return False, ''


def _tipsport_href_state(href, leg):
    """Classify an anchor href on a Tipsport search row: 'match', 'none', or 'mismatch'."""
    if not href or not isinstance(href, str):
        return 'none'
    raw = href.strip()
    if not raw or raw == '#' or raw.lower().startswith('javascript:'):
        return 'none'
    resolved = urljoin('https://www.tipsport.sk/', raw)
    fid = str(leg.get('fixture') or '')
    event_url = (leg.get('deep_link') or {}).get('event_url') or ''
    if not fid or not event_url:
        return 'mismatch'
    if resolved in (event_url, event_url + '/co-sa-tipuje'):
        return 'match'
    if re.fullmatch(
        r'https://www\.tipsport\.sk/kurzy/zapas/[a-z0-9-]+/' + re.escape(fid) + r'(?:/co-sa-tipuje)?',
        resolved,
    ):
        return 'match'
    return 'mismatch'


def _select_tipsport_candidate(candidates, leg, *, now=None):
    """Return the unique verified candidate index for a Tipsport search modal, or None."""
    teams = _split_teams(leg.get('event_name') or '')
    if len(teams) != 2 or not all(t.strip() for t in teams):
        return None
    expected_title = _norm_event_title(leg['event_name'])
    native_start = leg.get('native_start')
    expected_dt = (
        datetime.fromtimestamp(native_start, TIPSPORT_TZ)
        if _num(native_start) and native_start > 0 else None
    )
    now_ts = _tipsport_clock() if now is None else now
    now_dt = datetime.fromtimestamp(now_ts, TIPSPORT_TZ)
    expected_youth = {
        m.group(0).upper()
        for field in (leg.get('event_name') or '', leg.get('native_competition') or '')
        for m in _YOUTH_TAG_RE.finditer(field)
    }

    matched = []
    ambiguous_same_team = False

    for idx, cand in enumerate(candidates):
        ok_title, subtitle = _extract_tipsport_title_and_subtitle(cand.get('lines') or (), expected_title)
        if not ok_title:
            continue
        href_state = _tipsport_href_state(cand.get('href'), leg)
        if href_state == 'mismatch':
            continue
        subtitle_norm = _norm_text(subtitle)
        if subtitle_norm:
            if _TIPSPORT_LIVE_RE.search(subtitle_norm):
                continue
            parsed = _parse_tipsport_kickoff(subtitle_norm, now_dt)
            if parsed is None or expected_dt is None:
                ambiguous_same_team = True
                continue
            sub_youth = {m.group(0).upper() for m in _YOUTH_TAG_RE.finditer(subtitle_norm)}
            if sub_youth - expected_youth:
                continue
            resolved_date, hour, minute = parsed
            if (resolved_date, hour, minute) != (expected_dt.date(), expected_dt.hour, expected_dt.minute):
                continue
            matched.append(idx)
        else:
            if href_state == 'match':
                matched.append(idx)
            else:
                ambiguous_same_team = True

    if ambiguous_same_team or len(matched) != 1:
        return None
    return matched[0]


def _poll_tipsport_suggestion(page, search, leg, denied, timeout_ms):
    """Poll Tipsport's search modal for a single unambiguously verified clickable target."""
    home, away = _split_teams(leg['event_name'])
    end = time.monotonic() + max(0.05, timeout_ms / 1000.0)
    while True:
        require(not denied and time.time() < leg['until'])
        search_el = None
        handle = None
        try:
            try:
                if search.count():
                    search_el = search.first.element_handle(timeout=1000)
            except BrowserTimeout:
                search_el = None
            if search_el is not None:
                handle = page.evaluate_handle(
                    _TIPSPORT_SEARCH_JS,
                    [search_el, {'home': home, 'away': away}],
                )
                candidates = handle.evaluate('res => res.candidates')
                idx = _select_tipsport_candidate(candidates, leg)
                if idx is not None:
                    target_handle = handle.evaluate_handle('(res, i) => res.targets[i]', idx)
                    target = target_handle.as_element()
                    if target is not None:
                        return target
                    target_handle.dispose()
        finally:
            if handle is not None:
                handle.dispose()
            if search_el is not None:
                search_el.dispose()
        rem = end - time.monotonic()
        if rem <= 0:
            return None
        page.wait_for_timeout(min(150, max(10, int(rem * 1000))))


def _check_proxy_failure():
    failed = _ACTIVE_PROXY_FAILED.get()
    if failed is not None and failed.is_set():
        raise ProxyFailure(PROXY_FAIL_MESSAGE)


def _register_thread_relay(proxy):
    ident = get_ident()
    with _RELAYS_LOCK:
        _THREAD_RELAYS.setdefault(ident, set()).add(proxy)


def _unregister_thread_relay(proxy):
    ident = get_ident()
    with _RELAYS_LOCK:
        bucket = _THREAD_RELAYS.get(ident)
        if bucket is not None:
            bucket.discard(proxy)
            if not bucket:
                _THREAD_RELAYS.pop(ident, None)


def _cancel_thread_relays(ident):
    with _RELAYS_LOCK:
        relays = list(_THREAD_RELAYS.get(ident) or ())
    for proxy in relays:
        try:
            proxy.close()
        except Exception:
            pass


def require(condition):
    if not condition:
        raise ValueError('unconfirmed')


def revalidate(key):
    conn = http.client.HTTPConnection('127.0.0.1', 18790, timeout=20)
    try:
        conn.request('POST', '/api/arb/revalidate', json.dumps({'key': key, 'force': True}),
                     {'Origin': ORIGIN, 'Content-Type': 'application/json'})
        response = conn.getresponse()
        require(response.status == 200)
        return json.load(response)
    finally:
        conn.close()


def inspector_get(path, **params):
    conn = http.client.HTTPConnection('127.0.0.1', 18790, timeout=12)
    try:
        conn.request('GET', path + '?' + urlencode(params))
        response = conn.getresponse()
        return json.load(response) if response.status == 200 else {}
    finally:
        conn.close()


def attempt_leg(request):
    """Unverified reference. Only Inspector may supply a destination; never use an import URL."""
    snapshot = request['leg']
    book = snapshot['bookmaker']
    fallback = dict(bookmaker=book, pick=False, deep_link={'event_url': HOME[book]})
    require(request.get('archive') is None)
    if request['live'] is not False:
        return fallback
    ids = {k: snapshot.get(k) or '' for k in FIELDS[:5]}
    if not ids['fixture'] or ids['source'] not in ('prematch', 'prematch-cdp'):
        return fallback
    current = inspector_get('/api/arb/leg', **ids)
    url = current.get('event_url')
    if not url or urlsplit(url).netloc != urlsplit(HOME[book]).netloc or urlsplit(url).scheme != 'https':
        return fallback
    mismatch = any(snapshot.get(k) and snapshot[k] != current.get(k)
                   for k in ('event_name', 'native_start', 'native_competition'))
    # Stake reuses 12/13 across totals. The snapshot must also identify the original line.
    needs_line = ((book == 'Stake' and current.get('type_id') in ('412', '314')) or
                  (book in ('NikeSK', 'Tipos') and current.get('market_name') != 'Zápas'))
    pick = (not mismatch and request['pick'] is True and all(ids.values()) and (current.get('price') or 0) > 1
            and (current.get('native_start') or 0) > time.time()
            and (not needs_line or (snapshot.get('selection_name') and
                                    (book == 'Stake' or snapshot.get('market_name'))))
            and all(not snapshot.get(k) or snapshot[k] == current.get(k)
                    for k in ('market_name', 'type_id', 'selection_name')))
    return dict(current, **ids, pick=bool(pick), mismatch=mismatch, deep_link={'event_url': url}, until=time.time()+45)


def guest_target(leg):
    fid, mid, sid = (leg[k] for k in ('fixture', 'market_id', 'selection_id'))
    url = leg['deep_link']['event_url']
    home, away = _split_teams(leg['event_name'])
    kind, name = leg['type_id'], leg['selection_name']
    require(home and away and home != away and name)
    if leg['bookmaker'] == 'TipsportSK':
        require(all(re.fullmatch('[1-9][0-9]*', x) for x in (fid, mid, sid)))
        require(re.fullmatch(r'https://www\.tipsport\.sk/kurzy/zapas/[a-z0-9-]+/' + fid, url))
        if kind == 'WINNER_WHOLE_MATCH':
            labels = {'1': home, '0': 'Remíza', '2': away, '10': 'Neprehra ' + home, '02': 'Neprehra ' + away}
            require(name in labels)
            return labels[name]
        # Other markets must show the exact native selection label beside the native IDs.
        return name
    require(leg['bookmaker'] == 'Stake' and re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', fid))
    require(re.fullmatch(r'https://stake\.com/sports/(?:[a-z0-9_-]+/){3}'
                         + str(int(leg['native_start'] * 1000)) + r'-[a-z0-9_-]+', url))
    require(mid == f'{fid}:mkt{kind}')
    if kind in ('412', '314'):
        if kind == '314':
            require('/sports/volleyball/' in url)
        require(leg['market_name'] == ('Total Sets' if kind == '314' else 'Total (Incl. Overtime and Penalties)')
                and re.fullmatch(r'(Over|Under) [0-9]+(?:\.[0-9]+)?', name)
                and sid == ('12' if name.startswith('Over ') else '13'))
    else:
        yes_no = {'74': 'Yes', '76': 'No'}
        teams = {'4': home, '5': away}
        markets = {
            '406': ('Winner (Incl. Overtime and Penalties)', teams),
            '1': ('1x2', {'1': home, '2': 'Draw', '3': away}),
            '10': ('Double Chance', {'9': home+' or Draw', '10': home+' or '+away, '11': 'Draw or '+away}),
            '419': ('Odd/Even (Incl. Overtime and Penalties)', {'70': 'Odd', '72': 'Even'}),
            '29': ('Both Teams to Score', yes_no),
            '75': ('1st Half - Both Teams to Score', yes_no),
            '95': ('2nd Half - Both Teams to Score', yes_no),
        }
        require(kind in markets and leg['market_name'] == markets[kind][0] and markets[kind][1].get(sid) == name)
        if kind == '419':
            require('/sports/ice-hockey/' in url)
        elif kind not in ('1', '406'):
            require('/sports/soccer/' in url)
    return name


def checked_pick(request, result, *, with_card=False):
    """Never navigate to a caller-provided URL. Bind consent to the whole production episode."""
    try:
        checked = checked_row(request, result, time.time())
    except (BetproofError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('unconfirmed') from exc
    row, legs = checked['row'], checked['row']['legs']
    index = request['index']
    require(type(index) is int and 0 <= index < len(legs))
    leg = legs[index]
    # checked_row deadline cez všetky nohy je tvrdejší než pôvodný per-leg termín.
    deadline = checked['deadline']
    link = leg['deep_link']
    book, fid, mid, sid = (leg[k] for k in ('bookmaker', 'fixture', 'market_id', 'selection_id'))
    require((book, fid, mid, sid) == tuple(link[k] for k in ('bookmaker', 'native_event_id', 'native_market_id', 'native_selection_id')))
    require(leg['source'] in ('prematch', 'prematch-cdp') and leg['price'] > 1)
    if book in GUEST:
        guest_target(leg)
    elif book in ('Tipos', 'Synottip'):
        host = 'tipkurz.etipos.sk' if book == 'Tipos' else 'sport.synottip.sk'
        require(all(re.fullmatch('[1-9][0-9]*', x) for x in (fid, mid, sid)))
        require(re.fullmatch(re.escape(f'https://{host}/zapas/{fid}') + 'cxx[0-9]+', link['event_url']))
        if book == 'Synottip' or leg['market_name'] == 'Zápas':
            require(leg['type_id'] == '19' and leg['market_name'] == 'Zápas'
                    and row['event']['sport'] in MATCH_SPORTS
                    and leg['selection_name'] in ('1', 'X', '0', '2'))
    else:
        require(book in ('FortunaSK', 'NikeSK') and link['capabilities']['prefill_betslip'] is True)
        if book == 'NikeSK':
            require(all(re.fullmatch('[1-9][0-9]{0,15}', x) and int(x) < 2**53 for x in (fid, mid, sid)))
            require(link['event_url'] == f'https://www.nike.sk/tipovanie/zapas/{fid}')
            require(link['betslip_url'] == f"{link['event_url']}?betId={mid}&selectionCode={sid}")
        else:
            option = re.fullmatch(r'ufo:opt:([a-z0-9]+-[a-z0-9]+)-([a-z0-9]+)-[a-z0-9]+', sid)
            require(option and fid == 'ufo:mtch:' + option[1] and mid == f'ufo:mkt:{option[1]}-{option[2]}')
            require(re.fullmatch(r'https://www\.ifortuna\.sk/stavkovanie/[a-z0-9/-]+\?filter=all&tab=offer', link['event_url']))
            require(link['betslip_url'] == link['event_url'] + '&productSelections=PREMATCH-' + sid.replace(':', '%3A'))
    target = dict(leg, until=deadline, pick=True, verified=True, sport=row['event']['sport'],
                  execution=(result.get('state') or {}).get('execution'))
    return (target, card_data(request, row, target)) if with_card else target


def _num(v):
    return type(v) in (int, float) and v == v and abs(v) != float('inf')


def _alloc_stakes(legs, alloc):
    keys = ('bookmaker', 'fixture', 'market_id', 'selection_id', 'outcome', 'price')
    require(isinstance(alloc, dict) and alloc.get('valid') is True)
    items = alloc.get('legs') or ()
    require(isinstance(items, (list, tuple)) and len(items) == len(legs))
    def ident(item):
        return tuple(item[k] for k in keys)
    require(sorted(map(ident, items), key=str) == sorted(map(ident, legs), key=str))
    stakes = {}
    for item in items:
        stake = item.get('stake')
        require(_num(stake) and 0 < stake < float('inf'))
        stakes[ident(item)] = stake
    return [stakes[ident(leg)] for leg in legs]



def _native_key(leg, fixture_key):
    return (leg.get('bookmaker'), leg.get(fixture_key) or leg.get('fixture_id') or leg.get('fixture'),
            leg.get('market_id'), leg.get('selection_id'))


def _proof_maps(legs, proof_legs, alloc_legs):
    """Exact bijection row legs <-> proof legs (fixture_id) <-> allocation legs."""
    require(isinstance(proof_legs, list) and isinstance(alloc_legs, (list, tuple))
            and len(proof_legs) == len(legs) and len(alloc_legs) == len(legs))
    rk = [_native_key(l, 'fixture') for l in legs]
    require(len(set(rk)) == len(rk) and all(all(k) for k in rk))
    rmap = {}
    for l in proof_legs:
        k = _native_key(l, 'fixture_id')
        require(k not in rmap)
        rmap[k] = l
    amap = {}
    for l in alloc_legs:
        k = _native_key(l, 'fixture')
        require(k not in amap)
        amap[k] = l
    require(set(rmap) == set(rk) and set(amap) == set(rk))
    return rmap, amap


def _pending_ok(row, proof, rmap, legs):
    """pending_recheck anomaly may survive a successful force revalidation:
    allowed only with force_fresh and every leg confirmed after requested_at."""
    if not row.get('pending_recheck'):
        return True
    if proof.get('force_fresh') is not True:
        return False
    req_at = proof.get('requested_at')
    if not _num(req_at):
        return False
    return all(_num(rmap[_native_key(leg, 'fixture')].get('confirmed_at'))
               and rmap[_native_key(leg, 'fixture')]['confirmed_at'] >= req_at
               for leg in legs)


def _fresh_proof(legs):
    """Every proof leg fresh: confirmed_at + quote_updated_at present, positive,
    sane. Age windows stay with the producer (Lane view already sanitized);
    here we bind identity/price/completion to the current row."""
    for rl, leg in legs:
        cat = rl.get('confirmed_at')
        require(_num(cat) and cat > 0)
        upd = rl.get('quote_updated_at')
        require(upd is None or (_num(upd) and upd > 0))
        require(rl.get('price') == leg.get('price'))


def _manual_axes(row):
    st, ss = row.get('settlement'), row.get('settlement_status')
    if st == 'verified' and ss == 'compatible':
        rules = True
    elif ss == 'unknown' and st in ('unverified', 'unknown', None):
        rules = False
    else:
        return None
    if (row.get('identity_verified') is True and row.get('identity_provisional') in (False, None)
            and row.get('klass') == 'confirmed'):
        ident = True
    elif (row.get('identity_verified') is False and row.get('identity_provisional') is True
            and row.get('klass') == 'provisional'):
        ident = False
    else:
        return None
    return rules, ident

def _pair_card(request, row, legs, stakes, i, deadline, manual):
    """Per-leg HUD card prep as in checked_pick/card_data. None = unsupported leg."""
    leg = legs[i]
    link = dict(leg['deep_link'])
    book, fid, mid, sid = (leg[k] for k in ('bookmaker', 'fixture', 'market_id', 'selection_id'))
    # Manual rows carry a blank deep_link (not actionable); hud_event_url is the
    # producer-supplied navigation URL. Never trust caller URLs.
    if not link.get('event_url') and leg.get('hud_event_url'):
        link['event_url'] = leg['hud_event_url']
    leg = dict(leg, deep_link=link)
    require(book in HOME and (book, fid, mid, sid) == tuple(link[k] for k in ('bookmaker', 'native_event_id', 'native_market_id', 'native_selection_id')))
    require(leg['source'] in ('prematch', 'prematch-cdp') and leg['price'] > 1)
    if book in GUEST:
        guest_target(leg)
    elif book in ('Tipos', 'Synottip'):
        host = 'tipkurz.etipos.sk' if book == 'Tipos' else 'sport.synottip.sk'
        require(all(re.fullmatch('[1-9][0-9]*', x) for x in (fid, mid, sid)))
        require(re.fullmatch(re.escape(f'https://{host}/zapas/{fid}') + 'cxx[0-9]+', link['event_url']))
    elif book == 'NikeSK':
        require(re.fullmatch('[1-9][0-9]*', fid))
        require(link['event_url'] == f'https://www.nike.sk/tipovanie/zapas/{fid}')
    else:
        require(book == 'FortunaSK' and re.fullmatch(
            r'https://www\.ifortuna\.sk/stavkovanie/(?:[a-z0-9-]+/){3}[a-z0-9-]+\?filter=all&tab=offer', link['event_url']))
    target = dict(leg, until=deadline, pick=False, verified=not manual, manual_review=manual,
                  stake=stakes[i], sport=row['event']['sport'])
    others = []
    hud = hud_leg(target)
    for j, other_leg in enumerate(legs):
        if j != i:
            others.append(dict(bookmaker=other_leg['bookmaker'], price=other_leg['price'],
                               market_name=other_leg['market_name'], selection_name=other_leg['selection_name'], stake=stakes[j]))
    require(others and 'stake' in hud)
    data = dict(key=row['key'], inspector_since=request['episode'], index=i,
                legs=[[l.get(k) for k in FIELDS] for l in legs])
    return hud, others, ORIGIN + '/operator/bettracker/#bt=' + quote(json.dumps(data), safe='')


def checked_pair(request, state):
    """Exact current pair from one GET /api/arb click. No revalidation, no retry.

    Real producer shapes (Lane.view): revalidation.legs carry fixture_id +
    confirmed_at/quote_updated_at/requested_at (no FIELDS names); allocation
    legs carry fixture. Estimated is manual review with at least one unverified
    axis: verified identity + unverified settlement, OR provisional identity
    + verified/unverified settlement. pending_recheck survives only with
    force_fresh + all legs confirmed after requested_at.
    """
    now = time.time()
    require(isinstance(request, dict) and isinstance(state, dict))
    require(request.get('mode', 'MANUAL') == 'MANUAL' and 'index' not in request and 'archive' not in request)
    key, episode, req_legs = request.get('key'), request.get('episode'), request.get('legs')
    require(isinstance(key, str) and key and _num(episode) and episode > 0)
    require(isinstance(req_legs, list) and len(req_legs) == 2
            and all(isinstance(l, list) and len(l) == len(FIELDS) for l in req_legs))
    require(state.get('running') is True and (state.get('eligibility') or {}).get('ok') is True and not state.get('error'))
    rows = [o for o in state.get('opportunities') or [] if isinstance(o, dict) and o.get('key') == key]
    require(len(rows) == 1)
    row = rows[0]
    legs = row.get('legs')
    require(isinstance(legs, list) and len(legs) == 2
            and [[leg.get(k) for k in FIELDS] for leg in legs] == [list(l) for l in req_legs])
    require(row.get('state') == 'active' and row.get('live') is False
            and row.get('active_since') == episode
            and row.get('settlement') != 'incompatible' and row.get('settlement_status') != 'incompatible')
    proof = row.get('revalidation') or {}
    # No blanket force_fresh requirement: a fresh PREMATCH server-revalidated
    # current positive valid allocation passes without it. pending_recheck is
    # the exception (below): it needs force_fresh + post-request confirmations.
    require(_num(proof.get('episode_since')) and proof.get('episode_since') == episode)
    manual = False
    if proof.get('status') == 'confirmed':
        require(row.get('actionable') is True and row.get('identity_verified') is True
                and not row.get('identity_provisional') and proof.get('guarantee_verified') is True
                and proof.get('quotes_fresh') is True
                and row.get('settlement_status') == 'compatible' and row.get('settlement') == 'verified')
        alloc = row.get('allocation')
        require(isinstance(alloc, dict) and alloc.get('guarantee_safe') is True and not alloc.get('preliminary'))
        stakes = _alloc_stakes(legs, alloc)
        rmap, amap = _proof_maps(legs, proof.get('legs') or (), alloc.get('legs') or ())
        require(_pending_ok(row, proof, rmap, legs))
        require(all(amap[_native_key(leg, 'fixture')].get('price') == leg.get('price') for leg in legs))
        _fresh_proof([(rmap[_native_key(leg, 'fixture')], leg) for leg in legs])
        terms = [request.get('until'), row.get('identity_valid_until'), row.get('actionable_until')]
    elif proof.get('status') == 'estimated':
        manual = True
        axes = _manual_axes(row)
        require(axes is not None)
        rules_ok, ident_ok = axes
        require(not (rules_ok and ident_ok))  # exactly one axis unverified
        require(row.get('actionable') is not True and proof.get('quotes_fresh') is True
                and proof.get('guarantee_verified') is not True)
        alloc = proof.get('allocation')
        require(isinstance(alloc, dict) and alloc.get('valid') is True
                and alloc.get('preliminary') is True
                and alloc.get('guarantee_safe') is not True and alloc.get('payout_basis') != 'legs_only'
                and alloc.get('states') and _num(alloc.get('profit_pct')) and alloc.get('profit_pct') > 0
                and _num(proof.get('estimated_profit')) and proof.get('estimated_profit') > 0
                and abs(float(proof['estimated_profit']) - float(alloc['profit_pct'])) < 0.01)
        stakes = _alloc_stakes(legs, alloc)
        rmap, _amap = _proof_maps(legs, proof.get('legs') or (), alloc.get('legs') or ())
        require(_pending_ok(row, proof, rmap, legs))
        _fresh_proof([(rmap[_native_key(leg, 'fixture')], leg) for leg in legs])
        if ident_ok:
            require(_num(row.get('identity_valid_until')) and row['identity_valid_until'] > now)
        prelim = row.get('preliminary_allocation')
        if isinstance(prelim, dict):
            require(_alloc_stakes(legs, prelim) == stakes)
        terms = [request.get('until'), row.get('manual_review_until')]
    else:
        raise ValueError('unconfirmed')
    terms += [leg.get('native_start') for leg in legs]
    require(all(_num(v) for v in terms))
    deadline = min(float(v) for v in terms)
    require(deadline > now)
    items, seen = [], set()
    for i, leg in enumerate(legs):
        book = leg['bookmaker']
        stake = stakes[i]
        try:
            require(book not in seen)
            card = _pair_card(request, row, legs, stakes, i, deadline, manual)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            card = None
        if card is None:
            notice = (f'{book}: {leg.get("market_name")} › {leg.get("selection_name") or leg.get("outcome")} — '
                      f'bez overenej trasy pomocníka, otvor zápas ručne a skontroluj tiket. '
                      f'Kurz {leg.get("price")} · navrhovaný vklad {stake:.2f} €'
                      + (' · manuálna kontrola zhody/pravidiel, over ručne.' if manual else ''))
            target = dict(leg, until=deadline, pick=False, verified=not manual, manual_review=manual, stake=stake)
        else:
            notice, target = None, card[0]
            target['execution'] = state.get('execution')
        seen.add(book)
        items.append(dict(leg=target, card=card, notice=notice, status='supported' if card else 'unsupported'))
    return dict(legs=items, manual_review=manual, deadline=deadline, row=row, proof=proof)


def hud_leg(leg):
    url = leg['deep_link']['event_url']
    target = dict(leg, mode='hud', routes=[url])
    book = leg['bookmaker']
    if book in GUEST:
        target['label'] = guest_target(leg)
        suffix = '/co-sa-tipuje' if book == 'TipsportSK' else {
            '419': '/markets/all', '75': '/markets/1st2ndhalfmarkets', '95': '/markets/1st2ndhalfmarkets',
        }.get(leg['type_id'])
        if suffix:
            target['routes'].append(url + suffix)
    elif book == 'FortunaSK' and 'selection_long' not in leg:
        target['selection_long'] = current_leg(leg).get('selection_long')
    elif book == 'Synottip' and leg['selection_name'] == '0' and (leg.get('outcome') or leg.get('role')) == 'draw':
        target['selection_name'] = 'X'
    return target


def card_data(request, row, leg):
    fields = ('bookmaker', 'fixture', 'market_id', 'selection_id', 'outcome', 'price')
    others = []
    target = hud_leg(leg)
    for i, current in enumerate(row['legs']):
        item, = [a for a in row['allocation']['legs'] if all(a[k] == current[k] for k in fields)]
        stake = item['stake']
        require(type(stake) in (float, int) and 0 < stake < float('inf'))
        if i == request['index']:
            target['stake'] = stake
        else:
            others.append(dict(bookmaker=current['bookmaker'], price=current['price'],
                               market_name=current['market_name'], selection_name=current['selection_name'], stake=stake))
    require(others and 'stake' in target)
    data = dict(key=row['key'], inspector_since=request['episode'], index=request['index'],
                legs=[[l.get(k) for k in FIELDS] for l in row['legs']])
    return target, others, ORIGIN + '/operator/bettracker/#bt=' + quote(json.dumps(data), safe='')


def card_route(url, leg):
    if leg['bookmaker'] == 'Tipos':
        url = re.sub(r'\?gameGroup=\d+$', '', url)
    return url in leg['routes']


def install_card(page, card):
    leg, others, url = card
    require(card_route(page.url, leg))
    cdp = page.context.new_cdp_session(page)
    frame = cdp.send('Page.getFrameTree')['frameTree']['frame']['id']
    world = cdp.send('Page.createIsolatedWorld', {'frameId': frame, 'worldName': 'manual-check'})
    expr = CALCULATOR + f'\n({HUD})({json.dumps(leg)}, {json.dumps(others)}, ({PICK}))'
    result = cdp.send('Runtime.evaluate', {'expression': expr, 'contextId': world['executionContextId']})
    require('exceptionDetails' not in result)
    poll = dict(objectId=result['result']['objectId'], functionDeclaration='function(){ return this(); }')

    def tick():
        try:
            state = cdp.send('Runtime.callFunctionOn', poll)['result'].get('value')
        except Error:
            return False  # navigation destroys the isolated world
        if state == 'record' and url:
            subprocess.run(['/usr/bin/open', url], timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return state in ('watch', 'record')
    return tick


ROOT = Path.home() / '.config/surebet-private/prefill'
DEFAULT_CHROME = ROOT / '159.0.8154.59/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'


def _unique_keys(items):
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


def _proxy(value):
    if value is None or value == 'direct':
        return None
    if type(value) is int:
        require(0 < value <= 65535)
        return value
    if isinstance(value, str):
        require(not re.search(r'[\s\x00-\x1f]|%(?![0-9a-fA-F]{2})', value))
        parsed = urlsplit(value)
        require(parsed.path in ('', '/') and not parsed.query and not parsed.fragment)
        scheme, host, port = parsed.scheme, parsed.hostname, parsed.port
        user, password = (unquote(x, errors='strict') if x is not None else None
                          for x in (parsed.username, parsed.password))
    else:
        require(isinstance(value, dict) and set(value) <= {'type','host','port','username','password'})
        scheme, host, port = value['type'], value['host'], value['port']
        user, password = value.get('username'), value.get('password')
    require(scheme in ('http', 'https') and type(port) is int and 0 < port <= 65535)
    require(isinstance(host, str) and re.fullmatch(r'[a-zA-Z0-9._:-]+', host))
    if user is not None or password is not None:
        require(isinstance(user, str) and user and ':' not in user and isinstance(password, str)
                and not re.search(r'[\x00-\x1f]', user + password))
    return scheme, host, port, user, password


def proxy_config(path, book):
    try:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as f:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= 65536)
            data = json.load(f, object_pairs_hook=_unique_keys)
        require(isinstance(data, dict) and not ('default' in data and '_default' in data))
        require(book in WINDOWS and set(data) <= WINDOWS.keys() | {'default','_default'})
        routes = {k: _proxy(v) for k, v in data.items()}
        return routes.get(book, routes.get('default', routes.get('_default')))
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        raise ProxyFailure('Skontroluj proxy.json a práva 0600.') from None


@contextmanager
def _proxy_port(route):
    if route is None or isinstance(route, int):
        yield route
        return
    try:
        from prefill_proxy import relay
    except ModuleNotFoundError:
        if __package__:
            from .prefill_proxy import relay
        else:
            from tools.prefill_proxy import relay
    with ExitStack() as stack:
        try:
            proxy = stack.enter_context(relay(*route))
        except Exception:
            raise ProxyFailure('Lokálne proxy sa nespustilo.') from None
        token = _ACTIVE_PROXY_FAILED.set(proxy.failed)
        _register_thread_relay(proxy)
        try:
            yield proxy.port
        except (Error, OSError, ValueError):
            if proxy.failed.is_set():
                raise ProxyFailure('Proxy je nedostupné alebo odmietlo prihlásenie.') from None
            raise
        finally:
            _unregister_thread_relay(proxy)
            _ACTIVE_PROXY_FAILED.reset(token)


def proxy_args(port):
    if port is None:
        return []
    require(type(port) is int and 0 < port <= 65535)
    return [f'--proxy-server=http://127.0.0.1:{port}', '--proxy-bypass-list=<-loopback>',
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', '--disable-quic',
            '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']


def _private_context(pw, book, port):
    require(book in WINDOWS)
    profile = ROOT / book
    for folder in (ROOT.parent, ROOT, profile):
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = folder.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
    # Dedicated browser process; no TCP debugger on the owner's authenticated profile.
    args = [f'--user-data-dir={profile}', '--remote-debugging-pipe', '--no-first-run',
            '--no-default-browser-check', '--window-size=1280,920', '--disable-extensions', *proxy_args(port), 'about:blank']
    return pw.chromium.launch_persistent_context(profile, executable_path='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', headless=False,
        no_viewport=True, ignore_default_args=True, args=args, timeout=12000)


@contextmanager
def private_page(pw, book):
    with _proxy_port(proxy_config(ROOT / 'proxy.json', book)) as port:
        context = _private_context(pw, book, port)
        try:
            page, = context.pages
            require(page.url == 'about:blank')
            yield page
        finally:
            context.close()


def executable():
    exe = os.environ.get('CHROME_FOR_TESTING', str(DEFAULT_CHROME))
    require(Path(exe).is_absolute() and Path(exe).is_file())
    return exe


def _chrome_for_testing_ready():
    try:
        executable()
        return True
    except (ValueError, OSError):
        return False


@contextmanager
def _track_guest_window():
    global _GUEST_WINDOWS_OPEN
    with _GUEST_WINDOWS_LOCK:
        _GUEST_WINDOWS_OPEN += 1
    try:
        yield
    finally:
        with _GUEST_WINDOWS_LOCK:
            _GUEST_WINDOWS_OPEN = max(0, _GUEST_WINDOWS_OPEN - 1)


def status_payload():
    """Passive diagnostic JSON for GET /status. Zero bookmaker pings, zero paths/secrets."""
    with _GUEST_WINDOWS_LOCK:
        open_guest = _GUEST_WINDOWS_OPEN
    busy = BUSY.locked()
    active_books = [book for book, lock in WINDOWS.items() if lock.locked()]
    return {
        'status': 'ok',
        'ok': True,
        'passive': True,
        'version': HELPER_VERSION,
        'support_matrix_version': SUPPORT_MATRIX_VERSION,
        'chrome_ready': _chrome_for_testing_ready(),
        'busy': busy,
        'state': 'busy' if busy else 'idle',
        'open_guest_windows': open_guest,
        'open_guest_window_warning': open_guest > 0,
        'active_books': active_books,
        'profile_empty_slip_click_supported': False,
        'empty_slip_guard': False,
    }


@contextmanager
def guest_page(pw, book):
    route = proxy_config(ROOT / 'proxy.json', book)
    if book == 'Tipos' and route is None and 'TIPOS_TEST_CONNECT_PORT' in os.environ:
        port = os.environ['TIPOS_TEST_CONNECT_PORT']
        require(port.isascii() and port.isdecimal())
        route = int(port)
    with _proxy_port(route) as port, _guest_browser(pw, book, proxy_args(port)) as page:
        yield page


@contextmanager
def _guest_browser(pw, book, args):
    exe = executable()
    if book not in GUEST:
        browser = pw.chromium.launch(executable_path=exe, headless=False,
                                     args=['--window-size=1200,940', *args], timeout=12000)
        try:
            with _track_guest_window():
                yield browser.new_page(no_viewport=True)
        finally:
            browser.close()
        return
    with tempfile.TemporaryDirectory(prefix='classic-guest-') as profile:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        chrome = subprocess.Popen([exe, '--user-data-dir=' + profile, f'--remote-debugging-port={port}',
                                   '--remote-debugging-address=127.0.0.1',
                                   '--no-first-run', '--window-size=1200,940', *args, 'about:blank'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            # Never attach to a pre-existing window, even if another process took the port.
            for _ in range(40):
                require(chrome.poll() is None)
                if subprocess.run(['/usr/sbin/lsof', '-anP', '-p', str(chrome.pid),
                                   f'-iTCP@127.0.0.1:{port}', '-sTCP:LISTEN'],
                                  stdout=subprocess.DEVNULL, timeout=2).returncode == 0:
                    break
                time.sleep(.1)
            else:
                raise ValueError('Chrome startup')
            browser = pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', timeout=5000)
            context, = browser.contexts
            page, = context.pages
            require(page.url == 'about:blank')
            with _track_guest_window():
                yield page
        finally:
            if chrome.poll() is None:
                chrome.terminate()
                try:
                    chrome.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    chrome.kill()
                    chrome.wait()


def open_guest(page, leg, denied, result):
    stake = leg['bookmaker'] == 'Stake'
    url = leg['deep_link']['event_url']
    home, away = _split_teams(leg['event_name'])
    page.set_default_timeout(6000)

    def ready():
        require(not denied and time.time() < leg['until'])

    def navigate(control):
        control.wait_for()
        ready()
        control.click()

    ready()
    root = 'https://stake.com/' if stake else 'https://www.tipsport.sk/'
    response = page.goto(root, wait_until='domcontentloaded', timeout=15000)
    require(response and response.status == 200 and not response.request.redirected_from and page.url == root)
    if stake:
        path = url[len(root)-1:]
        # Search includes competitions missing from the Top Sports sidebar.
        page.get_by_test_id('search').wait_for()
        ready()
        page.keyboard.press('Meta+k')
        navigate(page.get_by_text('Sportsbook', exact=True).first)
        ready()
        page.get_by_test_id('search').first.fill(home)
        links = page.locator(f'a[href="{path}"]')
        links.filter(has_text=re.compile('^' + re.escape(leg['event_name']) + '$')).wait_for()
        team = links.filter(has_text=re.compile('^(?:' + re.escape(home) + '|' + re.escape(away) + ')$'))
        navigate(team.first)
        page.wait_for_url(url)
        page.get_by_text(re.compile(': ' + re.escape(leg['event_name']) + r' \| Sports Betting$')).first.wait_for(state='attached')
        result['event'] = True
        if not leg['pick']:
            return
        if leg['type_id'] == '419':
            navigate(page.get_by_test_id('tab-all'))
            page.wait_for_url(url + '/markets/all')
        elif leg['type_id'] in ('75', '95'):
            navigate(page.get_by_test_id('tab-1st2ndhalfmarkets'))
            page.wait_for_url(url + '/markets/1st2ndhalfmarkets')
            header = page.get_by_text('Half - Both Teams to Score', exact=True)
            block = header.locator('xpath=ancestor::*[.//button[normalize-space(.)="2nd Half"]][1]')
            half = '1st Half' if leg['type_id'] == '75' else '2nd Half'
            period = block.get_by_role('button', name=half, exact=True)
            if period.get_attribute('aria-pressed') == 'false':
                navigate(period)
    else:
        # Existing homepage path is the only proven route: a direct document
        # request to the event URL was denied before (403 Document, STOP).
        # No fallback after any denial/challenge/redirect/mismatch/click:
        # optional banners are declined only when they actually appear, and
        # the suggestion wait polls for the exact event instead of counting
        # whatever rendered first (SPA hydration race on attempts 1-2).
        def decline_optional_text(text, timeout=3000):
            control = page.get_by_text(text, exact=True)
            try:
                control.first.wait_for(timeout=timeout)
            except BrowserTimeout:
                return
            ready()
            control.first.click()
        decline_optional_text('Odmietnuť všetko')
        decline_optional_text('NEMÁM ZÁUJEM')
        navigate(page.get_by_text('Hľadať', exact=True))
        search = page.get_by_placeholder('Hľadať v ponuke', exact=True)
        search.wait_for()
        ready()
        search.fill(home)

        def remaining_ms(cap=10000):
            require(not denied and time.time() < leg['until'])
            return max(500, min(cap, int((leg['until'] - time.time()) * 1000)))

        # Wait only decides the single unambiguously verified target; click happens
        # once outside any fallback/timeout handler (no fallback after a click).
        pass1_ms = max(500, min(6000, int(remaining_ms(12000) * 0.45)))
        chosen = _poll_tipsport_suggestion(page, search, leg, denied, pass1_ms)
        if chosen is None:
            ready()
            search.fill(f'{home} - {away}')
            chosen = _poll_tipsport_suggestion(page, search, leg, denied, remaining_ms(10000))
        require(chosen is not None)
        try:
            ready()
            chosen.click()
        finally:
            chosen.dispose()
        page.wait_for_url(url + '/co-sa-tipuje')
        require(not denied and time.time() < leg['until'])
        result['event'] = True
        if not leg['pick']:
            return
        page.get_by_text('Tiket je prázdny.', exact=True).wait_for()
        page.locator(f'[data-id="{leg["selection_id"]}"][data-event-id="{leg["market_id"]}"]').first.wait_for()
    ready()
    label = guest_target(leg)
    target = dict(leg, label=label, verify=False)
    select_once(page, target, result, denied)


def watch_access(page, leg):
    denied = []
    def observe(response):
        if response.headers.get('cf-mitigated') == 'challenge':
            denied.append('challenge')
            return
        if response.status not in (401, 403, 407, 429):
            return
        # A broken promotional image is not a ticket-builder response.
        if (leg['bookmaker'] == 'TipsportSK' and response.status == 403
                and response.request.resource_type == 'image'
                and response.url.startswith('https://www.tipsport.sk/imgproxy/')):
            return
        u = urlsplit(response.url)
        # The signed-out Fortuna page probes the account even with a usable public offer.
        if (leg['bookmaker'] == 'FortunaSK' and response.status == 401 and u.netloc == 'api.ifortuna.sk'
                and u.path in ('/v1/_validate-login-session', '/pams/api/v2/player/details')):
            return
        denied.append(f'{response.status} · {response.request.resource_type} · {u.hostname}')
    page.on('response', observe)
    return denied


def select_once(page, target, result, denied):
    # Read twice, click at most once. A price change after preview cancels the click.
    # The quote wait polls the whole PICK readiness condition (hydrated offer +
    # empty slip + exact identity), so its budget follows the leg deadline
    # instead of one fixed 10 s: slow SPA hydration under a proxy must not
    # starve a short deadline, and the wait itself never passes it in a way
    # that can click (clickPrice re-checks the deadline in-page).
    preview = dict(target, mode='quote')
    until = target.get('until')
    remaining = until - time.time() if _num(until) else 10.0
    timeout = int(max(1000, min(20000, remaining * 1000)))
    quote = page.wait_for_function(PICK, arg=preview, polling=200, timeout=timeout).json_value()
    require(not denied and isinstance(quote, dict) and quote['price'] > 1)
    result.update(event=True, market=True, selection=True, price=quote['price'])
    if target.get('verified') and quote['price'] != target['price']:
        result['message'] = 'Kurz sa zmenil. Nič som nepridal.'
        return
    target = dict(target, price=quote['price'], mode='select')
    page.wait_for_function(PICK, arg=dict(target, mode='preview'), polling=150, timeout=4000)
    require(not denied)
    result['added'] = None
    if page.evaluate(PICK, target) != 'clicked':
        result.update(added=False, message='Výber je prekrytý, zmenil sa kurz alebo uplynul čas. Nič som nepridal.')
        return
    require(not denied)
    proof = dict(target, verify=True)
    page.wait_for_function(PICK, arg=proof, timeout=8000)
    page.wait_for_timeout(300)
    require(not denied and page.evaluate(PICK, proof) is True and not denied)
    result.update(added=True, editable=True, message=f"Tiket: {target['market_name']} · "
                  f"{target.get('label') or target['selection_name']} · {quote['price']:.2f}. "
                  "Výber je na tikete, vklad je upraviteľný. Skontroluj predvolenú sumu.")


def nike_detail(response, leg):
    data = response.json()
    event, = [e for e in data['sportEvents'] if e['sportEventId'] == leg['fixture']]
    bet, = [b for b in data['bets'] if b['betId'] == leg['market_id']]
    require(event['isLive'] is False and event['tournamentId'] == leg['competition_id']
            and event['tournamentName'].strip() == leg['native_competition']
            and ' - '.join(event['participants']) == leg['event_name'].replace(' – ', ' - ')
            and bet['sportEventId'] == leg['fixture'] and str(bet['marketId']) == leg['type_id']
            and bet['header'] == leg['market_name'] and bet['game'] == 'Prematch'
            and bet['bettingState'] == 'RUNNING')
    if bet['header'] == 'Zápas':
        require(leg['selection_id'] in ('49', '88', '50', '51', '52', '53'))
    else:
        require(leg['selection_id'] in ('49', '50') and re.search(r' [+-]?\d+(?:[.,]\d+)?$', leg['selection_name']))
        teams = ' - '.join(event['participants'])
        header = bet['header'].removeprefix(teams + ' ')
        require(header == 'Handicap' or header.startswith('Počet '))
    cell, = [c for row in bet['selectionGrid'] for c in row
             if c['type'] == 'selection' and str(c['tip']) == leg['selection_id']]
    require(cell['name'] == leg['selection_name'] and cell['enabled'] is True and cell['locked'] is False)
    return dict(expiration=event['expiration'], native_price=cell['odds'])


def decline_optional(page, book, denied):
    if book == 'Synottip':
        customize = page.locator('#CybotCookiebotDialogBodyLevelButtonCustomize')
        refuse = page.locator('#CybotCookiebotDialogBodyButtonDecline')
    elif book == 'Tipos':
        customize = None
        refuse = page.locator('#CybotCookiebotDialogBodyButtonDecline').filter(has_text=re.compile(r'^\s*Odmietnuť\s*$', re.I))
    else:
        customize = None
        refuse = page.locator('button.uc-deny-button').filter(has_text=re.compile('odmietnuť|len nevyhnutné', re.I))
    try:
        (customize or refuse).wait_for(timeout=2500)
    except BrowserTimeout:
        return
    require(not denied)
    if customize and not refuse.is_visible():
        customize.click(timeout=2500)
        prefix = 'CybotCookiebotDialogBodyLevelButton'
        for category in ('Preferences', 'Statistics', 'Marketing'):
            control = page.locator('#' + prefix + category + 'Inline')
            if control.is_checked():
                require(not denied)
                control.uncheck(timeout=2500)
        require(not page.locator('#CybotCookiebotDialog input:enabled:checked').count())
    require(not denied)
    refuse.click(timeout=2500)
    refuse.wait_for(state='hidden', timeout=2500)


def inspect_attempt(page, leg):
    book = leg['bookmaker']
    url = leg['deep_link']['event_url']
    result = dict(added=False, message='Zápas alebo pôvodný výber sa nepodarilo jednoznačne potvrdiť.')
    denied = watch_access(page, leg)
    response = None
    try:
        if url == HOME[book]:
            response = page.goto(url, wait_until='domcontentloaded', timeout=12000)
            require(response and response.ok and not denied)
            result['message'] = 'Zápas sa nedá potvrdiť. Otvorená ponuka na ručné vyhľadanie.'
        elif book in GUEST:
            open_guest(page, leg, denied, result)
        else:
            details = []
            def observe(response):
                u = urlsplit(response.url)
                if (u.netloc == 'www.nike.sk' and u.path.endswith('/boxes/extended/sport-event-id')
                        and parse_qs(u.query).get('sportEventId') == [leg['fixture']]):
                    details.append(response)
            if book == 'NikeSK':
                page.on('response', observe)
            response = page.goto(url, wait_until='domcontentloaded', timeout=12000)
            if response and (page.url != url or response.request.redirected_from):
                result.update(event=False, message='Presmerovanie mimo pôvodného detailu. Tiket som nezmenil.')
            require(response and response.ok and not denied and page.url == url and not response.request.redirected_from)
            if book == 'NikeSK':
                page.locator('[data-atid=bet-group-view] .bet-left').first.wait_for(timeout=10000)
                decline_optional(page, book, denied)
                result['event'] = page.locator(f'[data-match-id="{leg["fixture"]}"]').count() > 0
            elif book in ('Tipos', 'Synottip'):
                page.locator('.event-detail-title').wait_for(timeout=8000)
                result['event'] = page.locator('.event-detail-title').inner_text().strip() == leg['event_name']
                decline_optional(page, book, denied)
            elif book == 'FortunaSK':
                teams = _split_teams(leg['event_name'])
                require(len(teams) == 2)
                if not leg['pick']:
                    page.wait_for_function(r"""teams => teams.every(t => document.body.innerText.split('\n').includes(t))""",
                                           arg=teams, timeout=8000)
                    result['event'] = page.url == url
                # With a pick, select_once polls the full PICK condition
                # (teams, competition, hydrated odds button, empty slip)
                # under the leg deadline and sets event=True only on a
                # confirmed quote; a failed hydration on a 200 shell must
                # not report event=True (a separate teams-only wait would
                # also spend the same budget twice).
                decline_optional(page, book, denied)
            if leg['pick']:
                if book == 'Tipos' and leg['market_name'] != 'Zápas':
                    require(result['event'] and not denied and time.time() < leg['until'])
                    tab = 'Handicap' if leg['market_name'].startswith('Handicap') else {
                        'Celkový počet gólov': 'Góly', 'Počet gólov': 'Góly',
                        'Celkový počet bodov': 'Body', 'Počet bodov': 'Body',
                    }.get(leg['market_name'])
                    if tab and not page.evaluate(PICK, dict(leg, mode='page')):
                        tabs = page.locator('.event-detail-tabs div[data-test-role="game-group-tabs__item"]')
                        control = tabs.filter(has_text=re.compile(r'^\s*' + tab + r'\s*$'))
                        if control.count() == 1:
                            require(not denied and time.time() < leg['until'] and
                                    not control.evaluate('e => !!e.closest("form,button,a,[inert],[aria-disabled=true]")'))
                            control.click(timeout=2500)
                if book in ('NikeSK', 'Tipos') and leg['market_name'] != 'Zápas':
                    # No click on an unsupported or unbound line; the HUD can still compare the offer.
                    require(result['event'] and not denied)
                    quote = page.wait_for_function(PICK, arg=dict(leg, mode='page'),
                                                   polling=200, timeout=8000).json_value()
                    require(not denied and isinstance(quote, dict) and quote['price'] > 1)
                    result.update(market=True, selection=True, price=quote['price'])
                    if time.time() >= leg['until']:
                        result['message'] = 'Návrh Inspectora vypršal. Obnov zoznam.'
                        return result
                    if quote['price'] != leg['price']:
                        result['message'] = f"Kurz sa zmenil na {quote['price']:.2f}. Tiket sa nezmenil."
                        return result
                    if not (details if book == 'NikeSK' else tab):
                        result.update(page_only=True, message=f"Kurz na stránke: {quote['price']:.2f}. Tiket sa nezmenil.")
                        return result
                target = dict(leg, verify=False)
                if book == 'NikeSK':
                    require(result['event'])
                    require(details and not denied)
                    target.update(nike_detail(details[-1], leg))
                elif book in ('Tipos', 'Synottip'):
                    if leg.get('sport') not in MATCH_SPORTS:
                        result['message'] = 'Šport nemá overené označenie trhu. Tiket som nezmenil.'
                        return result
                    target['sport_label'] = MATCH_SPORTS[leg['sport']]
                    require(result['event'] and all(re.fullmatch('[1-9][0-9]*', leg[k])
                                                    for k in ('fixture','market_id','selection_id')))
                    if leg['market_name'] == 'Zápas':
                        require(leg['type_id'] == '19')
                    else:
                        require(book == 'Tipos' and re.search(r'\d', leg['selection_name']) and
                                re.fullmatch('[1-9][0-9]*', leg['type_id']) and leg['type_id'] != '19')
                    if leg['selection_name'] == '0' and leg['role'] == 'draw':
                        target['selection_name'] = 'X'
                require(not denied)
                select_once(page, target, result, denied)
        if result.get('event') and not leg['pick']:
            result['message'] = 'Zápas otvorený. Pôvodný výber nie je potvrdený, tiket sa nezmenil.'
    except ProxyFailure:
        raise
    except (Error, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        _check_proxy_failure()
        if result['added'] is None:
            result['message'] = 'Obsah tiketu nepotvrdený. Skontroluj okno, klik sa nezopakuje.'
        elif response is None and book not in GUEST and isinstance(exc, Error):
            if isinstance(exc, BrowserTimeout):
                result.update(error='navigation_timeout', message='Stránka sa nenačítala do 12 s. Skontroluj sieť a proxy.')
            else:
                result.update(error='navigation_failed', message='Načítanie stránky zlyhalo. Skontroluj pripojenie a proxy.')
        elif result.get('event'):
            result['message'] = 'Zápas otvorený, trh alebo výber sa nepodarilo jednoznačne identifikovať.'
    if leg.get('mismatch'):
        result.update(event=None, message='Údaje zápasu sa zmenili. Skontroluj názov, súťaž a čas. Bez výberu.')
    if denied:
        note = f'Stávkovka odmietla načítanie ({denied[0]}).'
        result['message'] = (result['message'] + ' ' + note if result['added'] is not False
                             else note + ' Pokus zastavený.')
    return result


def current_leg(leg):
    current = inspector_get('/api/arb/leg', **{k: leg[k] for k in FIELDS[:5]})
    require(current.get('event_url') == leg['deep_link']['event_url'] and current.get('price') == leg['price']
            and all(current.get(k) == leg[k] for k in FIELDS[7:] + ('type_id',)))
    return current


def open_pick(page, leg):
    require(time.time() < leg['until'])
    if leg['bookmaker'] in ('FortunaSK', 'NikeSK', 'Synottip', 'Tipos'):
        leg = dict(leg, **current_leg(leg))
    return inspect_attempt(page, leg)


class ProfileBusy(Exception):
    pass


class ProxyFailure(ValueError):
    """Proxy config/connection failure. Workers show only the fixed safe text."""
    pass


PROXY_FAIL_MESSAGE = 'Proxy zlyhalo, skontroluj proxy.json a prihlásenie; bez priameho spojenia.'


def open_cards(items):
    """Start one thread per supported leg; each owns its Playwright + context.

    Returns (results, threads). Threads run concurrently (leg 2 never waits
    for leg 1's page.goto) and keep their window open independently until the
    user closes it or dismisses the HUD. Partial success is reported per leg;
    a failed leg never claims 'launched' for the pair.
    """
    results = [None] * len(items)
    threads = []
    seen = set()
    state_lock = Lock()
    for idx, item in enumerate(items):
        leg, card = item['leg'], item.get('card')
        book = leg['bookmaker']
        if card is None:
            results[idx] = dict(bookmaker=book, status='unsupported',
                                message=item.get('notice') or f'{book}: bez overenej trasy pomocníka, otvor zápas ručne.')
            seen.add(book)
            continue
        if book in seen:
            results[idx] = dict(bookmaker=book, status='unsupported',
                                message=f'{book}: druhý tiket tej istej stávkovky v jednom profile neotvárame, skontroluj ručne.')
            continue
        seen.add(book)
        results[idx] = dict(bookmaker=book, status='failed',
                            message=f'{book}: okno sa nepodarilo otvoriť, skontroluj Chrome.')
        if leg.get('demo'):
            item = dict(item, slot=Lock())
        done = Event()
        cancel = Event()
        thread = Thread(target=_card_worker, args=(idx, item, results, done, cancel, state_lock),
                        daemon=True, name=f'prefill-{book}')
        thread._done = done
        thread._cancel = cancel
        thread._state_lock = state_lock
        threads.append(thread)
    for thread in threads:
        thread.start()
    return results, threads


def _card_worker(idx, item, results, done, cancel=None, state_lock=None):
    leg, card = item['leg'], item.get('card')
    book = leg['bookmaker']
    slot = item.get('slot') if leg.get('demo') else WINDOWS.get(book)
    if slot is None or not slot.acquire(False):
        with (state_lock if state_lock is not None else ExitStack()):
            if cancel is None or not cancel.is_set():
                results[idx] = dict(bookmaker=book, status='unsupported',
                                    message=f'{book}: profil už používa iné okno, zatvor ho a otvor ručne.')
        done.set()
        return

    def cancelled():
        return cancel is not None and cancel.is_set()

    def set_outcome(val, *, only_unlaunched=False):
        with (state_lock if state_lock is not None else ExitStack()):
            if cancelled():
                return False
            if only_unlaunched and results[idx].get('status') == 'launched':
                return False
            results[idx] = val
            return True

    tick = None
    try:
        if cancelled():
            return
        with sync_playwright() as pw:
            if cancelled():
                return
            if leg.get('demo'):
                with tempfile.TemporaryDirectory(prefix='prefill-preview-') as profile:
                    if cancelled():
                        return
                    context = pw.chromium.launch_persistent_context(
                        profile, executable_path=executable(), headless=False,
                        args=['--no-first-run', '--window-size=1200,940'], timeout=12000)
                    try:
                        if cancelled():
                            return
                        page = context.pages[0]
                        page.context.set_offline(True)
                        page.set_content('<html lang="sk"><title>Ukážka HUD</title><body style="font:18px system-ui;margin:5%">'
                                         '<h1>Ukážka HUD</h1><p>Vymyslený zápas bez spojenia so stávkovkou.</p>'
                                         '<p>V karte vľavo dole otvor ručný záznam v BetTrackeri. Formulár sa nedá odoslať.</p></body></html>')
                        if cancelled():
                            return
                        tick = install_card(page, card)
                        if not set_outcome(dict(bookmaker=book, status='launched',
                                                message='Ukážka HUD: kontrola otvorená, výber aj podanie sú ručné.')):
                            return
                        done.set()
                        _watch(tick, cancel)
                    finally:
                        context.close()
            else:
                if cancelled():
                    return
                with private_page(pw, book) as page:
                    if cancelled():
                        return
                    denied = watch_access(page, leg)
                    require(time.time() < leg['until'])
                    response = page.goto(card[0]['routes'][-1], wait_until='domcontentloaded', timeout=12000)
                    if cancelled():
                        return
                    require(response and response.ok and not response.request.redirected_from and not denied)
                    tick = install_card(page, card)
                    if not set_outcome(dict(bookmaker=book, status='launched',
                                            message=f'{book}: kontrola otvorená, výber aj podanie sú ručné.')):
                        return
                    done.set()
                    _watch(tick, cancel)
    except BrowserTimeout:
        set_outcome(dict(bookmaker=book, status='failed', message=f'{book}: vypršal čas otvorenia. Skontroluj Chrome a proxy.'))
    except ProxyFailure:
        set_outcome(dict(bookmaker=book, status='failed', message=PROXY_FAIL_MESSAGE))
    except ProfileBusy:
        set_outcome(dict(bookmaker=book, status='unsupported',
                         message=f'{book}: profil už používa iné okno, zatvor ho a otvor ručne.'))
    except Exception:
        # Generic only: never leak exception text (URLs, proxy, account data).
        set_outcome(dict(bookmaker=book, status='failed',
                         message=f'{book}: okno sa nepodarilo otvoriť, skontroluj Chrome.'),
                    only_unlaunched=True)
    finally:
        done.set()
        slot.release()


def _watch(tick, cancel=None):
    """Keep the window open until the user closes it / dismisses the HUD.

    HUD expiry alone does NOT close a visible profile: tick() returns
    'watch' while the panel exists (expired state is shown inside the HUD);
    only 'closed'/'record' or a destroyed world ends the watch.
    """
    while tick and not (cancel is not None and cancel.is_set()) and tick():
        time.sleep(0.4)

def preview_items():
    def card(book, other_book, me, other):
        leg = dict(demo=True, routes=['about:blank'], bookmaker=book, event_name='Modrí - Bieli',
                   market_name='Víťaz', selection_name=me, price=2.1, stake=50.0, until=time.time()+600)
        other_leg = dict(bookmaker=other_book, market_name='Víťaz', selection_name=other, price=2.1, stake=50.0)
        return dict(leg=dict(leg), card=(leg, [other_leg], ORIGIN + '/operator/bettracker/#hud-demo'), notice=None)
    return [card('Tipos', 'Niké', 'Modrí', 'Bieli'), card('NikeSK', 'Tipos', 'Bieli', 'Modrí')]



class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, message):
        body = json.dumps(message if isinstance(message, dict) else {'message': message}).encode()
        self.send_response(status)
        self.send_header('Access-Control-Allow-Origin', ORIGIN)
        self.send_header('Access-Control-Allow-Methods', 'GET' if self.path == '/status' else 'POST')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self, paths=('/prefill', '/attempt', '/hud', '/profile', '/preview', '/hud-pair')):
        return (self.path in paths and self.headers.get_all('Host') == [HOST]
                and self.headers.get_all('Origin') == [ORIGIN])

    def do_GET(self):
        if not self.allowed(('/status',)):
            return self.reply(403, 'Nepovolený pôvod alebo cesta.')
        self.reply(200, status_payload())

    def do_OPTIONS(self):
        self.reply(200 if self.allowed() or self.allowed(('/status',)) else 403, '')

    def do_POST(self):
        if not self.allowed() or self.headers.get('Content-Type') != 'application/json':
            return self.reply(403, 'Nepovolený pôvod alebo formát.')
        if not BUSY.acquire(False):
            return self.reply(409, 'Práve sa overuje iný tiket.')
        locked = True
        window = None
        try:
            self.connection.settimeout(5)
            size = int(self.headers['Content-Length'])
            require(0 < size <= 16384)
            request = json.loads(self.rfile.read(size))
            require(isinstance(request, dict) and request.get('mode', 'MANUAL') == 'MANUAL')
            attempt = self.path == '/attempt'
            private = self.path == '/hud'
            preview = self.path == '/preview'
            profile = self.path == '/profile'
            tick = None
            pair = self.path == '/hud-pair'
            if pair or preview:
                if pair:
                    require(isinstance(request.get('key'), str) and request['key']
                            and _num(request.get('until')))
                    items = checked_pair(request, inspector_get('/api/arb'))['legs']
                else:
                    require(request == {})
                    items = preview_items()
                # Per-window threads own Playwright+context and run in parallel;
                # reply waits only for each thread's launch outcome, never for
                # the other leg's page load, and only claims launched legs.
                results, threads = open_cards(items)
                end = time.monotonic() + _PAIR_LAUNCH_TIMEOUT
                for thread in threads:
                    thread._done.wait(timeout=max(0.0, end - time.monotonic()))
                locks = {getattr(t, '_state_lock', None) for t in threads} - {None}
                with (next(iter(locks)) if len(locks) == 1 else ExitStack()):
                    for thread in threads:
                        if not thread._done.is_set():
                            cancel = getattr(thread, '_cancel', None)
                            if cancel is not None:
                                cancel.set()
                            if thread.ident is not None:
                                _cancel_thread_relays(thread.ident)
                    snapshot = [dict(r) if isinstance(r, dict) else r for r in results]
                join_end = time.monotonic() + min(0.25, _PAIR_LAUNCH_TIMEOUT)
                for thread in threads:
                    cancel = getattr(thread, '_cancel', None)
                    if cancel is not None and cancel.is_set():
                        thread.join(timeout=max(0.0, join_end - time.monotonic()))
                launched = [r for r in snapshot if r and r.get('status') == 'launched']
                notes = ' '.join(r['message'] for r in snapshot if r and r.get('status') != 'launched')
                if pair:
                    message = (f'Otvorené nohy: {", ".join(r["bookmaker"] for r in launched)}. '
                               'Výber aj podanie sú ručné.' + (f' {notes}' if notes else '')
                               if launched else notes)
                else:
                    message = (f'Ukážka HUD otvorená pre: {", ".join(r["bookmaker"] for r in launched)}.'
                               + (f' {notes}' if notes else '') if launched else 'Ukážku sa nepodarilo otvoriť.')
                self.reply(200 if launched else 409, dict(message=message, legs=snapshot))
                return
            elif profile:
                book = request['bookmaker']
                require(set(request) == {'bookmaker'} and book in HOME)
                slot, launch = WINDOWS[book], private_page
            else:
                if attempt:
                    leg = attempt_leg(request)
                    card = None
                else:
                    require(isinstance(request['key'], str) and request['key'] and request['until'] > time.time())
                    leg, card = checked_pick(request, revalidate(request['key']), with_card=True)
                book = leg['bookmaker']
                slot, launch = WINDOWS[book], private_page if private else guest_page
            if not slot.acquire(False):
                return self.reply(409, 'Najprv skontroluj a zatvor predchádzajúce okno tejto stávkovky.')
            window = slot
            with sync_playwright() as pw, launch(pw, book) as page:
                try:
                    if profile:
                        response = page.goto(HOME[book], wait_until='domcontentloaded', timeout=12000)
                        require(response and response.ok)
                        message = f'{book}: prihlás sa ručne. Pred kontrolou tiketu zatvor okno profilu.'
                    elif private:
                        denied = watch_access(page, leg)
                        require(time.time() < leg['until'])
                        response = page.goto(card[0]['routes'][-1], wait_until='domcontentloaded', timeout=12000)
                        require(response and response.ok and not response.request.redirected_from and not denied)
                        tick = install_card(page, card)
                        message = 'Kontrola v súkromnom profile. Výber aj podanie sú ručné.'
                    else:
                        message = inspect_attempt(page, leg) if attempt else open_pick(page, leg)
                        _check_proxy_failure()
                        # Losing a page context or an unsupported HUD cannot undo a slip click.
                        try:
                            if attempt and leg.get('until') and not leg.get('mismatch') and leg.get('market_name'):
                                expected = request['leg'].get('price')
                                if _num(expected) and expected > 1:
                                    card = hud_leg(dict(leg, price=expected)), [], None
                            if card and not message.get('error') and card_route(page.url, card[0]):
                                tick = install_card(page, card)
                        except (Error, KeyError, TypeError, ValueError, OSError, http.client.HTTPException):
                            message['message'] += ' HUD nie je dostupný. Skontroluj tiket v okne.'
                except ProxyFailure:
                    raise
                except (Error, ValueError):
                    _check_proxy_failure()
                    if private or profile:
                        raise
                    self.reply(409, 'Výber nepotvrdený. Skontroluj samostatné okno. Pridanie sa nezopakuje.')
                else:
                    ok = profile or private or attempt or message.get('added') is True or message.get('page_only')
                    self.reply(200 if ok else 409, message)
                    if isinstance(message, dict) and message.get('error'):
                        return  # Do not keep a stalled navigation or its window lock alive.
                locked = False
                BUSY.release()
                while page.context.pages:
                    page.context.pages[0].wait_for_timeout(400)
                    if tick and not tick():
                        tick = None
        except BrowserTimeout:
            if locked:
                self.reply(409, 'Vypršal čas otvorenia. Skontroluj Chrome a proxy.')
        except ProxyFailure:
            if locked:
                self.reply(409, 'Chyba proxy. Skontroluj proxy.json, práva 0600 a prihlásenie. Bez priameho spojenia.')
        except (Error, OSError, http.client.HTTPException, KeyError, TypeError, ValueError, AttributeError):
            if locked:
                self.reply(409, 'Nepotvrdená príležitosť alebo nedostupný Chrome. Obnov zoznam.')
        finally:
            if window is not None:
                window.release()
            if locked:
                BUSY.release()


if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', 18791), Handler).serve_forever()

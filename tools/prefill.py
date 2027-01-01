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
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from surebet.chrome_flags import chrome_keychain_args
from surebet.inspector.betproof import BetproofError, FIELDS, checked_row
from surebet.execution_policy import BOOKMAKER_STORNO, evaluate_pair_risk
try:
    import prefill_selectors
    import prefill_cdp
except ModuleNotFoundError:
    if __package__:
        from . import prefill_selectors, prefill_cdp
    else:
        from tools import prefill_selectors, prefill_cdp

ORIGIN = 'http://127.0.0.1:18790'
HOST = '127.0.0.1:18791'
PICK = Path(__file__).with_suffix('.js').read_text(encoding='utf-8')
HUD = Path(__file__).with_name('prefill_hud.js').read_text(encoding='utf-8')
_STATIC = Path(__file__).resolve().parents[1] / 'surebet/inspector/static'
CALCULATOR = '\n'.join((_STATIC / name).read_text(encoding='utf-8') for name in ('execution.js', 'assisted.js'))
BUSY = Lock()
# Allow the other legs of the opportunity, but never stack windows for one bookmaker.
GUEST = ('Stake', 'TipsportSK')
MATCH_SPORTS = {
    'soccer': 'Futbal',
    'basketball': 'Basketbal',
    'handball': 'Hádzaná',
    'icehockey': 'Hokej',
    'tennis': 'Tenis',
    'volleyball': 'Volejbal',
    'tabletennis': 'Stolný tenis',
}
HOME = {'FortunaSK': 'https://www.ifortuna.sk/', 'NikeSK': 'https://www.nike.sk/tipovanie',
        'Tipos': 'https://tipkurz.etipos.sk/', 'Synottip': 'https://sport.synottip.sk/',
        'Stake': 'https://stake.com/', 'TipsportSK': 'https://www.tipsport.sk/',
        'MonacoBetSK': 'https://kurzy.monacobet.sk/kurzy'}
WINDOWS = {book: Lock() for book in HOME}
HELPER_VERSION = '1.0.0'
_DEFAULT_SUPPORT_MATRIX_VERSION = '2026-12-16.1'
try:
    from surebet.inspector.prefill_support import MATRIX_VERSION as SUPPORT_MATRIX_VERSION
except Exception:
    SUPPORT_MATRIX_VERSION = _DEFAULT_SUPPORT_MATRIX_VERSION
PROFILE_EMPTY_SLIP_CLICK_SUPPORTED = {
    'FortunaSK': True,
    'NikeSK': True,
    'Tipos': True,
    'Synottip': True,
    'TipsportSK': True,
    'Stake': True,
    'MonacoBetSK': True,
}
STAKE_INPUT_PREFILL_SUPPORTED = {
    'FortunaSK': True,
    'NikeSK': True,
    'Tipos': True,
    'Synottip': True,
    'TipsportSK': True,
    'Stake': True,
    'MonacoBetSK': True,
}
_STATUS_LOCK = Lock()
_OPEN_GUEST_WINDOWS = 0
_ACTIVE_BOOKS: dict[str, int] = {}
_FORTUNA_EVENT_URL_RE = re.compile(
    r'https://www\.ifortuna\.sk/stavkovanie/[a-z0-9-]+(?:/[a-z0-9-]+)+\?filter=all&tab=offer'
)
_MONACOBET_EVENT_URL_RE = re.compile(
    r'https://kurzy\.monacobet\.sk/kurzy(?:/[a-z0-9_/-]+)?'
)
_NIKE_LINE_RE = re.compile(r' [+-]?\d+(?:[.,]\d+)?$')
_NIKE_HANDICAP_LINE_RE = re.compile(r' [+-]\d+(?:[.,]\d+)?$')
_NIKE_HANDICAP_HEADER_RE = re.compile(r'\bhandicap\b', re.IGNORECASE)
_NIKE_LINED_HEADER_RE = re.compile(r'(?:\bhandicap\b|\bpočet\b|\bpoč\.|\bgóly\b|\bbody\b)', re.IGNORECASE)
_BETSYS_3WAY_SPORTS = frozenset({'soccer', 'basketball', 'handball', 'icehockey'})
_BETSYS_WINNER_3W_TYPES = frozenset({'19', '64', '81', '105', '187'})
_BETSYS_WINNER_2W_TYPES = frozenset({'2', '13', '100', '6', '277', '21', '112'})
_BETSYS_HANDICAP_2W_TYPES = frozenset({
    '3', '9', '24', '68', '85', '101', '113', '114', '115', '175',
    '182', '189', '190', '191', '192', '196', '265', '279',
})
_BETSYS_HANDICAP_3W_TYPES = frozenset({'22', '169', '487'})
_BETSYS_TOTALS_TYPES = frozenset({
    '4', '7', '25', '27', '28', '69', '70', '71', '89', '90', '91',
    '102', '107', '108', '109', '170', '171', '183', '184', '185',
    '194', '195', '197', '243', '244', '245', '246', '266', '280',
    '350', '430', '431', '432', '433', '434', '435', '436', '437',
    '438', '439', '440', '441', '442', '755', '756',
})
_BETSYS_TAB_RULES = (
    ('handicap', 'Handicap'),
    ('gól', 'Góly'),
    ('bod', 'Body'),
    ('set', 'Sety'),
    ('gem', 'Gemy'),
    ('polčas', 'Polčasy'),
)
_TIPSPORT_WINNER_FAMILIES = frozenset({
    'WINNER_WHOLE_MATCH',
    'WINNER_3W',
    'WINNER_2W',
    'WINNER_FINAL_DECISION',
    'DRAW_NO_BET',
    'WINNER_FIRST_GAME_PART',
    'WINNER_2W_SET',
    'WINNER_QUARTER',
    'WINNER_HALFTIME',
})
_STAKE_HANDICAP_TYPES = frozenset({'16', '410', '188'})
_STAKE_TOTALS_TYPES = frozenset({'18', '68', '19', '20', '412', '314', '238'})
_STAKE_LINED_TYPES = _STAKE_HANDICAP_TYPES | _STAKE_TOTALS_TYPES
_STAKE_HALF_TAB_TYPES = frozenset({'60', '68', '75', '95'})
PROFILE_CLICK_NOTES = {
    'profile_slip_not_empty': 'Tiket v profile nie je prázdny — len HUD náhľad bez kliknutia.',
    'profile_otb_enabled': 'One-Tap-Bet je zapnutý — len HUD náhľad bez kliknutia.',
    'manual_review': 'Manuálna kontrola — len HUD náhľad bez automatického kliknutia.',
    'unverified': 'Výber nie je plne overený — len HUD náhľad bez automatického kliknutia.',
    'expired': 'Návrh Inspectora vypršal — len HUD náhľad bez kliknutia.',
    'price_changed': 'Kurz sa zmenil — len HUD náhľad bez kliknutia.',
    'not_clicked': 'Výber sa nepodarilo bezpečne pridať — len HUD náhľad bez kliknutia.',
    'unsupported_market': 'Trh nemá overené automatické pridanie — len HUD náhľad bez kliknutia.',
    'access_denied': 'Stávkovka odmietla načítanie — len HUD náhľad bez kliknutia.',
    'unconfirmed': 'Výber sa nepodarilo jednoznačne overiť — len HUD náhľad bez kliknutia.',
    'click_unconfirmed': 'Klik prebehol, ale obsah tiketu sa nepodarilo potvrdiť — skontroluj okno ručne, klik sa nezopakuje.',
    'iframe_not_found': 'Rámec stávkovky (DualSoft) sa nenašiel — len HUD náhľad bez kliknutia.',
    'iframe_ambiguous': 'Nájdených viacero rámcov stávkovky — z bezpečnostných dôvodov bez kliknutia.',
    'iframe_origin_mismatch': 'Neoverený pôvod rámca stávkovky — len HUD náhľad bez kliknutia.',
    'iframe_detached': 'Rámec stávkovky bol odpojený — len HUD náhľad bez kliknutia.',
}
STAKE_PREFILL_NOTES = {
    'aborted_odds_drift': 'R16 varovanie: kurz na tikete klesol (najhorší čistý výsledok ≤ 0 €) — vklad nebol zadaný, skontroluj a nepodávaj.',
    'aborted_multi_leg': 'Tiket nemá práve 1 overený výber — vklad nebol zadaný. Skontroluj tiket ručne.',
    'input_not_editable': 'Pole vkladu nie je upraviteľné alebo je chránené — vklad nebol zadaný.',
    'readback_mismatch': 'Overenie zadaného vkladu nesedí (možný limit stávkovky) — skontroluj sumu na tikete ručne.',
    'readback_unparseable': 'Zadaný vklad sa nepodarilo prečítať späť z tiketu — skontroluj sumu ručne.',
    'payout_mismatch': 'Možná výhra na tikete nesedí s očakávaným výpočtom — skontroluj kurz a vklad ručne.',
    'not_added': 'Výber nebol potvrdený na tikete — vklad nebol zadaný.',
    'manual_review': 'Manuálna kontrola — vklad sa automaticky nevkladá.',
    'unverified': 'Výber nie je plne overený — vklad sa automaticky nevkladá.',
    'expired': 'Návrh Inspectora vypršal — vklad nebol zadaný.',
    'pair_blocked': 'Blokované pravidlom rizika páru — vklad nebol zadaný.',
    'access_denied': 'Stávkovka odmietla načítanie — vklad nebol zadaný.',
    'stake_unavailable': 'Nepodarilo sa vypočítať bezpečný celoeurový vklad — zadaj vklad ručne.',
    'exceeds_leg_cap': 'Vklad prekračuje R16 limit na nohu — vklad nebol zadaný.',
    'exceeds_total_cap': 'Vklad prekračuje R16 celkový limit — vklad nebol zadaný.',
    'iframe_not_found': 'Rámec stávkovky sa nenašiel — vklad nebol zadaný.',
    'iframe_ambiguous': 'Nájdených viacero rámcov stávkovky — vklad nebol zadaný.',
    'iframe_origin_mismatch': 'Neoverený pôvod rámca stávkovky — vklad nebol zadaný.',
    'iframe_detached': 'Rámec stávkovky bol odpojený — vklad nebol zadaný.',
}
_STAKE_POST_FILL_NOTES = {
    'aborted_multi_leg': 'Po zadaní vkladu sa tiket zmenil alebo sa výber nedá overiť.',
    'aborted_odds_drift': 'Po zadaní vkladu sa kurz zmenil.',
    'invalid_price': 'Po zadaní vkladu sa kurz nedá overiť.',
    'exceeds_leg_cap': 'Po zadaní vkladu je prekročený limit na nohu.',
    'exceeds_total_cap': 'Po zadaní vkladu je prekročený celkový limit.',
}
_STAKE_ABORT_REASONS = frozenset({
    'aborted_odds_drift', 'aborted_multi_leg', 'readback_mismatch', 'readback_unparseable',
    'payout_mismatch', 'pair_blocked', 'exceeds_leg_cap', 'exceeds_total_cap',
    'iframe_ambiguous', 'iframe_origin_mismatch',
})
_PROOF_TIMEOUT_MS = 8000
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


def _tipsport_family(kind):
    return str(kind or '').split('-', 1)[0].strip().upper()


def _tipsport_is_lined(kind):
    fam = _tipsport_family(kind)
    return fam.startswith('ASIAN_HANDICAP') or fam.startswith('ASIAN_TOTAL')


def _tipsport_has_valid_line(kind, selection_name):
    if not isinstance(selection_name, str) or not selection_name.strip():
        return False
    fam = _tipsport_family(kind)
    if fam.startswith('ASIAN_HANDICAP'):
        return bool(re.search(r'[+-]\s*\d+(?:[.,]\d+)?', selection_name))
    if fam.startswith('ASIAN_TOTAL'):
        return bool(re.search(r'\d+(?:[.,]\d+)?', selection_name))
    return True


def _stake_has_valid_line(kind, selection_name):
    if not isinstance(selection_name, str) or not selection_name.strip():
        return False
    if kind in _STAKE_HANDICAP_TYPES:
        return bool(re.search(r' (?:\([+-][0-9]+(?:\.[0-9]+)?\)|[+-][0-9]+(?:\.[0-9]+)?)$', selection_name))
    if kind in _STAKE_TOTALS_TYPES:
        return bool(re.fullmatch(r'(Over|Under) [0-9]+(?:\.[0-9]+)?', selection_name))
    return True


def _stake_tab_info(type_id):
    kind = str(type_id or '')
    if kind in _STAKE_HALF_TAB_TYPES:
        return '/markets/1st2ndhalfmarkets', 'tab-1st2ndhalfmarkets'
    if kind == '419':
        return '/markets/all', 'tab-all'
    return None, None


def _betsys_tabs(market_name):
    low = (market_name or '').lower()
    tabs = []
    for needle, tab in _BETSYS_TAB_RULES:
        if needle in low and tab not in tabs:
            tabs.append(tab)
    return tabs


def _betsys_market_kind(leg, *, sport=None):
    """Classify a supported Tipos/Synottip 1X2/Moneyline, Handicap, or Totals leg; None if unsupported."""
    kind = str(leg.get('type_id') or '')
    mname = leg.get('market_name') or ''
    sname = leg.get('selection_name') or ''
    sp = sport if sport is not None else leg.get('sport')
    if not (re.fullmatch('[1-9][0-9]*', kind) and isinstance(mname, str) and mname.strip()
            and isinstance(sname, str) and sname.strip()):
        return None
    if sp is not None and sp not in MATCH_SPORTS:
        return None
    if kind == '19' or mname == 'Zápas':
        if kind != '19' or mname != 'Zápas':
            return None
        if sp is not None and sp not in _BETSYS_3WAY_SPORTS:
            return None
        return 'winner_3w' if sname in ('1', 'X', '0', '2') else None
    if kind in _BETSYS_WINNER_3W_TYPES:
        if sp is not None and sp not in _BETSYS_3WAY_SPORTS:
            return None
        return 'winner_3w' if sname in ('1', 'X', '0', '2') else None
    if kind in _BETSYS_WINNER_2W_TYPES:
        return 'winner_2w' if sname in ('1', '2') else None
    if kind in _BETSYS_HANDICAP_2W_TYPES:
        if 'handicap' not in mname.lower():
            return None
        return 'handicap' if re.search(r'[+-]\s*\d+(?:[.,]\d+)?', sname) else None
    if kind in _BETSYS_HANDICAP_3W_TYPES:
        if 'handicap' not in mname.lower():
            return None
        if not (re.search(r'\d+:\d+', mname) or re.search(r'\d+:\d+', sname)):
            return None
        return 'euro_handicap'
    if kind in _BETSYS_TOTALS_TYPES:
        return 'totals' if re.search(r'\d+(?:[.,]\d+)?', sname) else None
    return None


def parse_allow_profile_click(request):
    """Strictly fail-closed parser for opt-in empty-slip-only profile clicking."""
    return isinstance(request, dict) and request.get('allow_profile_empty_slip_click') is True


def parse_prefill_stake_input(request):
    """Strictly fail-closed parser for opt-in whole-euro stake input prefill."""
    return isinstance(request, dict) and request.get('prefill_stake_input') is True


def _monacobet_ids_ok(leg):
    fid = leg.get('fixture')
    mid = leg.get('market_id')
    sid = leg.get('selection_id')
    tid = str(leg.get('type_id') or '')
    if not all(isinstance(x, str) for x in (fid, mid, sid)):
        return False
    return (
        bool(re.fullmatch(r'[1-9][0-9]*', fid))
        and bool(re.fullmatch(r'[1-9][0-9]*', sid))
        and bool(re.fullmatch(r'[1-9][0-9]*', tid))
        and bool(re.fullmatch(r'[1-9][0-9]*:.+', mid))
        and mid.startswith(tid + ':')
    )


def _monacobet_frame_leg(leg, origins=None):
    allowed = list(origins if origins is not None else prefill_selectors.iframe_origins('MonacoBetSK'))
    return dict(leg, allow_iframe=True, expected_frame_origins=allowed)


def _stake_prefill_dict(
    *,
    attempted=False,
    typing_started=False,
    filled=False,
    planned_stake_eur=None,
    readback_stake_eur=None,
    observed_odds=None,
    payout_readback=None,
    payout_verified=False,
    slip_count=None,
    worst_net_cents=None,
    skipped_reason=None,
):
    return {
        'attempted': bool(attempted),
        'typing_started': bool(typing_started),
        'filled': bool(filled),
        'planned_stake_eur': planned_stake_eur,
        'readback_stake_eur': readback_stake_eur,
        'observed_odds': observed_odds,
        'payout_readback': payout_readback,
        'payout_verified': bool(payout_verified),
        'slip_count': slip_count,
        'worst_net_cents': worst_net_cents,
        'skipped_reason': skipped_reason,
    }


def _format_stake_prefill_notice(sp):
    if not isinstance(sp, dict):
        return None, None
    reason = sp.get('skipped_reason')
    if reason == 'disabled':
        return None, None
    if sp.get('filled') is True:
        eur = sp.get('planned_stake_eur')
        payout = sp.get('payout_readback')
        if _num(payout):
            note = (f'Vklad predvyplnený: {eur} € (overené čítaním · možná výhra '
                    f'{payout:.2f} €). Skontroluj tiket a podaj ručne.')
        else:
            note = f'Vklad predvyplnený: {eur} € (overené čítaním). Skontroluj tiket a podaj ručne.'
        return note, 'filled'
    if sp.get('typing_started') and reason not in ('readback_mismatch', 'readback_unparseable', 'payout_mismatch'):
        cause = _STAKE_POST_FILL_NOTES.get(reason, 'Po zadaní vkladu sa tiket nepodarilo overiť.')
        return f'{cause} Suma môže byť v poli — skontroluj vklad ručne a tiket nepodávaj.', 'aborted'
    if not reason:
        return None, None
    status = 'aborted' if reason in _STAKE_ABORT_REASONS else 'skipped'
    if reason == 'readback_mismatch' and sp.get('planned_stake_eur') is not None:
        rb = sp.get('readback_stake_eur')
        rb_txt = f'{rb:g} €' if _num(rb) else 'neznáma hodnota'
        note = (f'Overenie zadaného vkladu nesedí (plán {sp["planned_stake_eur"]} €, '
                f'na tikete {rb_txt}) — skontroluj sumu na tikete ručne.')
    else:
        note = STAKE_PREFILL_NOTES.get(
            reason,
            'Predvyplnenie vkladu bolo preskočené — zadaj vklad ručne.',
        )
    if sp.get('typing_started'):
        note += ' Suma môže byť v poli. Tiket nepodávaj.'
    return note, status


def _unverified_stake_warning(sp):
    """Notice for a stake that may be in the field but failed verification, else None."""
    if not isinstance(sp, dict) or not sp.get('typing_started') or sp.get('filled') is True:
        return None
    return _format_stake_prefill_notice(sp)[0]


def _apply_stake_notice(hud, sp):
    if not isinstance(hud, dict):
        return
    note, status = _format_stake_prefill_notice(sp)
    if note:
        hud['stake_prefill_note'] = note
        hud['stake_prefill_status'] = status
    else:
        hud.pop('stake_prefill_note', None)
        hud.pop('stake_prefill_status', None)


def _storno_sort_key(book):
    rule = BOOKMAKER_STORNO.get(str(book or '')) or {}
    return int(rule.get('rank', 99)), str(book or '')


def _resolve_r16_stake_plan(target, others, policy, allocation):
    """Derive server-authoritative R16 whole-euro stakes consistent with Assisted.ordered + execution.js."""
    counterparts = [o for o in (others or ()) if isinstance(o, dict)]
    if len(counterparts) == 1:
        other = counterparts[0]
        pair = [
            (0, target.get('bookmaker'), target.get('price'), target.get('stake')),
            (1, other.get('bookmaker'), other.get('price'), other.get('stake')),
        ]
        ordered = sorted(pair, key=lambda item: (_storno_sort_key(item[1]), item[0]))
        local_idx = next(i for i, item in enumerate(ordered) if item[0] == 0)
        prices = [item[2] for item in ordered]
        alloc_arg = allocation
        if alloc_arg is None and all(_num(item[3]) and item[3] > 0 for item in ordered):
            alloc_arg = {'legs': [{'stake': item[3], 'price': item[2]} for item in ordered]}
        return prefill_cdp.compute_whole_euro_stakes(prices, local_idx, policy, allocation=alloc_arg)
    if len(counterparts) > 1:
        # Fail closed on 3+ leg opportunities: R16 whole-euro/worst-net math is strictly 2-leg.
        return {'ok': False, 'reason': 'stake_unavailable', 'local_stake_eur': None,
                'other_stake_eur': None, 'local_price': target.get('price'),
                'other_price': None, 'worst_net_cents': None}
    # Single-leg fallback (strictly len(counterparts) == 0): require positive whole-euro
    # server allocation stake within R16 policy caps.
    raw_stake = target.get('stake')
    if not _num(raw_stake) or raw_stake < 1:
        return {'ok': False, 'reason': 'stake_unavailable', 'local_stake_eur': None,
                'other_stake_eur': None, 'local_price': target.get('price'),
                'other_price': None, 'worst_net_cents': None}
    whole = int(raw_stake)
    caps = prefill_cdp.caps_whole(policy)
    if caps['leg_cap_eur'] is not None:
        whole = min(whole, caps['leg_cap_eur'])
    if caps['total_cap_eur'] is not None:
        whole = min(whole, caps['total_cap_eur'])
    if whole < 1:
        return {'ok': False, 'reason': 'cap_too_small', 'local_stake_eur': None,
                'other_stake_eur': None, 'local_price': target.get('price'),
                'other_price': None, 'worst_net_cents': None}
    return {'ok': True, 'reason': None, 'local_stake_eur': whole, 'other_stake_eur': None,
            'local_price': target.get('price'), 'other_price': None, 'worst_net_cents': None}


def _ensure_iframe_attached(page, bridge, deadline, denied, *, max_wait_s=6.0):
    """Wait up to bounded deadline for the unique allowlisted sportsbook iframe; fail closed."""
    now = time.time()
    rem = (deadline - now) if _num(deadline) else max_wait_s
    budget = max(0.2, min(max_wait_s, rem))
    end = time.monotonic() + budget
    mismatch_deadline = None
    last_exc = None
    while True:
        require(not denied and (not _num(deadline) or time.time() < deadline))
        try:
            _, _, target = bridge.ensure_world()
            return target
        except prefill_cdp.IframeTargetError as exc:
            last_exc = exc
            if exc.reason == 'iframe_ambiguous':
                raise
            now_mono = time.monotonic()
            if exc.reason == 'iframe_origin_mismatch':
                # Nested iframes may briefly expose an outer wrapper before the inner sportsbook iframe mounts.
                if mismatch_deadline is None:
                    mismatch_deadline = min(end, now_mono + 1.0)
                if now_mono >= mismatch_deadline:
                    raise
            if now_mono >= end:
                raise
            wait_ms = min(150, max(20, int((end - now_mono) * 1000)))
            try:
                page.wait_for_timeout(wait_ms)
            except Exception:
                time.sleep(wait_ms / 1000.0)
    raise last_exc or prefill_cdp.IframeTargetError('iframe_not_found')


def _profile_skip_note(reason):
    return PROFILE_CLICK_NOTES.get(
        reason,
        'Automatické pridanie v profile bolo preskočené — len HUD náhľad bez kliknutia.',
    )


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
    # Stake reuses 12/13 (totals) and 1714/1715 (handicaps); Tipsport/BetSys/Nike lined markets
    # also require the snapshot to identify the exact original line so a missing/mismatched line fails closed.
    cur_type = current.get('type_id')
    stake_lined = book == 'Stake' and cur_type in _STAKE_LINED_TYPES
    tipsport_lined = book == 'TipsportSK' and _tipsport_is_lined(cur_type)
    needs_line = (
        stake_lined
        or (book in ('NikeSK', 'Tipos', 'Synottip') and current.get('market_name') != 'Zápas')
        or tipsport_lined
    )
    line_ok = (
        (not stake_lined or _stake_has_valid_line(cur_type, current.get('selection_name')))
        and (not tipsport_lined or _tipsport_has_valid_line(cur_type, current.get('selection_name')))
    )
    pick = (not mismatch and request['pick'] is True and all(ids.values()) and (current.get('price') or 0) > 1
            and (current.get('native_start') or 0) > time.time()
            and line_ok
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
        fam = _tipsport_family(kind)
        require(fam in _TIPSPORT_WINNER_FAMILIES or _tipsport_is_lined(fam))
        short_3w = {
            '1': home, '0': 'Remíza', '2': away,
            '10': 'Neprehra ' + home, '02': 'Neprehra ' + away, '12': 'Nebude remíza',
        }
        short_2w = {'1': home, '2': away}
        if fam == 'WINNER_WHOLE_MATCH':
            require(name in short_3w)
            return short_3w[name]
        if fam in ('WINNER_2W', 'WINNER_2W_SET', 'WINNER_FINAL_DECISION', 'DRAW_NO_BET'):
            require(name not in ('0', '10', '02', '12'))
            return short_2w.get(name, name)
        if fam in ('WINNER_3W', 'WINNER_FIRST_GAME_PART', 'WINNER_QUARTER', 'WINNER_HALFTIME'):
            return short_3w.get(name, name)
        # Lined ASIAN_HANDICAP* and ASIAN_TOTAL*: fail closed unless an explicit line (and sign for handicap) is present.
        require(_tipsport_has_valid_line(fam, name))
        return name
    require(leg['bookmaker'] == 'Stake' and re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', fid))
    require(re.fullmatch(r'https://stake\.com/sports/(?:[a-z0-9_-]+/){3}'
                         + str(int(leg['native_start'] * 1000)) + r'-[a-z0-9_-]+', url))
    require(re.fullmatch(re.escape(fid) + r':mkt[1-9][0-9]*', mid))
    mname = leg['market_name']
    if kind in _STAKE_TOTALS_TYPES:
        totals_markets = {
            '18': (('Total',), '/sports/soccer/'),
            '68': (('1st Half - Total',), '/sports/soccer/'),
            '19': ((f'{home} Total', 'Home Total'), '/sports/soccer/'),
            '20': ((f'{away} Total', 'Away Total'), '/sports/soccer/'),
            '412': (('Total (Incl. Overtime and Penalties)',), None),
            '314': (('Total Sets',), '/sports/volleyball/'),
            '238': (('Total Points',), '/sports/volleyball/'),
        }
        allowed_names, sport_path = totals_markets[kind]
        if sport_path:
            require(sport_path in url)
        require(mname in allowed_names
                and re.fullmatch(r'(Over|Under) [0-9]+(?:\.[0-9]+)?', name)
                and sid == ('12' if name.startswith('Over ') else '13'))
    elif kind in _STAKE_HANDICAP_TYPES:
        hcp_markets = {
            '16': (('Asian Handicap', 'Handicap'), '/sports/soccer/'),
            '410': (('Handicap (Incl. Overtime and Penalties)', 'Asian Handicap (Incl. Overtime and Penalties)'),
                    '/sports/ice-hockey/'),
            '188': (('Set Handicap', 'Handicap'), '/sports/volleyball/'),
        }
        allowed_names, sport_path = hcp_markets[kind]
        require(sport_path in url and mname in allowed_names)
        expected_team = home if sid == '1714' else away if sid == '1715' else None
        require(expected_team is not None)
        require(re.fullmatch(
            re.escape(expected_team) + r' (?:\([+-][0-9]+(?:\.[0-9]+)?\)|[+-][0-9]+(?:\.[0-9]+)?)',
            name,
        ))
    else:
        yes_no = {'74': 'Yes', '76': 'No'}
        teams = {'4': home, '5': away}
        one_x_two = {'1': home, '2': 'Draw', '3': away}
        markets = {
            '1': ('1x2', one_x_two, None),
            '60': ('1st Half - 1x2', one_x_two, ('/sports/soccer/',)),
            '10': ('Double Chance', {'9': home + ' or Draw', '10': home + ' or ' + away, '11': 'Draw or ' + away},
                   ('/sports/soccer/',)),
            '11': ('Draw No Bet', teams, ('/sports/soccer/',)),
            '406': ('Winner (Incl. Overtime and Penalties)', teams, None),
            '186': ('Winner', teams, ('/sports/tennis/', '/sports/volleyball/')),
            '202': ('1st Set - Winner', teams, ('/sports/tennis/', '/sports/volleyball/')),
            '419': ('Odd/Even (Incl. Overtime and Penalties)', {'70': 'Odd', '72': 'Even'}, ('/sports/ice-hockey/',)),
            '29': ('Both Teams to Score', yes_no, ('/sports/soccer/',)),
            '75': ('1st Half - Both Teams to Score', yes_no, ('/sports/soccer/',)),
            '95': ('2nd Half - Both Teams to Score', yes_no, ('/sports/soccer/',)),
        }
        require(kind in markets and mname == markets[kind][0] and markets[kind][1].get(sid) == name)
        sport_paths = markets[kind][2]
        if sport_paths is not None:
            require(any(p in url for p in sport_paths))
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
        require(_betsys_market_kind(leg, sport=row['event']['sport']) is not None)
    elif book == 'MonacoBetSK':
        require(_monacobet_ids_ok(leg))
        require(isinstance(link.get('event_url'), str) and _MONACOBET_EVENT_URL_RE.fullmatch(link['event_url']))
        teams = _split_teams(leg.get('event_name') or '')
        require(len(teams) == 2 and all(t.strip() for t in teams) and teams[0] != teams[1])
    else:
        require(book in ('FortunaSK', 'NikeSK') and link['capabilities']['prefill_betslip'] is True)
        if book == 'NikeSK':
            require(all(re.fullmatch('[1-9][0-9]{0,15}', x) and int(x) < 2**53 for x in (fid, mid, sid)))
            require(link['event_url'] == f'https://www.nike.sk/tipovanie/zapas/{fid}')
            require(link['betslip_url'] == f"{link['event_url']}?betId={mid}&selectionCode={sid}")
        else:
            option = re.fullmatch(r'ufo:opt:([a-z0-9]+-[a-z0-9]+)-([a-z0-9]+)-[a-z0-9]+', sid)
            require(option and fid == 'ufo:mtch:' + option[1] and mid == f'ufo:mkt:{option[1]}-{option[2]}')
            require(_FORTUNA_EVENT_URL_RE.fullmatch(link['event_url']))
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
    elif book == 'MonacoBetSK':
        require(_monacobet_ids_ok(leg))
        require(isinstance(link.get('event_url'), str) and _MONACOBET_EVENT_URL_RE.fullmatch(link['event_url']))
    else:
        require(book == 'FortunaSK' and _FORTUNA_EVENT_URL_RE.fullmatch(link['event_url']))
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
        if book == 'TipsportSK':
            target['routes'].append(url + '/co-sa-tipuje')
        else:
            suffix, _ = _stake_tab_info(leg['type_id'])
            if suffix == '/markets/all':
                target['routes'] = [url, url + '/markets/all']
            elif suffix:
                target['routes'] = [url, url + '/markets/all', url + suffix]
            else:
                # Keep primary event URL at routes[-1] for read-only goto while also accepting /markets/all.
                target['routes'] = [url + '/markets/all', url]
    elif book == 'FortunaSK' and not leg.get('selection_long'):
        sl = _fortuna_selection_long(leg)
        if sl:
            target['selection_long'] = sl
    elif book in ('Tipos', 'Synottip') and leg['selection_name'] == '0' and (leg.get('outcome') or leg.get('role')) == 'draw':
        target['selection_name'] = 'X'
    elif book == 'MonacoBetSK':
        target['allow_iframe'] = True
        target['expected_frame_origins'] = list(prefill_selectors.iframe_origins('MonacoBetSK'))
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
    if leg.get('bookmaker') in ('Tipos', 'Synottip'):
        url = re.sub(r'\?gameGroup=\d+$', '', url)
    if leg.get('bookmaker') == 'MonacoBetSK':
        return url in leg['routes'] or bool(isinstance(url, str) and _MONACOBET_EVENT_URL_RE.fullmatch(url))
    return url in leg['routes']


def _probe_iframe_hud(bridge, top_cdp, iframe_probe_leg):
    try:
        expr = f'({PICK})({json.dumps(iframe_probe_leg)})'
        obs = bridge.evaluate(expr, top_cdp=top_cdp)
        if isinstance(obs, dict) and isinstance(obs.get('state'), str):
            return obs
    except (prefill_cdp.IframeTargetError, Error, KeyError, TypeError, ValueError):
        pass
    return {'state': 'unknown'}


def install_card(page, card):
    leg, others, url = card
    require(card_route(page.url, leg))
    cdp = page.context.new_cdp_session(page)
    is_iframe = prefill_selectors.is_iframe_bookmaker(leg.get('bookmaker')) and not leg.get('demo')
    bridge = None
    iframe_probe_leg = None
    initial_obs = None
    closed = False

    def _cleanup():
        nonlocal closed
        if closed:
            return
        closed = True
        if bridge is not None:
            try:
                bridge.close()
            except Exception:
                pass
        try:
            cdp.detach()
        except Exception:
            pass

    try:
        frame = cdp.send('Page.getFrameTree')['frameTree']['frame']['id']
        world = cdp.send('Page.createIsolatedWorld', {'frameId': frame, 'worldName': 'manual-check'})
        if is_iframe:
            allowed_origins = leg.get('expected_frame_origins') or prefill_selectors.iframe_origins(leg['bookmaker'])
            iframe_probe_leg = _monacobet_frame_leg(dict(leg, mode='hud'), origins=allowed_origins)
            bridge = prefill_cdp.FrameBridge(page, leg['bookmaker'], allowed_origins=allowed_origins)
            initial_obs = _probe_iframe_hud(bridge, cdp, iframe_probe_leg)
        if initial_obs is not None:
            expr = CALCULATOR + f'\n({HUD})({json.dumps(leg)}, {json.dumps(others)}, ({PICK}), {json.dumps(initial_obs)})'
        else:
            expr = CALCULATOR + f'\n({HUD})({json.dumps(leg)}, {json.dumps(others)}, ({PICK}))'
        result = cdp.send('Runtime.evaluate', {'expression': expr, 'contextId': world['executionContextId']})
        require('exceptionDetails' not in result)
        hud_obj_id = result['result']['objectId']
    except Exception:
        _cleanup()
        raise
    poll = dict(objectId=hud_obj_id, functionDeclaration='function(){ return this(); }')

    def tick(stake_notice=None):
        try:
            if is_iframe:
                obs = _probe_iframe_hud(bridge, cdp, iframe_probe_leg) if card_route(page.url, leg) else {'state': 'unknown'}
                if stake_notice is not None:
                    call = dict(
                        objectId=hud_obj_id,
                        functionDeclaration='function(o, s){ return this(o, s); }',
                        arguments=[{'value': obs}, {'value': stake_notice}],
                    )
                else:
                    call = dict(
                        objectId=hud_obj_id,
                        functionDeclaration='function(o){ return this(o); }',
                        arguments=[{'value': obs}],
                    )
                state = cdp.send('Runtime.callFunctionOn', call)['result'].get('value')
            elif stake_notice is not None:
                call = dict(
                    objectId=hud_obj_id,
                    functionDeclaration='function(s){ return this(undefined, s); }',
                    arguments=[{'value': stake_notice}],
                )
                state = cdp.send('Runtime.callFunctionOn', call)['result'].get('value')
            else:
                state = cdp.send('Runtime.callFunctionOn', poll)['result'].get('value')
        except Error:
            _cleanup()
            return False  # navigation destroys the isolated world
        if state == 'record' and url:
            subprocess.run(['/usr/bin/open', url], timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        alive = state in ('watch', 'record')
        if not alive:
            _cleanup()
        return alive

    if bridge is not None:
        tick.bridge = bridge
    tick.close = _cleanup
    return tick


ROOT = Path.home() / '.config/surebet-private/prefill'
DEFAULT_CHROME = ROOT / '159.0.8154.59/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'
PRIVATE_CHROME = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')


def _chrome_ready():
    """Pure local filesystem check for Chrome binary availability. Never spawns Chrome."""
    env = os.environ.get('CHROME_FOR_TESTING')
    candidates = (env,) if env else (str(DEFAULT_CHROME), str(PRIVATE_CHROME))
    for candidate in candidates:
        if not candidate:
            continue
        try:
            p = Path(candidate)
            if p.is_absolute() and p.is_file():
                return True
        except OSError:
            continue
    return False


@contextmanager
def _track_guest_window():
    global _OPEN_GUEST_WINDOWS
    with _STATUS_LOCK:
        _OPEN_GUEST_WINDOWS += 1
    try:
        yield
    finally:
        with _STATUS_LOCK:
            _OPEN_GUEST_WINDOWS = max(0, _OPEN_GUEST_WINDOWS - 1)


def _mark_book_active(book):
    if book in HOME:
        with _STATUS_LOCK:
            _ACTIVE_BOOKS[book] = _ACTIVE_BOOKS.get(book, 0) + 1


def _mark_book_inactive(book):
    if book in HOME:
        with _STATUS_LOCK:
            count = _ACTIVE_BOOKS.get(book, 0) - 1
            if count > 0:
                _ACTIVE_BOOKS[book] = count
            else:
                _ACTIVE_BOOKS.pop(book, None)


def status_payload():
    """Passive in-process status diagnostics (zero network, zero Chrome launches, zero secrets)."""
    busy = BUSY.locked()
    with _STATUS_LOCK:
        guest_windows = _OPEN_GUEST_WINDOWS
        tracked_books = {book for book, count in _ACTIVE_BOOKS.items() if count > 0}
    locked_books = {book for book, lock in WINDOWS.items() if lock.locked()}
    active_books = sorted(tracked_books | locked_books)
    return {
        'status': 'ok',
        'ok': True,
        'passive': True,
        'version': HELPER_VERSION,
        'support_matrix_version': SUPPORT_MATRIX_VERSION,
        'chrome_ready': _chrome_ready(),
        'busy': busy,
        'state': 'busy' if busy else 'idle',
        'open_guest_windows': guest_windows,
        'open_guest_window_warning': guest_windows > 0,
        'active_books': active_books,
        'profile_empty_slip_click_supported': dict(PROFILE_EMPTY_SLIP_CLICK_SUPPORTED),
        'empty_slip_guard': True,
        'stake_input_guard': True,
        'stake_input_prefill_supported': dict(STAKE_INPUT_PREFILL_SUPPORTED),
    }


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


@contextmanager
def guest_page(pw, book):
    route = proxy_config(ROOT / 'proxy.json', book)
    if book == 'Tipos' and route is None and 'TIPOS_TEST_CONNECT_PORT' in os.environ:
        port = os.environ['TIPOS_TEST_CONNECT_PORT']
        require(port.isascii() and port.isdecimal())
        route = int(port)
    with _proxy_port(route) as port, _guest_browser(pw, book, proxy_args(port)) as page, _track_guest_window():
        yield page


@contextmanager
def _guest_browser(pw, book, args):
    exe = executable()
    if book not in GUEST:
        browser = pw.chromium.launch(executable_path=exe, headless=False,
                                     args=['--window-size=1200,940', *args], timeout=12000)
        try:
            yield browser.new_page(no_viewport=True)
        finally:
            browser.close()
        return
    with tempfile.TemporaryDirectory(prefix='classic-guest-') as profile:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        chrome = subprocess.Popen([exe, '--user-data-dir=' + profile, f'--remote-debugging-port={port}',
                                   *chrome_keychain_args(),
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
            yield page
        finally:
            if chrome.poll() is None:
                chrome.terminate()
                try:
                    chrome.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    chrome.kill()
                    chrome.wait()


def open_guest(page, leg, denied, result, *, allow_logged_in=False):
    logged_in = allow_logged_in is True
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
        suffix, tab_testid = _stake_tab_info(leg['type_id'])
        if suffix and tab_testid:
            navigate(page.get_by_test_id(tab_testid))
            page.wait_for_url(url + suffix)
            if leg['type_id'] in ('75', '95'):
                header = page.get_by_text('Half - Both Teams to Score', exact=True)
                block = header.locator('xpath=ancestor::*[.//button[normalize-space(.)="2nd Half"]][1]')
                half = '1st Half' if leg['type_id'] == '75' else '2nd Half'
                period = block.get_by_role('button', name=half, exact=True)
                if period.get_attribute('aria-pressed') == 'false':
                    navigate(period)
        else:
            # Wait for main tab markets/slip hydration before checking whether /markets/all fallback is needed.
            try:
                page.wait_for_function(
                    """() => !!document.querySelector('button[data-testid="fixture-outcome"],[data-testid="neo-betslip-count"]')""",
                    polling=100,
                    timeout=4000,
                )
            except BrowserTimeout:
                pass
            ready()
            has_market_or_slip = page.evaluate(
                """m => !!document.querySelector('[data-testid="neo-betslip-count"],[data-testid="betslip-odds-payout"]') ||
                    (document.body.innerText || '').split('\\n').some(line => line.trim() === m)""",
                leg['market_name'],
            )
            if not has_market_or_slip:
                tab_all = page.get_by_test_id('tab-all')
                if tab_all.count() == 1 and tab_all.is_visible():
                    navigate(tab_all)
                    page.wait_for_url(url + '/markets/all')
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
        if logged_in:
            # Wait for SPA hydration of either empty-slip marker, existing slip row, or offer cell
            # so a non-empty logged-in slip reaches select_once cleanly instead of timing out here.
            page.wait_for_function(
                """([sid, mid]) => document.body.innerText.includes('Tiket je prázdny.') ||
                    !!document.querySelector('[data-atid^="oppRow||"]') ||
                    !!document.querySelector(`[data-id="${sid}"][data-event-id="${mid}"]`)""",
                arg=[leg['selection_id'], leg['market_id']],
                polling=100,
                timeout=6000,
            )
        else:
            page.get_by_text('Tiket je prázdny.', exact=True).wait_for()
            page.locator(f'[data-id="{leg["selection_id"]}"][data-event-id="{leg["market_id"]}"]').first.wait_for()
    ready()
    label = guest_target(leg)
    target = dict(leg, label=label, verify=False)
    if logged_in:
        select_once(page, target, result, denied, allow_logged_in=True)
    else:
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


def select_once(page, target, result, denied, *, allow_logged_in=False, eval_target=None):
    # Read twice, click at most once. A price change after preview cancels the click.
    # The quote wait polls the whole PICK readiness condition (hydrated offer +
    # empty slip + exact identity), so its budget follows the leg deadline
    # instead of one fixed 10 s: slow SPA hydration under a proxy must not
    # starve a short deadline, and the wait itself never passes it in a way
    # that can click (clickPrice re-checks the deadline in-page).
    target = dict(target)
    if allow_logged_in is True:
        target['allow_logged_in'] = True
    else:
        target.pop('allow_logged_in', None)
    frame = eval_target if eval_target is not None else page

    def _ensure_attached():
        if eval_target is not None:
            is_det = getattr(eval_target, 'is_detached', None)
            if callable(is_det) and is_det():
                raise prefill_cdp.IframeTargetError('iframe_detached', 'Iframe detached during selection')

    def _refused(val):
        if isinstance(val, dict) and val.get('ok') is False:
            reason = str(val.get('reason') or 'unconfirmed')
            result.update(added=False, skipped_reason=reason, message=_profile_skip_note(reason))
            return True
        return False

    _ensure_attached()
    preview = dict(target, mode='quote')
    until = target.get('until')
    remaining = until - time.time() if _num(until) else 10.0
    timeout = int(max(1000, min(20000, remaining * 1000)))
    quote = frame.wait_for_function(PICK, arg=preview, polling=200, timeout=timeout).json_value()
    _ensure_attached()
    require(not denied)
    if _refused(quote):
        return
    require(isinstance(quote, dict) and _num(quote.get('price')) and quote['price'] > 1)
    result.update(event=True, market=True, selection=True, price=quote['price'])
    if target.get('verified') and quote['price'] != target['price']:
        result.update(added=False, skipped_reason='price_changed', message='Kurz sa zmenil. Nič som nepridal.')
        return
    target = dict(target, price=quote['price'], mode='select')
    preview_val = frame.wait_for_function(PICK, arg=dict(target, mode='preview'), polling=150, timeout=4000).json_value()
    _ensure_attached()
    require(not denied)
    if _refused(preview_val):
        return
    require(preview_val is True)
    result['added'] = None
    click_val = frame.evaluate(PICK, target)
    _ensure_attached()
    if _refused(click_val):
        return
    if click_val != 'clicked':
        result.update(added=False, skipped_reason='not_clicked',
                      message='Výber je prekrytý, zmenil sa kurz alebo uplynul čas. Nič som nepridal.')
        return
    require(not denied)
    proof = dict(target, verify=True)
    proof_val = frame.wait_for_function(PICK, arg=proof, timeout=_PROOF_TIMEOUT_MS).json_value()
    _ensure_attached()
    require(not denied and proof_val is True)
    page.wait_for_timeout(300)
    _ensure_attached()
    require(not denied and frame.evaluate(PICK, proof) is True and not denied)
    result.update(added=True, editable=True, message=f"Tiket: {target['market_name']} · "
                  f"{target.get('label') or target['selection_name']} · {quote['price']:.2f}. "
                  "Výber je na tikete, vklad je upraviteľný. Skontroluj predvolenú sumu.")


def fill_stake_once(
    page,
    target,
    result,
    denied,
    *,
    eval_target=None,
    others=None,
    policy=None,
    allocation=None,
    prefill_stake_input=False,
):
    """Opt-in whole-euro stake typing + readback + payout verification with strict safety guards.

    IRONCLAD INVARIANTS:
    - Strictly disabled unless ``prefill_stake_input is True``.
    - Never runs on demo, manual_review, unverified, expired, pair-blocked, or unadded legs.
    - Never types unless ``slip_count == 1`` and ``slip_state == 'match'``.
    - Never types if live slip odds drifted unfavorably (``live_price < planned_price``) or
      ``worst_net_cents <= 0`` (R16 rational-cent guard).
    - Never clicks submit / place-bet / any button, never presses Enter, never submits any form.
    """
    if prefill_stake_input is not True:
        return _stake_prefill_dict(skipped_reason='disabled')
    if not isinstance(target, dict):
        return _stake_prefill_dict(skipped_reason='unverified')
    if target.get('demo') or target.get('manual_review') is True:
        return _stake_prefill_dict(skipped_reason='manual_review')
    if target.get('verified') is not True:
        return _stake_prefill_dict(skipped_reason='unverified')
    if not isinstance(result, dict) or result.get('added') is not True:
        return _stake_prefill_dict(skipped_reason='not_added')
    if denied:
        return _stake_prefill_dict(skipped_reason='access_denied')
    now = time.time()
    until = target.get('until')
    native_start = target.get('native_start')
    if not _num(until) or now >= until or (_num(native_start) and now >= native_start):
        return _stake_prefill_dict(skipped_reason='expired')

    book = target.get('bookmaker')
    stake_sel = prefill_selectors.stake_input_selector(book)
    if not stake_sel:
        return _stake_prefill_dict(skipped_reason='input_not_editable')

    eff_policy = policy if isinstance(policy, dict) else (
        target.get('execution') if isinstance(target.get('execution'), dict) else None
    )
    pair_books = [book] + [
        o.get('bookmaker') for o in (others or ()) if isinstance(o, dict) and o.get('bookmaker')
    ]
    if len(pair_books) >= 2 and eff_policy is not None:
        blocks, _ = evaluate_pair_risk(pair_books, eff_policy)
        if blocks:
            return _stake_prefill_dict(attempted=True, filled=False, skipped_reason='pair_blocked')

    plan = _resolve_r16_stake_plan(target, others, eff_policy, allocation)
    if not plan.get('ok'):
        reason = plan.get('reason') or 'stake_unavailable'
        if reason == 'unprofitable':
            reason = 'aborted_odds_drift'
        return _stake_prefill_dict(
            attempted=True,
            filled=False,
            planned_stake_eur=plan.get('local_stake_eur'),
            worst_net_cents=plan.get('worst_net_cents'),
            skipped_reason=reason,
        )

    planned_eur = plan['local_stake_eur']
    other_eur = plan.get('other_stake_eur')
    other_price = plan.get('other_price')
    planned_price = target.get('price')

    bridge = None
    typing = False
    frame = eval_target if eval_target is not None else page
    inspect_leg = dict(target)
    try:
        if prefill_selectors.is_iframe_bookmaker(book):
            allowed_origins = target.get('expected_frame_origins') or prefill_selectors.iframe_origins(book)
            inspect_leg = _monacobet_frame_leg(target, origins=allowed_origins)
            if eval_target is None:
                bridge = prefill_cdp.FrameBridge(page, book, allowed_origins=allowed_origins)
                iframe_tgt = _ensure_iframe_attached(page, bridge, until, denied, max_wait_s=4.0)
                frame = iframe_tgt.frame

        insp = frame.evaluate(PICK, dict(inspect_leg, mode='stake_inspect'))
        if not isinstance(insp, dict):
            return _stake_prefill_dict(
                attempted=True, filled=False, planned_stake_eur=planned_eur,
                skipped_reason='input_not_editable',
            )
        slip_count = insp.get('slip_count')
        slip_state = insp.get('slip_state')
        live_price = insp.get('observed_odds')
        if slip_count != 1 or slip_state != 'match':
            return _stake_prefill_dict(
                attempted=True, filled=False, planned_stake_eur=planned_eur,
                observed_odds=live_price, slip_count=slip_count,
                skipped_reason='aborted_multi_leg',
            )

        guard = prefill_cdp.evaluate_live_stake_guard(
            planned_eur, planned_price, live_price, other_eur, other_price, policy=eff_policy,
        )
        if not guard.get('ok'):
            return _stake_prefill_dict(
                attempted=True, filled=False, planned_stake_eur=planned_eur,
                observed_odds=live_price, slip_count=slip_count,
                worst_net_cents=guard.get('worst_net_cents'),
                skipped_reason=guard.get('reason') or 'aborted_odds_drift',
            )

        if (insp.get('stake_input_found') is not True
                or insp.get('stake_input_editable') is not True
                or insp.get('stake_input_unsafe') is not False):
            return _stake_prefill_dict(
                attempted=True, filled=False, planned_stake_eur=planned_eur,
                observed_odds=live_price, slip_count=slip_count,
                worst_net_cents=guard.get('worst_net_cents'),
                skipped_reason='input_not_editable',
            )

        if denied or time.time() >= until or (_num(native_start) and time.time() >= native_start):
            return _stake_prefill_dict(
                attempted=True, filled=False, planned_stake_eur=planned_eur,
                observed_odds=live_price, slip_count=slip_count,
                worst_net_cents=guard.get('worst_net_cents'),
                skipped_reason='access_denied' if denied else 'expired',
            )

        loc = frame.locator(stake_sel)
        if loc.count() != 1:
            return _stake_prefill_dict(
                attempted=True, filled=False, planned_stake_eur=planned_eur,
                observed_odds=live_price, slip_count=slip_count,
                worst_net_cents=guard.get('worst_net_cents'),
                skipped_reason='input_not_editable',
            )
        trap_sel = ','.join((
            'button', 'a', '[role=button]', '[type=submit]', '[type=button]',
            '[type=image]', '[type=reset]', '[data-harness-trap]',
            *prefill_selectors.submit_trap_selectors(),
        ))
        safe_el = loc.evaluate(
            """(el, traps) => el.tagName === 'INPUT' &&
              ['text','number','tel',''].includes((el.getAttribute('type') || 'text').toLowerCase()) &&
              !el.disabled && !el.readOnly &&
              !el.matches(traps) && !el.closest(traps)""",
            trap_sel,
        )
        if safe_el is not True:
            return _stake_prefill_dict(
                attempted=True, filled=False, planned_stake_eur=planned_eur,
                observed_odds=live_price, slip_count=slip_count,
                worst_net_cents=guard.get('worst_net_cents'),
                skipped_reason='input_not_editable',
            )

        # The DOM calls above also deliver responses, so a denial can arrive after the previous check.
        if denied:
            return _stake_prefill_dict(
                attempted=True, filled=False, planned_stake_eur=planned_eur,
                observed_odds=live_price, slip_count=slip_count,
                worst_net_cents=guard.get('worst_net_cents'),
                skipped_reason='access_denied',
            )

        # Fill whole-euro stake ONLY; NEVER press Enter, NEVER click any submit/place-bet button.
        typing = True
        loc.fill(str(planned_eur), timeout=3000)
        page.wait_for_timeout(250)
        if denied:
            # A denial during fill() cannot stop the typing. The slip may have changed since, so do
            # not touch it again; never claim that the stake was not entered.
            return _stake_prefill_dict(
                attempted=True, typing_started=typing, filled=False, planned_stake_eur=planned_eur,
                observed_odds=live_price, slip_count=slip_count,
                skipped_reason='readback_unparseable',
            )

        after = frame.evaluate(PICK, dict(inspect_leg, mode='stake_inspect'))
        if not isinstance(after, dict):
            return _stake_prefill_dict(
                attempted=True, typing_started=typing, filled=False, planned_stake_eur=planned_eur,
                skipped_reason='readback_unparseable',
            )
        after_count = after.get('slip_count')
        after_state = after.get('slip_state')
        after_price = after.get('observed_odds')
        if after_count != 1 or after_state != 'match':
            return _stake_prefill_dict(
                attempted=True, typing_started=typing, filled=False, planned_stake_eur=planned_eur,
                observed_odds=after_price, slip_count=after_count,
                skipped_reason='aborted_multi_leg',
            )

        guard2 = prefill_cdp.evaluate_live_stake_guard(
            planned_eur, planned_price, after_price, other_eur, other_price, policy=eff_policy,
        )
        if not guard2.get('ok'):
            return _stake_prefill_dict(
                attempted=True, typing_started=typing, filled=False, planned_stake_eur=planned_eur,
                observed_odds=after_price, slip_count=after_count,
                worst_net_cents=guard2.get('worst_net_cents'),
                skipped_reason=guard2.get('reason') or 'aborted_odds_drift',
            )

        rb = prefill_cdp.verify_stake_readback(
            planned_eur,
            after.get('stake_value'),
            after_price,
            readback_payout_raw=after.get('payout_value'),
        )
        if not rb.get('ok'):
            return _stake_prefill_dict(
                attempted=True, typing_started=typing,
                filled=False,
                planned_stake_eur=planned_eur,
                readback_stake_eur=rb.get('readback_stake_eur'),
                observed_odds=after_price,
                payout_readback=rb.get('payout_readback'),
                payout_verified=bool(rb.get('payout_verified')),
                slip_count=after_count,
                worst_net_cents=guard2.get('worst_net_cents'),
                skipped_reason=rb.get('reason') or 'readback_mismatch',
            )

        return _stake_prefill_dict(
            attempted=True, typing_started=typing,
            filled=True,
            planned_stake_eur=planned_eur,
            readback_stake_eur=rb.get('readback_stake_eur'),
            observed_odds=after_price,
            payout_readback=rb.get('payout_readback'),
            payout_verified=bool(rb.get('payout_verified')),
            slip_count=after_count,
            worst_net_cents=guard2.get('worst_net_cents'),
            skipped_reason=None,
        )
    except prefill_cdp.IframeTargetError as exc:
        return _stake_prefill_dict(
            attempted=True, typing_started=typing, filled=False, planned_stake_eur=planned_eur,
            skipped_reason='readback_unparseable' if typing else exc.reason,
        )
    except (Error, BrowserTimeout, ValueError, TypeError, KeyError):
        # Once typing has started, an error does not prove that the field stayed empty.
        return _stake_prefill_dict(
            attempted=True, typing_started=typing, filled=False, planned_stake_eur=planned_eur,
            skipped_reason='readback_unparseable' if typing else 'input_not_editable',
        )
    finally:
        if bridge is not None:
            bridge.close()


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
    require(isinstance(leg.get('selection_name'), str) and leg['selection_name'].strip())
    require(leg['selection_id'] in ('49', '88', '50', '51', '52', '53'))
    if bet['header'] != 'Zápas':
        teams = ' - '.join(event['participants'])
        teams_compact = '-'.join(event['participants'])
        header = bet['header']
        for prefix in (teams + ': ', teams + ':', teams + ' ', teams_compact + ': ', teams_compact + ':', teams_compact + ' '):
            if header.startswith(prefix):
                header = header[len(prefix):]
                break
        is_handicap = bool(_NIKE_HANDICAP_HEADER_RE.search(header))
        is_lined = is_handicap or bool(_NIKE_LINED_HEADER_RE.search(header))
        has_trailing_num = bool(_NIKE_LINE_RE.search(leg['selection_name']))
        if is_handicap:
            require(leg['selection_id'] in ('49', '50') and bool(_NIKE_HANDICAP_LINE_RE.search(leg['selection_name'])))
        elif is_lined:
            require(leg['selection_id'] in ('49', '50') and has_trailing_num)
        elif has_trailing_num:
            require(leg['selection_id'] in ('49', '50'))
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


def _betsys_switch_tab(page, leg, denied):
    """Switch BetSys/Synot game-group tab for both Tipos and Synottip when market isn't already visible."""
    candidates = _betsys_tabs(leg.get('market_name'))
    if not candidates or page.evaluate(PICK, dict(leg, mode='page')):
        return
    tabs = page.locator('.event-detail-tabs div[data-test-role="game-group-tabs__item"]')
    for idx, tab in enumerate(candidates):
        control = tabs.filter(has_text=re.compile(r'^\s*' + re.escape(tab) + r'\s*$', re.I))
        if control.count() == 1:
            require(not denied and time.time() < leg['until'] and
                    not control.evaluate('e => !!e.closest("form,button,a,[inert],[aria-disabled=true]")'))
            control.click(timeout=2500)
            if idx + 1 >= len(candidates):
                return
            try:
                page.wait_for_function(PICK, arg=dict(leg, mode='page'), polling=100, timeout=600)
                return
            except BrowserTimeout:
                continue


def inspect_attempt(page, leg, *, allow_logged_in=False, denied=None):
    logged_in = allow_logged_in is True
    book = leg['bookmaker']
    url = leg['deep_link']['event_url']
    result = dict(added=False, message='Zápas alebo pôvodný výber sa nepodarilo jednoznačne potvrdiť.')
    if denied is None:
        denied = watch_access(page, leg)
    response = None
    try:
        if url == HOME[book] and not (book == 'MonacoBetSK' and leg.get('pick')):
            response = page.goto(url, wait_until='domcontentloaded', timeout=12000)
            require(response and response.ok and not denied)
            result['message'] = 'Zápas sa nedá potvrdiť. Otvorená ponuka na ručné vyhľadanie.'
        elif book == 'MonacoBetSK':
            response = page.goto(url, wait_until='domcontentloaded', timeout=12000)
            if response and (not card_route(page.url, {'bookmaker': 'MonacoBetSK', 'routes': [url]})
                             or response.request.redirected_from):
                result.update(event=False, message='Presmerovanie mimo pôvodného detailu. Tiket som nezmenil.')
            require(response and response.ok and not denied
                    and card_route(page.url, {'bookmaker': 'MonacoBetSK', 'routes': [url]})
                    and not response.request.redirected_from)
            try:
                page.wait_for_load_state('load', timeout=4000)
            except BrowserTimeout:
                pass
            require(not denied)
            allowed_origins = leg.get('expected_frame_origins') or prefill_selectors.iframe_origins('MonacoBetSK')
            bridge = prefill_cdp.FrameBridge(page, 'MonacoBetSK', allowed_origins=allowed_origins)
            try:
                iframe_tgt = _ensure_iframe_attached(page, bridge, leg.get('until'), denied)
                result['iframe_target'] = bridge.target_info()
                if leg['pick']:
                    require(_monacobet_ids_ok(leg))
                    target = _monacobet_frame_leg(dict(leg, verify=False), origins=allowed_origins)
                    require(not denied)
                    if logged_in:
                        select_once(page, target, result, denied, allow_logged_in=True, eval_target=iframe_tgt.frame)
                    else:
                        select_once(page, target, result, denied, eval_target=iframe_tgt.frame)
                else:
                    ev_count = iframe_tgt.frame.evaluate(
                        """fid => [...document.querySelectorAll('[data-ds-event-id]')].filter(
                            el => el.getAttribute('data-ds-event-id') === fid
                                && !el.matches('[data-ds-betslip-item]')
                                && !el.closest('[data-ds-betslip]')
                        ).length""",
                        leg['fixture'],
                    )
                    result['event'] = ev_count == 1
            except prefill_cdp.IframeTargetError as exc:
                result['iframe_target'] = bridge.target_info()
                if result['added'] is None:
                    result.update(
                        skipped_reason='click_unconfirmed',
                        message='Obsah tiketu nepotvrdený. Skontroluj okno, klik sa nezopakuje.',
                    )
                else:
                    result.update(
                        added=False,
                        skipped_reason=exc.reason,
                        message=_profile_skip_note(exc.reason),
                    )
                return result
            finally:
                bridge.close()
        elif book in GUEST:
            if logged_in:
                open_guest(page, leg, denied, result, allow_logged_in=True)
            else:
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
                result['event'] = (
                    _norm_event_title(page.locator('.event-detail-title').inner_text())
                    == _norm_event_title(leg['event_name'])
                )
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
                page_leg = dict(leg)
                if book in ('Tipos', 'Synottip'):
                    if page_leg.get('selection_name') == '0' and (page_leg.get('role') or page_leg.get('outcome')) == 'draw':
                        page_leg['selection_name'] = 'X'
                    if page_leg.get('sport') in MATCH_SPORTS:
                        page_leg['sport_label'] = MATCH_SPORTS[page_leg['sport']]
                if book in ('Tipos', 'Synottip') and leg['market_name'] != 'Zápas':
                    require(result['event'] and not denied and time.time() < leg['until'])
                    _betsys_switch_tab(page, page_leg, denied)
                if book in ('NikeSK', 'Tipos', 'Synottip') and leg['market_name'] != 'Zápas':
                    # No click on an unsupported or unbound line; the HUD can still compare the offer.
                    require(result['event'] and not denied)
                    quote = page.wait_for_function(PICK, arg=dict(page_leg, mode='page'),
                                                   polling=200, timeout=8000).json_value()
                    require(not denied and isinstance(quote, dict) and quote['price'] > 1)
                    result.update(market=True, selection=True, price=quote['price'])
                    if time.time() >= leg['until']:
                        result.update(skipped_reason='expired', message='Návrh Inspectora vypršal. Obnov zoznam.')
                        return result
                    if quote['price'] != leg['price']:
                        result.update(skipped_reason='price_changed',
                                      message=f"Kurz sa zmenil na {quote['price']:.2f}. Tiket sa nezmenil.")
                        return result
                    click_supported = bool(details) if book == 'NikeSK' else (_betsys_market_kind(leg) is not None)
                    if not click_supported:
                        result.update(page_only=True, skipped_reason='unsupported_market',
                                      message=f"Kurz na stránke: {quote['price']:.2f}. Tiket sa nezmenil.")
                        return result
                target = dict(page_leg, verify=False)
                if book == 'NikeSK':
                    require(result['event'])
                    require(details and not denied)
                    target.update(nike_detail(details[-1], leg))
                elif book == 'FortunaSK':
                    require(bool(target.get('selection_long')))
                elif book in ('Tipos', 'Synottip'):
                    if leg.get('sport') not in MATCH_SPORTS:
                        result.update(skipped_reason='unsupported_market',
                                      message='Šport nemá overené označenie trhu. Tiket som nezmenil.')
                        return result
                    target['sport_label'] = MATCH_SPORTS[leg['sport']]
                    require(result['event'] and all(re.fullmatch('[1-9][0-9]*', leg[k])
                                                    for k in ('fixture', 'market_id', 'selection_id')))
                    require(_betsys_market_kind(leg) is not None)
                require(not denied)
                if logged_in:
                    select_once(page, target, result, denied, allow_logged_in=True)
                else:
                    select_once(page, target, result, denied)
        if result.get('event') and not leg['pick']:
            result['message'] = 'Zápas otvorený. Pôvodný výber nie je potvrdený, tiket sa nezmenil.'
    except ProxyFailure:
        raise
    except (Error, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        _check_proxy_failure()
        if result['added'] is None:
            result.update(
                skipped_reason='click_unconfirmed',
                message='Obsah tiketu nepotvrdený. Skontroluj okno, klik sa nezopakuje.',
            )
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
        result.setdefault('skipped_reason', 'access_denied')
        note = f'Stávkovka odmietla načítanie ({denied[0]}).'
        result['message'] = (result['message'] + ' ' + note if result['added'] is not False
                             else note + ' Pokus zastavený.')
    return result


def _current_leg_meta(leg):
    """Fetch current Inspector leg metadata without failing on minor live price movement."""
    try:
        current = inspector_get('/api/arb/leg', **{k: leg[k] for k in FIELDS[:5]})
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return None
    if not isinstance(current, dict) or not current:
        return None
    event_url = (leg.get('deep_link') or {}).get('event_url')
    if current.get('event_url') and event_url and current.get('event_url') != event_url:
        return None
    for k in FIELDS[7:] + ('type_id',):
        if current.get(k) is not None and leg.get(k) is not None and current.get(k) != leg.get(k):
            return None
    return current


def _fortuna_selection_long(leg):
    meta = _current_leg_meta(leg)
    return meta.get('selection_long') if isinstance(meta, dict) else None


def current_leg(leg):
    current = inspector_get('/api/arb/leg', **{k: leg[k] for k in FIELDS[:5]})
    require(current.get('event_url') == leg['deep_link']['event_url'] and current.get('price') == leg['price']
            and all(current.get(k) == leg[k] for k in FIELDS[7:] + ('type_id',)))
    return current


def open_pick(page, leg, *, denied=None):
    require(time.time() < leg['until'])
    if leg['bookmaker'] in ('FortunaSK', 'NikeSK', 'Synottip', 'Tipos'):
        leg = dict(leg, **current_leg(leg))
    return inspect_attempt(page, leg, denied=denied) if denied is not None else inspect_attempt(page, leg)


def attempt_profile_click(page, card, *, allow_profile_empty_slip_click=False, denied=None, leg=None):
    """Navigate a private profile page and optionally click once ONLY on an empty slip.

    Fail-closed contract:
    - Unless allow_profile_empty_slip_click is literally True: read-only navigation, 0 clicks.
    - Never clicks manual_review, unverified, or expired legs (still navigates read-only so HUD mounts).
    - Never clears/modifies an existing slip, never clicks when OTB is enabled, never clicks submit/stake.
    - On any safety skip (non-empty slip, OTB enabled, price moved, wrong line/sign, disabled,
      ambiguous, missing), sets card[0]['profile_click_note'] and returns cleanly so HUD still mounts.
    """
    hud = card[0]
    meta = leg if leg is not None else hud
    book = hud.get('bookmaker') or meta.get('bookmaker')
    until = hud.get('until') if hud.get('until') is not None else meta.get('until')
    native_start = hud.get('native_start') if hud.get('native_start') is not None else meta.get('native_start')
    allow_click = allow_profile_empty_slip_click is True
    if denied is None:
        denied = watch_access(page, meta)

    def _goto_readonly():
        response = page.goto(hud['routes'][-1], wait_until='domcontentloaded', timeout=12000)
        require(response and response.ok and not response.request.redirected_from and not denied)

    if not allow_click:
        require(_num(until) and time.time() < until)
        _goto_readonly()
        return {'attempted': False, 'clicked': False, 'skipped_reason': None}

    now = time.time()
    if hud.get('manual_review') is True or meta.get('manual_review') is True:
        require(_num(until) and now < until)
        _goto_readonly()
        hud['profile_click_note'] = _profile_skip_note('manual_review')
        return {'attempted': False, 'clicked': False, 'skipped_reason': 'manual_review'}

    if (hud.get('verified') is False or meta.get('verified') is False
            or (hud.get('verified') is not True and meta.get('verified') is not True)):
        require(_num(until) and now < until)
        _goto_readonly()
        hud['profile_click_note'] = _profile_skip_note('unverified')
        return {'attempted': False, 'clicked': False, 'skipped_reason': 'unverified'}

    if not _num(until) or now >= until or (_num(native_start) and now >= native_start):
        if not card_route(getattr(page, 'url', ''), hud):
            _goto_readonly()
        hud['profile_click_note'] = _profile_skip_note('expired')
        return {'attempted': False, 'clicked': False, 'skipped_reason': 'expired'}

    click_leg = dict(meta)
    for k, v in hud.items():
        if k not in ('mode', 'routes', 'profile_click_note'):
            click_leg.setdefault(k, v)
    click_leg.update(pick=True, verified=True, until=until)

    if book == 'NikeSK' and not click_leg.get('competition_id'):
        extra = _current_leg_meta(click_leg)
        if extra and extra.get('competition_id'):
            click_leg['competition_id'] = extra['competition_id']
    elif book == 'FortunaSK' and not click_leg.get('selection_long'):
        sl = _fortuna_selection_long(click_leg)
        if sl:
            click_leg['selection_long'] = sl
            hud['selection_long'] = sl

    result = inspect_attempt(page, click_leg, allow_logged_in=True, denied=denied)
    _check_proxy_failure()

    if result.get('error') == 'navigation_timeout':
        raise BrowserTimeout('navigation')
    if result.get('added') is None and card_route(getattr(page, 'url', ''), hud):
        hud['profile_click_note'] = PROFILE_CLICK_NOTES['click_unconfirmed']
        return {'attempted': True, 'clicked': None, 'skipped_reason': 'click_unconfirmed'}
    if denied or result.get('error') == 'navigation_failed' or not card_route(getattr(page, 'url', ''), hud):
        raise ValueError('unconfirmed')

    if result.get('added') is True:
        hud.pop('profile_click_note', None)
        out = {'attempted': True, 'clicked': True, 'skipped_reason': None}
        if 'iframe_target' in result:
            out['iframe_target'] = result['iframe_target']
        return out

    reason = result.get('skipped_reason') or 'unconfirmed'
    hud['profile_click_note'] = _profile_skip_note(reason)
    out = {'attempted': True, 'clicked': False, 'skipped_reason': reason}
    if 'iframe_target' in result:
        out['iframe_target'] = result['iframe_target']
    return out


class ProfileBusy(Exception):
    pass


class ProxyFailure(ValueError):
    """Proxy config/connection failure. Workers show only the fixed safe text."""
    pass


PROXY_FAIL_MESSAGE = 'Proxy zlyhalo, skontroluj proxy.json a prihlásenie; bez priameho spojenia.'


def open_cards(items, *, allow_profile_empty_slip_click=False, prefill_stake_input=False):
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
    batch_allow = allow_profile_empty_slip_click is True
    batch_stake = prefill_stake_input is True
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
        item_allow = (not leg.get('demo')) and (batch_allow or (item.get('allow_profile_empty_slip_click') is True))
        item_stake = (not leg.get('demo')) and (batch_stake or (item.get('prefill_stake_input') is True))
        done = Event()
        cancel = Event()
        thread = Thread(target=_card_worker, args=(idx, item, results, done, cancel, state_lock),
                        kwargs={
                            'allow_profile_empty_slip_click': item_allow,
                            'prefill_stake_input': item_stake,
                        },
                        daemon=True, name=f'prefill-{book}')
        thread._done = done
        thread._cancel = cancel
        thread._state_lock = state_lock
        threads.append(thread)
    for thread in threads:
        thread.start()
    return results, threads


def _card_worker(
    idx, item, results, done, cancel=None, state_lock=None,
    *, allow_profile_empty_slip_click=False, prefill_stake_input=False,
):
    leg, card = item['leg'], item.get('card')
    book = leg['bookmaker']
    is_demo = bool(leg.get('demo'))
    slot = item.get('slot') if is_demo else WINDOWS.get(book)
    if slot is None or not slot.acquire(False):
        with (state_lock if state_lock is not None else ExitStack()):
            if cancel is None or not cancel.is_set():
                results[idx] = dict(bookmaker=book, status='unsupported',
                                    message=f'{book}: profil už používa iné okno, zatvor ho a otvor ručne.')
        done.set()
        return

    if not is_demo:
        _mark_book_active(book)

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
            if is_demo:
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
                item_allow = (allow_profile_empty_slip_click is True) or (
                    item.get('allow_profile_empty_slip_click') is True
                )
                item_stake = (prefill_stake_input is True) or (
                    item.get('prefill_stake_input') is True
                )
                with private_page(pw, book) as page:
                    if cancelled():
                        return
                    denied = watch_access(page, leg)
                    profile_click = attempt_profile_click(
                        page, card, allow_profile_empty_slip_click=item_allow, denied=denied, leg=leg,
                    )
                    if cancelled():
                        return
                    stake_prefill = None
                    if item_stake:
                        stake_prefill = fill_stake_once(
                            page,
                            card[0],
                            {'added': profile_click.get('clicked') is True},
                            denied,
                            others=card[1],
                            policy=card[0].get('execution') or leg.get('execution'),
                            prefill_stake_input=True,
                        )
                        _apply_stake_notice(card[0], stake_prefill)
                    if cancelled():
                        return
                    tick = install_card(page, card)
                    if stake_prefill and stake_prefill.get('filled') is True:
                        msg = (f'{book}: výber pridaný na prázdny tiket a vklad '
                               f'{stake_prefill["planned_stake_eur"]} € predvyplnený. Podanie je ručné.')
                    elif stake_warning := _unverified_stake_warning(stake_prefill):
                        msg = f'{book}: {stake_warning}'
                    elif profile_click['clicked'] is True:
                        msg = f'{book}: výber pridaný na prázdny tiket v profile. Podanie aj vklad sú ručné.'
                    elif profile_click['skipped_reason']:
                        note = card[0].get('profile_click_note') or _profile_skip_note(profile_click['skipped_reason'])
                        msg = f'{book}: {note}'
                    else:
                        msg = f'{book}: kontrola otvorená, výber aj podanie sú ručné.'
                    outcome_dict = dict(bookmaker=book, status='launched', message=msg,
                                        profile_click=profile_click)
                    if stake_prefill is not None:
                        outcome_dict['stake_prefill'] = stake_prefill
                    if prefill_selectors.is_iframe_bookmaker(book):
                        if 'iframe_target' in profile_click:
                            outcome_dict['iframe_target'] = profile_click['iframe_target']
                        elif getattr(tick, 'bridge', None) is not None:
                            outcome_dict['iframe_target'] = tick.bridge.target_info()
                    if not set_outcome(outcome_dict):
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
        if not is_demo:
            _mark_book_inactive(book)
        slot.release()


def _watch(tick, cancel=None):
    """Keep the window open until the user closes it / dismisses the HUD.

    HUD expiry alone does NOT close a visible profile: tick() returns
    'watch' while the panel exists (expired state is shown inside the HUD);
    only 'closed'/'record' or a destroyed world ends the watch.
    """
    try:
        while tick and not (cancel is not None and cancel.is_set()) and tick():
            time.sleep(0.4)
    finally:
        close_fn = getattr(tick, 'close', None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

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
        active_book = None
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
                allow_click = parse_allow_profile_click(request) if pair else False
                allow_stake = parse_prefill_stake_input(request) if pair else False
                if pair:
                    require(isinstance(request.get('key'), str) and request['key']
                            and _num(request.get('until')))
                    items = checked_pair(request, inspector_get('/api/arb'))['legs']
                    if allow_click or allow_stake:
                        items = [
                            dict(
                                it,
                                **({'allow_profile_empty_slip_click': True} if allow_click else {}),
                                **({'prefill_stake_input': True} if allow_stake else {}),
                            )
                            for it in items
                        ]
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
                    clicked_books = [r['bookmaker'] for r in launched if (r.get('profile_click') or {}).get('clicked') is True]
                    unconfirmed_books = [r['bookmaker'] for r in launched if (r.get('profile_click') or {}).get('clicked') is None]
                    filled_books = [r['bookmaker'] for r in launched if (r.get('stake_prefill') or {}).get('filled') is True]
                    unverified_books = [r['bookmaker'] for r in launched if _unverified_stake_warning(r.get('stake_prefill'))]
                    if launched and (clicked_books or unconfirmed_books or filled_books or unverified_books):
                        parts = [f'Otvorené nohy: {", ".join(r["bookmaker"] for r in launched)}.']
                        if clicked_books:
                            parts.append(f'Pridané na prázdny tiket: {", ".join(clicked_books)}.')
                        if filled_books:
                            parts.append(f'Predvyplnený vklad: {", ".join(filled_books)}.')
                        if unconfirmed_books:
                            parts.append(f'Nepotvrdený klik (skontroluj ručne, klik sa nezopakuje): {", ".join(unconfirmed_books)}.')
                        if unverified_books:
                            parts.append(f'Neoverený vklad ({", ".join(unverified_books)}): Suma môže byť v poli — '
                                         'skontroluj vklad ručne a tiket nepodávaj.')
                        else:
                            parts.append('Podanie je ručné.' if filled_books else 'Vklad aj podanie sú ručné.')
                        if notes:
                            parts.append(notes)
                        message = ' '.join(parts)
                    else:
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
            active_book = book
            _mark_book_active(active_book)
            with sync_playwright() as pw, launch(pw, book) as page:
                try:
                    if profile:
                        response = page.goto(HOME[book], wait_until='domcontentloaded', timeout=12000)
                        require(response and response.ok)
                        message = f'{book}: prihlás sa ručne. Pred kontrolou tiketu zatvor okno profilu.'
                    elif private:
                        allow_click = parse_allow_profile_click(request)
                        allow_stake = parse_prefill_stake_input(request)
                        denied = watch_access(page, leg)
                        profile_click = attempt_profile_click(
                            page, card, allow_profile_empty_slip_click=allow_click, denied=denied, leg=leg,
                        )
                        stake_prefill = None
                        if allow_stake:
                            stake_prefill = fill_stake_once(
                                page,
                                card[0],
                                {'added': profile_click.get('clicked') is True},
                                denied,
                                others=card[1],
                                policy=card[0].get('execution') or leg.get('execution'),
                                prefill_stake_input=True,
                            )
                            _apply_stake_notice(card[0], stake_prefill)
                        tick = install_card(page, card)
                        if stake_prefill and stake_prefill.get('filled') is True:
                            msg_text = (f'{book}: výber pridaný na prázdny tiket a vklad '
                                        f'{stake_prefill["planned_stake_eur"]} € predvyplnený. Podanie je ručné.')
                        elif stake_warning := _unverified_stake_warning(stake_prefill):
                            msg_text = f'{book}: {stake_warning}'
                        elif profile_click['clicked'] is True:
                            msg_text = f'{book}: výber pridaný na prázdny tiket v profile. Podanie aj vklad sú ručné.'
                        elif profile_click['skipped_reason']:
                            note = card[0].get('profile_click_note') or _profile_skip_note(profile_click['skipped_reason'])
                            msg_text = f'Kontrola v súkromnom profile. {note}'
                        else:
                            msg_text = 'Kontrola v súkromnom profile. Výber aj podanie sú ručné.'
                        message = {'message': msg_text, 'profile_click': profile_click}
                        if stake_prefill is not None:
                            message['stake_prefill'] = stake_prefill
                        if prefill_selectors.is_iframe_bookmaker(book):
                            if 'iframe_target' in profile_click:
                                message['iframe_target'] = profile_click['iframe_target']
                            elif getattr(tick, 'bridge', None) is not None:
                                message['iframe_target'] = tick.bridge.target_info()
                    else:
                        # POST /prefill and POST /attempt ALWAYS stay guest-only (ignore allow_profile_empty_slip_click).
                        # POST /attempt ALWAYS ignores prefill_stake_input (unverified reference).
                        allow_stake = (not attempt) and parse_prefill_stake_input(request)
                        denied = None
                        if allow_stake:
                            denied = watch_access(page, leg)
                            message = open_pick(page, leg, denied=denied)
                        else:
                            message = inspect_attempt(page, leg) if attempt else open_pick(page, leg)
                        _check_proxy_failure()
                        if allow_stake and isinstance(message, dict):
                            stake_target = card[0] if card else leg
                            stake_others = card[1] if card else []
                            stake_policy = stake_target.get('execution') or leg.get('execution')
                            stake_prefill = fill_stake_once(
                                page,
                                stake_target,
                                message,
                                denied,
                                others=stake_others,
                                policy=stake_policy,
                                prefill_stake_input=True,
                            )
                            message['stake_prefill'] = stake_prefill
                            if stake_warning := _unverified_stake_warning(stake_prefill):
                                message['message'] = f'{book}: {stake_warning}'
                            if card:
                                _apply_stake_notice(card[0], stake_prefill)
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
                        if prefill_selectors.is_iframe_bookmaker(book) and isinstance(message, dict):
                            if 'iframe_target' not in message and getattr(tick, 'bridge', None) is not None:
                                message['iframe_target'] = tick.bridge.target_info()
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
                try:
                    while page.context.pages:
                        page.context.pages[0].wait_for_timeout(400)
                        if tick and not tick():
                            tick = None
                finally:
                    close_fn = getattr(tick, 'close', None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass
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
            if active_book is not None:
                _mark_book_inactive(active_book)
            if window is not None:
                window.release()
            if locked:
                BUSY.release()


if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', 18791), Handler).serve_forever()

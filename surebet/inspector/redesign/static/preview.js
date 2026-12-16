import { api, BOOK_ORDER, bookInfo, fmt, h, ico, referenceBookBadge, render, shared, sportInfo as sportByKey } from './core.js';
import { readCurrent, selectionLabel, validEventUrl } from './current_model.js';
import { browseUrl, DEFAULT_FILTERS, episodeUrl, eventTitle, groupUrl, kindLabel, nativeBookId, recentUrl } from './archive_model.js';
import { calculator } from './preview_calc.js';
import { supports, validPrices } from './optimizer.js';
import { mount } from './bettracker.js';
import { balanceTotal } from './bettracker_stats.js';

const $ = selector => document.querySelector(selector);
const notice = $('#notice'), list = $('#list'), detail = $('#detail');
const search = $('#search input'), order = $('#sort'), sport = $('#sport'), book = $('#book');
const mobile = matchMedia('(max-width: 860px)');
const time = ts => new Date(ts * 1000).toLocaleTimeString('sk-SK', { hour12: false });
const matchName = ({ event }) => eventTitle(event, 'Zápas bez názvu');
const sportInfo = key => sportByKey(key === 'tabletennis' ? 'table-tennis' : key);
const market = row => row.label || row.legs[0].market_name || (row.market === 'h2h' ? 'Víťaz zápasu' : 'Výbery');
const odds = price => Number.isFinite(price) ? price.toLocaleString('sk-SK', { minimumFractionDigits: 2, maximumFractionDigits: 8 }) : fmt.odds(price);
const fold = text => text.toLowerCase().normalize('NFD').replace(/\p{M}/gu, '');
const icon = name => ico(name, { size: 16 });
const now = () => Date.now() / 1000;

const pages = { ponuky: ['Arbitráže', 'activity'], archiv: ['Archív', 'clock'],
  vypocet: ['Kalkulačka', 'chart'], tracker: ['BetTracker', 'ticket'] };
const personal = ['tracker', 'statistiky', 'zostatky'];
const href = key => 'static/preview.html#' + key;
let page, tracker, selected, shown, snapshot, rows = [], total, cursor, historyMode;
let request = 0, filterTimer, expiry, refreshTimer, reading, nextRead = 0;

function item(row) {
  const sport = sportInfo(row.event.sport);
  const stamp = row.ended || row.event.start;
  return h('button', { class: 'offer', 'aria-pressed': String(row.key === selected),
    dataset: { key: row.key }, 'aria-controls': 'detail', onclick: e => choose(row, e.currentTarget) },
    h('span', { class: 'sport ' + sport.icon, title: sport.label }, ico(sport.icon, { size: 22 })),
    h('span', { class: 'fixture' }, h('strong', matchName(row)),
      h('span', { class: 'meta' }, sport.label, ' · ', market(row))),
    h('span', { class: 'quotes' }, row.legs.map(leg => h('span', referenceBookBadge(leg.bookmaker, { size: 'sm' }), h('b', odds(leg.price))))),
    h('span', { class: 'value' }, h('strong', fmt.pct(row.profit)),
      h('span', { class: 'meta' }, fmt.dayLabel(stamp) === 'DNES' ? '' : fmt.dayLabel(stamp) + ' ', fmt.time(stamp))),
    icon('right'));
}

// The Scanner snapshot carries native identifiers, never a trusted navigation URL.
async function eventLink(slot, { bookmaker, source, fixture }, row) {
  const book = bookInfo(bookmaker);
  try {
    const query = new URLSearchParams({ bookmaker, source, fixture });
    const data = await api.get(`/api/arb/leg?${query}`);
    if (!slot.isConnected || row.deadline <= now()) return;
    if (validEventUrl(data?.event_url, book.key)) {
      render(slot, h('a', { href: data.event_url, target: '_blank', rel: 'noopener noreferrer',
        'aria-label': `Otvoriť zápas v ${book.name} na novej karte`,
        onclick: event => { if (row.deadline <= now()) event.preventDefault(); } }, 'Otvoriť zápas', icon('external')));
      return;
    }
  } catch { /* Missing navigation does not change the published odds. */ }
  render(slot, 'Odkaz nie je dostupný');
}

function legView(row, leg) {
  const link = h('div', { class: 'destination' }, 'Hľadám odkaz…');
  if (!row.ended) eventLink(link, leg, row);
  return h('div', { class: 'leg' },
    h('div', { class: 'bar' }, referenceBookBadge(leg.bookmaker), h('b', odds(leg.price)),
      h('strong', fmt.eur(leg.stake))),
    h('strong', leg.selection_name || leg.bet_label || selectionLabel(leg.outcome, row.market)),
    leg.market_name && h('span', { class: 'meta' }, leg.market_name), !row.ended && link);
}

function timeline(row) {
  const panel = h('details', h('summary', icon('clock'), 'Priebeh ponuky', icon('down')));
  function more(root, url, key, draw, cursor = null) {
    const action = h('button', { class: 'btn sm', onclick: load }, 'Ďalšie záznamy');
    root.append(action);
    async function load() {
      action.disabled = true;
      action.textContent = 'Načítavam…';
      try {
        const data = await api.get(url(cursor));
        action.replaceWith(...data[key].map(draw));
        if (data.next_cursor) more(root, url, key, draw, data.next_cursor);
      } catch {
        action.textContent = 'Skúsiť znova';
        action.disabled = false;
      }
    }
    if (!cursor) load();
  }
  function episode(ep) {
    const box = h('details', h('summary', fmt.dateTime(ep.since), ' · ', fmt.age(ep.ended_at - ep.since), icon('down')));
    box.addEventListener('toggle', () => more(box, c => episodeUrl(ep.id, c), 'transitions', t =>
      h('div', { class: 'bar step' }, time(t.at), h('span', ({ revalidated: 'Kontrola kurzu', legs_changed: 'Zmena výberov' })[t.kind] || kindLabel(t.kind)), fmt.pct(t.profit))), { once: true });
    return box;
  }
  panel.addEventListener('toggle', () => {
    if (row.group) more(panel, c => groupUrl(row.group, c), 'episodes', episode);
    else { const box = episode(row); panel.append(box); box.open = true; }
  }, { once: true });
  return panel;
}

function showDetail(row) {
  detail.hidden = !row;
  if (!row) { shown = null; return render(detail); }
  // New confirmations alone must not replace an in-progress calculation.
  const signature = JSON.stringify([row.key, row.first_seen, row.event, row.market, row.label, row.payout_basis,
    row.profit, row.legs.map(({ updated, expires, quote_updated_at, ...leg }) => leg)]);
  if (shown?.signature === signature) { Object.assign(shown.row, row); return; }
  shown = { row, signature };
  detail.scrollTop = 0;
  const sport = sportInfo(row.event.sport);
  const stake = row.legs.every(leg => Number.isFinite(leg.stake)) ? row.legs.reduce((s, leg) => s + leg.stake, 0) : null;
  const calc = !row.ended && supports(row.payout_basis) && validPrices(row.legs.map(l => l.price)) && h('div');
  render(detail,
    h('button', { class: 'back btn', onclick: back }, icon('left'), 'Späť na zoznam'),
    h('div', { class: 'summary' },
      h('div', { class: 'league' }, ico(sport.icon), sport.label, ' · ', row.event.league),
      h('h3', { id: 'match' }, matchName(row)),
      h('div', { class: 'kickoff' }, icon('calendar'), fmt.dateTime(row.event.start)),
      h('div', { class: 'totals' },
        h('div', h('span', row.ended ? 'Výnos v archíve' : 'Výnos'), h('strong', icon('trend'), fmt.pct(row.profit))),
        h('div', h('span', 'Pôvodný vklad'), h('strong', fmt.eur(stake)))),
      stake && h('div', { class: 'allocation' }, row.legs.map(l => h('i', { style: { flex: l.stake } })))),
    h('div', { class: 'breakdown' }, h('h4', market(row)),
      h('div', { class: 'columns bar' }, h('span', 'Stávkovka'), h('span', 'Kurz'), h('span', 'Vklad')),
      row.legs.map(leg => legView(row, leg)),
      h('div', { class: 'note' }, icon('info'), row.ended ? 'Ukončené ' + fmt.dateTime(row.ended) + '. Kurzy už neplatia.' + (row.verified ? '' : ' Bez potvrdenia.')
        : 'Pred podaním skontrolujte kurz a pravidlá každej stávky.'), row.ended && timeline(row)), calc);
  if (calc) calculator(calc, row, trackerEnabled);
  if (!matchMedia('(prefers-reduced-motion: reduce)').matches) detail.animate([
    { opacity: .55, transform: 'translateY(5px)' }, { opacity: 1, transform: 'none' }], { duration: 210, easing: 'ease-out' });
}

function choose(row, active) {
  selected = row.key;
  for (const button of list.querySelectorAll('.offer')) button.setAttribute('aria-pressed', String(button === active));
  showDetail(row);
  if (mobile.matches) {
    document.body.classList.add('opened');
    detail.focus();
    window.scrollTo(0, 0);
  }
}
function back() {
  document.body.classList.remove('opened');
  list.querySelector('[aria-pressed=true]')?.focus();
}

function filters() {
  return { ...DEFAULT_FILTERS, live: 'prematch', sort: order.value, q: search.value.trim(),
    sports: sport.value ? [sport.value] : [], bookmaker: nativeBookId(book.value),
    minProfit: $('#minimum').value, maxProfit: $('#maximum').value };
}
function sports(keys) {
  const previous = sport.value;
  render(sport, h('option', { value: '' }, 'Všetky športy'), [...new Set([...keys, previous])].filter(Boolean)
    .map(key => h('option', { value: key }, sportInfo(key).label)));
  sport.value = previous;
}
function message(text, action, onclick) {
  back();
  showDetail(null);
  render(list, h('div', { class: 'message', role: 'status' }, text, action && h('button', { class: 'btn', onclick }, action)));
}
function paint() {
  const f = filters(), query = fold(f.q), hours = Number($('#start').value);
  const archive = page === 'archiv';
  $('#filters').hidden = false;
  $('#startField').hidden = historyMode;
  if (!archive) sports(rows.map(r => r.event.sport));
  const visible = archive ? rows : rows.filter(r =>
    (!sport.value || sport.value === r.event.sport) && (!book.value || r.legs.some(l => bookInfo(l.bookmaker).key === book.value)) &&
    (!hours || (r.event.start > now() && r.event.start <= now() + hours * 3600)) &&
    (!f.minProfit || r.profit >= +f.minProfit) && (!f.maxProfit || r.profit <= +f.maxProfit) &&
    fold([matchName(r), r.event.league, sportInfo(r.event.sport).label, market(r), ...r.legs.map(l => bookInfo(l.bookmaker).name)].join(' ')).includes(query));
  if (!archive) {
    if (f.sort === 'roi') visible.sort((a, b) => b.profit - a.profit);
    else if (f.sort === 'start') visible.sort((a, b) => a.event.start - b.event.start);
    else visible.sort((a, b) => (b.ended ?? b.first_seen) - (a.ended ?? a.first_seen));
  }
  render($('#heading'), archive ? 'Ukončené ponuky' : historyMode ? 'Nedávno ukončené' : 'Aktuálne ponuky',
    h('span', { class: 'count' }, fmt.num(archive ? total : visible.length)));
  if (historyMode && !rows.length && !f.q && !sport.value && !book.value && !f.minProfit && !f.maxProfit) {
    return message('Zatiaľ tu nie sú žiadne ukončené ponuky.');
  }
  if (!visible.length) return message('Žiadne zodpovedajúce zápasy.', 'Zrušiť filtre', reset);
  const row = visible.find(r => r.key === selected) || visible[0];
  if (row.key !== selected) document.body.classList.remove('opened');
  selected = row.key;
  const focused = document.activeElement.dataset.key;
  render(list, h('div', { class: 'head' }, h('span', 'Zápas a stávka'), h('span', 'Kurzy'),
    h('span', historyMode ? 'Výnos / koniec' : 'Výnos / štart')), visible.map(item),
    archive && cursor && h('button', { class: 'more btn', onclick: () => loadHistory(cursor) }, 'Načítať ďalšie', icon('down')),
    !archive && historyMode && h('a', { class: 'more btn', href: href('archiv') }, 'Celý archív', icon('right')));
  if (focused) [...list.querySelectorAll('.offer')].find(button => button.dataset.key === focused)?.focus({ preventScroll: true });
  showDetail(row);
}

async function loadHistory(after = null) {
  const id = ++request, archive = page === 'archiv';
  if (after) list.querySelector('.more').disabled = true;
  else { rows = []; message('Načítavam históriu…'); }
  try {
    const data = await api.get(archive ? browseUrl(filters(), after) : recentUrl());
    if (id !== request) return;
    if (!data?.enabled || !Array.isArray(data.rows)) throw new Error();
    const batch = data.rows.filter(r => r.live === false).map(r => {
      const ep = archive ? r.episodes[0] : r;
      if (!ep.latest?.event || !ep.latest.legs?.length || !Number.isFinite(ep.ended_at)) throw new Error();
      return { ...ep.latest, key: 'history:' + ep.id, id: ep.id, since: ep.since, ended_at: ep.ended_at,
        group: archive && r.group_key, profit: r.profit, ended: ep.ended_at,
        verified: r.publication_verified === true && r.identity_verified === true };
    });
    rows.push(...batch);
    if (archive) { cursor = data.next_cursor; total = data.total; sports(Object.keys(data.sports || {})); }
    paint();
  } catch {
    if (id === request) message('Históriu sa nepodarilo načítať.', 'Skúsiť znova', () => loadHistory());
  }
}
function applySnapshot() {
  clearTimeout(expiry);
  const { state, rows: current } = readCurrent(snapshot, now());
  for (const r of current) r.deadline = Math.min(snapshot.expires_at, r.expires_at, r.event.start, ...r.legs.map(l => l.expires));
  if (state !== 'unavailable') {
    const end = Math.min(snapshot.expires_at, ...current.map(r => r.deadline));
    expiry = setTimeout(applySnapshot, Math.max(1, Math.ceil(end * 1000 - Date.now())));
  }
  render($('#stamp'), icon('refresh'), state === 'unavailable' ? 'Bez aktuálnych údajov' : 'Kontrola ' + time(snapshot.as_of));
  notice.hidden = state === 'available';
  if (!notice.hidden && notice.dataset.state !== state) {
    notice.dataset.state = state;
    const empty = state === 'empty';
    render(notice, empty ? h('i', { class: 'radar' }) : ico('warn', { size: 25 }),
      h('div', h('strong', empty ? 'Zatiaľ bez novej arbitráže' : 'Aktuálne kurzy sa nepodarilo overiť'),
        h('span', 'Ponuku kontrolujeme automaticky.')), h('a', { href: href('archiv') }, 'Otvoriť archív', icon('right')));
  }
  if (current.length) {
    if (historyMode) { ++request; clearFilters(); }
    historyMode = false;
    rows = current;
    paint();
  } else if (!historyMode) {
    historyMode = true;
    clearFilters();
    loadHistory();
  }
}

async function refresh() {
  clearTimeout(refreshTimer);
  if (page !== 'ponuky' || document.hidden || reading) return;
  if (nextRead > Date.now()) {
    refreshTimer = setTimeout(refresh, nextRead - Date.now());
    return;
  }
  reading = true;
  nextRead = Date.now() + 10000;
  try { snapshot = await api.get('/api/app/current'); }
  catch { snapshot = null; }
  reading = false;
  if (page === 'ponuky') {
    refreshTimer = setTimeout(refresh, Math.max(0, nextRead - Date.now()));
    applySnapshot();
  }
}
function change() {
  if (page !== 'archiv') return paint();
  ++request;
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => loadHistory(), 280);
}
function clearFilters() {
  for (const input of document.querySelectorAll('#advanced input, #advanced select, #search input')) input.value = '';
  order.value = 'newest';
}
function reset() { clearFilters(); change(); }
$('#reset').onclick = reset;
$('#search').prepend(icon('search'));
$('#refine').prepend(icon('sliders'));
$('#refine').onclick = () => {
  const advanced = $('#advanced');
  advanced.hidden = !advanced.hidden;
  $('#refine').setAttribute('aria-expanded', String(!advanced.hidden));
};
book.append(...BOOK_ORDER.map(key => h('option', { value: key }, bookInfo(key).name)));
search.oninput = order.onchange = $('#advanced').oninput = change;
const trackerEnabled = (await api.get('/api/app/meta').catch(() => null))?.preview_tracker === true;
if (!trackerEnabled) delete pages.tracker;
$('#wallet').hidden = !trackerEnabled;
render($('nav'), Object.entries(pages).map(([key, [title, name]]) => h('a', { href: href(key), dataset: { page: key } }, icon(name), title)));
function wallet({ balances }) {
  render($('#wallet'), icon('wallet'), h('span', 'Voľné'), balances ? fmt.eur(balanceTotal(balances).available) : 'Zostatky');
}
shared.subscribe(wallet);
if (trackerEnabled && !personal.includes(location.hash.slice(1))) api.get('/api/app/balances').then(data => {
  if (!shared.get().balances) shared.set({ balances: data.balances });
}).catch(() => wallet({}));
async function route() {
  const key = location.hash.slice(1);
  page = (trackerEnabled && personal.includes(key)) || Object.hasOwn(pages, key) ? key : 'ponuky';
  const tab = personal.includes(page) ? 'tracker' : page;
  const title = pages[tab][0];
  document.title = title + ' · Surebet';
  $('h1').textContent = title;
  for (const a of document.querySelectorAll('nav a')) {
    if (a.dataset.page === tab) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  }
  ++request;
  clearTimeout(refreshTimer);
  clearTimeout(filterTimer);
  clearTimeout(expiry);
  tracker?.unmount();
  document.body.classList.remove('opened');
  window.scrollTo(0, 0);
  selected = null;
  showDetail(null);
  $('#offers').hidden = !['ponuky','archiv'].includes(page);
  $('#calculator').hidden = tab !== 'vypocet';
  $('#tracker').hidden = tab !== 'tracker';
  $('#stamp').hidden = notice.hidden = page !== 'ponuky';
  if (tab === 'tracker') tracker = await mount($('#tracker'), { shared, personal: page });
  else if (page === 'vypocet') calculator($('#calculator'));
  else {
    clearFilters();
    historyMode = page === 'archiv';
    $('#filters').hidden = $('#advanced').hidden = true;
    $('#refine').setAttribute('aria-expanded', 'false');
    render($('#heading'));
    render(list);
    if (historyMode) loadHistory();
    else { if (snapshot !== undefined) applySnapshot(); refresh(); }
  }
}
window.addEventListener('hashchange', route);
document.addEventListener('keydown', e => { if (e.key === 'Escape' && document.body.classList.contains('opened')) back(); });
mobile.onchange = () => document.body.classList.remove('opened');
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && page === 'ponuky') { if (snapshot !== undefined) applySnapshot(); refresh(); }
});
route();

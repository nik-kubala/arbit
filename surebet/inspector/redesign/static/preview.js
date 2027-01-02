import { api, BOOK_ORDER, bookInfo, fmt, h, ico, referenceBookBadge, render, shared, sportInfo as sportByKey } from './core.js';
import { readCurrent, selectionLabel, validEventUrl } from './current_model.js';
import { browseUrl, DEFAULT_FILTERS, episodeUrl, eventTitle, groupUrl, kindLabel, nativeBookId, recentUrl } from './archive_model.js';
import { calculator } from './preview_calc.js';
import { supports, validPrices } from './optimizer.js';
import { mount } from './bettracker.js';
import { mountAnalytics } from './analytics.js';
import { mountOperatorProxy } from './operator_proxy.js';
import {
  classifyFreshness, createHelperController, createPolicyController, filterArbRows, isEventLinkAllowed,
  legStornoTag, normalizeArbPayload, orderLegsForStorno, renderArbDetailBlocks, renderArbRowChips,
} from './preview_arb.js';
import { createArchiveSummaryBar, renderArchiveReturnBadge } from './preview_archive.js';
import { createBetTrackerV2Controller } from './preview_bt.js';
import { drawArtwork, updateTelemetry } from './obsidian.js';
import { mountResources } from './resources.js';
import { mountOperatorQuality } from './operator_quality.js';

const $ = selector => document.querySelector(selector);
const notice = $('#notice'), list = $('#list'), detail = $('#detail');
const search = $('#search input'), order = $('#sort'), sport = $('#sport'), book = $('#book');
const twoOnlyChip = $('#twoOnlyChip'), realizableChip = $('#realizableChip');
const policyToggle = $('#policyToggle'), policyPanel = $('#policyPanel');
const helperStatusSlot = $('#helperStatusSlot'), archiveSummarySlot = $('#archiveSummarySlot');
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
const personalLegacy = ['tracker', 'statistiky', 'zostatky'];
const personalV2 = ['tracker', 'statistiky', 'zostatky', 'bt-bankroll', 'bt-actions', 'bt-attribution', 'bt-statements'];
const BT_V2_VIEW_MAP = {
  tracker: 'overview',
  'bt-bankroll': 'bankroll',
  zostatky: 'bankroll',
  'bt-actions': 'actions',
  'bt-attribution': 'attribution',
  statistiky: 'attribution',
  'bt-statements': 'statements',
};
const pagePath = () => (typeof location !== 'undefined' && location?.pathname ? location.pathname : 'static/preview.html');
const href = key => pagePath() + '#' + key;
let analytics, closeProxy, closeResources, closeQuality;
let page, tracker, selected, shown, snapshot, arbPayload, liveSource = null;
let rows = [], total, cursor, historyMode;
let twoLegOnly = false, realizableOnly = false, presetsLoaded = false;
let request = 0, filterTimer, expiry, refreshTimer, reading, nextRead = 0;

const CLASSIC_HASH_RE = /^#\/(?:arb|analytics|bandwidth|books|b|odds|quality|servers|ops|proxy|review|bettracker)(?:\/|$)/;
const classicUrl = typeof document !== 'undefined'
  ? (document.querySelector('meta[name="surebet-classic-url"]')?.content || null)
  : null;
if (classicUrl && typeof location !== 'undefined' && CLASSIC_HASH_RE.test(location.hash || '')) {
  location.replace(classicUrl + location.hash);
  await new Promise(() => {});
}

drawArtwork($('#orbit'), $('#spectrum'));
const brandLink = $('.brand');
if (brandLink) brandLink.href = href('ponuky');
const meta = await api.get('/api/app/meta').catch(() => null);
const operatorDirect = meta?.mode === 'operator';
const bettrackerV2 = meta?.bettracker_v2 === true;
const trackerEnabled = operatorDirect ? bettrackerV2 : meta?.preview_tracker === true;
const helperProxyEnabled = meta?.helper_proxy === true;
const liveArbEnabled = Boolean((meta?.preview_tracker || operatorDirect) && meta?.upstream);
const directArbFallback = Boolean(!liveArbEnabled && classicUrl);
const personal = bettrackerV2 ? personalV2 : personalLegacy;

const helperCtrl = helperProxyEnabled ? createHelperController() : null;
const policyCtrl = createPolicyController({
  helper: helperCtrl,
  onSaved: () => { if (page === 'ponuky') { nextRead = 0; refresh(); } },
});
const archiveSummary = createArchiveSummaryBar();
render(archiveSummarySlot, archiveSummary.el);
render(policyPanel, policyCtrl.renderPanel({ helper: helperCtrl, hidden: false }));
if (helperCtrl) render(helperStatusSlot, helperCtrl.renderStatusPill());

function renderWalletV2(state) {
  const el = $('#wallet');
  if (!state || state.locked) {
    analytics?.lock();
    el.href = href('tracker');
    el.dataset.locked = 'true';
    render(el, icon('lock'), h('span', 'BetTracker'), 'Zamknuté');
    return;
  }
  el.href = href('bt-bankroll');
  el.dataset.locked = 'false';
  render(el, icon('wallet'), h('span', 'BetTracker'), 'Odomknuté');
}

const btV2Ctrl = bettrackerV2 ? createBetTrackerV2Controller({ onWalletChange: renderWalletV2, diagnostics: true }) : null;

function item(row) {
  const sport = sportInfo(row.event.sport);
  const stamp = row.ended || row.event.start;
  const archiveRet = row.ended ? renderArchiveReturnBadge(row, { compact: true }) : null;
  const liveChips = !row.ended ? renderArbRowChips(row, policyCtrl.getPolicy(), now()) : null;
  return h('button', { class: 'offer', 'aria-pressed': String(row.key === selected),
    dataset: { key: row.key }, 'aria-controls': 'detail', onclick: e => choose(row, e.currentTarget) },
    h('span', { class: 'sport ' + sport.icon, title: sport.label }, ico(sport.icon, { size: 22 })),
    h('span', { class: 'fixture' }, h('strong', matchName(row)),
      h('span', { class: 'meta' }, h('span', { class: 'meta-text' }, sport.label, ' · ', market(row)), archiveRet),
      liveChips),
    h('span', { class: 'quotes' }, row.legs.map(leg => h('span', referenceBookBadge(leg.bookmaker, { size: 'sm' }), h('b', odds(leg.price))))),
    h('span', { class: 'value' }, h('strong', fmt.pct(row.profit)),
      h('span', { class: 'meta' }, fmt.dayLabel(stamp) === 'DNES' ? '' : fmt.dayLabel(stamp) + ' ', fmt.time(stamp))),
    icon('right'));
}

// The Scanner snapshot carries native identifiers, never a trusted navigation URL.
async function eventLink(slot, leg, row) {
  const { bookmaker, source, fixture } = leg;
  const book = bookInfo(bookmaker);
  const policySnap = policyCtrl.getPolicy();
  if (!isEventLinkAllowed(row, policySnap, now()) || leg.deep_link?.capabilities?.event_link === false) {
    render(slot, 'Odkaz nie je dostupný');
    return;
  }
  const preUrl = leg.deep_link?.event_url;
  if (validEventUrl(preUrl, book.key)) {
    render(slot, h('a', { href: preUrl, target: '_blank', rel: 'noopener noreferrer',
      'aria-label': `Otvoriť zápas v ${book.name} na novej karte`,
      onclick: event => { if (!isEventLinkAllowed(row, policyCtrl.getPolicy(), now())) event.preventDefault(); } }, 'Otvoriť zápas', icon('external')));
    return;
  }
  if (!source || !fixture) {
    render(slot, 'Odkaz nie je dostupný');
    return;
  }
  try {
    const query = new URLSearchParams({ bookmaker, source, fixture });
    const data = await api.get(`/api/arb/leg?${query}`);
    if (!slot.isConnected) return;
    if (!isEventLinkAllowed(row, policyCtrl.getPolicy(), now())) {
      render(slot, 'Odkaz nie je dostupný');
      return;
    }
    if (validEventUrl(data?.event_url, book.key)) {
      render(slot, h('a', { href: data.event_url, target: '_blank', rel: 'noopener noreferrer',
        'aria-label': `Otvoriť zápas v ${book.name} na novej karte`,
        onclick: event => { if (!isEventLinkAllowed(row, policyCtrl.getPolicy(), now())) event.preventDefault(); } }, 'Otvoriť zápas', icon('external')));
      return;
    }
  } catch { /* Missing navigation does not change the published odds. */ }
  if (slot.isConnected) render(slot, 'Odkaz nie je dostupný');
}

function legView(row, leg, legIndex) {
  const link = h('div', { class: 'destination' }, 'Hľadám odkaz…');
  if (!row.ended) eventLink(link, leg, row);
  const stornoTag = !row.ended && Number.isInteger(legIndex) ? legStornoTag(row, legIndex) : null;
  return h('div', { class: 'leg' },
    stornoTag && h('div', { class: 'leg-storno-row' }, stornoTag),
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
  const policySnap = policyCtrl.getPolicy();
  const nowSec = now();
  const fresh = !row.ended ? classifyFreshness(row, policySnap, nowSec) : null;
  const runningFlag = row.running !== false && row.rawArb?.running !== false;
  // Re-render whenever eligibility, deadlines, settlement, freshness phase/zone, or policy change.
  const signature = JSON.stringify([
    row.key, row.first_seen, row.event, row.market, row.label, row.payout_basis, row.profit,
    runningFlag,
    row.state ?? row.rawArb?.state ?? null,
    row.actionable ?? row.rawArb?.actionable ?? null,
    row.actionable_until ?? row.rawArb?.actionable_until ?? null,
    row.manual_review_until ?? row.rawArb?.manual_review_until ?? null,
    row.identity_verified ?? row.rawArb?.identity_verified ?? null,
    row.identity_valid_until ?? row.rawArb?.identity_valid_until ?? null,
    row.settlement ?? row.rawArb?.settlement ?? null,
    row.settlement_status ?? row.rawArb?.settlement_status ?? null,
    row.settlement_tiers ?? row.rawArb?.settlement_tiers ?? null,
    row.revalidation?.status ?? row.rawArb?.revalidation?.status ?? null,
    row.deadline ?? null,
    fresh ? [fresh.phase, fresh.reactionZone, fresh.tone] : null,
    !row.ended ? policySnap : null,
    row.legs.map(({ updated, expires, quote_updated_at, quote_age_sec, confirmed_at, freshness, ...leg }) => leg),
  ]);
  if (shown?.signature === signature) {
    Object.assign(shown.row, row);
    if (!row.ended && shown.summaryBadgesSlot?.isConnected) {
      const freshBlocks = renderArbDetailBlocks(row, { policy: policySnap, helper: null, nowSec });
      render(shown.summaryBadgesSlot, freshBlocks.summaryBadges);
    }
    return;
  }
  const changedSelection = shown?.row.key !== row.key;
  const changedRoi = shown?.row.profit !== row.profit;
  detail.scrollTop = 0;
  const sport = sportInfo(row.event.sport);
  const stake = row.legs.every(leg => Number.isFinite(leg.stake)) ? row.legs.reduce((s, leg) => s + leg.stake, 0) : null;
  const liveBlocks = !row.ended ? renderArbDetailBlocks(row, { policy: policySnap, helper: helperCtrl, nowSec }) : null;
  const summaryBadgesSlot = !row.ended ? h('div', { class: 'detail-badges-slot' }, liveBlocks.summaryBadges) : null;
  const archiveRetBadge = row.ended ? renderArchiveReturnBadge(row) : null;
  const orderedLegs = !row.ended ? orderLegsForStorno(row) : row.legs.map((leg, legIndex) => ({ leg, legIndex }));
  const canOptimize = supports(row.payout_basis);
  const canCalc = !row.ended && validPrices(row.legs.map(l => l.price)) && (canOptimize || row.legs.length === 2);
  const calc = canCalc && h('div');
  shown = { row, signature, summaryBadgesSlot };
  render(detail,
    h('button', { class: 'back btn', onclick: back }, icon('left'), 'Späť na zoznam'),
    h('div', { class: 'summary' },
      h('div', { class: 'league' }, ico(sport.icon), sport.label, ' · ', row.event.league, archiveRetBadge),
      h('h3', { id: 'match' }, matchName(row)),
      h('div', { class: 'kickoff' }, icon('calendar'), fmt.dateTime(row.event.start)),
      summaryBadgesSlot,
      h('div', { class: 'totals' },
        h('div', h('span', row.ended ? 'Výnos v archíve' : 'Výnos'), h('strong', icon('trend'), fmt.pct(row.profit))),
        h('div', h('span', 'Pôvodný vklad'), h('strong', fmt.eur(stake)))),
      stake && h('div', { class: 'allocation' }, orderedLegs.map(({ leg }) => h('i', { style: { flex: leg.stake } })))),
    h('div', { class: 'breakdown' }, h('h4', market(row)),
      liveBlocks?.stornoBar,
      h('div', { class: 'columns bar' }, h('span', 'Stávkovka'), h('span', 'Kurz'), h('span', 'Vklad')),
      orderedLegs.map(({ leg, legIndex }) => legView(row, leg, legIndex)),
      liveBlocks?.prefillBar,
      h('div', { class: 'note' }, icon('info'), row.ended ? 'Ukončené ' + fmt.dateTime(row.ended) + '. Kurzy už neplatia.' + (row.verified ? '' : ' Bez potvrdenia.')
        : 'Pred podaním skontrolujte kurz a pravidlá každej stávky.'), row.ended && timeline(row)), calc);
  if (calc) {
    const origIndices = orderedLegs.map(x => x.legIndex);
    const calcRow = { ...row, legs: orderedLegs.map(x => x.leg) };
    const initialMode = (canOptimize && calcRow.legs.every(l => Number.isFinite(l.stake) && l.stake > 0)) ? 'optimizer' : 'recalc';
    calculator(calc, calcRow, Boolean(trackerEnabled && !bettrackerV2 && row.scannerRow), {
      policy: policySnap,
      origIndices,
      initialMode,
    });
  }
  if ((changedSelection || changedRoi) && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    const target = changedSelection ? detail : detail.querySelector('.totals strong');
    target.animate([{ opacity: .55, transform: 'translateY(5px)' }, { opacity: 1, transform: 'none' }],
      { duration: 210, easing: 'ease-out' });
  }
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

function syncQuickFilterButtons() {
  const showLiveToggles = page === 'ponuky' && !historyMode;
  twoOnlyChip.hidden = !showLiveToggles;
  realizableChip.hidden = !showLiveToggles;
  twoOnlyChip.setAttribute('aria-pressed', String(twoLegOnly));
  realizableChip.setAttribute('aria-pressed', String(realizableOnly));
  policyToggle.hidden = !(page === 'ponuky' && liveArbEnabled);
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
  syncQuickFilterButtons();
  if (!archive) sports(rows.map(r => r.event.sport));
  const baseRows = (!archive && !historyMode)
    ? filterArbRows(rows, { twoLegOnly, realizableOnly }, now(), policyCtrl.getPolicy())
    : rows;
  const visible = archive ? rows : baseRows.filter(r =>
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
  const focused = document.activeElement?.dataset?.key;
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
  else { rows = []; message('Načítavam históriu…'); list.firstChild.classList.add('skeleton'); }
  try {
    const data = await api.get(archive ? browseUrl(filters(), after) : recentUrl());
    if (id !== request) return;
    if (!data?.enabled || !Array.isArray(data.rows)) throw new Error();
    const batch = [];
    for (const r of data.rows) {
      if (r?.live !== false) continue;
      const ep = archive ? (Array.isArray(r.episodes) ? r.episodes[0] : null) : r;
      if (!ep?.latest?.event || !ep.latest.legs?.length || !Number.isFinite(ep.ended_at)) continue;
      batch.push({
        ...ep.latest, key: 'history:' + ep.id, id: ep.id, since: ep.since, ended_at: ep.ended_at,
        group: archive && r.group_key, profit: r.profit, ended: ep.ended_at,
        verified: r.publication_verified === true && r.identity_verified === true,
        episodes_total: r.episodes_total ?? ep.episodes_total,
        episode_count: r.episode_count ?? ep.episode_count,
        return_count: r.return_count ?? ep.return_count,
        return_info: r.return_info ?? ep.return_info ?? null,
        peak_roi_pct: r.peak_roi_pct ?? r.best_profit ?? r.best ?? ep.peak_roi_pct ?? null,
      });
    }
    rows.push(...batch);
    if (archive) { cursor = data.next_cursor; total = data.total; sports(Object.keys(data.sports || {})); }
    paint();
  } catch {
    if (id === request) message('Históriu sa nepodarilo načítať.', 'Skúsiť znova', () => loadHistory());
  }
}

function updateNotice(state, stampTs) {
  render($('#stamp'), icon('refresh'), (state === 'unavailable' || !Number.isFinite(stampTs)) ? 'Bez aktuálnych údajov' : 'Kontrola ' + time(stampTs));
  notice.hidden = state === 'available';
  if (!notice.hidden && notice.dataset.state !== state) {
    notice.dataset.state = state;
    const empty = state === 'empty';
    render(notice, empty ? h('i', { class: 'radar' }) : ico('warn', { size: 25 }),
      h('div', h('strong', empty ? 'Zatiaľ bez novej arbitráže' : 'Aktuálne kurzy sa nepodarilo overiť'),
        h('span', 'Ponuku kontrolujeme automaticky.')), h('a', { href: href('archiv') }, 'Otvoriť archív', icon('right')));
  }
}

function nextArbBoundarySec(listRows, policy, nowSec) {
  const softSec = Number.isFinite(Number(policy?.latency_warn_soft_sec)) && Number(policy.latency_warn_soft_sec) > 0
    ? Number(policy.latency_warn_soft_sec) : 10;
  const hardSec = Number.isFinite(Number(policy?.latency_warn_hard_sec)) && Number(policy.latency_warn_hard_sec) > 0
    ? Number(policy.latency_warn_hard_sec) : 15;
  let soonest = Infinity;
  const consider = (ts) => {
    if (Number.isFinite(ts) && ts > nowSec && ts < soonest) soonest = ts;
  };
  for (const r of listRows) {
    const raw = r.rawArb || r;
    consider(r.deadline);
    consider(r.event?.start);
    consider(r.actionable_until);
    consider(raw.actionable_until);
    consider(r.manual_review_until);
    consider(raw.manual_review_until);
    consider(r.identity_valid_until);
    consider(raw.identity_valid_until);
    consider(raw.feasibility?.verification?.valid_until);
    consider(raw.actionable_window?.valid_until);
    const legConfirmed = (raw.legs || r.legs || [])
      .map(l => Number(l?.confirmed_at))
      .filter(v => Number.isFinite(v) && v > 0);
    const confirmedAt = (legConfirmed.length ? Math.min(...legConfirmed) : null)
      ?? (Number.isFinite(Number(raw.confirmed_at)) && Number(raw.confirmed_at) > 0 ? Number(raw.confirmed_at) : null)
      ?? (Number.isFinite(Number(raw.revalidation?.completed_at)) && Number(raw.revalidation.completed_at) > 0 ? Number(raw.revalidation.completed_at) : null);
    if (confirmedAt !== null) {
      consider(confirmedAt + softSec + 0.05);
      consider(confirmedAt + hardSec + 0.05);
      const pubMax = Number(raw.freshness?.publish_max_age_sec ?? raw.actionable_window?.policy_max_age_sec);
      if (Number.isFinite(pubMax) && pubMax > 0) consider(confirmedAt + pubMax + 0.05);
    }
    const passiveTs = (raw.legs || r.legs || [])
      .map(l => Number(l?.updated))
      .filter(v => Number.isFinite(v) && v > 0);
    if (passiveTs.length) {
      const ttl = Number(raw.freshness?.candidate_ttl_sec ?? raw.feasibility?.verification?.candidate_ttl_sec);
      consider(Math.min(...passiveTs) + (Number.isFinite(ttl) && ttl > 0 ? ttl : 300) + 0.05);
    }
  }
  return Number.isFinite(soonest) ? soonest : null;
}

function applySnapshot() {
  clearTimeout(expiry);
  if (liveSource === 'arb') {
    const nowSec = now();
    const current = normalizeArbPayload(arbPayload, nowSec);
    if (arbPayload && typeof arbPayload === 'object') {
      const isRunning = arbPayload.running !== false;
      for (const r of current) {
        if (r.running === undefined) r.running = isRunning;
      }
    }
    const rawStamp = Number.isFinite(arbPayload?.now) && arbPayload.now > 0
      ? arbPayload.now
      : (Number.isFinite(arbPayload?.updated) && arbPayload.updated > 0 ? arbPayload.updated : null);
    const state = (!arbPayload || (arbPayload.running === false && !current.length) || rawStamp === null)
      ? 'unavailable'
      : current.length ? 'available' : 'empty';
    if (current.length) {
      const nextEdge = nextArbBoundarySec(current, policyCtrl.getPolicy(), nowSec);
      if (nextEdge !== null) {
        expiry = setTimeout(applySnapshot, Math.max(50, Math.ceil((nextEdge - nowSec) * 1000) + 25));
      }
    }
    updateNotice(state, rawStamp);
    updateTelemetry($('#telemetry'), state, current.length, arbPayload);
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
    return;
  }
  const { state, rows: current } = readCurrent(snapshot, now());
  for (const r of current) r.deadline = Math.min(snapshot.expires_at, r.expires_at, r.event.start, ...r.legs.map(l => l.expires));
  if (state !== 'unavailable') {
    const end = Math.min(snapshot.expires_at, ...current.map(r => r.deadline));
    expiry = setTimeout(applySnapshot, Math.max(1, Math.ceil(end * 1000 - Date.now())));
  }
  updateNotice(state, snapshot?.as_of);
  updateTelemetry($('#telemetry'), state, current.length);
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
  if (liveArbEnabled) {
    try {
      const data = await api.get('/api/arb');
      if (data && typeof data === 'object') {
        arbPayload = data;
        liveSource = 'arb';
        policyCtrl.syncFromArb(data);
        if (!presetsLoaded) {
          presetsLoaded = true;
          policyCtrl.loadPresets();
        }
      } else {
        throw new Error('invalid_arb');
      }
    } catch {
      if (operatorDirect) {
        arbPayload = null;
        liveSource = 'arb';
      } else {
        liveSource = 'current';
        try { snapshot = await api.get('/api/app/current'); }
        catch { snapshot = null; }
      }
    }
  } else if (directArbFallback) {
    liveSource = 'arb';
    try {
      const data = await api.get('/api/arb');
      if (data && typeof data === 'object') {
        arbPayload = data;
        policyCtrl.syncFromArb(data);
      } else {
        arbPayload = null;
      }
    } catch {
      arbPayload = null;
    }
  } else {
    liveSource = 'current';
    try { snapshot = await api.get('/api/app/current'); }
    catch { snapshot = null; }
  }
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
  twoLegOnly = false;
  realizableOnly = false;
  syncQuickFilterButtons();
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
twoOnlyChip.onclick = () => { twoLegOnly = !twoLegOnly; syncQuickFilterButtons(); paint(); };
realizableChip.onclick = () => { realizableOnly = !realizableOnly; syncQuickFilterButtons(); paint(); };
policyToggle.prepend(icon('gear'));
policyToggle.onclick = () => {
  policyPanel.hidden = !policyPanel.hidden;
  policyToggle.setAttribute('aria-expanded', String(!policyPanel.hidden));
};
book.append(...BOOK_ORDER.map(key => h('option', { value: key }, bookInfo(key).name)));
search.oninput = order.onchange = $('#advanced').oninput = change;

if (!trackerEnabled) delete pages.tracker;
if (liveArbEnabled) {
  pages.analytika = ['Analytika', 'trend'];
  if (meta?.resources) {
    pages.server = ['Server', 'database'];
    pages.kvalita = ['Kvalita', 'chart'];
  }
  pages.proxy = ['Proxy', 'server'];
}
$('#wallet').hidden = !trackerEnabled;
render($('nav'), Object.entries(pages).map(([key, [title, name]]) => h('a', { href: href(key), dataset: { page: key } }, icon(name), title)));

if (bettrackerV2) {
  renderWalletV2({ locked: true, availableMinor: null, currency: 'EUR', label: 'Zamknuté' });
  window.addEventListener('pagehide', () => { if (btV2Ctrl?.isUnlocked()) btV2Ctrl.lock(null); });
} else {
  $('#wallet').href = href('zostatky');
  function wallet({ balances }) {
    render($('#wallet'), icon('wallet'), h('span', 'BetTracker'), 'Účty');
  }
  shared.subscribe(wallet);
  if (trackerEnabled && !personal.includes(location.hash.slice(1))) api.get('/api/app/balances').then(data => {
    if (!shared.get().balances) shared.set({ balances: data.balances });
  }).catch(() => wallet({}));
}

async function route() {
  if (classicUrl && typeof location !== 'undefined' && CLASSIC_HASH_RE.test(location.hash || '')) {
    location.replace(classicUrl + location.hash);
    return;
  }
  const key = location.hash.slice(1);
  page = (trackerEnabled && personal.includes(key)) || Object.hasOwn(pages, key) ? key : 'ponuky';
  const tab = personal.includes(page) ? 'tracker' : page;
  const title = tab === 'server' ? 'Zdroje servera a diagnostika' : tab === 'kvalita' ? 'Kvalita zberu a prenos dát' : pages[tab][0];
  document.title = title + ' · Surebet';
  $('h1').textContent = title;
  $('#instrument').hidden = tab !== 'ponuky';
  for (const a of document.querySelectorAll('nav a')) {
    if (a.dataset.page === tab) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  }
  ++request;
  clearTimeout(refreshTimer);
  clearTimeout(filterTimer);
  clearTimeout(expiry);
  helperCtrl?.stop();
  analytics?.unmount();
  analytics = null;
  closeResources?.();
  closeResources = null;
  closeQuality?.();
  closeQuality = null;
  closeProxy?.();
  closeProxy = null;
  tracker?.unmount();
  tracker = null;
  document.body.classList.remove('opened');
  window.scrollTo(0, 0);
  selected = null;
  showDetail(null);
  policyPanel.hidden = true;
  policyToggle.setAttribute('aria-expanded', 'false');
  $('#offers').hidden = !['ponuky', 'archiv'].includes(page);
  $('#calculator').hidden = tab !== 'vypocet';
  $('#tracker').hidden = tab !== 'tracker';
  $('#analytics').hidden = tab !== 'analytika';
  $('#resources').hidden = tab !== 'server';
  $('#kvalita').hidden = tab !== 'kvalita';
  $('#proxy').hidden = tab !== 'proxy';
  $('#proxy').replaceChildren();
  $('#stamp').hidden = notice.hidden = page !== 'ponuky';
  helperStatusSlot.hidden = !(page === 'ponuky' && helperCtrl);
  if (page === 'archiv') {
    archiveSummarySlot.hidden = false;
    archiveSummary.load();
  } else {
    archiveSummary.hide();
    archiveSummarySlot.hidden = true;
  }
  if (tab === 'server') {
    closeResources = mountResources($('#resources'));
    return;
  }
  if (tab === 'kvalita') {
    closeQuality = mountOperatorQuality($('#kvalita'));
    return;
  }
  if (tab === 'proxy') {
    closeProxy = mountOperatorProxy($('#proxy'), { operator: liveArbEnabled });
    return;
  }
  if (tab === 'analytika') {
    analytics = mountAnalytics($('#analytics'), btV2Ctrl, meta?.pilot_available);
    return;
  }
  if (tab === 'tracker') {
    if (btV2Ctrl) {
      tracker = btV2Ctrl;
      await btV2Ctrl.mount($('#tracker'), BT_V2_VIEW_MAP[page] || 'overview');
    } else {
      tracker = await mount($('#tracker'), { shared, personal: page });
    }
  } else if (page === 'vypocet') {
    calculator($('#calculator'), null, false, { policy: policyCtrl.getPolicy() });
  } else {
    clearFilters();
    historyMode = page === 'archiv';
    $('#filters').hidden = $('#advanced').hidden = true;
    $('#refine').setAttribute('aria-expanded', 'false');
    render($('#heading'));
    render(list);
    if (historyMode) loadHistory();
    else {
      if (helperCtrl && !document.hidden) helperCtrl.poll();
      if (liveSource !== null) applySnapshot();
      refresh();
    }
  }
}
window.addEventListener('hashchange', route);
document.addEventListener('keydown', e => { if (e.key === 'Escape' && document.body.classList.contains('opened')) back(); });
mobile.onchange = () => document.body.classList.remove('opened');
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    helperCtrl?.stop();
  } else if (page === 'ponuky') {
    if (helperCtrl) helperCtrl.poll();
    if (liveSource !== null) applySnapshot();
    refresh();
  }
});
route();

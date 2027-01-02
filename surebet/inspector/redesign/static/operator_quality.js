// Kvalita zberu a prenos dát v Obsidian shelli (operátorský režim, tab #kvalita).
// Audience: User UI — agregované KPI a grafy pre operátora; surové JSON ostáva len
// v rozbalovacích detailoch (quality_detail.js), nie v hlavnom pohľade.
// Dáta len GET: /api/books, /api/ops, /api/host, /api/quality/history, /api/bandwidth, /api/outages.
// Render reuse: qualityTable/qualityTrends/bandwidthDetail (quality_detail.js) +
// admin_model.js + core.js + charts.js — rovnaké moduly ako administrácia (app.js shell).
import { api, BOOK_ORDER, bookBadge, bookInfo, fmt, h, isNum } from './core.js';
import { lineChart } from './charts.js';
import { qualityTable, qualityTrends, bandwidthDetail } from './quality_detail.js';
import { bKey, bookStatus, seriesFor } from './admin_model.js';

const num = (v, d = 0) => fmt.dec(v, d);
const REFRESH_SEC = 30;

const stPill = (level) => {
  const map = { ok: ['pill ok', 'V poriadku'], warn: ['pill warn', 'Pozor'], bad: ['pill bad', 'Problém'], off: ['pill', 'Vypnutá'], unknown: ['pill', 'Bez údajov'] };
  const [cls, txt] = map[level] || map.unknown;
  return h('span', { class: cls }, txt);
};

function stat(label, value, sub = '') {
  return h('div', { class: 'ad-stat' },
    h('div', { class: 'ad-stat-l' }, label),
    h('div', { class: 'ad-stat-v num' }, value),
    sub ? h('div', { class: 'ad-stat-s muted' }, sub) : null);
}

const banner = (text, tone) => h('div', {
  role: 'status',
  style: {
    padding: '10px 14px', borderRadius: '10px', marginBottom: '8px', fontSize: '13px',
    background: `color-mix(in srgb, var(${tone}, #f5b942) 12%, transparent)`,
    border: `1px solid color-mix(in srgb, var(${tone}, #f5b942) 45%, transparent)`,
  },
}, text);

export function mountOperatorQuality(root, { doc = document } = {}) {
  let closed = false, timer = null;
  const feed = {
    data: {}, errors: {}, loadedAt: null, busy: false, unmounted: false,
    qualityMinutes: 60, bwRange: '6h', sort: 0, direction: 1, metric: 'net',
    hidden: new Set(), expanded: new Set(),
    onChange: () => draw(),
    load: () => load(),
  };

  function outageBanners() {
    const list = (feed.data.outages?.bookmakers || []).filter(b => b.state && b.state !== 'HEALTHY');
    return list.map(b => banner(
      `Výpadok (${b.state}): ${b.bookmaker} – trvá ${fmt.age(b.duration_sec)} (od ${fmt.dateTime(b.since)} – dôvod: ${b.reason})`,
      b.state === 'BLOCKED' ? '--error' : '--warning'));
  }

  function toolbar() {
    return h('div', { class: 'ad-head' },
      h('div', { class: 'muted' },
        feed.loadedAt ? `Načítané ${fmt.time(feed.loadedAt)} · automatická obnova každých ${REFRESH_SEC} s · dáta len na čítanie` : 'Načítavam…'),
      h('button', { type: 'button', class: 'btn ghost sm', onclick: () => load() }, 'Obnoviť'));
  }

  function errorBanner() {
    const keys = Object.keys(feed.errors);
    return keys.length ? banner(`Nepodarilo sa načítať: ${keys.join(', ')} — ostatné sekcie zobrazujú posledné známe dáta.`, '--warning') : null;
  }

  function rangePicker() {
    const ranges = [[15, '15 min'], [60, '1 h'], [360, '6 h'], [1440, '24 h']];
    return h('div', { class: 'ad-ranges', role: 'group', 'aria-label': 'Rozsah histórie kvality' },
      ranges.map(([m, label]) => h('button', {
        type: 'button', class: `chip ${feed.qualityMinutes === m ? 'on' : ''}`, 'aria-pressed': String(feed.qualityMinutes === m),
        onclick: () => { feed.qualityMinutes = m; delete feed.data.quality; load(); },
      }, label)));
  }

  function bookCards() {
    const d = feed.data;
    const points = d.quality?.points || [];
    const last = points.length ? points[points.length - 1] : null;
    const rows = last?.rows || [];
    const bookBy = Object.fromEntries((Array.isArray(d.books?.books) ? d.books.books : []).map((b) => [bKey(b.bookmaker), b]));
    return h('div', { class: 'ad-grid-q' }, ...BOOK_ORDER.map((key) => {
      const row = rows.find((r) => bKey(r.bookmaker) === key);
      const expiredSeries = seriesFor(points, key, 'expired_pct');
      const effExpired = row?.expired_pct;
      const bookLevel = bookBy[key] ? bookStatus(bookBy[key]).level : 'unknown';
      const info = bookInfo(key);
      return h('section', { class: 'card card-pad ad-qcard' },
        h('div', { class: 'ad-qcard-head' },
          bookBadge(key, { size: 'md' }),
          stPill(effExpired == null ? bookLevel : effExpired > 25 ? 'bad' : effExpired > 8 ? 'warn' : 'ok')),
        h('div', { class: 'ad-book-stats' },
          stat('p50', isNum(row?.p50) ? fmt.age(row.p50) : '–'),
          stat('p95', isNum(row?.p95) ? fmt.age(row.p95) : '–'),
          stat('Expirované', isNum(effExpired) ? fmt.pct(effExpired, 1) : '–'),
          stat('Kompletné', isNum(row?.complete_pct) ? fmt.pct(row.complete_pct, 1) : '–'),
          stat('Zmeny/min', isNum(row?.changes) ? num(row.changes) : '–'),
          stat('Po meškaní', isNum(row?.overdue) ? num(row.overdue) : '–')),
        expiredSeries.some(([, v]) => isNum(v))
          ? h('div', { class: 'ad-chartbox' }, lineChart([
            { name: '% expirovaných', color: info.accent, points: expiredSeries, gapLimit: (d.quality?.step_sec || 600) * 1.5 },
          ], { height: 150, yFmt: (v) => `${num(v, 1)} %`, xFmt: fmt.time, zero: true, label: `% expirovaných – ${info.name}` }))
          : h('p', { class: 'muted' }, 'Bez série – zdroj nevykazuje použiteľné dáta.'));
    }));
  }

  function draw() {
    if (closed) return;
    if (!feed.loadedAt && feed.busy) {
      root.replaceChildren(h('div', { class: 'ad-page' }, h('p', { class: 'muted' }, 'Načítavam kvalitu zberu a prenos dát…')));
      return;
    }
    const points = feed.data.quality?.points || [];
    root.replaceChildren(h('div', { class: 'ad-page' },
      ...outageBanners(),
      toolbar(),
      errorBanner(),
      qualityTable(feed),
      h('div', { class: 'ad-quality-bar' }, rangePicker(),
        h('span', { class: 'muted num' }, points.length ? `${points.length} bodov · krok ${num(feed.data.quality?.step_sec)} s` : 'bez bodov')),
      bookCards(),
      qualityTrends(feed),
      bandwidthDetail(feed)));
  }

  async function load() {
    if (feed.busy || closed) return;
    feed.busy = true;
    draw();
    const minutes = feed.qualityMinutes, range = feed.bwRange;
    const jobs = [
      ['books', '/api/books'], ['ops', '/api/ops'], ['host', '/api/host'],
      ['quality', `/api/quality/history?minutes=${minutes}`],
      ['bw', `/api/bandwidth?range=${range}`],
      ['outages', '/api/outages'],
    ];
    const settled = await Promise.allSettled(jobs.map(async ([key, path]) => [key, await api.get(path)]));
    if (closed) return;
    if (minutes !== feed.qualityMinutes || range !== feed.bwRange) {
      feed.busy = false;
      return load();
    }
    let anyOk = false;
    settled.forEach((r, i) => {
      const key = jobs[i][0];
      if (r.status === 'fulfilled') { feed.data[key] = r.value[1]; delete feed.errors[key]; anyOk = true; }
      else feed.errors[key] = r.reason;
    });
    if (anyOk) feed.loadedAt = Date.now() / 1000;
    feed.busy = false;
    draw();
  }

  function schedule() {
    clearTimeout(timer);
    if (closed) return;
    timer = setTimeout(async () => {
      if (!doc.hidden) await load();
      schedule();
    }, REFRESH_SEC * 1000);
  }

  load();
  schedule();
  return () => {
    closed = true;
    feed.unmounted = true;
    clearTimeout(timer);
    root.replaceChildren();
  };
}

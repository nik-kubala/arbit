import { api, btn, fmt, h, render } from './core.js';

const windows = { '24h': '24 hodín', '7d': '7 dní', '30d': '30 dní' };
const states = {
  available: ['Dostupný', 'ok'], stale: ['Neaktuálny', 'warn'], unknown: ['Bez údajov', ''],
  disabled: ['Vypnutý', ''], blocked: ['Blokovaný', 'bad'], stopped: ['Zastavený', 'bad'],
  access_stop: ['ACCESS-STOP', 'bad'], unavailable: ['Nedostupný', 'warn'],
};
const note = text => h('p', { class: 'muted obs-note' }, text);
const status = text => h('p', { class: 'muted obs-note', role: 'status' }, text);
const metric = (label, value) => h('div', h('small', label), h('strong', value));
const pageHref = key => ((typeof location !== 'undefined' && location?.pathname) || 'static/preview.html') + '#' + key;
const panel = (title, ...children) => h('section', { class: 'card obs-panel' }, h('h2', title), ...children);

export function automationStrip(data) {
  if (data === undefined) return status('Načítavam automatizáciu…');
  if (!data?.available) return status('Súhrn automatizácie nie je dostupný.');
  return h('div', { class: 'obs-stats', 'data-automation': data.window },
    metric('Dokončené', fmt.num(data.completed)),
    metric('Preskočené', fmt.num(data.skipped)),
    metric('Skončili pred podaním', fmt.num(data.ended_before_submit)));
}

function ranking(rows, empty) {
  if (!rows.length) return note(empty);
  return h('ol', { class: 'obs-ranking' }, rows.map(row => h('li',
    h('span', row.label || row.books.join(' × ')),
    row.books && h('span', { class: 'muted' }, fmt.pct(row.roi)),
    h('b', fmt.num(row.count)),
    h('i', { 'aria-hidden': 'true', style: { width: (100 * row.count / rows[0].count) + '%' } }))));
}

function collectorTable(rows) {
  return panel('Kvalita zberu', note('Aktuálny stav PREMATCH. Vek udáva čas od najnovšieho potvrdenia trhu.'),
    h('div', { class: 'obs-scroll' }, h('table', { class: 'obs-table' },
      h('thead', h('tr', ['Stávkovka', 'Stav zberu', 'Udalosti', 'Vek potvrdenia'].map(t => h('th', t)))),
      h('tbody', rows.map(row => {
        const [label, tone] = states[row.state] || states.unknown;
        return h('tr', h('th', { scope: 'row' }, row.name),
          h('td', h('span', { class: 'pill ' + tone }, label)),
          h('td', fmt.num(row.events)), h('td', row.age_seconds == null ? '–' : fmt.age(row.age_seconds)));
      })))));
}

export function mountAnalytics(root, tracker, pilotAvailable) {
  let seq = 0, selected = '24h';
  const buttons = Object.entries(windows).map(([key, title]) =>
    [key, h('button', { type: 'button', onclick: () => load(key) }, title)]);
  const controls = h('div', { class: 'segments', role: 'group', 'aria-label': 'Obdobie' }, buttons.map(b => b[1]));
  const results = h('div', { class: 'obs-results' });
  const pilot = h('div', { class: 'obs-pilot' });
  const locked = () => render(pilot, note('Súhrn je chránený kľúčom vlastníka.'),
    h('a', { class: 'btn', href: pageHref('tracker') }, 'Odomknúť BetTracker'));
  const retry = () => btn('Skúsiť znova', { icon: 'refresh', onClick: () => load(selected) });

  async function loadAutomation(window, id) {
    if (!pilotAvailable) return render(pilot, note('Automatizácia nie je dostupná.'));
    if (!tracker?.isUnlocked()) return locked();
    render(pilot, automationStrip());
    const data = await tracker.automation(window).catch(() => null);
    if (id !== seq) return;
    if (!tracker.isUnlocked()) return locked();
    render(pilot, automationStrip(data),
      data?.available ? [
        note('Dokončené zahŕňajú aj úspešné testy. Opakované preskočenia s rovnakým rozhodnutím sa počítajú raz.'),
        h('h3', 'Najčastejšie dôvody preskočenia'), ranking(data.reasons, 'V tomto období bez preskočení.'),
      ] : retry());
  }

  async function load(window) {
    const id = ++seq;
    selected = window;
    for (const [key, button] of buttons) {
      if (key === window) button.setAttribute('aria-current', 'true');
      else button.removeAttribute('aria-current');
    }
    render(results, status('Načítavam prehľad…'));
    loadAutomation(window, id);
    try {
      const data = await api.get('/api/analytics/overview?window=' + window);
      if (id !== seq) return;
      const stats = data.opportunities;
      render(results, stats ? [
        h('div', { class: 'obs-stats' }, metric('Arbitráže', fmt.num(stats.count)),
          metric('Priemerné ROI', fmt.pct(stats.roi)), metric('Najvyššie ROI', fmt.pct(stats.best_roi))),
        panel('Najčastejšie dvojice', note('Priemerné ROI a počet nových dvojíc v archíve.'),
          ranking(stats.pairs, stats.count ? 'Bez dvojíc v tomto období.' : 'V tomto období bez arbitráží.')),
      ] : panel('Arbitráže', note('Archív nie je dostupný.'), retry()), collectorTable(data.collectors));
    } catch {
      if (id === seq) render(results, panel('Prehľad', status('Údaje sa nepodarilo načítať.'), retry()));
    }
  }

  render(root, h('div', { class: 'obs-bar' }, h('h2', 'Príležitosti a automatizácia'), controls,
    btn('Obnoviť', { icon: 'refresh', onClick: () => load(selected) })),
    h('div', { class: 'obs-dashboard' }, results, panel('Automatizácia', pilot)));
  load(selected);
  return { lock() { if (pilotAvailable) locked(); }, unmount() { ++seq; root.replaceChildren(); } };
}

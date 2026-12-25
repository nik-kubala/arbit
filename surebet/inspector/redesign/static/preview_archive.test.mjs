// Offline Node testy pre Tab 2 (Archív) preview_archive.js.
// Spustenie: node --test surebet/inspector/redesign/static/preview_archive.test.mjs
import { describe, it, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import {
  ANALYTICS_URL,
  SCORECARD_URL,
  archiveEpisodeTotal,
  archiveReturnCount,
  buildArchiveSummaryModel,
  createArchiveSummaryBar,
  formatPairLabel,
  renderArchiveReturnBadge,
} from './preview_archive.js';

// ------------------------------------------------------------------ minimálny DOM mock pre Node
class MockNode {
  constructor() {
    this.parentNode = null;
    this.childNodes = [];
  }
  get firstChild() {
    return this.childNodes[0] || null;
  }
  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) {
      this.childNodes.splice(idx, 1);
      child.parentNode = null;
    }
    return child;
  }
  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }
}

class MockText extends MockNode {
  constructor(text) {
    super();
    this.nodeValue = String(text);
  }
  get textContent() {
    return this.nodeValue;
  }
}

class MockElement extends MockNode {
  constructor(tag) {
    super();
    this.tagName = String(tag).toUpperCase();
    this.attrs = new Map();
    this.dataset = {};
    this.style = {
      _props: new Map(),
      setProperty(k, v) { this._props.set(k, String(v)); },
    };
    this.className = '';
    this._hidden = false;
  }
  get hidden() {
    return this._hidden;
  }
  set hidden(v) {
    this._hidden = Boolean(v);
    if (this._hidden) this.attrs.set('hidden', '');
    else this.attrs.delete('hidden');
  }
  setAttribute(k, v) {
    const val = String(v);
    this.attrs.set(k, val);
    if (k === 'hidden') this._hidden = true;
    if (k === 'class') this.className = val;
  }
  getAttribute(k) {
    return this.attrs.has(k) ? this.attrs.get(k) : null;
  }
  append(...items) {
    for (const item of items) {
      const node = item instanceof MockNode ? item : new MockText(item);
      if (node.parentNode) node.parentNode.removeChild(node);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  get textContent() {
    return this.childNodes.map(c => c.textContent).join('');
  }
  querySelectorAll(cls) {
    const want = cls.startsWith('.') ? cls.slice(1) : cls;
    const out = [];
    const walk = node => {
      for (const child of node.childNodes) {
        if (child instanceof MockElement) {
          const classes = child.className.split(/\s+/).filter(Boolean);
          if (classes.includes(want)) out.push(child);
          walk(child);
        }
      }
    };
    walk(this);
    return out;
  }
}

function installMockDom() {
  const prevNode = globalThis.Node;
  const prevDoc = globalThis.document;
  globalThis.Node = MockNode;
  globalThis.document = {
    createElement: tag => new MockElement(tag),
    createElementNS: (_ns, tag) => new MockElement(tag),
    createTextNode: text => new MockText(text),
  };
  return () => {
    if (prevNode === undefined) delete globalThis.Node;
    else globalThis.Node = prevNode;
    if (prevDoc === undefined) delete globalThis.document;
    else globalThis.document = prevDoc;
  };
}

// ------------------------------------------------------------------ ukážkové R19 payloady
const SAMPLE_SCORECARD = {
  available: true,
  scope: 'prematch production',
  low_sample_threshold: 20,
  episodes_total: 128,
  summary: {
    unique_opportunities: 64,
    episodes_total: 128,
    verified_opportunities: 44,
    verification_rate_pct: 68.75,
    verification_n: 64,
    low_sample_warning: false,
  },
  bookmakers: [
    { bookmaker: 'FortunaSK', episodes: 80, unique_opportunities: 42, verification_rate_pct: 76.2 },
    { bookmaker: 'MonacoBetSK', episodes: 54, unique_opportunities: 30, verification_rate_pct: 70.0 },
    { bookmaker: 'NikeSK', episodes: 46, unique_opportunities: 25, verification_rate_pct: 64.0 },
    { bookmaker: 'Tipos', episodes: 22, unique_opportunities: 12, verification_rate_pct: 58.3 },
  ],
};

const SAMPLE_ANALYTICS = {
  available: true,
  episodes_total: 128,
  roi: {
    n: 128,
    avg_pct: 2.48,
    median_pct: 1.95,
    avg_best_pct: 2.91,
  },
  pairs: [
    { pair: 'FortunaSK × MonacoBetSK', episodes: 42, n: 42, avg_roi_pct: 2.74 },
    { pair: 'FortunaSK × NikeSK', episodes: 31, n: 31, avg_roi_pct: 2.12 },
    { pair: 'NikeSK × Tipos', episodes: 19, n: 19, avg_roi_pct: 1.85 },
    { pair: 'Synottip × TipsportSK', episodes: 11, n: 11, avg_roi_pct: 3.10 },
  ],
  // Real /api/arb-analytics sets pairs_most to pairs[0] (single object)
  pairs_most: { pair: 'FortunaSK × MonacoBetSK', episodes: 42, n: 42, avg_roi_pct: 2.74 },
};

// ------------------------------------------------------------------ 1. formatPairLabel
describe('formatPairLabel', () => {
  it('formats all 7/7 canonical bookmaker names including MonacoBetSK', () => {
    assert.equal(formatPairLabel('FortunaSK × MonacoBetSK'), 'Fortuna × MonacoBet');
    assert.equal(formatPairLabel('NikeSK × Tipos'), 'Niké × Tipos');
    assert.equal(formatPairLabel('Synottip × TipsportSK'), 'SYNOTtip × Tipsport');
    assert.equal(formatPairLabel('Stake × MonacoBetSK'), 'Stake × MonacoBet');
  });

  it('handles alternate separators (+, x, |, /, -) and aliases', () => {
    assert.equal(formatPairLabel('FortunaSK + Tipos'), 'Fortuna × Tipos');
    assert.equal(formatPairLabel('NikeSK x Synottip'), 'Niké × SYNOTtip');
    assert.equal(formatPairLabel('|MonacoBetSK|TipsportSK|'), 'MonacoBet × Tipsport');
    assert.equal(formatPairLabel('monacobet.sk / etipos'), 'MonacoBet × Tipos');
    assert.equal(formatPairLabel('FortunaSK - Stake'), 'Fortuna × Stake');
    assert.equal(formatPairLabel(['FortunaSK', 'MonacoBetSK']), 'Fortuna × MonacoBet');
  });

  it('preserves unknown bookmakers and returns empty string on missing input', () => {
    assert.equal(formatPairLabel('FortunaSK × CustomBook'), 'Fortuna × CustomBook');
    assert.equal(formatPairLabel('MonacoBetSK'), 'MonacoBet');
    assert.equal(formatPairLabel(''), '');
    assert.equal(formatPairLabel('   '), '');
    assert.equal(formatPairLabel(null), '');
    assert.equal(formatPairLabel(undefined), '');
  });
});

// ------------------------------------------------------------------ 2. buildArchiveSummaryModel
describe('buildArchiveSummaryModel', () => {
  it('combines full R19 scorecard + arb-analytics with top 3 pairs and MonacoBetSK formatting', () => {
    const model = buildArchiveSummaryModel(SAMPLE_SCORECARD, SAMPLE_ANALYTICS);
    assert.equal(model.available, true);
    assert.equal(model.avgRoiPct, 2.48);
    assert.equal(model.medianRoiPct, 1.95);
    assert.equal(model.roiCount, 128);
    assert.equal(model.verifiedRatePct, 68.75);
    assert.equal(model.verifiedCount, 44);
    assert.equal(model.uniqueCount, 64);
    assert.equal(model.episodesTotal, 128);
    assert.equal(model.lowSampleWarning, false);
    assert.equal(model.topPairs.length, 3);
    assert.deepEqual(model.topPairs[0], {
      kind: 'pair',
      pair: 'FortunaSK × MonacoBetSK',
      label: 'Fortuna × MonacoBet',
      episodes: 42,
      avgRoiPct: 2.74,
    });
    assert.equal(model.topPairs[1].label, 'Fortuna × Niké');
    assert.equal(model.topPairs[2].label, 'Niké × Tipos');
  });

  it('supports pairs_most as array or single-object fallback', () => {
    const asArray = buildArchiveSummaryModel(null, {
      available: true,
      episodes_total: 30,
      roi: { n: 30, avg_pct: 1.8, median_pct: 1.5 },
      pairs_most: [
        { pair: 'Tipos + MonacoBetSK', episodes: 12, avg_roi_pct: 2.1 },
        { pair: 'FortunaSK + NikeSK', episodes: 18, avg_roi_pct: 1.6 },
      ],
    });
    assert.equal(asArray.available, true);
    assert.equal(asArray.topPairs.length, 2);
    assert.equal(asArray.topPairs[0].label, 'Fortuna × Niké');
    assert.equal(asArray.topPairs[1].label, 'Tipos × MonacoBet');

    const asSingle = buildArchiveSummaryModel(null, {
      available: true,
      episodes_total: 9,
      pairs_most: { pair: 'FortunaSK × MonacoBetSK', episodes: 9, avg_roi_pct: 2.3 },
    });
    assert.equal(asSingle.available, true);
    assert.equal(asSingle.topPairs.length, 1);
    assert.equal(asSingle.topPairs[0].label, 'Fortuna × MonacoBet');
  });

  it('gracefully falls back to top 3 bookmakers from scorecard when analytics is absent/unavailable', () => {
    const model = buildArchiveSummaryModel(SAMPLE_SCORECARD, { available: false, episodes_total: 0, pairs: [] });
    assert.equal(model.available, true);
    assert.equal(model.avgRoiPct, null);
    assert.equal(model.verifiedRatePct, 68.75);
    assert.equal(model.episodesTotal, 128);
    assert.equal(model.topPairs.length, 3);
    assert.deepEqual(model.topPairs, [
      { kind: 'bookmaker', bookmaker: 'FortunaSK', label: 'Fortuna', episodes: 80, verificationRatePct: 76.2 },
      { kind: 'bookmaker', bookmaker: 'MonacoBetSK', label: 'MonacoBet', episodes: 54, verificationRatePct: 70.0 },
      { kind: 'bookmaker', bookmaker: 'NikeSK', label: 'Niké', episodes: 46, verificationRatePct: 64.0 },
    ]);
  });

  it('propagates low_sample_warning flag (explicit and threshold-derived)', () => {
    const explicit = buildArchiveSummaryModel({
      available: true,
      low_sample_threshold: 20,
      episodes_total: 12,
      summary: {
        unique_opportunities: 8,
        verified_opportunities: 6,
        verification_rate_pct: 75.0,
        low_sample_warning: true,
      },
      bookmakers: [{ bookmaker: 'MonacoBetSK', episodes: 12, verification_rate_pct: 75.0 }],
    }, null);
    assert.equal(explicit.available, true);
    assert.equal(explicit.lowSampleWarning, true);
    assert.equal(explicit.lowSampleThreshold, 20);

    const derived = buildArchiveSummaryModel({
      available: true,
      low_sample_threshold: 20,
      episodes_total: 10,
      summary: { unique_opportunities: 7, verified_opportunities: 5, verification_rate_pct: 71.4 },
    }, null);
    assert.equal(derived.lowSampleWarning, true);
  });

  it('returns available:false when both sources are unavailable or have zero episodes', () => {
    assert.equal(buildArchiveSummaryModel(null, null).available, false);
    assert.equal(buildArchiveSummaryModel({ available: false }, { available: false }).available, false);

    const zero = buildArchiveSummaryModel(
      {
        available: true,
        episodes_total: 0,
        summary: { unique_opportunities: 0, verified_opportunities: 0, verification_rate_pct: null, low_sample_warning: true },
        bookmakers: [],
      },
      {
        available: true,
        episodes_total: 0,
        roi: { n: 0, avg_pct: null, median_pct: null },
        pairs: [],
      },
    );
    assert.equal(zero.available, false);
    assert.deepEqual(zero.topPairs, []);
  });
});

// ------------------------------------------------------------------ 3. archiveReturnCount & archiveEpisodeTotal
describe('archiveReturnCount & archiveEpisodeTotal', () => {
  it('prefers return_info.return_count, then flat return_count, then episodes_total/episode_count - 1', () => {
    assert.equal(archiveReturnCount({ return_info: { return_count: 3 }, return_count: 1, episodes_total: 9 }), 3);
    assert.equal(archiveReturnCount({ return_info: { return_count: 0 }, episodes_total: 5 }), 0);
    assert.equal(archiveReturnCount({ return_count: 2, episodes_total: 8 }), 2);
    assert.equal(archiveReturnCount({ episodes_total: 1 }), 0);
    assert.equal(archiveReturnCount({ episodes_total: 5 }), 4);
    assert.equal(archiveReturnCount({ episode_count: 3 }), 2);
    assert.equal(archiveReturnCount({ return_info: { occurrence_count: 4 } }), 3);
  });

  it('clamps negatives and safely handles missing or invalid values', () => {
    assert.equal(archiveReturnCount({ return_count: -2 }), 0);
    assert.equal(archiveReturnCount({ episodes_total: 0 }), 0);
    assert.equal(archiveReturnCount({ episodes_total: NaN }), 0);
    assert.equal(archiveReturnCount({ return_count: true }), 0);
    assert.equal(archiveReturnCount({}), 0);
    assert.equal(archiveReturnCount(null), 0);
    assert.equal(archiveReturnCount(undefined), 0);
  });

  it('computes archiveEpisodeTotal (>= 1) consistently across row shapes', () => {
    assert.equal(archiveEpisodeTotal({ episodes_total: 5 }), 5);
    assert.equal(archiveEpisodeTotal({ episode_count: 3 }), 3);
    assert.equal(archiveEpisodeTotal({ return_info: { occurrence_count: 6 } }), 6);
    assert.equal(archiveEpisodeTotal({ return_info: { return_count: 2 } }), 3);
    assert.equal(archiveEpisodeTotal({ return_count: 4 }), 5);
    assert.equal(archiveEpisodeTotal({ episodes_total: 0 }), 1);
    assert.equal(archiveEpisodeTotal({}), 1);
    assert.equal(archiveEpisodeTotal(null), 1);
  });
});

// ------------------------------------------------------------------ 4. DOM rendering & summary bar lifecycle
describe('DOM rendering: renderArchiveReturnBadge & createArchiveSummaryBar', () => {
  let restoreDom;
  beforeEach(() => { restoreDom = installMockDom(); });
  afterEach(() => { restoreDom(); });

  it('renderArchiveReturnBadge returns null for single-occurrence rows and compact badge for returning rows', () => {
    assert.equal(renderArchiveReturnBadge({ episodes_total: 1 }), null);
    assert.equal(renderArchiveReturnBadge({ return_count: 0 }), null);
    assert.equal(renderArchiveReturnBadge({}), null);

    const badge = renderArchiveReturnBadge({ episodes_total: 5, best_profit: 3.45 });
    assert.ok(badge);
    assert.equal(badge.tagName, 'SPAN');
    assert.equal(badge.className, 'p-arch-return');
    assert.equal(badge.textContent, 'Návrat č. 4');
    assert.equal(badge.dataset.returnCount, '4');
    assert.equal(badge.dataset.episodesTotal, '5');
    assert.match(badge.getAttribute('title'), /Opakovaná príležitosť · spolu 5 výskytov/);
    assert.match(badge.getAttribute('title'), /3,45 %/);

    const compact = renderArchiveReturnBadge({ return_info: { return_count: 1, occurrence_count: 2 } }, { compact: true });
    assert.ok(compact);
    assert.equal(compact.className, 'p-arch-return p-arch-return--compact');
    assert.equal(compact.textContent, 'Návrat č. 1');
    assert.match(compact.getAttribute('title'), /spolu 2 výskyty/);
  });

  it('createArchiveSummaryBar loads scorecard + arb-analytics in parallel and renders compact bar', async () => {
    const requested = [];
    const bar = createArchiveSummaryBar({
      fetchJson: async url => {
        requested.push(url);
        if (url === SCORECARD_URL) return SAMPLE_SCORECARD;
        if (url === ANALYTICS_URL) return SAMPLE_ANALYTICS;
        throw new Error('unexpected url: ' + url);
      },
    });
    assert.equal(bar.el.tagName, 'SECTION');
    assert.equal(bar.el.className, 'p-arch-summary');
    assert.equal(bar.el.getAttribute('aria-label'), 'Súhrn archívu');
    assert.equal(bar.el.hidden, true);

    const model = await bar.load();
    assert.deepEqual(requested, [SCORECARD_URL, ANALYTICS_URL]);
    assert.equal(model.available, true);
    assert.equal(bar.el.hidden, false);
    assert.match(bar.el.textContent, /2,48 %/);
    assert.match(bar.el.textContent, /68,8 %/);
    assert.match(bar.el.textContent, /Fortuna × MonacoBet/);
    assert.equal(bar.el.querySelectorAll('.p-arch-chip').length, 3);
  });

  it('shows analytics while scorecard is pending and never revives a closed archive', async () => {
    let finish;
    const slow = new Promise(resolve => { finish = resolve; });
    const bar = createArchiveSummaryBar({ fetchJson: url => url === SCORECARD_URL ? slow : SAMPLE_ANALYTICS });
    const loading = bar.load();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(bar.el.hidden, false);
    assert.match(bar.el.textContent, /2,48 %/);
    assert.doesNotMatch(bar.el.textContent, /68,8 %/);
    bar.hide();
    finish(SAMPLE_SCORECARD);
    assert.equal(await loading, null);
    assert.equal(bar.el.hidden, true);
  });

  it('renders scorecard-only bookmaker fallback cleanly when arb-analytics fails', async () => {
    const bar = createArchiveSummaryBar({
      fetchJson: async url => {
        if (url === SCORECARD_URL) return SAMPLE_SCORECARD;
        throw new Error('analytics 503');
      },
    });
    const model = await bar.load();
    assert.equal(model.available, true);
    assert.equal(bar.el.hidden, false);
    assert.match(bar.el.textContent, /Najčastejšie stávkovky/);
    assert.match(bar.el.textContent, /MonacoBet/);
    const chips = bar.el.querySelectorAll('.p-arch-chip');
    assert.equal(chips.length, 3);
    assert.equal(chips[0].dataset.kind, 'bookmaker');
  });

  it('stays hidden without errors when both endpoints fail, throw synchronously, or have zero episodes', async () => {
    const failBar = createArchiveSummaryBar({
      fetchJson: async () => { throw new Error('offline'); },
    });
    const m1 = await failBar.load();
    assert.equal(m1.available, false);
    assert.equal(failBar.el.hidden, true);
    assert.equal(failBar.el.childNodes.length, 0);

    const syncThrowBar = createArchiveSummaryBar({
      fetchJson: () => { throw new Error('sync fail'); },
    });
    const mSync = await syncThrowBar.load();
    assert.equal(mSync.available, false);
    assert.equal(syncThrowBar.el.hidden, true);

    const zeroBar = createArchiveSummaryBar({
      fetchJson: async () => ({ available: true, episodes_total: 0, summary: { unique_opportunities: 0 }, roi: { n: 0, avg_pct: null }, pairs: [] }),
    });
    const m2 = await zeroBar.load();
    assert.equal(m2.available, false);
    assert.equal(zeroBar.el.hidden, true);
    assert.equal(zeroBar.el.childNodes.length, 0);
  });

  it('ignores stale responses and respects hide() (including in-flight) and destroy()', async () => {
    let resolveSlow;
    let resolveHideRace;
    let call = 0;
    const bar = createArchiveSummaryBar({
      fetchJson: url => {
        call += 1;
        if (call <= 2) {
          return new Promise(res => {
            if (url === SCORECARD_URL) resolveSlow = res;
            else res(null);
          });
        }
        if (call <= 4) {
          return Promise.resolve(url === SCORECARD_URL ? {
            available: true,
            low_sample_threshold: 20,
            episodes_total: 15,
            summary: { unique_opportunities: 10, verified_opportunities: 8, verification_rate_pct: 80.0, low_sample_warning: true },
            bookmakers: [{ bookmaker: 'MonacoBetSK', episodes: 15, verification_rate_pct: 80.0 }],
          } : null);
        }
        return new Promise(res => {
          if (url === SCORECARD_URL) resolveHideRace = res;
          else res(null);
        });
      },
    });

    const p1 = bar.load();
    const p2 = bar.load();
    await p2;
    assert.equal(bar.el.hidden, false);
    assert.match(bar.el.textContent, /Malá vzorka/);
    assert.match(bar.el.textContent, /MonacoBet/);

    // Now resolve the stale first request — must NOT overwrite newer DOM
    resolveSlow(SAMPLE_SCORECARD);
    assert.equal(await p1, null);
    assert.match(bar.el.textContent, /Malá vzorka/);

    // hide() cancels in-flight response from unhiding
    const p3 = bar.load();
    bar.hide();
    assert.equal(bar.el.hidden, true);
    resolveHideRace(SAMPLE_SCORECARD);
    assert.equal(await p3, null);
    assert.equal(bar.el.hidden, true);

    bar.destroy();
    assert.equal(bar.el.hidden, true);
    assert.equal(bar.el.childNodes.length, 0);
    assert.equal(await bar.load(), null);
  });
});

// Tab 2 (Archív) pre preview.html: kompaktný súhrn archívu z rýchlych read-only
// endpointov (/api/analytics/scorecard?low_sample_n=20 + /api/arb-analytics) a odznaky
// počtu návratov opakovaných príležitostí. Čisto read-only, bez mutujúcich požiadaviek.
import { api, bookInfo, fmt, h, isNum, render } from './core.js';

export const SCORECARD_URL = '/api/analytics/scorecard?low_sample_n=20';
export const ANALYTICS_URL = '/api/arb-analytics';

const PAIR_SPLIT_RE = /\s*(?:×|\+|\||\/)\s*|\s+(?:[xX]|[–—-]|vs\.?)\s+/i;

function toFiniteNum(v) {
  if (v == null || v === '' || typeof v === 'boolean') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function toCount(v) {
  return isNum(v) && v >= 0 ? Math.trunc(v) : null;
}

function occurrenceWord(n) {
  if (n === 1) return 'výskyt';
  if (n >= 2 && n <= 4) return 'výskyty';
  return 'výskytov';
}

/** Formátuje kanonický pár stávkoviek (napr. "FortunaSK × MonacoBetSK" alebo "FortunaSK + Tipos")
 *  do čitateľných slovenských názvov cez core.js bookInfo() pre všetkých 7/7 stávkoviek. */
export function formatPairLabel(pairStr) {
  if (Array.isArray(pairStr)) {
    const names = pairStr
      .map(part => String(part ?? '').trim())
      .filter(Boolean)
      .map(part => bookInfo(part).name);
    return names.join(' × ');
  }
  const raw = String(pairStr ?? '').trim();
  if (!raw) return '';
  const parts = raw.split(PAIR_SPLIT_RE).map(p => p.trim()).filter(Boolean);
  if (!parts.length) return '';
  return parts.map(part => bookInfo(part).name).join(' × ');
}

function extractRawPairs(analytics) {
  if (!analytics || typeof analytics !== 'object') return [];
  if (Array.isArray(analytics.pairs_most) && analytics.pairs_most.length) return analytics.pairs_most;
  if (Array.isArray(analytics.pairs) && analytics.pairs.length) return analytics.pairs;
  if (analytics.pairs_most && typeof analytics.pairs_most === 'object' && analytics.pairs_most.pair) {
    return [analytics.pairs_most];
  }
  return [];
}

/** Čistý view-model súhrnu archívu z R19 /api/analytics/scorecard a /api/arb-analytics. */
export function buildArchiveSummaryModel(scorecard, analytics) {
  const scOk = Boolean(
    scorecard && typeof scorecard === 'object' && scorecard.available !== false
    && (scorecard.summary || Array.isArray(scorecard.bookmakers) || isNum(scorecard.episodes_total))
  );
  const anOk = Boolean(
    analytics && typeof analytics === 'object' && analytics.available !== false
    && (analytics.roi || Array.isArray(analytics.pairs) || analytics.pairs_most || isNum(analytics.episodes_total))
  );

  const sc = scOk ? scorecard : null;
  const an = anOk ? analytics : null;

  const avgRoiPct = isNum(an?.roi?.avg_pct) ? an.roi.avg_pct : null;
  const medianRoiPct = isNum(an?.roi?.median_pct) ? an.roi.median_pct : null;
  const roiCount = toCount(an?.roi?.n);

  const verifiedRatePct = isNum(sc?.summary?.verification_rate_pct) ? sc.summary.verification_rate_pct : null;
  const verifiedCount = toCount(sc?.summary?.verified_opportunities);
  const uniqueCount = toCount(sc?.summary?.unique_opportunities);

  const scEpisodes = toCount(sc?.episodes_total) ?? toCount(sc?.summary?.episodes_total);
  const anEpisodes = toCount(an?.episodes_total);
  const episodesTotal = (scEpisodes !== null && scEpisodes > 0)
    ? scEpisodes
    : (anEpisodes !== null && anEpisodes > 0 ? anEpisodes : (scEpisodes ?? anEpisodes));

  const lowSampleThreshold = toCount(sc?.low_sample_threshold);
  const lowSampleWarning = sc
    ? (typeof sc.summary?.low_sample_warning === 'boolean'
        ? sc.summary.low_sample_warning
        : (uniqueCount !== null && lowSampleThreshold !== null ? uniqueCount < lowSampleThreshold : false))
    : false;

  let topPairs = extractRawPairs(an)
    .filter(p => p && typeof p === 'object' && typeof p.pair === 'string' && p.pair.trim())
    .map(p => {
      const episodes = toCount(p.episodes) ?? toCount(p.n) ?? 0;
      const pair = p.pair.trim();
      const rawAvg = p.avg_roi_pct ?? p.avgRoiPct;
      return {
        kind: 'pair',
        pair,
        label: formatPairLabel(pair),
        episodes,
        avgRoiPct: isNum(rawAvg) ? rawAvg : null,
      };
    })
    .filter(p => p.label && p.episodes > 0)
    .sort((a, b) => b.episodes - a.episodes)
    .slice(0, 3);

  if (!topPairs.length && Array.isArray(sc?.bookmakers)) {
    topPairs = sc.bookmakers
      .filter(b => b && typeof b === 'object' && typeof b.bookmaker === 'string' && b.bookmaker.trim())
      .map(b => {
        const episodes = toCount(b.episodes) ?? toCount(b.unique_opportunities) ?? 0;
        const rawRate = b.verification_rate_pct ?? b.verificationRatePct;
        const bookmaker = b.bookmaker.trim();
        return {
          kind: 'bookmaker',
          bookmaker,
          label: bookInfo(bookmaker).name,
          episodes,
          verificationRatePct: isNum(rawRate) ? rawRate : null,
        };
      })
      .filter(b => b.label && b.episodes > 0)
      .sort((a, b) => b.episodes - a.episodes || a.label.localeCompare(b.label, 'sk'))
      .slice(0, 3);
  }

  const hasEpisodes = episodesTotal !== null && episodesTotal > 0;
  const hasMetrics = avgRoiPct !== null || verifiedRatePct !== null || topPairs.length > 0
    || (uniqueCount !== null && uniqueCount > 0);
  const available = Boolean((scOk || anOk) && (hasEpisodes || hasMetrics));

  return {
    available,
    avgRoiPct,
    medianRoiPct,
    roiCount,
    verifiedRatePct,
    verifiedCount,
    uniqueCount,
    episodesTotal,
    lowSampleWarning,
    lowSampleThreshold,
    topPairs,
    sources: { scorecard: scOk, analytics: anOk },
  };
}

function statBlock(label, value, { accent = false, sub = null, pill = null, title = null } = {}) {
  return h('div', { class: 'p-arch-stat', title },
    h('span', { class: 'p-arch-stat-lbl' }, label),
    h('div', { class: 'p-arch-stat-row' },
      h('strong', { class: accent ? 'p-arch-stat-val p-arch-stat-val--accent' : 'p-arch-stat-val' }, value),
      sub && h('span', { class: 'p-arch-stat-sub' }, sub),
      pill));
}

function topChip(item) {
  if (item.kind === 'bookmaker') {
    const info = bookInfo(item.bookmaker || item.label);
    const tipParts = [`${item.label} · ${fmt.num(item.episodes)} epizód`];
    if (item.verificationRatePct !== null) tipParts.push(`overené ${fmt.pct(item.verificationRatePct, 1)}`);
    return h('span', { class: 'p-arch-chip', dataset: { kind: 'bookmaker' }, title: tipParts.join(' · ') },
      h('i', { class: 'p-arch-chip-dot', style: { background: info.accent }, 'aria-hidden': 'true' }),
      h('span', { class: 'p-arch-chip-name' }, item.label),
      h('span', { class: 'p-arch-chip-meta' }, `${fmt.num(item.episodes)}×`),
      item.verificationRatePct !== null && h('span', { class: 'p-arch-chip-rate' }, fmt.pct(item.verificationRatePct, 0)));
  }
  const tipParts = [`${item.label} · ${fmt.num(item.episodes)} epizód`];
  if (item.avgRoiPct !== null) tipParts.push(`priem. výnos ${fmt.pct(item.avgRoiPct, 2)}`);
  return h('span', { class: 'p-arch-chip', dataset: { kind: 'pair' }, title: tipParts.join(' · ') },
    h('span', { class: 'p-arch-chip-name' }, item.label),
    h('span', { class: 'p-arch-chip-meta' }, `${fmt.num(item.episodes)}×`),
    item.avgRoiPct !== null && h('span', { class: 'p-arch-chip-roi' }, fmt.pct(item.avgRoiPct, 1)));
}

/** Vykreslí model súhrnu archívu do cieľového elementu; bez dát ho nechá skrytý. */
export function renderArchiveSummary(el, model) {
  if (!el) return false;
  if (!model?.available) {
    el.hidden = true;
    render(el);
    return false;
  }

  const stats = [];

  if (model.avgRoiPct !== null) {
    const roiTip = [
      `Priemerný výnos ${fmt.pct(model.avgRoiPct, 2)}`,
      model.medianRoiPct !== null ? `medián ${fmt.pct(model.medianRoiPct, 2)}` : null,
      model.roiCount !== null ? `vzorka ${fmt.num(model.roiCount)}` : null,
    ].filter(Boolean).join(' · ');
    stats.push(statBlock('Priem. výnos', fmt.pct(model.avgRoiPct, 2), {
      accent: true,
      sub: model.medianRoiPct !== null ? `med. ${fmt.pct(model.medianRoiPct, 2)}` : null,
      title: roiTip,
    }));
  }

  if (model.verifiedRatePct !== null) {
    const lowTip = model.lowSampleThreshold !== null
      ? `Menej ako ${fmt.num(model.lowSampleThreshold)} unikátnych príležitostí — orientačný údaj`
      : 'Nízky počet vzoriek — orientačný údaj';
    const lowPill = model.lowSampleWarning
      ? h('span', { class: 'p-arch-low-sample', title: lowTip }, 'Malá vzorka')
      : null;
    const verSub = (model.verifiedCount !== null && model.uniqueCount !== null)
      ? `${fmt.num(model.verifiedCount)}/${fmt.num(model.uniqueCount)}`
      : null;
    const verTip = [
      `Overené príležitosti: ${fmt.pct(model.verifiedRatePct, 1)}`,
      verSub ? `(${verSub})` : null,
      model.lowSampleWarning ? lowTip : null,
    ].filter(Boolean).join(' · ');
    const matrix = lowPill ? null : h('span', { class: 'p-arch-matrix', 'aria-hidden': 'true' });
    matrix?.style.setProperty('--verified', `${model.verifiedRatePct}%`);
    stats.push(statBlock('Overené', fmt.pct(model.verifiedRatePct, 1), {
      sub: verSub,
      pill: lowPill || matrix,
      title: verTip,
    }));
  }

  if (model.episodesTotal !== null && model.episodesTotal > 0) {
    const epSub = (model.uniqueCount !== null && model.uniqueCount > 0 && model.uniqueCount !== model.episodesTotal)
      ? `${fmt.num(model.uniqueCount)} unik.`
      : null;
    stats.push(statBlock('Epizódy', fmt.num(model.episodesTotal), {
      sub: epSub,
      title: epSub
        ? `Spolu ${fmt.num(model.episodesTotal)} epizód (${fmt.num(model.uniqueCount)} unikátnych)`
        : `Spolu ${fmt.num(model.episodesTotal)} epizód v archíve`,
    }));
  }

  const topBlock = model.topPairs.length
    ? h('div', { class: 'p-arch-top' },
        h('span', { class: 'p-arch-top-lbl' },
          model.topPairs[0].kind === 'bookmaker' ? 'Najčastejšie stávkovky' : 'Najčastejšie páry'),
        h('div', { class: 'p-arch-chips' }, model.topPairs.map(topChip)))
    : null;

  render(el,
    stats.length ? h('div', { class: 'p-arch-stats' }, stats) : null,
    topBlock);
  el.hidden = false;
  return true;
}

function safeGet(get, url) {
  try {
    return Promise.resolve(get(url));
  } catch (err) {
    return Promise.reject(err);
  }
}

/** Súhrn archívu. Pomalá agregácia nesmie blokovať dostupné metriky. */
export function createArchiveSummaryBar({ fetchJson } = {}) {
  const get = typeof fetchJson === 'function' ? fetchJson : api.get;
  const el = h('section', { class: 'p-arch-summary', hidden: true, 'aria-label': 'Súhrn archívu' });
  el.hidden = true;
  let reqId = 0;
  let destroyed = false;

  async function load() {
    if (destroyed) return null;
    const id = ++reqId;
    el.hidden = false;
    el.setAttribute('aria-busy', 'true');
    render(el, h('div', { class: 'message skeleton', role: 'status' }, 'Načítavam súhrn…'));
    let sc = null, an = null, model = null, remaining = 2;
    function update() {
      if (destroyed || id !== reqId) return;
      model = buildArchiveSummaryModel(sc, an);
      if (--remaining === 0) el.setAttribute('aria-busy', 'false');
      if (model.available || !remaining) renderArchiveSummary(el, model);
    }
    await Promise.all([
      safeGet(get, SCORECARD_URL).then(value => { sc = value; update(); }, update),
      safeGet(get, ANALYTICS_URL).then(value => { an = value; update(); }, update),
    ]);
    return id === reqId ? model : null;
  }

  function hide() {
    ++reqId;
    el.hidden = true;
  }

  function destroy() {
    destroyed = true;
    ++reqId;
    el.hidden = true;
    render(el);
    if (typeof el.remove === 'function') el.remove();
  }

  return { el, load, hide, destroy };
}

/** Počet návratov opakovanej príležitosti (>= 0; 0 pri jedinom výskyte). */
export function archiveReturnCount(row) {
  if (!row || typeof row !== 'object') return 0;
  const fromReturnInfo = toFiniteNum(row.return_info?.return_count);
  if (fromReturnInfo !== null) return Math.max(0, Math.trunc(fromReturnInfo));
  const fromFlat = toFiniteNum(row.return_count);
  if (fromFlat !== null) return Math.max(0, Math.trunc(fromFlat));
  const total = toFiniteNum(row.episodes_total)
    ?? toFiniteNum(row.episode_count)
    ?? toFiniteNum(row.return_info?.occurrence_count);
  if (total !== null) return Math.max(0, Math.trunc(total) - 1);
  return 0;
}

/** Celkový počet výskytov príležitosti (>= 1). */
export function archiveEpisodeTotal(row) {
  if (!row || typeof row !== 'object') return 1;
  const direct = toFiniteNum(row.episodes_total)
    ?? toFiniteNum(row.episode_count)
    ?? toFiniteNum(row.return_info?.occurrence_count);
  if (direct !== null) return Math.max(1, Math.trunc(direct));
  return Math.max(1, archiveReturnCount(row) + 1);
}

/** Jemný kompaktný odznak „Návrat č. X“ len pre opakované príležitosti; inak null. */
export function renderArchiveReturnBadge(row, { compact = false } = {}) {
  const count = archiveReturnCount(row);
  if (count <= 0) return null;
  const total = archiveEpisodeTotal(row);
  const peakRoi = toFiniteNum(row?.return_info?.peak_roi_pct)
    ?? toFiniteNum(row?.peak_roi_pct)
    ?? toFiniteNum(row?.best_profit)
    ?? toFiniteNum(row?.best);
  const tipParts = [`Opakovaná príležitosť · spolu ${fmt.num(total)} ${occurrenceWord(total)}`];
  if (peakRoi !== null) tipParts.push(`najlepšie ROI ${fmt.pct(peakRoi, 2)}`);
  return h('span', {
    class: compact ? 'p-arch-return p-arch-return--compact' : 'p-arch-return',
    title: tipParts.join(' · '),
    dataset: { returnCount: String(count), episodesTotal: String(total) },
  }, `Návrat č. ${count}`);
}

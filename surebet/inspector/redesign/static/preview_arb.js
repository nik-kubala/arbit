// Tab 1 (Arbitráže) pre AG-PREVIEW-18796:
// R20 čerstvosť, storno poradie nôh, 2-úrovňové vyhodnotenie, návraty príležitostí,
// normalizácia /api/arb (7/7 stávkoviek vrátane MonacoBetSK), jednotný rýchly prefill
// s pasívnym stavom lokálneho pomocníka a inline panel pravidiel exekúcie.
// Čistý ES modul bez buildu; žiadne automatické podávanie stávok, žiadna operátorská záťaž.

import { api, bookInfo, bookKey, fmt, h, ico, render, toast } from './core.js';
import { selectionLabel, validEventUrl } from './current_model.js';

export const CANONICAL_BOOKS = Object.freeze([
  'FortunaSK',
  'NikeSK',
  'Tipos',
  'Synottip',
  'TipsportSK',
  'Stake',
  'MonacoBetSK',
]);

const KEY_TO_CANONICAL = Object.freeze({
  fortuna: 'FortunaSK',
  nike: 'NikeSK',
  tipos: 'Tipos',
  synottip: 'Synottip',
  tipsport: 'TipsportSK',
  stake: 'Stake',
  monacobet: 'MonacoBetSK',
});

export function canonicalBookmaker(name) {
  const k = bookKey(name);
  return (k && KEY_TO_CANONICAL[k]) || (typeof name === 'string' && name.trim() ? name.trim() : '');
}

export const STORNO_RULES = Object.freeze({
  FortunaSK: Object.freeze({
    online: 'verified',
    minutes: 10,
    rank: 1,
    jurisdiction_blocked: false,
    conditions: 'Do 10 min od prijatia pri aktivácii, bez LIVE a bez zatvorenia príležitosti.',
  }),
  NikeSK: Object.freeze({
    online: 'verified',
    minutes: 5,
    rank: 2,
    jurisdiction_blocked: false,
    conditions: 'V aplikácii do 5 min od uzavretia, bez LIVE a pred štartom prvého tipu.',
  }),
  Tipos: Object.freeze({
    online: 'verified',
    minutes: 1,
    rank: 3,
    jurisdiction_blocked: false,
    conditions: 'Detail e-tiketu: štandard 60 s od uzavretia, najviac do konca príjmu, bez LIVE.',
  }),
  TipsportSK: Object.freeze({
    online: 'verified',
    minutes: null,
    rank: 4,
    jurisdiction_blocked: false,
    conditions: 'Pri aktivácii najmenej 30 s od prijatia, bez LIVE; overte priamo na tikete.',
  }),
  MonacoBetSK: Object.freeze({
    online: 'verified',
    minutes: null,
    rank: 4,
    jurisdiction_blocked: false,
    conditions: 'Ak je aktivované, najmenej 30 s od prijatia, bez LIVE; overte priamo na tikete.',
  }),
  Synottip: Object.freeze({
    online: 'unavailable',
    minutes: null,
    rank: 5,
    jurisdiction_blocked: false,
    conditions: 'Bez online storna — iba telefonická žiadosť na zákaznícku linku.',
  }),
  Stake: Object.freeze({
    online: 'unavailable',
    minutes: null,
    rank: 6,
    jurisdiction_blocked: true,
    conditions: 'Bez storna (ani telefonicky). Slovensko je medzi obmedzenými jurisdikciami.',
  }),
});

export const POSTPONEMENT_WINDOWS = Object.freeze({
  FortunaSK: 'Fortuna D+1',
  Tipos: 'Tipos D+2',
  NikeSK: 'Niké 24h',
  TipsportSK: 'Tipsport 12h',
  MonacoBetSK: 'MonacoBet 12h',
  Stake: 'Stake 48h',
  Synottip: 'SYNOTtip (nejednoznačné)',
});

const POSTPONEMENT_SUMMARY =
  'Fortuna D+1 · Tipos D+2 · Niké 24h · Tipsport & MonacoBet 12h · Stake 48h';

export const EMPTY_SLIP_PREF_KEY = 'surebet.inspector.allow_profile_empty_slip_click';
export const STAKE_INPUT_PREF_KEY = 'surebet.inspector.prefill_stake_input';

export const DEFAULT_POLICY = Object.freeze({
  stake: 25,
  leg_limit: 15,
  daily_limit: 4,
  start: '08:00',
  end: '22:00',
  two_only: true,
});

const HELPER_POLL_ONLINE_MS = 15000;
const HELPER_POLL_OFFLINE_MS = 30000;
const VALID_TONES = new Set(['neutral', 'info', 'ok', 'warn', 'bad']);
const TIME_HM_RE = /^(?:[01]\d|2[0-3]):[0-5]\d$/;

const isFiniteNum = (v) => typeof v === 'number' && Number.isFinite(v);
const toNum = (v) => {
  if (v == null || v === '' || typeof v === 'boolean') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};
const round2 = (v) => Math.round(v * 100) / 100;

function parseEpoch(v) {
  const n = toNum(v);
  if (n !== null) return n;
  if (typeof v === 'string' && v.trim()) {
    const ms = Date.parse(v);
    if (Number.isFinite(ms)) return ms / 1000;
  }
  return null;
}

function normalizeTone(raw, fallback = 'neutral') {
  const t = String(raw || '').toLowerCase();
  if (VALID_TONES.has(t)) return t;
  if (t === 'success' || t === 'optimal') return 'ok';
  if (t === 'warning' || t === 'elevated') return 'warn';
  if (t === 'error' || t === 'danger' || t === 'critical') return 'bad';
  return fallback;
}

function sanitizeCopy(text) {
  if (typeof text !== 'string') return '';
  return text.replace(/kalibrovan[áa]\s+simul[áa]cia/gi, '').trim();
}

// =========================================================================
// 1. R20 Freshness Badges
// =========================================================================

const DEFAULT_CLOCK_AHEAD_SEC = 5;
const DEFAULT_PUBLISH_MAX_AGE_SEC = 30;
const DEFAULT_HIGH_ROI_MAX_AGE_SEC = 15;

function finitePos(v) {
  const n = toNum(v);
  return n !== null && n > 0 ? n : null;
}

function roundHalfUp(sec) {
  return Math.max(0, Math.floor(sec + 0.5));
}

function effectiveHardLimit(hardSec, publishMaxAgeSec) {
  const h = toNum(hardSec);
  const p = toNum(publishMaxAgeSec);
  const hv = h !== null && h > 0 ? h : 0;
  const pv = p !== null && p > 0 ? p : 0;
  if (hv > 0 && pv > 0) return Math.min(hv, pv);
  return hv > 0 ? hv : pv;
}

function roundedExceedsThreshold(age, thresh) {
  if (age === null || thresh <= 0 || !(age > thresh)) return false;
  return roundHalfUp(age) > thresh;
}

function ageFromTsOrSnapshot(ts, snapshotAge, asOf, nowSec, clockAheadSec = DEFAULT_CLOCK_AHEAD_SEC) {
  const ahead = toNum(clockAheadSec);
  const guard = ahead !== null && ahead >= 0 ? ahead : DEFAULT_CLOCK_AHEAD_SEC;
  const t = finitePos(ts);
  if (t !== null && nowSec !== null) {
    const raw = nowSec - t;
    if (raw < -guard) return null;
    return Math.max(0, raw);
  }
  const snap = toNum(snapshotAge);
  if (snap === null || snap < 0) return null;
  const ref = finitePos(asOf);
  if (ref !== null && nowSec !== null) {
    const delta = nowSec - ref;
    if (delta < -guard) return null;
    return Math.max(0, snap + Math.max(0, delta));
  }
  return snap;
}

export function formatAgeSk(sec) {
  const n = toNum(sec);
  if (n === null || n < 0) return '–';
  const total = roundHalfUp(n);
  if (total < 60) return `${total} s`;
  if (total < 3600) {
    const m = Math.floor(total / 60);
    const s = total % 60;
    return s > 0 ? `${m} m ${s} s` : `${m} m`;
  }
  if (total < 86400) {
    const hr = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    return m > 0 ? `${hr} h ${m} m` : `${hr} h`;
  }
  const d = Math.floor(total / 86400);
  const hr = Math.floor((total % 86400) / 3600);
  return hr > 0 ? `${d} d ${hr} h` : `${d} d`;
}

function defaultToneFor(phase, reactionZone) {
  if (phase === 'invalidated' || phase === 'expired' || reactionZone === 'expired' || reactionZone === 'invalidated') {
    return 'bad';
  }
  if (phase === 'revalidation_pending') return 'info';
  if (phase === 'estimated_window' || phase === 'live') return 'warn';
  if (phase === 'confirmed_window') {
    return reactionZone === 'elevated' ? 'warn' : 'ok';
  }
  return 'neutral';
}

function buildFreshnessCopy({ phase, reactionZone, passiveAgeSec, confirmedAgeSec, candidateTtlSec, softSec, hardSec, effectiveHardSec, guaranteeVerified }) {
  const boundHard = toNum(effectiveHardSec) ?? hardSec;
  const softInt = roundHalfUp(softSec);
  const hardInt = roundHalfUp(boundHard);
  const passiveLabel = passiveAgeSec != null ? formatAgeSk(passiveAgeSec) : null;
  const confirmedLabel = confirmedAgeSec != null ? formatAgeSk(confirmedAgeSec) : null;
  const noGuarantee = guaranteeVerified === false || phase === 'estimated_window';

  if (phase === 'live') {
    return {
      tone: 'warn',
      badge: 'LIVE ponuka — mimo PREMATCH okna',
      banner: 'LIVE kurzy sa menia v sekundách a nepodliehajú PREMATCH reakčnému oknu.',
    };
  }
  if (phase === 'invalidated') {
    return {
      tone: 'bad',
      badge: 'Neplatné — kurz sa zmenil',
      banner: 'Ponuka bola zneplatnená — pred podaním znova overte kurzy.',
    };
  }
  if (phase === 'revalidation_pending') {
    return {
      tone: 'info',
      badge: passiveLabel ? `Overuje sa… · ponuka ${passiveLabel}` : 'Overuje sa…',
      banner: null,
    };
  }
  if (phase === 'expired' || reactionZone === 'expired') {
    const suffix = noGuarantee ? ' (bez garancie)' : '';
    const detailSuffix = noGuarantee ? ', bez garancie' : '';
    const exceededHard = confirmedAgeSec !== null && boundHard > 0 && confirmedAgeSec > boundHard;
    const showAgeAndHard = exceededHard && roundedExceedsThreshold(confirmedAgeSec, boundHard);
    if (showAgeAndHard && confirmedLabel !== null) {
      return {
        tone: 'bad',
        badge: `Potvrdenie vypršalo (> ${hardInt} s) — nutná nová kontrola${suffix}`,
        banner: `Potvrdenie vypršalo (${confirmedLabel} > ${hardInt} s${detailSuffix}) — nutná nová kontrola kurzu pred podaním.`,
      };
    }
    if (exceededHard && boundHard > 0) {
      // Boundary case e.g. 15.01 s > 15 s where roundHalfUp(age) == 15 -> avoid "15 s > 15 s"
      return {
        tone: 'bad',
        badge: `Potvrdenie vypršalo (> ${hardInt} s) — nutná nová kontrola${suffix}`,
        banner: `Potvrdenie vypršalo (> ${hardInt} s${detailSuffix}) — nutná nová kontrola kurzu pred podaním.`,
      };
    }
    if (confirmedLabel !== null) {
      return {
        tone: 'bad',
        badge: `Potvrdenie vypršalo (${confirmedLabel}) — nutná nová kontrola${suffix}`,
        banner: `Potvrdenie vypršalo (${confirmedLabel}${detailSuffix}) — nutná nová kontrola kurzu pred podaním.`,
      };
    }
    if (boundHard > 0) {
      return {
        tone: 'bad',
        badge: `Potvrdenie vypršalo (> ${hardInt} s) — nutná nová kontrola${suffix}`,
        banner: `Potvrdenie vypršalo (> ${hardInt} s${detailSuffix}) — nutná nová kontrola kurzu pred podaním.`,
      };
    }
    return {
      tone: 'bad',
      badge: `Potvrdenie vypršalo — nutná nová kontrola${suffix}`,
      banner: `Potvrdenie vypršalo${noGuarantee ? ' (bez garancie)' : ''} — nutná nová kontrola kurzu pred podaním.`,
    };
  }
  if (phase === 'estimated_window') {
    if (reactionZone === 'elevated') {
      const showSoftAge = confirmedLabel !== null && roundedExceedsThreshold(confirmedAgeSec, softSec);
      return {
        tone: 'warn',
        badge: showSoftAge
          ? `Odhadované pred ${confirmedLabel} · spomaľuje sa (bez garancie)`
          : `Odhadované · spomaľuje sa (> ${softInt} s, bez garancie)`,
        banner: showSoftAge
          ? `Odhadované pred ${confirmedLabel} · spomaľuje sa (> ${softInt} s, bez garancie) — sledujte zmenu kurzu alebo znova overte.`
          : `Odhadované · spomaľuje sa (> ${softInt} s, bez garancie) — sledujte zmenu kurzu alebo znova overte.`,
      };
    }
    return {
      tone: 'warn',
      badge: confirmedLabel
        ? `Odhadované pred ${confirmedLabel} · bez garancie`
        : (passiveLabel ? `Odhadované · ponuka ${passiveLabel} (bez garancie)` : 'Odhadované · bez garancie'),
      banner: null,
    };
  }
  if (phase === 'confirmed_window') {
    if (reactionZone === 'elevated') {
      const showSoftAge = confirmedLabel !== null && roundedExceedsThreshold(confirmedAgeSec, softSec);
      return {
        tone: 'warn',
        badge: showSoftAge
          ? `Potvrdené pred ${confirmedLabel} · spomaľuje sa`
          : `Potvrdené · spomaľuje sa (> ${softInt} s)`,
        banner: showSoftAge
          ? `Potvrdené pred ${confirmedLabel} · spomaľuje sa (> ${softInt} s) — sledujte zmenu kurzu alebo znova overte.`
          : `Potvrdené · spomaľuje sa (> ${softInt} s) — sledujte zmenu kurzu alebo znova overte.`,
      };
    }
    return {
      tone: 'ok',
      badge: confirmedLabel
        ? `Potvrdené pred ${confirmedLabel} · reakčné okno OK`
        : 'Potvrdené · reakčné okno OK',
      banner: null,
    };
  }
  // passive_catalog (never triggers red >15s alarm on passive age!)
  if (passiveAgeSec != null && passiveAgeSec > candidateTtlSec) {
    const ttlLabel = formatAgeSk(candidateTtlSec);
    const showPassiveAge = passiveLabel !== null && roundedExceedsThreshold(passiveAgeSec, candidateTtlSec);
    return {
      tone: 'warn',
      badge: showPassiveAge ? `Starší kurz v ponuke · ${passiveLabel}` : `Starší kurz v ponuke (> ${ttlLabel})`,
      banner: `Starší kurz v ponuke (> ${ttlLabel}) — pred stávkou overte kurzy.`,
    };
  }
  return {
    tone: 'neutral',
    badge: passiveLabel ? `Čaká na potvrdenie · vek v ponuke ${passiveLabel}` : 'Čaká na potvrdenie',
    banner: null,
  };
}

function defaultReactionZoneFor(phase) {
  if (phase === 'expired') return 'expired';
  if (phase === 'invalidated') return 'invalidated';
  if (phase === 'live') return 'live';
  if (phase === 'passive_catalog' || phase === 'revalidation_pending') return 'waiting';
  return 'optimal';
}

function normalizeDelegatedFreshness(res, thresholds) {
  const phase = res.phase || 'passive_catalog';
  const reactionZone = res.reactionZone ?? res.reaction_zone ?? defaultReactionZoneFor(phase);
  const passiveAgeSec = toNum(res.passiveAgeSec ?? res.passive_age_sec);
  const confirmedAgeSec = toNum(res.confirmedAgeSec ?? res.confirmed_age_sec);
  const guaranteeVerified = res.guaranteeVerified ?? res.guarantee_verified;
  const effectiveHardSec = toNum(res.effectiveHardSec ?? res.effective_hard_sec)
    ?? toNum(thresholds.effectiveHardSec)
    ?? effectiveHardLimit(thresholds.hardSec, thresholds.publishMaxAgeSec);
  const effectiveUntil = finitePos(res.effectiveUntil ?? res.effective_until);
  const quotesRevalidated = (phase === 'confirmed_window' || phase === 'estimated_window')
    && reactionZone !== 'expired'
    && res.quotes_revalidated !== false
    && res.quotesRevalidated !== false;
  const fallbackCopy = buildFreshnessCopy({
    phase,
    reactionZone,
    passiveAgeSec,
    confirmedAgeSec,
    guaranteeVerified,
    ...thresholds,
    effectiveHardSec,
  });
  const tone = normalizeTone(res.tone ?? res.severity, defaultToneFor(phase, reactionZone));
  const rawBadge = res.badge ?? res.badge_sk ?? res.status_sk;
  const rawBanner = res.banner ?? res.banner_sk;
  const badge = sanitizeCopy(rawBadge) || fallbackCopy.badge;
  const banner = rawBanner ? sanitizeCopy(rawBanner) || null : (rawBanner === null ? null : fallbackCopy.banner);
  return {
    phase,
    reactionZone,
    tone,
    badge,
    banner,
    passiveAgeSec,
    confirmedAgeSec,
    effectiveHardSec,
    effectiveUntil,
    quotesRevalidated,
    quotes_revalidated: quotesRevalidated,
    legs: Array.isArray(res.legs) ? res.legs : [],
  };
}

function findRvLeg(rvLegs, leg) {
  if (!Array.isArray(rvLegs) || !leg) return null;
  const bk = canonicalBookmaker(leg.bookmaker);
  return rvLegs.find((r) =>
    r && canonicalBookmaker(r.bookmaker) === bk
    && (!leg.fixture || !r.fixture && !r.fixture_id || r.fixture === leg.fixture || r.fixture_id === leg.fixture)
    && (!leg.selection_id || !r.selection_id || r.selection_id === leg.selection_id)
  ) || rvLegs.find((r) => r && canonicalBookmaker(r.bookmaker) === bk) || null;
}

export function classifyFreshness(row, policy = null, nowSec = Date.now() / 1000) {
  const now = toNum(nowSec) ?? (Date.now() / 1000);
  const src = (row && typeof row === 'object') ? (row.rawArb && typeof row.rawArb === 'object' ? row.rawArb : row) : null;

  const softRaw = toNum(policy?.latency_warn_soft_sec);
  const hardRaw = toNum(policy?.latency_warn_hard_sec);
  const softSec = softRaw != null && softRaw >= 0 ? softRaw : 10;
  const hardSec = hardRaw != null && hardRaw >= 0 ? hardRaw : Math.max(15, softSec);
  const candidateTtlSec = toNum(
    src?.freshness?.candidate_ttl_sec
    ?? src?.feasibility?.verification?.candidate_ttl_sec
    ?? src?.actionable_window?.candidate_ttl_sec
  ) ?? 300;
  const highRoi = Boolean(src && (src.high_roi_review || (toNum(src.profit) !== null && toNum(src.profit) >= 10)));
  const publishMaxRaw = toNum(
    src?.freshness?.publish_max_age_sec
    ?? src?.actionable_window?.policy_max_age_sec
    ?? src?.feasibility?.verification?.policy_max_age_sec
  );
  const publishMaxAgeSec = publishMaxRaw != null && publishMaxRaw >= 0
    ? publishMaxRaw
    : (highRoi ? DEFAULT_HIGH_ROI_MAX_AGE_SEC : DEFAULT_PUBLISH_MAX_AGE_SEC);
  const effectiveHardSec = effectiveHardLimit(hardSec, publishMaxAgeSec);
  const clockAheadRaw = toNum(policy?.clock_ahead_sec ?? src?.freshness?.clock_ahead_sec);
  const clockAheadSec = clockAheadRaw != null && clockAheadRaw >= 0 ? clockAheadRaw : DEFAULT_CLOCK_AHEAD_SEC;
  const thresholds = { candidateTtlSec, softSec, hardSec, publishMaxAgeSec, effectiveHardSec };

  if (!src) {
    return {
      phase: 'passive_catalog',
      reactionZone: 'waiting',
      tone: 'neutral',
      badge: 'Čaká na potvrdenie',
      banner: null,
      passiveAgeSec: null,
      confirmedAgeSec: null,
      effectiveHardSec,
      effectiveUntil: null,
      quotesRevalidated: false,
      quotes_revalidated: false,
      legs: [],
    };
  }

  // 1) Delegate to shared R20 helper when loaded
  if (typeof globalThis.SurebetFreshness?.classifyOpportunityFreshness === 'function') {
    const delegated = globalThis.SurebetFreshness.classifyOpportunityFreshness(src, policy, now);
    if (delegated && typeof delegated === 'object') {
      return normalizeDelegatedFreshness(delegated, thresholds);
    }
  }

  // 2) Direct R20 /api/arb `freshness` object fallback
  const direct = (row?.freshness && typeof row.freshness === 'object')
    ? row.freshness
    : (src.freshness && typeof src.freshness === 'object' ? src.freshness : null);
  if (direct && typeof direct.phase === 'string') {
    const dPublishMax = toNum(direct.publish_max_age_sec) ?? publishMaxAgeSec;
    const dHard = toNum(direct.reaction_hard_sec) ?? hardSec;
    const dEffHard = toNum(direct.effective_hard_sec) ?? effectiveHardLimit(dHard, dPublishMax);
    return normalizeDelegatedFreshness(direct, {
      candidateTtlSec: toNum(direct.candidate_ttl_sec) ?? candidateTtlSec,
      softSec: toNum(direct.reaction_soft_sec) ?? softSec,
      hardSec: dHard,
      publishMaxAgeSec: dPublishMax,
      effectiveHardSec: dEffHard,
    });
  }

  // 3) Locked R20 fallback from R19 fields (strict separation: passive leg.updated vs confirmed_at,
  //    fail-closed on clock-ahead > 5s, missing timestamps, manual_review_until / identity_valid_until)
  const legs = Array.isArray(src.legs) ? src.legs : (Array.isArray(row?.legs) ? row.legs : []);
  const rv = src.revalidation || row?.revalidation || null;
  const rvStatus = String(rv?.status || '').toLowerCase();
  const ver = src.feasibility?.verification || row?.feasibility?.verification || null;
  const verStatus = String(ver?.freshness_status || '').toLowerCase();
  const aw = src.actionable_window || row?.actionable_window || null;
  const rvLegs = Array.isArray(rv?.legs) ? rv.legs : [];
  const allocLegs = Array.isArray(src.allocation?.legs)
    ? src.allocation.legs
    : (rvStatus === 'confirmed' && Array.isArray(rv?.allocation?.legs) ? rv.allocation.legs : []);

  const isLive = src.live === true || src.event?.live === true || row?.live === true || row?.event?.live === true;
  const isInvalidated = rvStatus === 'invalidated' || verStatus === 'invalidated' || src.state === 'invalidated';
  const isRefreshing = rvStatus === 'refreshing' || verStatus === 'refreshing' || src.pending_recheck === true;

  // Passive catalog age comes strictly from passive feed timestamps (leg.updated)
  const passiveTimestamps = [];
  const legConfirmedAges = [];
  let legConfirmedCount = 0;
  let anyLegClockAhead = false;
  const legsOut = legs.map((leg) => {
    const passiveTs = finitePos(leg?.updated);
    if (passiveTs !== null) passiveTimestamps.push(passiveTs);
    const rvLeg = findRvLeg(rvLegs, leg);
    const allocLeg = findRvLeg(allocLegs, leg);
    const legConfirmedTs = (!isRefreshing && !isInvalidated)
      ? (finitePos(leg?.confirmed_at) ?? finitePos(rvLeg?.confirmed_at) ?? finitePos(allocLeg?.confirmed_at))
      : null;
    let legConfirmedAge = null;
    if (legConfirmedTs !== null) {
      legConfirmedCount += 1;
      legConfirmedAge = ageFromTsOrSnapshot(legConfirmedTs, null, null, now, clockAheadSec);
      if (legConfirmedAge === null) {
        anyLegClockAhead = true;
      } else {
        legConfirmedAges.push(legConfirmedAge);
      }
    }
    return {
      bookmaker: canonicalBookmaker(leg?.bookmaker),
      passiveAgeSec: passiveTs !== null ? ageFromTsOrSnapshot(passiveTs, null, null, now, clockAheadSec) : null,
      confirmedAgeSec: legConfirmedAge,
    };
  });

  const anyLegMissingConfirmed = legs.length > 0 && legConfirmedCount > 0 && legConfirmedCount < legs.length;

  const directPassiveAge = toNum(src.passive_age_sec ?? row?.passive_age_sec);
  const oldestPassiveTs = passiveTimestamps.length ? Math.min(...passiveTimestamps) : null;
  const passiveClockAhead = oldestPassiveTs !== null
    && ageFromTsOrSnapshot(oldestPassiveTs, null, null, now, clockAheadSec) === null;
  const passiveAgeSec = passiveClockAhead
    ? null
    : (directPassiveAge != null && directPassiveAge >= 0
      ? directPassiveAge
      : ageFromTsOrSnapshot(oldestPassiveTs, toNum(src.max_age), null, now, clockAheadSec));

  // Post-revalidation confirmation timestamp (NEVER falls back to passive leg.updated!)
  const directConfirmedAge = toNum(src.confirmed_age_sec ?? row?.confirmed_age_sec);
  const rvCompletedTs = (rvStatus === 'confirmed' || rvStatus === 'estimated') ? finitePos(rv?.completed_at) : null;
  const oppConfirmedAt = finitePos(src.confirmed_at ?? row?.confirmed_at)
    ?? finitePos(ver?.confirmed_at)
    ?? finitePos(aw?.confirmed_at)
    ?? rvCompletedTs
    ?? (rvStatus === 'confirmed' ? finitePos(src.verified_at ?? aw?.verified_at) : null);
  const oppConfirmedClockAhead = oppConfirmedAt !== null
    && ageFromTsOrSnapshot(oppConfirmedAt, null, null, now, clockAheadSec) === null;

  let confirmedAgeSec = null;
  if (anyLegClockAhead || anyLegMissingConfirmed || oppConfirmedClockAhead) {
    confirmedAgeSec = null;
  } else if (directConfirmedAge != null && directConfirmedAge >= 0) {
    confirmedAgeSec = directConfirmedAge;
  } else if (legs.length > 0 && legConfirmedCount === legs.length && legConfirmedAges.length === legs.length) {
    confirmedAgeSec = Math.max(...legConfirmedAges);
  } else {
    confirmedAgeSec = ageFromTsOrSnapshot(oppConfirmedAt, null, null, now, clockAheadSec);
  }

  const isEstimated = rvStatus === 'estimated' || verStatus === 'estimated'
    || src.guarantee_verified === false || row?.guarantee_verified === false;
  const isConfirmed = !isEstimated && (
    rvStatus === 'confirmed'
    || verStatus === 'confirmed'
    || oppConfirmedAt !== null
    || legConfirmedCount > 0
    || (directConfirmedAge !== null && directConfirmedAge >= 0)
  );

  const actionUntil = finitePos(src.actionable_until ?? row?.actionable_until);
  const manualUntil = finitePos(src.manual_review_until ?? row?.manual_review_until);
  const identUntil = finitePos(src.identity_valid_until ?? row?.identity_valid_until);
  const validUntilCands = [
    finitePos(aw?.valid_until),
    finitePos(ver?.valid_until),
    (isConfirmed || src.actionable === true) ? actionUntil : null,
    isEstimated ? manualUntil : null,
    identUntil,
  ].filter((v) => v !== null);
  const validUntil = validUntilCands.length ? Math.min(...validUntilCands) : null;

  const actionExpired = (isConfirmed || src.actionable === true) && actionUntil !== null && actionUntil <= now;
  const manualExpired = isEstimated && manualUntil !== null && manualUntil <= now;
  const identityExpired = identUntil !== null && identUntil <= now;
  const stateInactive = src.state != null && src.state !== 'active';
  const isExplicitExpired = verStatus === 'expired'
    || actionExpired
    || manualExpired
    || ((isConfirmed || isEstimated) && (identityExpired || stateInactive || (validUntil !== null && validUntil <= now)));

  let phase = 'passive_catalog';
  let reactionZone = 'waiting';
  let guaranteeVerified = !isEstimated;

  if (isLive) {
    phase = 'live';
    reactionZone = 'live';
  } else if (isInvalidated) {
    phase = 'invalidated';
    reactionZone = 'invalidated';
  } else if (isRefreshing) {
    phase = 'revalidation_pending';
    reactionZone = 'waiting';
  } else if (isExplicitExpired) {
    phase = 'expired';
    reactionZone = 'expired';
    if (isEstimated) guaranteeVerified = false;
  } else if (isEstimated) {
    guaranteeVerified = false;
    // Fail-closed: missing or clock-ahead (> 5s) confirmed_at, or exceeded effectiveHard/publishMaxAge -> expired
    if (confirmedAgeSec === null || anyLegClockAhead || anyLegMissingConfirmed
        || (effectiveHardSec > 0 && confirmedAgeSec > effectiveHardSec)) {
      phase = 'expired';
      reactionZone = 'expired';
    } else if (softSec > 0 && confirmedAgeSec > softSec) {
      phase = 'estimated_window';
      reactionZone = 'elevated';
    } else {
      phase = 'estimated_window';
      reactionZone = 'optimal';
    }
  } else if (isConfirmed) {
    if (confirmedAgeSec === null || anyLegClockAhead || anyLegMissingConfirmed
        || (effectiveHardSec > 0 && confirmedAgeSec > effectiveHardSec)) {
      phase = 'expired';
      reactionZone = 'expired';
    } else if (softSec > 0 && confirmedAgeSec > softSec) {
      phase = 'confirmed_window';
      reactionZone = 'elevated';
    } else {
      phase = 'confirmed_window';
      reactionZone = 'optimal';
    }
  } else {
    phase = 'passive_catalog';
    reactionZone = 'waiting';
  }

  const quotesRevalidated = (phase === 'confirmed_window' || phase === 'estimated_window') && reactionZone !== 'expired';
  const copy = buildFreshnessCopy({
    phase,
    reactionZone,
    passiveAgeSec,
    confirmedAgeSec,
    candidateTtlSec,
    softSec,
    hardSec,
    effectiveHardSec,
    guaranteeVerified,
  });

  return {
    phase,
    reactionZone,
    tone: copy.tone,
    badge: copy.badge,
    banner: copy.banner,
    passiveAgeSec,
    confirmedAgeSec,
    effectiveHardSec,
    effectiveUntil: (isConfirmed || isEstimated || isExplicitExpired) ? validUntil : null,
    quotesRevalidated,
    quotes_revalidated: quotesRevalidated,
    legs: legsOut,
  };
}

function compactFreshnessText(info, policy) {
  const pAge = info.passiveAgeSec != null ? formatAgeSk(info.passiveAgeSec) : null;
  const cAge = info.confirmedAgeSec != null ? formatAgeSk(info.confirmedAgeSec) : null;
  const hardRaw = toNum(info.effectiveHardSec ?? policy?.latency_warn_hard_sec);
  const hardInt = hardRaw != null && hardRaw > 0 ? roundHalfUp(hardRaw) : 15;
  switch (info.phase) {
    case 'passive_catalog':
      return pAge ? `Čaká na potvrdenie · ${pAge}` : 'Čaká na potvrdenie';
    case 'revalidation_pending':
      return 'Overuje sa…';
    case 'confirmed_window':
      if (info.reactionZone === 'elevated') return cAge ? `Potvrdené ${cAge} · pomalšie` : 'Potvrdené · pomalšie';
      return cAge ? `Potvrdené ${cAge}` : 'Potvrdené';
    case 'estimated_window':
      return cAge ? `Odhad ${cAge} · bez garancie` : 'Odhad · bez garancie';
    case 'expired':
      return info.confirmedAgeSec != null && info.confirmedAgeSec <= hardInt
        ? `Vypršalo (${formatAgeSk(info.confirmedAgeSec)})`
        : `Vypršalo (> ${hardInt} s)`;
    case 'invalidated':
      return 'Neplatné';
    case 'live':
      return 'LIVE';
    default:
      return info.badge;
  }
}

export function renderFreshnessBadge(row, policy = null, nowSec = Date.now() / 1000, { compact = false } = {}) {
  const info = classifyFreshness(row, policy, nowSec);
  const label = compact ? compactFreshnessText(info, policy) : info.badge;
  const badgeEl = h(
    'span',
    {
      class: `p-pill p-tone-${info.tone} p-arb-freshness${compact ? ' p-pill-sm' : ''}`,
      title: info.badge,
      dataset: { freshnessPhase: info.phase, reactionZone: info.reactionZone },
    },
    h('i', { class: 'p-dot', 'aria-hidden': 'true' }),
    h('span', label),
  );
  const bannerEl = info.banner
    ? h(
        'div',
        {
          class: `p-arb-banner p-tone-${info.tone}`,
          role: info.tone === 'bad' ? 'alert' : 'status',
          dataset: { freshnessPhase: info.phase, reactionZone: info.reactionZone },
        },
        ico(info.tone === 'bad' ? 'warn' : 'info', { size: 15 }),
        h('span', info.banner),
      )
    : null;
  return { badgeEl, bannerEl, info };
}

// =========================================================================
// 2. Storno Leg Order
// =========================================================================

function formatStornoShortLabel(order, { online, minutes, jurisdictionBlocked }) {
  if (jurisdictionBlocked) {
    return order === 1 ? 'Nepodávať zo SR (bez storna)' : `${order}. nepodávať zo SR`;
  }
  if (order === 1) {
    if (online === 'verified') {
      if (isFiniteNum(minutes) && minutes > 0) return `1. podať prvú (storno ${Math.round(minutes)}m)`;
      return '1. podať prvú (online storno)';
    }
    return '1. podať (bez online storna)';
  }
  return `${order}. po prijatí`;
}

export function orderLegsForStorno(row) {
  const legs = Array.isArray(row?.legs) ? row.legs : (Array.isArray(row?.rawArb?.legs) ? row.rawArb.legs : []);
  if (!legs.length) return [];

  const backendOrder = row?.feasibility?.technical?.storno_order ?? row?.rawArb?.feasibility?.technical?.storno_order;
  if (Array.isArray(backendOrder) && backendOrder.length === legs.length) {
    const sorted = [...backendOrder].sort((a, b) => (Number(a.order) || 0) - (Number(b.order) || 0));
    return sorted.map((item, pos) => {
      const origIdx = Number.isInteger(item.leg_index) && legs[item.leg_index] ? item.leg_index : pos;
      const leg = legs[origIdx] || legs[pos] || {};
      const bk = canonicalBookmaker(item.bookmaker || leg.bookmaker);
      const rule = STORNO_RULES[bk] || { online: 'unverified', minutes: null, rank: 99, jurisdiction_blocked: false, conditions: 'Neoverené' };
      const online = item.storno_online || rule.online;
      const minutes = item.storno_minutes !== undefined ? item.storno_minutes : rule.minutes;
      const jurisdictionBlocked = Boolean(item.jurisdiction_blocked ?? rule.jurisdiction_blocked ?? (bk === 'Stake'));
      const order = Number(item.order) || (pos + 1);
      return {
        order,
        legIndex: origIdx,
        bookmaker: bk,
        bookName: bookInfo(bk).name,
        outcome: item.outcome ?? leg.outcome ?? null,
        price: toNum(item.price ?? leg.price),
        stornoOnline: online,
        stornoMinutes: toNum(minutes),
        stornoRank: Number.isFinite(Number(item.storno_rank)) ? Number(item.storno_rank) : rule.rank,
        jurisdictionBlocked,
        conditions: item.storno_conditions || rule.conditions,
        shortLabel: formatStornoShortLabel(order, { online, minutes: toNum(minutes), jurisdictionBlocked }),
        instruction: item.instruction || formatStornoShortLabel(order, { online, minutes: toNum(minutes), jurisdictionBlocked }),
        leg,
      };
    });
  }

  if (typeof globalThis.Assisted?.ordered === 'function') {
    const prepared = legs.map((l, idx) => ({ ...l, bookmaker: canonicalBookmaker(l.bookmaker), _origIdx: idx }));
    const ordered = globalThis.Assisted.ordered(prepared);
    return ordered.map((item, pos) => {
      const origIdx = Number.isInteger(item._origIdx) ? item._origIdx : (Number.isInteger(item.index) ? item.index : pos);
      const leg = legs[origIdx] || item;
      const bk = canonicalBookmaker(item.bookmaker || leg.bookmaker);
      const fallbackRule = STORNO_RULES[bk] || { online: 'unverified', minutes: null, rank: 99, jurisdiction_blocked: false, conditions: 'Neoverené' };
      const rule = item.rule || fallbackRule;
      const online = rule.online || fallbackRule.online;
      const minutes = rule.minutes !== undefined ? rule.minutes : fallbackRule.minutes;
      const jurisdictionBlocked = Boolean(fallbackRule.jurisdiction_blocked || bk === 'Stake');
      const order = Number(item.order) || (pos + 1);
      return {
        order,
        legIndex: origIdx,
        bookmaker: bk,
        bookName: bookInfo(bk).name,
        outcome: leg.outcome ?? null,
        price: toNum(leg.price),
        stornoOnline: online,
        stornoMinutes: toNum(minutes),
        stornoRank: Number.isFinite(Number(rule.rank)) ? Number(rule.rank) : fallbackRule.rank,
        jurisdictionBlocked,
        conditions: item.storno || rule.conditions || fallbackRule.conditions,
        shortLabel: formatStornoShortLabel(order, { online, minutes: toNum(minutes), jurisdictionBlocked }),
        instruction: item.instruction || formatStornoShortLabel(order, { online, minutes: toNum(minutes), jurisdictionBlocked }),
        leg,
      };
    });
  }

  return legs
    .map((leg, origIdx) => {
      const bk = canonicalBookmaker(leg?.bookmaker);
      const rule = STORNO_RULES[bk] || { online: 'unverified', minutes: null, rank: 99, jurisdiction_blocked: false, conditions: 'Neoverené' };
      return { leg, origIdx, bk, rule };
    })
    .sort((a, b) => (a.rule.rank - b.rule.rank) || a.bk.localeCompare(b.bk) || (a.origIdx - b.origIdx))
    .map(({ leg, origIdx, bk, rule }, pos) => {
      const order = pos + 1;
      const jurisdictionBlocked = Boolean(rule.jurisdiction_blocked || bk === 'Stake');
      const shortLabel = formatStornoShortLabel(order, {
        online: rule.online,
        minutes: rule.minutes,
        jurisdictionBlocked,
      });
      return {
        order,
        legIndex: origIdx,
        bookmaker: bk,
        bookName: bookInfo(bk).name,
        outcome: leg.outcome ?? null,
        price: toNum(leg.price),
        stornoOnline: rule.online,
        stornoMinutes: rule.minutes,
        stornoRank: rule.rank,
        jurisdictionBlocked,
        conditions: rule.conditions,
        shortLabel,
        instruction: shortLabel,
        leg,
      };
    });
}

function toneForStornoEntry(entry) {
  if (entry.jurisdictionBlocked) return 'bad';
  if (entry.order === 1) return entry.stornoOnline === 'verified' ? 'ok' : 'warn';
  return 'neutral';
}

export function renderStornoOrderStrip(row) {
  const ordered = orderLegsForStorno(row);
  if (ordered.length < 2) return null;

  const hasBlocked = ordered.some((x) => x.jurisdictionBlocked);
  const noOnlineFirst = ordered[0].stornoOnline !== 'verified';
  const stripTone = hasBlocked ? 'bad' : (noOnlineFirst ? 'warn' : 'ok');

  const steps = [];
  ordered.forEach((entry, idx) => {
    if (idx > 0) {
      steps.push(h('span', { class: 'p-arb-storno-arrow', 'aria-hidden': 'true' }, '→'));
    }
    steps.push(
      h(
        'span',
        {
          class: `p-pill p-tone-${toneForStornoEntry(entry)} p-arb-storno-step`,
          title: `${entry.bookName}: ${entry.conditions}`,
          dataset: { stornoOrder: String(entry.order), legIndex: String(entry.legIndex), bookmaker: entry.bookmaker },
        },
        h('strong', entry.bookName),
        h('span', entry.shortLabel),
      ),
    );
  });

  return h(
    'div',
    {
      class: `p-arb-storno-strip p-tone-${stripTone}`,
      dataset: { stornoStrip: '1' },
      'aria-label': 'Odporúčané poradie podania podľa storna',
    },
    steps,
  );
}

export function legStornoTag(row, legIndex) {
  const ordered = orderLegsForStorno(row);
  const entry = ordered.find((item) => item.legIndex === legIndex);
  if (!entry) return null;
  return h(
    'span',
    {
      class: `p-pill p-pill-sm p-tone-${toneForStornoEntry(entry)} p-arb-leg-storno`,
      title: entry.conditions,
      dataset: { stornoOrder: String(entry.order), legIndex: String(entry.legIndex) },
    },
    entry.shortLabel,
  );
}

// =========================================================================
// 3. Two-Tier Settlement & Return Badge
// =========================================================================

export function classifySettlement(row) {
  const src = row?.rawArb || row || {};
  const tiers = row?.settlement_tiers ?? src.settlement_tiers ?? null;
  const settlement = row?.settlement ?? src.settlement ?? null;
  const settlementStatus = row?.settlement_status ?? src.settlement_status ?? null;
  const warnReason = row?.settlement_warning_reason ?? src.settlement_warning_reason ?? '';

  const completed = tiers?.completed ?? (settlement === 'incompatible' || settlementStatus === 'incompatible'
    ? 'incompatible'
    : (settlement === 'verified' || settlementStatus === 'compatible' ? 'verified' : 'unverified'));
  const postponement = tiers?.postponement ?? (settlement === 'verified' ? 'verified' : 'unverified');

  if (settlement === 'incompatible' || settlementStatus === 'incompatible' || completed === 'incompatible') {
    return {
      status: 'incompatible',
      tone: 'bad',
      label: 'Nekompatibilné vyhodnotenie',
      tooltip: warnReason || 'Stávkovky majú nekompatibilné pravidlá vyhodnotenia — túto dvojicu nepodávajte.',
      completed: 'incompatible',
      postponement,
    };
  }

  if (postponement === 'different') {
    const legBooks = (row?.legs || src.legs || []).map((l) => canonicalBookmaker(l?.bookmaker)).filter(Boolean);
    const legWindows = [...new Set(legBooks.map((b) => POSTPONEMENT_WINDOWS[b]).filter(Boolean))];
    const pairHint = legWindows.length ? `Tento pár: ${legWindows.join(' vs. ')}. ` : '';
    const completedHint = completed === 'verified' ? 'Riadne dohranie je zhodné. ' : '';
    return {
      status: 'postponement_different',
      tone: 'warn',
      label: 'Odloženie: odlišné pravidlá',
      tooltip: `${completedHint}${pairHint}Lehoty pri odložení: ${POSTPONEMENT_SUMMARY}.${warnReason ? ` (${warnReason})` : ''}`,
      completed,
      postponement: 'different',
    };
  }

  if (tiers) {
    if (completed === 'verified' && postponement === 'verified') {
      return {
        status: 'verified',
        tone: 'ok',
        label: 'Pravidlá overené',
        tooltip: 'Pravidlá riadneho dohrania aj odloženia zápasu sú overené a zhodné.',
        completed: 'verified',
        postponement: 'verified',
      };
    }
    return {
      status: 'unverified',
      tone: 'neutral',
      label: 'Pravidlá neoverené',
      tooltip: completed === 'verified'
        ? `Riadne dohranie je overené, pravidlá pri odložení zatiaľ nie sú overené (${POSTPONEMENT_SUMMARY}).`
        : (warnReason || 'Pravidlá vyhodnotenia zatiaľ nie sú plne overené — pred podaním skontrolujte herné plány.'),
      completed,
      postponement,
    };
  }

  if (settlement === 'verified') {
    return {
      status: 'verified',
      tone: 'ok',
      label: 'Pravidlá overené',
      tooltip: 'Pravidlá vyhodnotenia sú overené.',
      completed: 'verified',
      postponement: 'verified',
    };
  }

  return {
    status: 'unverified',
    tone: 'neutral',
    label: 'Pravidlá neoverené',
    tooltip: warnReason || 'Pravidlá vyhodnotenia zatiaľ nie sú plne overené — pred podaním skontrolujte herné plány.',
    completed,
    postponement,
  };
}

export function renderSettlementBadge(row, { compact = false } = {}) {
  const info = classifySettlement(row);
  const iconName = info.tone === 'ok' ? 'shield' : info.tone === 'neutral' ? 'info' : 'warn';
  return h(
    'span',
    {
      class: `p-pill p-tone-${info.tone} p-arb-settlement${compact ? ' p-pill-sm' : ''}`,
      title: info.tooltip,
      dataset: { settlementStatus: info.status },
    },
    ico(iconName, { size: compact ? 12 : 13 }),
    h('span', info.label),
  );
}

export function getReturnCount(row) {
  if (!row || typeof row !== 'object') return 0;
  const r = row.return_info ?? row.rawArb?.return_info ?? null;
  const retRaw = toNum(r?.return_count ?? row.return_count ?? row.rawArb?.return_count);
  const occRaw = toNum(r?.occurrence_count ?? row.episode_count ?? row.episodes_total ?? row.rawArb?.episode_count);
  const isReturning = r?.is_returning ?? row.is_returning ?? row.rawArb?.is_returning;

  let count = 0;
  if (retRaw !== null) count = Math.max(0, Math.floor(retRaw));
  else if (occRaw !== null) count = Math.max(0, Math.floor(occRaw) - 1);

  if (isReturning === true) return Math.max(1, count);
  if (isReturning === false && count === 0) return 0;
  return count;
}

export function renderReturnBadge(row, { compact = false } = {}) {
  const count = getReturnCount(row);
  if (count <= 0) return null;

  const r = row?.return_info ?? row?.rawArb?.return_info ?? null;
  const peakRoi = toNum(r?.peak_roi_pct ?? row?.peak_roi_pct ?? row?.best_profit);
  const firstAgo = toNum(r?.first_seen_ago_sec);
  const verOcc = toNum(r?.verified_occurrence_count);

  const tipParts = [`Návrat č. ${count}`];
  if (firstAgo !== null) tipParts.push(`prvýkrát pred ${formatAgeSk(firstAgo)}`);
  if (peakRoi !== null) tipParts.push(`najlepšie ROI ${fmt.pct(peakRoi)}`);
  if (verOcc !== null) tipParts.push(`overených výskytov: ${Math.round(verOcc)}`);

  const label = !compact && peakRoi !== null
    ? `Návrat č. ${count} · max ${fmt.pct(peakRoi)}`
    : `Návrat č. ${count}`;

  return h(
    'span',
    {
      class: `p-pill p-tone-info p-arb-return${compact ? ' p-pill-sm' : ''}`,
      title: tipParts.join(' · '),
      dataset: { returnCount: String(count) },
    },
    ico('refresh', { size: compact ? 11 : 12 }),
    h('span', label),
  );
}

// =========================================================================
// 4. Live /api/arb Normalization & 2-Leg / Actionable Filters
// =========================================================================

function matchAllocationLeg(allocLegs, leg, idx) {
  if (!Array.isArray(allocLegs) || !allocLegs.length) return null;
  const bk = canonicalBookmaker(leg.bookmaker);
  return allocLegs.find((al) =>
    al && canonicalBookmaker(al.bookmaker) === bk
    && (!leg.selection_id || !al.selection_id || al.selection_id === leg.selection_id)
    && (!leg.outcome || !al.outcome || al.outcome === leg.outcome)
  ) || (allocLegs[idx] && canonicalBookmaker(allocLegs[idx].bookmaker) === bk ? allocLegs[idx] : null);
}

function sanitizeDeepLink(leg, book) {
  const dl = leg?.deep_link;
  if (!dl || typeof dl !== 'object') return null;
  if (dl.schema && dl.schema !== 'surebet-deeplink/1') return null;
  if (Array.isArray(dl.limitations) && dl.limitations.includes('unverified_or_not_actionable')) return null;

  const caps = dl.capabilities && typeof dl.capabilities === 'object' ? { ...dl.capabilities } : null;
  let eventUrl = dl.event_url ?? null;
  if (caps && caps.event_link !== true) {
    eventUrl = null;
  } else if (eventUrl !== null && !validEventUrl(eventUrl, book)) {
    eventUrl = null;
  }

  return {
    ...dl,
    bookmaker: canonicalBookmaker(dl.bookmaker || leg.bookmaker),
    event_url: eventUrl,
    capabilities: caps,
    limitations: Array.isArray(dl.limitations) ? dl.limitations.filter((x) => typeof x === 'string') : [],
  };
}

function effectiveValidUntil(row) {
  if (!row || typeof row !== 'object') return null;
  const quoteCands = [
    toNum(row.actionable_window?.valid_until),
    toNum(row.feasibility?.verification?.valid_until),
    row.actionable === true ? toNum(row.actionable_until) : null,
  ].filter((v) => v !== null);
  let vu = quoteCands.length ? Math.min(...quoteCands) : null;
  const idUntil = toNum(row.identity_valid_until);
  if (vu !== null && idUntil !== null) vu = Math.min(vu, idUntil);
  return vu;
}

function normalizeOneArb(opp, sourceBucket, nowSec, running) {
  if (!opp || typeof opp !== 'object') return null;
  if (opp.live === true || opp.event?.live === true) return null;
  if (!Array.isArray(opp.legs) || opp.legs.length < 2) return null;

  const ev = opp.event && typeof opp.event === 'object' ? opp.event : {};
  const sport = ev.sport || opp.sport || 'other';
  const league = ev.league || opp.league || '';
  const home = ev.home || opp.home || '';
  const away = ev.away || opp.away || '';
  const start = parseEpoch(ev.start ?? opp.start) ?? (nowSec + 3600);
  const canonicalMarket = typeof opp.canonical_market === 'string' && opp.canonical_market
    ? opp.canonical_market
    : (typeof opp.market === 'string' ? opp.market : '');
  const allocLegs = opp.allocation?.legs || opp.preliminary_allocation?.legs || null;

  const legs = [];
  for (let i = 0; i < opp.legs.length; i += 1) {
    const rawLeg = opp.legs[i];
    if (!rawLeg || typeof rawLeg !== 'object') return null;
    const book = bookKey(rawLeg.bookmaker);
    const price = toNum(rawLeg.price);
    if (!book || price === null || price <= 1) return null;

    const bk = canonicalBookmaker(rawLeg.bookmaker);
    const allocLeg = matchAllocationLeg(allocLegs, rawLeg, i);
    const stake = toNum(rawLeg.stake) ?? toNum(allocLeg?.stake);
    const updated = toNum(rawLeg.updated);
    const confirmedAt = toNum(rawLeg.confirmed_at);
    const nativeStart = parseEpoch(rawLeg.native_start ?? rawLeg.native_event?.start_at ?? rawLeg.start_at);
    const nativeComp = rawLeg.native_competition ?? rawLeg.native_event?.competition ?? rawLeg.competition ?? null;

    legs.push({
      ...rawLeg,
      bookmaker: bk,
      book,
      family: book,
      price,
      stake,
      updated,
      confirmed_at: confirmedAt,
      quote_updated_at: toNum(rawLeg.quote_updated_at) ?? updated,
      quote_age_sec: toNum(rawLeg.quote_age_sec),
      expires: toNum(rawLeg.expires),
      event_name: typeof rawLeg.event_name === 'string' && rawLeg.event_name ? rawLeg.event_name : null,
      market_name: typeof rawLeg.market_name === 'string' && rawLeg.market_name ? rawLeg.market_name : null,
      selection_name: (typeof rawLeg.selection_name === 'string' && rawLeg.selection_name)
        ? rawLeg.selection_name
        : (selectionLabel(rawLeg.outcome, canonicalMarket) ?? rawLeg.outcome ?? null),
      native_start: nativeStart,
      native_competition: typeof nativeComp === 'string' && nativeComp ? nativeComp : null,
      deep_link: sanitizeDeepLink(rawLeg, book),
    });
  }

  const profit = toNum(opp.profit);
  const firstSeen = toNum(opp.first_seen) ?? toNum(opp.detected_at) ?? nowSec;
  const activeSince = toNum(opp.active_since) ?? firstSeen;
  const state = typeof opp.state === 'string' && opp.state ? opp.state : (sourceBucket === 'pending' ? 'pending' : 'active');

  const vu = effectiveValidUntil(opp);
  const legExpires = legs.map((l) => l.expires).filter((v) => v !== null);
  const oldestUpdated = legs.map((l) => l.updated).filter((v) => v !== null);
  const passiveFallbackDeadline = oldestUpdated.length
    ? Math.min(...oldestUpdated) + (toNum(opp.freshness?.candidate_ttl_sec ?? opp.feasibility?.verification?.candidate_ttl_sec) ?? 300)
    : nowSec + 300;
  const explicitDeadlines = [
    vu,
    toNum(opp.expires_at),
    ...legExpires,
    start,
  ].filter((v) => v !== null);
  const deadline = vu !== null || toNum(opp.expires_at) !== null || legExpires.length
    ? Math.min(...explicitDeadlines)
    : Math.min(start, passiveFallbackDeadline);

  const key = typeof opp.key === 'string' && opp.key
    ? opp.key
    : `${sport}:${home}:${away}:${canonicalMarket}:${legs.map((l) => `${l.bookmaker}:${l.selection_id || l.outcome}`).join('|')}`;

  return {
    key,
    profit: profit ?? 0,
    market: canonicalMarket,
    label: opp.label || opp.market || legs[0]?.market_name || '',
    payout_basis: opp.payout_basis ?? null,
    event: {
      sport,
      league,
      home,
      away,
      start,
      live: false,
      score: ev.score ?? opp.score ?? null,
      clock: ev.clock ?? opp.clock ?? null,
    },
    legs,
    first_seen: firstSeen,
    active_since: activeSince,
    live: false,
    ended: null,
    state,
    sourceBucket,
    running,
    rawArb: opp,
    freshness: opp.freshness ?? null,
    freshness_phase: opp.freshness_phase ?? opp.freshness?.phase ?? null,
    passive_age_sec: toNum(opp.passive_age_sec ?? opp.freshness?.passive_age_sec),
    confirmed_age_sec: toNum(opp.confirmed_age_sec ?? opp.freshness?.confirmed_age_sec),
    feasibility: opp.feasibility ?? null,
    revalidation: opp.revalidation ?? null,
    actionable_window: opp.actionable_window ?? null,
    settlement_tiers: opp.settlement_tiers ?? null,
    settlement: opp.settlement ?? null,
    settlement_status: opp.settlement_status ?? null,
    settlement_warning: opp.settlement_warning ?? null,
    settlement_warning_reason: opp.settlement_warning_reason ?? null,
    return_info: opp.return_info ?? null,
    realizable: typeof opp.realizable === 'boolean'
      ? opp.realizable
      : (typeof opp.feasibility?.realizable === 'boolean' ? opp.feasibility.realizable : null),
    actionable: opp.actionable === true,
    actionable_until: toNum(opp.actionable_until),
    identity_verified: opp.identity_verified === true,
    identity_valid_until: toNum(opp.identity_valid_until),
    confirmed_at: toNum(opp.confirmed_at),
    deadline,
  };
}

export function normalizeArbPayload(arbData, nowSec = Date.now() / 1000) {
  if (!arbData || typeof arbData !== 'object') return [];
  const now = toNum(nowSec) ?? toNum(arbData.now) ?? (Date.now() / 1000);
  const running = arbData.running !== false;
  const seen = new Set();
  const rows = [];

  for (const [bucket, list] of [['opportunities', arbData.opportunities], ['pending', arbData.pending]]) {
    if (!Array.isArray(list)) continue;
    for (const opp of list) {
      const row = normalizeOneArb(opp, bucket, now, running);
      if (!row || seen.has(row.key)) continue;
      seen.add(row.key);
      rows.push(row);
    }
  }
  return rows;
}

function hasJurisdictionBlockedLeg(row) {
  const legs = Array.isArray(row?.legs) ? row.legs : [];
  if (legs.some((l) => l?.jurisdiction_blocked === true || bookKey(l?.bookmaker) === 'stake')) return true;
  const stornoOrder = row?.feasibility?.technical?.storno_order ?? row?.rawArb?.feasibility?.technical?.storno_order;
  if (Array.isArray(stornoOrder) && stornoOrder.some((s) => s?.jurisdiction_blocked === true)) return true;
  return false;
}

export function filterArbRows(rows, { twoLegOnly = false, realizableOnly = false } = {}, nowSec = Date.now() / 1000) {
  if (!Array.isArray(rows)) return [];
  const now = toNum(nowSec) ?? (Date.now() / 1000);

  return rows.filter((row) => {
    if (!row || !Array.isArray(row.legs) || row.legs.length < 2) return false;
    if (twoLegOnly && row.legs.length > 2) return false;
    if (!realizableOnly) return true;

    if (row.live === true || row.event?.live === true) return false;
    if (row.ended) return false;
    if (row.running === false) return false;
    if (row.state && row.state !== 'active') return false;
    if (row.realizable === false || row.feasibility?.realizable === false) return false;
    if (row.feasibility?.technical?.valid === false) return false;
    if (row.settlement === 'incompatible' || row.settlement_status === 'incompatible') return false;
    if (hasJurisdictionBlockedLeg(row)) return false;

    const phase = row.freshness?.phase ?? row.freshness_phase ?? row.revalidation?.status;
    if (phase === 'expired' || phase === 'invalidated' || phase === 'live') return false;
    if (row.feasibility?.verification?.freshness_status === 'expired' || row.feasibility?.verification?.freshness_status === 'invalidated') {
      return false;
    }

    const deadline = toNum(row.deadline);
    if (deadline !== null && deadline <= now) return false;
    const vu = effectiveValidUntil(row);
    if (vu !== null && vu <= now) return false;
    const start = toNum(row.event?.start);
    if (start !== null && start <= now) return false;
    if (row.realizable == null && row.actionable === false) return false;

    return true;
  });
}

// =========================================================================
// 5. Unified Quick Prefill (7/7 Bookmakers) + Passive Helper Status
// =========================================================================

export function buildPairLegs(row) {
  const legs = Array.isArray(row?.legs) ? row.legs : (Array.isArray(row?.rawArb?.legs) ? row.rawArb.legs : []);
  return legs.map((x) => {
    const bk = canonicalBookmaker(x?.bookmaker);
    const nativeStart = parseEpoch(x?.native_start ?? x?.native_event?.start_at ?? x?.start_at);
    const nativeComp = x?.native_competition ?? x?.native_event?.competition ?? x?.competition ?? null;
    return [
      bk,
      x?.source ?? null,
      x?.fixture ?? null,
      x?.market_id ?? null,
      x?.selection_id ?? null,
      x?.outcome ?? null,
      toNum(x?.price),
      x?.event_name ?? null,
      x?.market_name ?? null,
      x?.selection_name ?? null,
      nativeStart,
      nativeComp,
    ];
  });
}

function getSafeStorage(customStorage) {
  if (customStorage) return customStorage;
  try {
    return typeof globalThis.localStorage !== 'undefined' ? globalThis.localStorage : null;
  } catch {
    return null;
  }
}

function readBoolPref(storage, key) {
  try {
    return storage?.getItem?.(key) === '1';
  } catch {
    return false;
  }
}

function writeBoolPref(storage, key, val) {
  try {
    storage?.setItem?.(key, val ? '1' : '0');
  } catch { /* ignore private mode / Node */ }
}

export function createHelperController({ fetchJson, postJson, onChange, storage, now } = {}) {
  const store = getSafeStorage(storage);
  const nowFn = typeof now === 'function' ? now : () => Date.now() / 1000;
  const doGet = typeof fetchJson === 'function' ? fetchJson : (path) => api.get(path);
  const doPost = typeof postJson === 'function'
    ? postJson
    : (typeof fetchJson === 'function'
        ? (path, body) => fetchJson(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body })
        : (path, body) => api.post(path, body));

  let stopped = false;
  let pollTimer = null;
  let pollInFlight = false;
  const pills = new Set();

  let statusState = {
    checked: false,
    reachable: false,
    busy: false,
    status: null,
    lastCheckedAt: 0,
  };

  let prefs = {
    allowEmptySlip: readBoolPref(store, EMPTY_SLIP_PREF_KEY),
    prefillStake: readBoolPref(store, STAKE_INPUT_PREF_KEY),
  };

  function bookList(bookOrBooks) {
    if (Array.isArray(bookOrBooks)) return bookOrBooks.map(canonicalBookmaker).filter(Boolean);
    if (typeof bookOrBooks === 'string' && bookOrBooks.trim()) return [canonicalBookmaker(bookOrBooks)];
    return null;
  }

  function supportsCapability(guardField, supportField, bookOrBooks) {
    const st = statusState.status;
    if (!statusState.reachable || !st || st[guardField] !== true) return false;
    const sup = st[supportField];
    if (sup === true) return true;
    if (sup && typeof sup === 'object') {
      const books = bookList(bookOrBooks);
      if (books && books.length) return books.every((bk) => Boolean(sup[bk]));
      return Object.values(sup).some(Boolean);
    }
    return false;
  }

  function canEmptySlip(book) {
    return Boolean(prefs.allowEmptySlip && supportsCapability('empty_slip_guard', 'profile_empty_slip_click_supported', book));
  }

  function canStakePrefill(book) {
    return Boolean(prefs.prefillStake && supportsCapability('stake_input_guard', 'stake_input_prefill_supported', book));
  }

  function getStatus() {
    return {
      ...statusState,
      status: statusState.status ? { ...statusState.status } : null,
    };
  }

  function getPrefs() {
    return { ...prefs };
  }

  function notify() {
    paintPills();
    try {
      onChange?.(getStatus(), getPrefs());
    } catch { /* caller callback isolation */ }
  }

  function setPrefs(patch = {}) {
    if (patch && typeof patch === 'object') {
      if ('allowEmptySlip' in patch) {
        prefs.allowEmptySlip = Boolean(patch.allowEmptySlip);
        writeBoolPref(store, EMPTY_SLIP_PREF_KEY, prefs.allowEmptySlip);
      }
      if ('prefillStake' in patch) {
        prefs.prefillStake = Boolean(patch.prefillStake);
        writeBoolPref(store, STAKE_INPUT_PREF_KEY, prefs.prefillStake);
      }
    }
    notify();
    return getPrefs();
  }

  function scheduleNext() {
    if (stopped) return;
    clearTimeout(pollTimer);
    const delay = statusState.reachable ? HELPER_POLL_ONLINE_MS : HELPER_POLL_OFFLINE_MS;
    pollTimer = setTimeout(() => { poll(); }, delay);
    pollTimer?.unref?.();
  }

  async function poll({ schedule = true } = {}) {
    if (pollInFlight) return getStatus();
    pollInFlight = true;
    stopped = false;
    try {
      const data = await doGet('/api/helper/status');
      const reachable = Boolean(
        data && typeof data === 'object'
        && data.reachable !== false
        && data.ok !== false
        && data.status !== 'offline'
      );
      statusState = {
        checked: true,
        reachable,
        busy: Boolean(reachable && (data.busy || data.state === 'busy')),
        status: data && typeof data === 'object' ? data : { ok: false, reachable: false, status: 'offline' },
        lastCheckedAt: nowFn(),
      };
    } catch {
      statusState = {
        checked: true,
        reachable: false,
        busy: false,
        status: { ok: false, reachable: false, status: 'offline' },
        lastCheckedAt: nowFn(),
      };
    } finally {
      pollInFlight = false;
    }
    notify();
    if (schedule) scheduleNext();
    return getStatus();
  }

  function stop() {
    stopped = true;
    clearTimeout(pollTimer);
    pollTimer = null;
  }

  function resolveUntil(row) {
    const cands = [
      effectiveValidUntil(row),
      toNum(row?.deadline),
      toNum(row?.event?.start),
    ].filter((v) => v !== null);
    return cands.length ? Math.min(...cands) : null;
  }

  async function prefillPair(row) {
    if (!row || !Array.isArray(row.legs) || row.legs.length < 2) {
      return { ok: false, error: 'invalid_row', message: 'Chýbajú nohy arbitráže.' };
    }
    const until = resolveUntil(row);
    if (until === null || until <= nowFn()) {
      return { ok: false, error: 'confirmation_expired', message: 'Platnosť potvrdenia vypršala — najprv znova overte kurzy.' };
    }
    const legs = buildPairLegs(row);
    const books = legs.map((l) => l[0]).filter(Boolean);
    const payload = {
      mode: 'MANUAL',
      key: row.key,
      episode: row.active_since ?? row.first_seen ?? null,
      until,
      legs,
      allow_profile_empty_slip_click: canEmptySlip(books),
    };
    if (canStakePrefill(books)) {
      payload.prefill_stake_input = true;
    }
    try {
      const data = await doPost('/api/helper/hud-pair', payload);
      return { ok: data?.ok !== false, data, message: data?.message || 'Okná pomocníka pripravené na kontrolu.' };
    } catch (err) {
      const body = err?.body;
      return {
        ok: false,
        error: body?.error || 'helper_unreachable',
        message: body?.message || 'Lokálny pomocník nie je dostupný (spustite tools/prefill.py).',
      };
    }
  }

  async function prefillLeg(row, legIdx) {
    const legs = buildPairLegs(row);
    if (!Number.isInteger(legIdx) || legIdx < 0 || legIdx >= legs.length) {
      return { ok: false, error: 'invalid_leg', message: 'Neplatný výber nohy.' };
    }
    const until = resolveUntil(row);
    if (until === null || until <= nowFn()) {
      return { ok: false, error: 'confirmation_expired', message: 'Platnosť potvrdenia vypršala — najprv znova overte kurzy.' };
    }
    const book = legs[legIdx][0];
    const payload = {
      key: row.key,
      episode: row.active_since ?? row.first_seen ?? null,
      index: legIdx,
      until,
      legs,
      allow_profile_empty_slip_click: canEmptySlip(book),
    };
    if (canStakePrefill(book)) {
      payload.prefill_stake_input = true;
    }
    try {
      const data = await doPost('/api/helper/hud', payload);
      return { ok: data?.ok !== false, data, message: data?.message || `Noha ${bookInfo(book).name} pripravená na kontrolu.` };
    } catch (err) {
      const body = err?.body;
      return {
        ok: false,
        error: body?.error || 'helper_unreachable',
        message: body?.message || 'Lokálny pomocník nie je dostupný (spustite tools/prefill.py).',
      };
    }
  }

  function pillPresentation() {
    const st = statusState.status || {};
    if (!statusState.checked) {
      return { tone: 'neutral', text: 'Pomocník…', title: 'Pasívna kontrola lokálneho pomocníka.' };
    }
    if (!statusState.reachable) {
      return {
        tone: 'neutral',
        text: 'Pomocník offline',
        title: 'Lokálny pomocník (127.0.0.1:18791) nie je spustený. Kliknutím znova skontrolujete.',
      };
    }
    const ver = st.version ? `v${st.version}` : 'aktívny';
    if (st.chrome_ready === false) {
      return { tone: 'bad', text: `Pomocník ${ver} · Chrome`, title: 'Lokálny pomocník hlási nepripravený Chrome.' };
    }
    if (statusState.busy) {
      return { tone: 'warn', text: `Pomocník ${ver} · pracuje`, title: 'Lokálny pomocník práve pripravuje tiket.' };
    }
    const guestCnt = Number(st.open_guest_windows || 0);
    if (st.open_guest_window_warning || guestCnt > 0) {
      return {
        tone: 'warn',
        text: `Pomocník ${ver} · okná: ${guestCnt}`,
        title: `Otvorené hosťovské okná: ${guestCnt}. Pred ďalším pokusom ich skontrolujte.`,
      };
    }
    return {
      tone: 'ok',
      text: `Pomocník ${ver}`,
      title: 'Lokálny pomocník je pripravený (len príprava tiketu, bez automatického podávania).',
    };
  }

  function applyPill(el) {
    const p = pillPresentation();
    el.className = `p-pill p-tone-${p.tone} p-arb-helper-pill`;
    el.title = p.title;
    el.dataset.helperState = !statusState.checked ? 'checking' : (statusState.reachable ? 'online' : 'offline');
    render(el, h('i', { class: 'p-dot', 'aria-hidden': 'true' }), h('span', p.text));
  }

  function paintPills() {
    for (const el of pills) {
      if (el.isConnected === false && pills.size > 8) {
        pills.delete(el);
        continue;
      }
      applyPill(el);
    }
  }

  function renderStatusPill() {
    const el = h('button', {
      type: 'button',
      class: 'p-pill p-tone-neutral p-arb-helper-pill',
      'aria-label': 'Stav lokálneho pomocníka',
      onclick: () => { poll({ schedule: !stopped }); },
    });
    applyPill(el);
    pills.add(el);
    return el;
  }

  return {
    poll,
    stop,
    getStatus,
    getPrefs,
    setPrefs,
    canEmptySlip,
    canStakePrefill,
    supportsEmptySlip: (book) => supportsCapability('empty_slip_guard', 'profile_empty_slip_click_supported', book),
    supportsStakePrefill: (book) => supportsCapability('stake_input_guard', 'stake_input_prefill_supported', book),
    prefillPair,
    prefillLeg,
    renderStatusPill,
  };
}

// =========================================================================
// 6. Quick Inline Execution Policy Panel & Compact Toolbar/Detail Renderers
// =========================================================================

const BASE_EXECUTION_DEFAULTS = Object.freeze({
  leg_limit: DEFAULT_POLICY.leg_limit,
  daily_limit: DEFAULT_POLICY.daily_limit,
  daily_cap: 0,
  start: DEFAULT_POLICY.start,
  end: DEFAULT_POLICY.end,
  spacing: 0,
  two_only: DEFAULT_POLICY.two_only,
});

export function createPolicyController({ fetchJson, postJson, onSaved, helper } = {}) {
  const doGet = typeof fetchJson === 'function' ? fetchJson : (path) => api.get(path);
  const doPost = typeof postJson === 'function' ? postJson : (path, body) => api.post(path, body);

  let stake = DEFAULT_POLICY.stake;
  let execution = { ...BASE_EXECUTION_DEFAULTS };
  let presetsData = null;
  let saving = false;
  const panels = new Set();

  function getPolicy() {
    return { ...BASE_EXECUTION_DEFAULTS, ...execution, stake };
  }

  function syncFromArb(arbData) {
    if (!arbData || typeof arbData !== 'object') return getPolicy();
    const incomingStake = toNum(arbData.params?.stake ?? arbData.config?.stake ?? arbData.execution?.stake);
    if (incomingStake !== null && incomingStake >= 1) {
      stake = round2(incomingStake);
    }
    if (arbData.execution && typeof arbData.execution === 'object') {
      const { stake: _ignoredStake, ...rest } = arbData.execution;
      execution = { ...BASE_EXECUTION_DEFAULTS, ...execution, ...rest };
    }
    syncPanels();
    return getPolicy();
  }

  async function loadPresets() {
    try {
      const data = await doGet('/api/execution-policy/presets');
      if (data && typeof data === 'object') {
        presetsData = data;
        syncPanels();
        return data;
      }
    } catch { /* Presets are optional enhancement */ }
    return null;
  }

  function buildSavePayload(edits = {}) {
    const nextStake = edits.stake !== undefined ? toNum(edits.stake) : stake;
    if (nextStake === null || nextStake < 1 || nextStake > 1_000_000) {
      throw new Error('Celkový vklad musí byť medzi 1 € a 1 000 000 €.');
    }
    const nextLegLimit = edits.leg_limit !== undefined ? toNum(edits.leg_limit) : toNum(execution.leg_limit);
    if (nextLegLimit === null || nextLegLimit < 0 || nextLegLimit > 1_000_000) {
      throw new Error('Limit na nohu musí byť nezáporné číslo.');
    }
    const nextDailyLimitRaw = edits.daily_limit !== undefined ? toNum(edits.daily_limit) : toNum(execution.daily_limit);
    if (nextDailyLimitRaw === null || !Number.isInteger(nextDailyLimitRaw) || nextDailyLimitRaw < 1 || nextDailyLimitRaw > 10000) {
      throw new Error('Denný limit musí byť celé číslo od 1 do 10 000.');
    }
    const nextStart = String(edits.start !== undefined ? edits.start : execution.start).trim();
    const nextEnd = String(edits.end !== undefined ? edits.end : execution.end).trim();
    if (!TIME_HM_RE.test(nextStart) || !TIME_HM_RE.test(nextEnd)) {
      throw new Error('Aktívne hodiny zadajte vo formáte HH:MM.');
    }
    if (nextStart === nextEnd) {
      throw new Error('Začiatok a koniec aktívnych hodín sa musia líšiť.');
    }

    const { stake: _stripStake, ...preserved } = { ...BASE_EXECUTION_DEFAULTS, ...execution };
    const nextExec = {
      ...preserved,
      leg_limit: round2(nextLegLimit),
      daily_limit: nextDailyLimitRaw,
      start: nextStart,
      end: nextEnd,
    };
    if (typeof edits.two_only === 'boolean') {
      nextExec.two_only = edits.two_only;
    }

    return {
      stake: round2(nextStake),
      execution: nextExec,
    };
  }

  async function save(edits = {}) {
    if (saving) return { ok: false, error: 'saving_in_progress' };
    let payload;
    try {
      payload = buildSavePayload(edits);
    } catch (err) {
      return { ok: false, error: 'validation', message: err.message };
    }

    saving = true;
    try {
      const res = await doPost('/api/arb/start', payload);
      if (res?.ok === false) {
        return { ok: false, error: res.error || 'rejected', message: res.message || res.error || 'Uloženie pravidiel zlyhalo.' };
      }
      stake = payload.stake;
      execution = { ...payload.execution };
      syncPanels();
      onSaved?.(getPolicy(), res);
      return { ok: true, policy: getPolicy(), payload, data: res };
    } catch (err) {
      const msg = err?.body?.error || err?.body?.message || 'Server neprijal aktualizáciu pravidiel.';
      return { ok: false, error: 'request_failed', message: msg };
    } finally {
      saving = false;
    }
  }

  function paintPresetRow(ref) {
    if (!ref.presetsRow) return;
    const list = Array.isArray(presetsData?.presets)
      ? presetsData.presets
      : (presetsData?.presets && typeof presetsData.presets === 'object'
          ? Object.entries(presetsData.presets).map(([id, cfg]) => ({ id, ...cfg }))
          : []);
    if (!list.length) {
      ref.presetsRow.hidden = true;
      render(ref.presetsRow);
      return;
    }
    ref.presetsRow.hidden = false;
    render(
      ref.presetsRow,
      h('span', { class: 'p-arb-section-label' }, 'Profily:'),
      list.map((preset) => {
        const cfg = preset.rules || preset.execution || preset.policy || preset;
        const label = preset.label || preset.name || preset.id || 'Profil';
        return h(
          'button',
          {
            type: 'button',
            class: 'btn sm p-policy-preset',
            onclick: () => {
              if (toNum(cfg.stake) !== null) ref.stake.value = String(cfg.stake);
              if (toNum(cfg.leg_limit) !== null) ref.legLimit.value = String(cfg.leg_limit);
              if (toNum(cfg.daily_limit) !== null) ref.dailyLimit.value = String(cfg.daily_limit);
              if (typeof cfg.start === 'string' && TIME_HM_RE.test(cfg.start)) ref.start.value = cfg.start;
              if (typeof cfg.end === 'string' && TIME_HM_RE.test(cfg.end)) ref.end.value = cfg.end;
            },
          },
          label,
        );
      }),
    );
  }

  function syncPanels() {
    const activeEl = typeof document !== 'undefined' ? document.activeElement : null;
    for (const ref of panels) {
      if (ref.root.isConnected === false && panels.size > 4) {
        panels.delete(ref);
        continue;
      }
      const p = getPolicy();
      if (ref.stake !== activeEl) ref.stake.value = String(p.stake);
      if (ref.legLimit !== activeEl) ref.legLimit.value = String(p.leg_limit);
      if (ref.dailyLimit !== activeEl) ref.dailyLimit.value = String(p.daily_limit);
      if (ref.start !== activeEl) ref.start.value = String(p.start);
      if (ref.end !== activeEl) ref.end.value = String(p.end);
      if (ref.helperCtrl) {
        const hp = ref.helperCtrl.getPrefs();
        ref.emptySlip.checked = hp.allowEmptySlip;
        ref.stakePrefill.checked = hp.prefillStake;
      }
      paintPresetRow(ref);
    }
  }

  function renderPanel({ helper: panelHelper = helper, hidden = true } = {}) {
    const p = getPolicy();
    const helperCtrl = panelHelper || null;
    const hp = helperCtrl ? helperCtrl.getPrefs() : {
      allowEmptySlip: readBoolPref(getSafeStorage(), EMPTY_SLIP_PREF_KEY),
      prefillStake: readBoolPref(getSafeStorage(), STAKE_INPUT_PREF_KEY),
    };

    const stakeInput = h('input', { type: 'number', step: 'any', min: '1', value: String(p.stake), 'aria-label': 'Celkový vklad (€)' });
    const legLimitInput = h('input', { type: 'number', step: 'any', min: '0', value: String(p.leg_limit), 'aria-label': 'Limit na nohu (€)' });
    const dailyLimitInput = h('input', { type: 'number', step: '1', min: '1', value: String(p.daily_limit), 'aria-label': 'Denný limit tiketov' });
    const startInput = h('input', { type: 'time', value: String(p.start), 'aria-label': 'Aktívne od' });
    const endInput = h('input', { type: 'time', value: String(p.end), 'aria-label': 'Aktívne do' });

    const emptySlipChk = h('input', {
      type: 'checkbox',
      checked: hp.allowEmptySlip,
      onchange: () => {
        if (helperCtrl) helperCtrl.setPrefs({ allowEmptySlip: emptySlipChk.checked });
        else writeBoolPref(getSafeStorage(), EMPTY_SLIP_PREF_KEY, emptySlipChk.checked);
      },
    });
    const stakePrefillChk = h('input', {
      type: 'checkbox',
      checked: hp.prefillStake,
      onchange: () => {
        if (helperCtrl) helperCtrl.setPrefs({ prefillStake: stakePrefillChk.checked });
        else writeBoolPref(getSafeStorage(), STAKE_INPUT_PREF_KEY, stakePrefillChk.checked);
      },
    });

    const presetsRow = h('div', { class: 'p-policy-presets', hidden: true });
    const statusLine = h('span', { class: 'p-policy-status', role: 'status', 'aria-live': 'polite' });
    const saveBtn = h('button', { type: 'submit', class: 'btn primary sm p-policy-save' }, 'Uložiť pravidlá');

    const form = h(
      'form',
      {
        class: 'p-policy-panel',
        hidden,
        onsubmit: async (ev) => {
          ev.preventDefault();
          saveBtn.disabled = true;
          statusLine.textContent = 'Ukladám…';
          statusLine.dataset.tone = 'info';
          const res = await save({
            stake: stakeInput.value,
            leg_limit: legLimitInput.value,
            daily_limit: dailyLimitInput.value,
            start: startInput.value,
            end: endInput.value,
          });
          saveBtn.disabled = false;
          if (res.ok) {
            statusLine.textContent = 'Pravidlá uložené.';
            statusLine.dataset.tone = 'ok';
          } else {
            statusLine.textContent = res.message || 'Uloženie zlyhalo.';
            statusLine.dataset.tone = 'bad';
          }
        },
      },
      presetsRow,
      h(
        'div',
        { class: 'p-policy-fields' },
        h('label', { class: 'p-policy-field' }, h('span', 'Vklad (€)'), stakeInput),
        h('label', { class: 'p-policy-field' }, h('span', 'Limit na nohu (€)'), legLimitInput),
        h('label', { class: 'p-policy-field' }, h('span', 'Denný limit'), dailyLimitInput),
        h('label', { class: 'p-policy-field' }, h('span', 'Aktívne od'), startInput),
        h('label', { class: 'p-policy-field' }, h('span', 'Aktívne do'), endInput),
      ),
      h(
        'div',
        { class: 'p-policy-toggles' },
        h(
          'label',
          {
            class: 'p-policy-toggle',
            title: 'Predvolene vypnuté. Klikne iba pri prázdnom tikete, ak to lokálny pomocník podporuje.',
          },
          emptySlipChk,
          h('span', 'Prázdny tiket v profile (opt-in)'),
        ),
        h(
          'label',
          {
            class: 'p-policy-toggle',
            title: 'Predvolene vypnuté. Predvyplní celé eurá bez odoslania tiketu, ak to pomocník podporuje.',
          },
          stakePrefillChk,
          h('span', 'Predvyplnenie vkladu (opt-in)'),
        ),
      ),
      h('div', { class: 'p-policy-actions' }, saveBtn, statusLine),
    );

    const ref = {
      root: form,
      presetsRow,
      stake: stakeInput,
      legLimit: legLimitInput,
      dailyLimit: dailyLimitInput,
      start: startInput,
      end: endInput,
      emptySlip: emptySlipChk,
      stakePrefill: stakePrefillChk,
      helperCtrl,
    };
    panels.add(ref);
    paintPresetRow(ref);
    return form;
  }

  return {
    getPolicy,
    getPresets: () => presetsData,
    syncFromArb,
    loadPresets,
    buildSavePayload,
    save,
    renderPanel,
  };
}

// =========================================================================
// Compact Toolbar / Row / Detail Slot Renderers
// =========================================================================

export function renderArbRowChips(row, policy = null, nowSec = Date.now() / 1000) {
  if (!row || typeof row !== 'object') return null;
  const chips = [];

  if (!row.ended) {
    const { badgeEl } = renderFreshnessBadge(row, policy, nowSec, { compact: true });
    chips.push(badgeEl);

    const settlement = classifySettlement(row);
    if (settlement.tone === 'warn' || settlement.tone === 'bad') {
      chips.push(renderSettlementBadge(row, { compact: true }));
    }
  }

  const returnEl = renderReturnBadge(row, { compact: true });
  if (returnEl) chips.push(returnEl);

  if (!chips.length) return null;
  // Strictly inline <span> wrapper because #list rows in preview.js are <button class="offer">
  return h('span', { class: 'p-arb-chips' }, chips);
}

export function renderArbDetailBlocks(row, { policy = null, helper = null, nowSec = Date.now() / 1000 } = {}) {
  if (!row || typeof row !== 'object') {
    return { summaryBadges: null, stornoBar: null, prefillBar: null };
  }

  // 1) Summary badges + optional freshness warning/expired banner
  const pills = [];
  let bannerEl = null;
  if (!row.ended) {
    const fresh = renderFreshnessBadge(row, policy, nowSec, { compact: false });
    pills.push(fresh.badgeEl);
    bannerEl = fresh.bannerEl;
  }
  pills.push(renderSettlementBadge(row, { compact: false }));
  const returnBadge = renderReturnBadge(row, { compact: false });
  if (returnBadge) pills.push(returnBadge);

  const summaryBadges = h(
    'div',
    { class: 'p-arb-summary-badges' },
    h('div', { class: 'p-arb-pill-row' }, pills),
    bannerEl,
  );

  // 2) Storno order strip
  const strip = renderStornoOrderStrip(row);
  const stornoBar = strip
    ? h(
        'div',
        { class: 'p-arb-storno-bar' },
        h('span', { class: 'p-arb-section-label' }, 'Poradie podania'),
        strip,
      )
    : null;

  // 3) Unified quick prefill bar across 7/7 bookmakers (active prematch only, strictly manual)
  let prefillBar = null;
  if (!row.ended && Array.isArray(row.legs) && row.legs.length >= 2) {
    const ordered = orderLegsForStorno(row);
    const feedback = h('span', { class: 'p-arb-prefill-msg', role: 'status', 'aria-live': 'polite' });
    const runAction = async (btn, fn) => {
      if (!helper) {
        feedback.textContent = 'Lokálny pomocník nie je pripojený.';
        feedback.dataset.tone = 'warn';
        return;
      }
      btn.disabled = true;
      feedback.textContent = 'Pripravujem tiket…';
      feedback.dataset.tone = 'info';
      const res = await fn();
      btn.disabled = false;
      feedback.textContent = res.message || (res.ok ? 'Pripravené.' : 'Akcia zlyhala.');
      feedback.dataset.tone = res.ok ? 'ok' : 'warn';
      try {
        if (typeof document !== 'undefined' && document.body) {
          toast(feedback.textContent, res.ok ? 'ok' : 'warn');
        }
      } catch { /* Node DOM safe */ }
    };

    const pairBtn = h(
      'button',
      {
        type: 'button',
        class: 'btn primary sm p-arb-prefill-pair',
        onclick: () => runAction(pairBtn, () => helper.prefillPair(row)),
      },
      ico('external', { size: 14 }),
      h('span', 'Predvyplniť pár'),
    );

    const legBtns = ordered.map((entry) => {
      const b = h(
        'button',
        {
          type: 'button',
          class: 'btn sm p-arb-prefill-leg',
          title: `Otvoriť a pripraviť nohu ${entry.order}. (${entry.bookName})`,
          dataset: { legIndex: String(entry.legIndex), bookmaker: entry.bookmaker },
          onclick: () => runAction(b, () => helper.prefillLeg(row, entry.legIndex)),
        },
        h('span', `${entry.order}. ${entry.bookName}`),
      );
      return b;
    });

    prefillBar = h(
      'div',
      { class: 'p-arb-prefill-bar' },
      h(
        'div',
        { class: 'p-arb-prefill-head' },
        h('span', { class: 'p-arb-section-label' }, 'Rýchla príprava tiketu'),
        helper ? helper.renderStatusPill() : null,
      ),
      h('div', { class: 'p-arb-prefill-actions' }, pairBtn, ...legBtns),
      feedback,
      h('span', { class: 'p-arb-prefill-note' }, 'Len otvorenie a príprava tiketu — stávku vždy podávate ručne.'),
    );
  }

  return { summaryBadges, stornoBar, prefillBar };
}

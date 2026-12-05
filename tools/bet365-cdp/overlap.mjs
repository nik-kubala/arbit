// Zdieľaný JS konzument overlap signálu a boost zoznamu z `plan` odpovede CDP brány (C3).

export function overlapSnapshot(plan, site) {
  const raw = plan && plan.overlap && plan.overlap[site];
  const boostList = Array.isArray(plan && plan.boost && plan.boost[site]) ? plan.boost[site] : [];
  const boostSet = new Set(boostList.map(String));
  if (!raw || typeof raw !== 'object') {
    return {signalVersion: 0, stale: true, fixtures: {}, boostSet};
  }
  return {
    signalVersion: Number(raw.signal_version || 0),
    stale: Boolean(raw.stale),
    fixtures: raw.fixtures && typeof raw.fixtures === 'object' ? raw.fixtures : {},
    boostSet,
  };
}

export function overlapTier(snap, fixtureId) {
  const fid = String(fixtureId);
  if (snap.boostSet && snap.boostSet.has(fid)) return 'active_arb';
  const entry = snap.fixtures && snap.fixtures[fid];
  if (!entry) return 'unmatched';
  if (entry.active_arb || entry.active_arb_candidate) return 'active_arb';
  const verified = entry.confidence === 'verified' || String(entry.identity_provenance || '').startsWith('verified_');
  if (Number(entry.bookmaker_count || 1) >= 3 && verified) return 'high_overlap';
  if (Number(entry.bookmaker_count || 1) >= 2) return 'overlap';
  return 'unmatched';
}

export function priorityScore(snap, fixtureId, {ageSec = 0, targetSec = 240, startInSec = null} = {}) {
  const tier = overlapTier(snap, fixtureId);
  const weight = tier === 'active_arb' ? 8 : tier === 'high_overlap' ? 4 : tier === 'overlap' ? 2 : 1;
  const urgency = Math.max(0, Number(ageSec)) / Math.max(1, Number(targetSec));
  let horizon = 1.0;
  if (Number.isFinite(startInSec) && startInSec >= 0) {
    if (startInSec <= 1800) horizon = 1.6;
    else if (startInSec <= 7200) horizon = 1.25;
  }
  return weight * (1 + urgency) * horizon;
}

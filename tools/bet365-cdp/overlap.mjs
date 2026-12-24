// Zdieľaný JS konzument overlap signálu a boost zoznamu z `plan` odpovede CDP brány (C3).
//
// Kanonická matematika násobiča žije na serveri (`OverlapEntry.priority_multiplier`,
// surebet/ingestion/overlap.py) a brána ju posiela hotovú v `entry.multiplier` – vrátane
// zohľadnenia kompatibilných rodín trhov a verified-only gatingu. JS ju len aplikuje.
// Fuzzy/diagnostické zhody (`identity_provenance` diagnostic_*) nikdy neakcelerujú zber:
// záznam bez overeného dôkazu identity (ani same-ID naprieč knihami) nie je dôkaz prekrytia.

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

const verifiedProvenance = entry =>
  String((entry && entry.identity_provenance) || '').startsWith('verified_');

// Vrstva prekrytia len z OVERENEJ identity (alebo boost/active_arb). Diagnostické fuzzy hinty
// sú 'unmatched' pre akceleráciu – plánovací hint neznamená dôkaz prekrytia dvoch kníh.
export function overlapTier(snap, fixtureId) {
  if (!snap || typeof snap !== 'object') return 'unmatched';
  const fid = String(fixtureId);
  if (snap.boostSet && snap.boostSet.has(fid)) return 'active_arb';
  const entry = snap.fixtures && Object.hasOwn(snap.fixtures, fid) ? snap.fixtures[fid] : null;
  if (!entry) return 'unmatched';
  if (entry.active_arb || entry.active_arb_candidate) return 'active_arb';
  if (!verifiedProvenance(entry)) return 'unmatched';
  if (Number(entry.bookmaker_count || 1) >= 3) return 'high_overlap';
  if (Number(entry.bookmaker_count || 1) >= 2) return 'overlap';
  return 'unmatched';
}

// Kanonický násobiteľ cieľového intervalu (menší = vyššia priorita) zo servera.
export function overlapFactor(snap, fixtureId) {
  const fid = String(fixtureId);
  if (!snap || typeof snap !== 'object') return 1;
  if (snap.boostSet && snap.boostSet.has(fid)) return 0.35;
  if (snap.stale) return 1;
  const entry = snap.fixtures && Object.hasOwn(snap.fixtures, fid) ? snap.fixtures[fid] : null;
  if (!entry) return 1;
  const server = Number(entry.multiplier);
  if (Number.isFinite(server) && server > 0 && server < 1) return server;
  if (entry.active_arb || entry.active_arb_candidate) return 0.35;
  // Záznam bez server multiplieru (starší producent): fallback len z OVERENEJ vrstvy;
  // diagnostic záznam ostáva neutrálny – fuzzy zhoda nesmie zrýchliť obnovu.
  const tier = overlapTier(snap, fid);
  return tier === 'high_overlap' ? 0.55 : tier === 'overlap' ? 0.70 : 1;
}

// Len na zoradenie práce; diagnostika nemení overený tier ani multiplier.
export function refreshPriority(snap, fixtureId) {
  const id = String(fixtureId);
  if (snap?.boostSet?.has(id)) return 2;
  if (!snap || snap.stale) return 0;
  const entry = snap.fixtures?.[id];
  if (entry?.active_arb || entry?.active_arb_candidate) return 2;
  return entry?.bookmaker_count >= 2 ? 1 : 0;
}

export function overlapTargetFactor(snap, fixtureId) {
  return overlapFactor(snap, fixtureId);
}

export function priorityScore(snap, fixtureId, {ageSec = 0, targetSec = 240, startInSec = null} = {}) {
  const tier = overlapTier(snap, fixtureId);
  const weight = tier === 'active_arb' ? 8 : tier === 'high_overlap' ? 4 : tier === 'overlap' ? 2 : 1;
  const age = Number.isFinite(Number(ageSec)) ? Math.max(0, Number(ageSec)) : 0;
  const target = Number.isFinite(Number(targetSec)) ? Math.max(1, Number(targetSec)) : 240;
  const urgency = age / target;
  let horizon = 1.0;
  if (Number.isFinite(startInSec) && startInSec >= 0) {
    if (startInSec <= 1800) horizon = 1.6;
    else if (startInSec <= 7200) horizon = 1.25;
  }
  return weight * (1 + urgency) * horizon;
}

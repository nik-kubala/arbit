// C4 revalidačný registry pre Tipsport: čakajúce žiadosti z `d.verify().by_site.tipsport`,
// zlúčené podľa zápasu, potvrdzované presnými natívnymi ID z každej post-request odpovede.
// Žiadny vlastný poller ani druhá fronta – riadky sa čítajú zdielanej odpovede brány, ktorú
// obnovuje main.mjs; plánovač len reaguje na ich aktuálny obsah (môže sa meniť aj počas čakania).
const num = v => typeof v === 'number' && Number.isFinite(v) ? v : null;

export const VOPEN = 'open', VCLOSED = 'closed', VABSENT = 'absent', VAMBIG = 'ambiguous';

// Cieľové ID: prázdne pole je povolené (riadok cieli len na druhú stranu), ale NEPRÁZDNY zoznam
// s nečíselným prvkom (alebo pole, ktoré nie je pole) sa odmieta celý – neznámy/poškodený cieľ sa
// nesmie ticho vyfiltrovať a nechať riadok potvrdiť zvyškom.
const targetIds = (value, what) => {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value)) throw new Error(what);
  const out = [];
  for (const x of value) {
    const s = String(x);
    if (!/^\d+$/.test(s)) throw new Error(what);
    out.push(s);
  }
  return out;
};

export function parseVerifyRow(row, now) {
  if (!row || typeof row !== 'object') return null;
  const fixtureId = row.fixture_id !== null && row.fixture_id !== undefined ? String(row.fixture_id) : null;
  const requestId = typeof row.request_id === 'string' ? row.request_id : null;
  if (!fixtureId || !requestId || !/^\d+$/.test(fixtureId)) return null;
  const deadlineAt = num(row.deadline_at);
  if (deadlineAt === null) return null;         // brána vždy nesie lehotu; bez nej nie je natívna úloha
  let marketIds, selectionIds;
  try {
    marketIds = targetIds(row.market_ids, 'market_ids');
    selectionIds = targetIds(row.selection_ids, 'selection_ids');
  } catch (_) { return null; }                   // poškodený cieľ = žiadny verdikt
  return {requestId, fixtureId, marketIds, selectionIds,
    deadlineAt,
    forceFresh: row.force_fresh === true,
    registeredAt: now};
}

// Registry živých riadkov. `sync(rows, now)` zlúči nové/obeťavené zoznamy – riadok,
// ktorý z plánu zmizol (gateway ho vypršala alebo ho splnil iný kanál), sa zahodí bez reportu:
// odpoveď brány je zdieľaná a jej obsah sa počas čakania mení.
export class VerifyRegistry {
  constructor() {
    this.rows = new Map();          // requestId -> row (+state)
    this.done = new Set();          // requestId už vyriešené/odstránené: starý poll ich nesmie vrátiť späť
    this.stats = {confirmed: 0, failed: 0, expired: 0, dropped: 0, coalesced: 0};
  }
  sync(rawRows, now) {
    const seen = new Set();
    for (const raw of Array.isArray(rawRows) ? rawRows : []) {
      const row = parseVerifyRow(raw, now);
      if (!row) continue;
      seen.add(row.requestId);
      if (this.done.has(row.requestId)) continue;   // vyriešený riadok sa nevracia (oneskorená odpoveď brány)
      const existing = this.rows.get(row.requestId);
      if (!existing) this.rows.set(row.requestId, row);
      else {                       // gateway môže riadok obnoviť (deadline, force) – zlúč, registráciu neresetuj
        existing.deadlineAt = Math.max(existing.deadlineAt, row.deadlineAt);
        existing.forceFresh = existing.forceFresh || row.forceFresh;
        existing.marketIds = [...new Set([...existing.marketIds, ...row.marketIds])];
        existing.selectionIds = [...new Set([...existing.selectionIds, ...row.selectionIds])];
      }
    }
    for (const id of [...this.rows.keys()]) {
      if (!seen.has(id)) { this.rows.delete(id); this.done.add(id); this.stats.dropped++; }
    }
    this._trimDone();
  }
  _trimDone() {
    while (this.done.size > 4000) this.done.delete(this.done.values().next().value);
  }
  pendingFixtures() {
    const out = new Map();          // fixtureId -> [rows]
    for (const row of this.rows.values()) {
      if (!out.has(row.fixtureId)) out.set(row.fixtureId, []);
      out.get(row.fixtureId).push(row);
    }
    return out;
  }
  // Sken jednej odpovede voči čakajúcim riadkom daného zápasu.
  // scan: výstup scanForConfirmation (selections/markets -> 'open'|'closed'|'absent', cellEvents, authoritativeAbsence).
  // startedAt: kedy SA odpoveď začala (request_started_at/captured_at). Riadok sa smie vyhodnotiť len
  //   odpoveďou, ktorá začala po jeho registrácii – opakovaný/starý detail nesmie tvoriť verdikt.
  // Výsledok: {confirmed: [rows], negative: [{row, error}], open: [rows]}
  evaluate(scan, rows, now, startedAt = null) {
    const confirmed = [], negative = [], open = [];
    for (const row of rows) {
      if (startedAt !== null && startedAt < row.registeredAt) { open.push(row); continue; }
      const targets = [...row.selectionIds.map(id => ['sel', id]), ...row.marketIds.map(id => ['mkt', id])];
      if (!targets.length) { open.push(row); continue; }
      // Presná trojica zápas/trh/výber: výber platí len z bunky, ktorej eventId je medzi žiadanými trhmi.
      const stateOf = (kind, id) => {
        const s = (kind === 'sel' ? scan.selections : scan.markets).get(id) || VABSENT;
        if (kind !== 'sel' || s === VABSENT || s === VAMBIG || !row.marketIds.length) return s;
        const ev = scan.cellEvents && scan.cellEvents.get(id);
        return ev && row.marketIds.includes(ev) ? s : VABSENT;
      };
      let allOpen = true, anyDefinite = false, anyAmbig = false;
      for (const [kind, id] of targets) {
        const s = stateOf(kind, id);
        if (s === VOPEN) continue;
        allOpen = false;
        if (s === VAMBIG) anyAmbig = true; else anyDefinite = true;
      }
      if (allOpen) { confirmed.push(row); continue; }
      // záporný dôkaz len z úplného detailu a len ak je aspoň jeden cieľ DEFINITÍVNE neponúkaný
      // a žiadny nie je protirečivý: protirečivý/neznámy dôkaz necháva riadok otvorený.
      if (scan.authoritativeAbsence && anyDefinite && !anyAmbig) { negative.push({row, error: 'selection_not_offered'}); continue; }
      open.push(row);
    }
    return {confirmed, negative, open};
  }
  expired(now) {
    const out = [];
    for (const row of this.rows.values()) if (now >= row.deadlineAt) out.push(row);
    return out;
  }
  remove(rows) {
    for (const row of rows) { this.rows.delete(row.requestId); this.done.add(row.requestId); }
    this._trimDone();
  }
  get size() { return this.rows.size; }
}

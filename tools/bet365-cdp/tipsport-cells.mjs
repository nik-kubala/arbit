// Čítače odpovedí Tipsportu (v2/offer zoznam, v3/offer pohľad, v3/matches detail) pre plánovač.
// Len čítanie štruktúry a presné ID (matchId/eventId/oppId) – význam trhu tu nikdy nevzniká,
// klasifikácia patrí serverovému balíku. Neznáme polia sa nehádžu: chýbajúca bunka je proste nepotvrdená.

const num = v => typeof v === 'number' && Number.isFinite(v) ? v : null;
const str = v => typeof v === 'string' && v ? v : null;

// `inLive` sám nedokazuje fázu; pri rozpore nepoužiť cenu na potvrdenie PREMATCH.
export const matchFlags = match => ({
  live: !!(match && match.inLive === true),
  ended: !!(match && match.ended === true),
  postponed: !!(match && (match.postponed === true || match.canceled === true || match.cancelled === true || match.abandoned === true))});

// Začiatok zápasu: `dateClosed` nesie posun ("+01:00"); reťazec bez posunu je Europe/Bratislava
// (zima UTC+1, leto UTC+2 – rozhodne sa podľa samotného dátumu, rovnako ako v zberači, z ktorého
// je pravidlo prevedené: Miro tipsport.js parseStart).
export function parseStart(s) {
  if (typeof s !== 'string' || !s) return null;
  if (/[+-]\d{2}:?\d{2}$/.test(s) || s.endsWith('Z')) {
    const t = Date.parse(s);
    return Number.isFinite(t) ? t / 1000 : null;
  }
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?/.exec(s);
  if (!m) return null;
  const year = Number(m[1]), month = Number(m[2]), day = Number(m[3]), hour = Number(m[4]), min = Number(m[5]), sec = Number(m[6] || 0);
  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || min > 59 || sec > 59) return null;
  const check = new Date(Date.UTC(year, month - 1, day));
  if (check.getUTCFullYear() !== year || check.getUTCMonth() !== month - 1 || check.getUTCDate() !== day) return null;
  const offset = month >= 4 && month <= 10 ? 2 : 1;        // zjednodušené letné obdobie; hranice DST neovplyvnia plánovanie
  const t = Date.UTC(year, month - 1, day, hour - offset, min, sec);
  return Number.isFinite(t) ? t / 1000 : null;
}

// Jedna bunka -> dôkaz. Obe natívne ID musia byť kladné (server bunku bez identity zahodí) a
// príznak ponuky musí byť výslovne `true`: chýbajúci `active`/`bettingEnabled` NIE je ponuka
// (rovnaké pravidlo ako serverové `mapping.selection`: `betting_enabled is True`).
function cellEvidence(c, layer, extra) {
  const oppId = num(c.id), eventId = num(c.eventId);
  if (oppId === null || eventId === null || oppId <= 0 || eventId <= 0) return null;
  const odd = num(c.odd);
  const enabled = (layer === 'detail' ? c.active : c.bettingEnabled) === true;
  return {oppId, eventId, odd, enabled,
    open: enabled && odd !== null && odd > 1,
    layer, ...extra};
}

const arr = v => Array.isArray(v) ? v : [];

// Bunky jedného riadku zoznamu/pohľadu (v2/v3): oppsTab[]. Prázdne bunky sa preskočia.
function* listCells(row) {
  for (const c of arr(row && row.oppsTab)) {
    if (!c || typeof c !== 'object') continue;
    const ev = cellEvidence(c, 'list', {});
    if (ev) yield ev;
  }
}

// Bunky detailu zápasu: match.eventTables[].boxes[].cells[].
function* detailCells(match) {
  for (const table of arr(match && match.eventTables)) {
    if (!table || typeof table !== 'object') continue;
    for (const box of arr(table.boxes)) {
      for (const c of arr(box && box.cells)) {
        if (!c || typeof c !== 'object') continue;
        const ev = cellEvidence(c, 'detail', {table: str(table.name), box: str(box && box.name)});
        if (ev) yield ev;
      }
    }
  }
}

// Zápasy jednej odpovede zoznamu/pohľadu so svojimi bunkami.
// Výstup: [{id, sportId, view, rows, cells, match}] – `view` je matchView záložky, z ktorej riadok je
// (subTab bez vlastného matchView dedí rodiča; zhodné s pravidlom prečítaným z klientskeho zberača).
export function* listMatches(data) {
  for (const ss of arr(data && data.offerSuperSports)) {
    if (!ss || typeof ss !== 'object') continue;
    const sidRaw = ss.id;
    const sportId = num(typeof sidRaw === 'object' && sidRaw ? sidRaw.superSportId : sidRaw);
    const sportName = str(ss.name);
    for (const tab of arr(ss.tabs)) {
      if (!tab || typeof tab !== 'object') continue;
      const tabView = str(tab.matchView) || null;
      const nodes = [[tab, tabView]];
      for (const st of arr(tab.subTabs)) {
        if (st && typeof st === 'object') nodes.push([st, str(st.matchView) || tabView]);
      }
      for (const [node, view] of nodes) {
        for (const ca of arr(node.offerCompetitionAnnuals)) {
          if (!ca || typeof ca !== 'object') continue;
          for (const m of arr(ca.matches)) {
            if (!m || typeof m !== 'object') continue;
            const id = num(m.id);
            if (id === null) continue;
            const rows = arr(m.oppRows).filter(r => r && typeof r === 'object');
            const cells = [];
            for (const row of rows) for (const cell of listCells(row)) cells.push(cell);
            yield {id: String(id), sportId, sportName, view, rows, cells, match: m,
              ...matchFlags(m), competition: str(ca.name) || str(m.competition)};
          }
        }
      }
    }
  }
}

// Deklarácie športov a pohľadov zo zoznamu: id/názov/deklarovaný počet zápasov + všetky matchView,
// ktoré server pre šport ponúka (záložky aj subzáložky, aj keď práve nemajú zápasy).
export function catalogueOf(data) {
  const sports = new Map();
  for (const ss of arr(data && data.offerSuperSports)) {
    if (!ss || typeof ss !== 'object') continue;
    const sidRaw = ss.id;
    const sportId = num(typeof sidRaw === 'object' && sidRaw ? sidRaw.superSportId : sidRaw);
    if (sportId === null) continue;
    const cur = sports.get(sportId) || {id: sportId, name: str(ss.name), declaredTotal: null, views: new Set()};
    if (num(ss.matchesTotalCount) !== null) cur.declaredTotal = num(ss.matchesTotalCount);
    for (const tab of arr(ss.tabs)) {
      if (!tab || typeof tab !== 'object') continue;
      if (str(tab.matchView)) cur.views.add(str(tab.matchView));
      for (const st of arr(tab.subTabs)) {
        if (st && typeof st === 'object' && str(st.matchView)) cur.views.add(str(st.matchView));
      }
    }
    sports.set(sportId, cur);
  }
  return sports;
}

export function paginationOf(data) {
  const p = data && data.pagination;
  if (!p || typeof p !== 'object') return {page: 1, nextPage: false, limit: null, offset: null};
  return {page: num(p.page) ?? 1, nextPage: p.nextPage === true || num(p.nextPage) > 0,
    limit: num(p.limit), offset: num(p.offset)};
}

// Dôkaz úplnosti detailu — ako server `_detail_completeness`, ale autorita vyžaduje aj NEprázdny
// `GROUP_ALL` a platný tvar tabuliek/boxov/buniek. Bez tohto dôkazu detail NIE JE autorita rozsahu:
// čiastočný alebo tvarovo neplatný detail nesmie tvoriť záporný (odstraňujúci) dôkaz.
export function detailCompleteness(match) {
  const tables = (match && match.eventTables) || [];
  if (!Array.isArray(match && match.eventTables) || !tables.length) return {complete: false, reason: 'no_tables'};
  const groups = match.eventTableGroups;
  let all = null;
  if (Array.isArray(groups)) for (const g of groups) if (g && typeof g === 'object' && g.groupId === 'GROUP_ALL') { all = g; break; }
  if (!all || !Array.isArray(all.tableIds) || !all.tableIds.length) return {complete: false, reason: 'group_all_missing'};
  const present = new Set(tables.filter(t => t && typeof t === 'object' && t.id !== null && t.id !== undefined).map(t => String(t.id)));
  if (!all.tableIds.every(id => present.has(String(id)))) return {complete: false, reason: 'group_all_missing_tables'};
  const shapeOk = tables.every(t => t && typeof t === 'object' && Array.isArray(t.boxes)
    && t.boxes.every(b => b && typeof b === 'object' && Array.isArray(b.cells)));
  if (!shapeOk) return {complete: false, reason: 'bad_shape'};
  const count = num(match.countEventTables);
  if (count !== null && count > tables.length) return {complete: false, reason: 'count_shortfall'};
  return {complete: true, reason: null};
}

// Detail: bunky + meta zápasu. `completeTables` = štrukturálny dôkaz úplnosti (GROUP_ALL ⊆ eventTables),
// jediný podklad pre autoritatívnu zápornú odpoveď.
export function detailScan(data) {
  const match = data && data.match;
  if (!match || typeof match !== 'object') return null;
  const cells = [...detailCells(match)];
  const tables = arr(match.eventTables).filter(t => t && typeof t === 'object');
  const comp = detailCompleteness(match);
  return {id: str(match.id) ?? (num(match.id) !== null ? String(num(match.id)) : null),
    match, cells, tables: tables.length, completeTables: comp.complete, completeReason: comp.reason,
    superSportId: num(match.superSportId), competitionId: num(match.competitionId),
    name: str(match.nameFull), url: str(match.url), start: parseStart(str(match.dateClosed)),
    ...matchFlags(match), srl: looksSrl(str(match.nameFull), str(match.competition), str(match.superSport))};
}

// Zhrnutie jednej odpovede zoznamu/pohľadu pre telemetriu a verify sken.
export function listScan(data) {
  const matches = [...listMatches(data)];
  let cells = 0, openCells = 0;
  for (const m of matches) for (const c of m.cells) { cells++; if (c.open) openCells++; }
  return {matches, cells, openCells, sports: catalogueOf(data),
    pagination: paginationOf(data),
    incrementalOffer: data && data.incrementalOffer === true};
}

// Verify sken jednej odpovede: pre daný zápas zistí stav žiadaných výberov/trhov podľa presných ID.
// oppIds/eventIds: čísla ako reťazce. Výstup len pre zápas `fixtureId`; iné zápasy odpovede sa ignorujú.
// Výsledok: {found, selections: Map(oppId -> 'open'|'closed'|'absent'|'ambiguous'), markets, cellEvents,
//            layer, authoritativeAbsence}
// SRL, neistá fáza a neznámy alebo uplynutý okamih štartu nedávajú verdikt.
// Protirečivý dôkaz (rovnaké oppId z rôznych trhov/cien/stavov) = 'ambiguous' -> nepotvrdzuje ani neodstraňuje.
// `authoritativeAbsence` je true len pri ŠTRUKTURÁLNE ÚPLNOM detaile (neprázdny GROUP_ALL, platný tvar):
// neprítomnosť v ňom je záporný dôkaz; čiastkový detail ani fragment zoznamu/pohľadu nič nedokazuje.
// `cellEvents` mapuje oppId -> eventId bunky, aby `evaluate` vedel viazať výber na žiadaný trh (presná
// trojica zápas/trh/výber).
export function scanForConfirmation(source, kind, fixtureId, oppIds, eventIds, now) {
  const future = date => typeof date === 'string' && /(?:Z|[+-]\d{2}:?\d{2})$/.test(date) &&
    Date.parse(date) / 1000 > now;
  const out = {found: false, selections: new Map(), markets: new Map(), cellEvents: new Map(),
    layer: kind === 'detail' ? 'detail' : 'list', authoritativeAbsence: false};
  for (const id of oppIds) out.selections.set(String(id), 'absent');
  for (const id of eventIds) out.markets.set(String(id), 'absent');
  let cells = null;
  if (kind === 'detail') {
    const scan = source;
    if (!scan || scan.id !== String(fixtureId)) return out;
    // Ten istý zápas, ale už nie PREMATCH: PREMATCH výber sa ním potvrdiť nedá (verdikt dá scanVerify).
    if (scan.srl || scan.postponed || scan.ended || scan.match.inLive !== false || !future(scan.match.dateClosed)) {
      out.notPrematch = true;
      return out;
    }
    out.found = true;
    out.authoritativeAbsence = scan.completeTables === true;   // čiastkový/tvarovo zlý detail nikdy neodstraňuje
    cells = scan.cells;
  } else {
    for (const m of source) {
      if (m.id !== String(fixtureId)) continue;
      // Fragment, ktorý je SRL alebo nesie natívny príznak odloženého/dohraného/hraného stavu, nepotvrdzuje.
      if (looksSrl(m.competition, m.match?.nameFull) || m.postponed || m.ended || m.match?.inLive !== false || !future(m.match?.dateClosed)) continue;
      out.found = true;
      if (!cells) cells = [];
      for (const c of m.cells) cells.push(c);
    }
    if (!out.found) return out;
  }
  // Zbieraj dôkazy o výbere: rovnaké oppId z rôznych trhov/cen/ponúk je protirečenie -> žiadny verdikt.
  const agg = new Map(), mkt = new Map();
  for (const c of cells || []) {
    const oid = c.oppId !== null ? String(c.oppId) : null;
    if (oid && out.selections.has(oid)) {
      let a = agg.get(oid);
      if (!a) { a = {events: new Set(), opens: new Set(), odds: new Set()}; agg.set(oid, a); }
      if (c.eventId !== null) a.events.add(String(c.eventId));
      a.opens.add(c.open === true);
      a.odds.add(c.odd === null ? 'null' : String(c.odd));
    }
    const eid = c.eventId !== null ? String(c.eventId) : null;
    if (eid && out.markets.has(eid)) mkt.set(eid, (mkt.get(eid) || false) || c.open === true);
  }
  for (const [oid, a] of agg) {
    if (a.events.size > 1 || a.opens.size > 1 || a.odds.size > 1) { out.selections.set(oid, 'ambiguous'); continue; }
    out.selections.set(oid, a.opens.has(true) ? 'open' : 'closed');
    if (a.events.size === 1) out.cellEvents.set(oid, [...a.events][0]);
  }
  for (const [eid, open] of mkt) out.markets.set(eid, open ? 'open' : 'closed');
  return out;
}

// SRL / simulácie: plánovací filter podľa názvu (autoritatívne vyradenie patrí serveru);
// používa sa len na šetrenie rozpočtu detailov, nikdy sa tým nemažu dáta.
const SRL_RE = /(?:^|[^a-z])srl(?:[^a-z]|$)|simulated reality|virtu[áa]ln/i;
export const looksSrl = (...names) => names.some(n => typeof n === 'string' && SRL_RE.test(n));

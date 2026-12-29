// Samostatný zberač Tiposu a SynotTipu (prematch) – verejná ponuka tipkurz.etipos.sk / sport.synottip.sk,
// NEPRIHLÁSENÁ karta v okne automatu. Každú požiadavku vykoná otvorená stránka (fetch v jej kontexte cez
// Runtime.evaluate), plánuje ich tento program; skripty samotnej stránky sú zakázané (browser-budget.mjs),
// takže pozadie nebeží. Anonymný kľúč relácie si zberač bootstrapuje vlastným fetchom GetLiveInitData
// (rovnaký tvar ako natívny klient api.py) a používa ho len v tej istej stránke – nikam sa neukladá ani neloguje.
// Zásady: len čítanie ponuky, žiadne prihlásenie. Rozpočet = séria štartov požiadaviek v regulátore tempo
// (AdaptiveRate.pace): odstupy dodržuje každá požiadavka vrátane cielenej revalidácie, odpovede sa môžu prekrývať.
// Tempo učí AdaptiveRate (adaptive-rate.mjs: "${site}_rps" = pôvodné tempo, "${site}_hard_max_rps" = povolený strop), 5xx s Retry-After
// predlžuje pauzu. Synottip má fail-closed strop 1 požiadavka/s (autorizovaný rozpočet) bez ohľadu na konfiguráciu;
// Tipos rast nad pôvodné tempo len explicitným `tipos_hard_max_rps` (technický strop platformy 10/s).
// Pri 401/403/407/429 (a pri overovacej stránke) zber na 30 min STOJÍ (dlhší Retry-After platí),
// tempo klesne na 75 %, brána dostane `__surebet_blocked` (miestny zákaz) a nič sa NEopakuje ani NEobnovuje.
// SynotTip 401 je terminálny rovnako: žiadne preskočenie, žiadna obnova relácie ani nové načítanie stránky –
// ani pri relácii, ktorá predtým úspešne odpovedala (rozhodnutie prevádzky; natívne sporadické 401 z 29. 11. 2026
// sa ako výnimka neakceptujú). Presmerovanie API (údržba/prihlásenie) sa nenasleduje – je to odmietnutie trasy.
// Keď API prestane kľúč prijímať pri bežnej odpovede (nie prístupové odmietnutie), kľúč sa zahodí a najbližšia
// požiadavka si vypýta nový bootstrap; po troch takých odmietnutiach za sebou zber 30 min stojí.
// Aktívna cielená revalidácia (C4): položky z `GET /api/ingest-verify` obslúži verifyFixture() – detail zápasu
// cez ten istý regulátor a ten istý sériový rozpočet, výsledok na `POST /api/ingest-verify-result`
// (createVerifyPoller, plan.mjs). Verify sa neobchádza zákaz ani pauzu a s bežným zberom zdieľa dedup detailov.
//   zoznam športu: GetWebStandardEvents {CategoryID, [From, To,] Top, Skip, GameIds} -> zápasy športu s trhmi naraz
//     Tipos: jedna požiadavka Top 1000 s From/To (pôvodné správanie).
//     Synottip: stránkuje sa (Top = synottip_page_size, predvolene 100, Skip += počet zápasov stránky, najviac
//     synottip_max_pages = 20 strán) a From/To sa NEposiela, lebo ho nemá ani natívna požiadavka stránky
//     (archív synottip.js:30). Športy z dôkazov (archív nike-synottip-scraper: SPORTS). GameIds = doložené
//     GAME_IDS (hlavný trh športu, napr. 19, v AvailableGames nie je) ∪ AvailableGames (pole 2) z posledného
//     zoznamu športu – ďalšia dávka žiada všetky ponúkané typy. 29. 11. 2026 naživo: s takými GameIds má každý
//     zápas zoznamu presne DetailCount trhov (923/923) a trhy aj výbery sú tie isté ako v detaile zápasu.
//     Syntetické „Zápasy“ 18446744073709551517 server odmietne (HTTP 400), preto sa vynechá.
//     F2 (len Synottip, opt-in `synottip_f2_sports`): plné a 72-hodinové kolo sa striedajú len
//     pri doloženom From/To a rezerve do expirácie. Filtrované stránky len potvrdzujú videné zápasy.
//   detail zápasu: GetWebStandardEventExt {EventID}                 -> všetky trhy zápasu (len spárované zápasy)
// Odpoveď je JSON s poľom ReturnValue (base64, protobuf) – posiela sa na server tak, ako prišla; rozbalí ju server
// (surebet/bookmakers/tipos/api.py), takže zmena čítania trhov nevyžaduje novú verziu tohto programu.
import {siteOff, looksHtml, createVerifyPoller} from './plan.mjs';
import {coopAttempt} from './browser-budget.mjs';
import {overlapFactor, overlapSnapshot, refreshPriority} from './overlap.mjs';
import {AdaptiveRate, restrictedStatus, retryAfter, statusOf} from './adaptive-rate.mjs';
export const TIPOS_ORIGIN = 'https://tipkurz.etipos.sk';
export const TIPOS_HOME = TIPOS_ORIGIN + '/';
export const API = '/WebServices/Api/SportsBettingService.svc/';
// Anonymný kľúč relácie vydá samostatný session endpoint (rovnaký tvar ako natívny klient api.py:
// Version/LanguageID/AppType/CanGetRightBanner/RecaptchaResponse). Zberač ho používa iba v tej istej stránke,
// nikam ho neukladá ani neloguje. AppType 1 = PREMATCH session.
export const INIT_API = '/WebServices/ApiSession/SportsBettingSessionService.svc/GetLiveInitData';
export const initBody = site => ({Version: site === 'synottip' ? 'CZ-I' : 'SK-I', LanguageID: 17, AppType: 1, CanGetRightBanner: site === 'synottip'});
export const SPORTS = {28: 'futbal', 31: 'hokej', 2: 'tenis', 41: 'volejbal', 5: 'basketbal', 54: 'hádzaná', 43: 'stolný tenis', 97: 'e-športy'};
// Ktoré športy zberač pre stránku žiada: Tipos ostáva na pôvodných 4. Synottip začne týmito 8 (archív
// nike-synottip-scraper/src/providers/browser/synottip.js: SPORTS) a po prvom katalógu (GetWebStandardCategories,
// každých CATALOGUE_SEC) žiada všetky športy, ktoré katalóg ponúka (prvá úroveň s podkategóriami; skratky ako
// „NHL“ alebo „Extraliga“ podkategórie nemajú a ich zápasy sú v športe).
export const SITE_SPORTS = {tipos: [28, 31, 2, 41], synottip: [28, 31, 2, 41, 5, 54, 43, 97]};
export const CATALOGUE_SEC = 600;
// Telo vlastného katalógu: natívna stránka posiela IncludeLiveCategories: true a TimeStamp poslednej verzie.
export const catalogueBody = () => ({TimeStamp: 0, IncludeLiveCategories: false});
// AvailableGames nesie aj syntetické „Zápasy“ 18446744073709551517 (uint64); také id server v GameIds odmietne (HTTP 400).
export const MAX_GAME_ID = 2 ** 31 - 1;
export const wcfDate = ms => `/Date(${Math.round(ms)}+0100)/`;        // čas je v ms od 1970 (UTC), „+0100“ je len označenie pásma
// 12. 11. 2026: zoznam športu vie vrátiť aj ďalšie trhy NARAZ, keď sa v požiadavke vymenujú ich čísla (GameIds) – tak ako to robí stránka
// pri filtri trhov. Jedna odpoveď (futbal ~400 kB, hokej ~470 kB, tenis ~80 kB, volejbal ~35 kB) nahradí stovky detailov zápasov.
// Čísla trhov (rovnaké na Tipose aj Synottipe, overené naživo): 19 Zápas, 20 Dvojtip, 21 Stávka bez remízy, 24 Handicap, 25 Celkový počet gólov,
// 27 / 28 góly tímu 1 / 2, 36 Obaja dajú gól, 64 1. polčas, 69 1. polčas - Počet gólov; hokej 100 / 101 / 102 = víťaz / handicap / góly
// vrátane predĺženia; tenis a volejbal 2 Víťaz zápasu, 6 X. set - Víťaz, 9 Sety - Handicap, 197 Celkový počet bodov.
// 5 / 54 / 43 / 97 = doložené typy pre Synottip: basketbal 2/24/25 (platformMarkets) + 19/13/182 (mapping RULES),
// hádzaná 19/20/21/24/25/27/36 (platformMarkets), stolný tenis 2/6/9/197 a e-športy 2 (platformMarkets).
export const GAME_IDS = {28: [19, 20, 21, 24, 25, 27, 28, 36, 64, 69], 31: [19, 20, 24, 25, 100, 101, 102], 2: [2, 6], 41: [2, 6, 9, 197],
  5: [2, 13, 19, 24, 25, 182], 54: [19, 20, 21, 24, 25, 27, 36], 43: [2, 6, 9, 197], 97: [2]};
// dates = From/To (Tipos áno, Synottip nie); gameIds = pre túto stránku doložené typy trhov (inak statické GAME_IDS)
export const listBody = (id, nowMs, hours, full = true, skip = 0, top = 1000, dates = true, gameIds = GAME_IDS[id]) => ({CategoryID: String(id),
  ...(dates ? {From: wcfDate(nowMs), To: wcfDate(nowMs + hours * 3600e3)} : {}), Top: top, Skip: skip, IncludeLiveCategories: false,
  ...(full && gameIds && gameIds.length ? {GameIds: gameIds.slice()} : {})});
// Stránky s týmto systémom ponuky: Tipos a Synottip (rovnaké API aj čísla športov a trhov).
export const SITES = {
  tipos: {site: 'tipos', label: 'Tipos', origin: 'https://tipkurz.etipos.sk', host: 'tipkurz.etipos.sk'},
  synottip: {site: 'synottip', label: 'Synottip', origin: 'https://sport.synottip.sk', host: 'sport.synottip.sk'}};
export const detailBody = id => ({EventID: Number(id), UseLongPolling: false, TimeStamp: 0});
// TESTOVACIA pomôcka (produkcia ju nepoužíva): rozlíšenie požiadaviek zberača od požiadaviek stránky
// a vytiahnutie kľúča z postData. Ostáva ako dôkaz, že sa nikdy nemiešajú identity prevádzky – transport
// už token nečíta (bootstrap vydáva vlastný).
export const isOurs = b => !!b && ((typeof b.Top === 'number' && b.Top > 50) || Array.isArray(b.GameIds) || (typeof b.Skip === 'number' && b.Skip > 0)
  || (b.UseLongPolling === false && 'EventID' in b) || (b.IncludeLiveCategories === false && !('CategoryID' in b)));
export const tokenOf = postData => {
  try {
    const b = JSON.parse(postData);
    if (isOurs(b) || typeof b.Token !== 'string' || !/^[0-9A-Za-z_-]{16,128}$/.test(b.Token)) return null;
    return {tok: b.Token, lang: Number.isInteger(b.LanguageID) ? b.LanguageID : 17};
  } catch (_) { return null; }
};
// Najskorší ďalší pokus o vydanie anonymného tokenu po neúspechu (žiadne opakovanie v slučke).
const SESSION_RETRY_SEC = 15;

const FETCH_TIMEOUT = 20;         // sekundy

// Plná cesta (session endpoint je mimo API prefix): relatívny názov metódy dostane API prefix, cesta s '/'
// sa použije tak, ako je.
export const apiPath = ep => ep.startsWith('/') ? ep : API + ep;

export const fetchExpression = (ep, body, host = 'tipkurz.etipos.sk') => `(async () => { try {
  if (!/(^|\\.)${host.replace(/\./g, '\\.')}$/.test(location.hostname)) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch(${JSON.stringify(apiPath(ep))}, {method: 'POST', credentials: 'include', redirect: 'manual', signal: AbortSignal.timeout(${FETCH_TIMEOUT * 1000}),
    headers: {'Content-Type': 'application/json', 'Accept': 'application/json, text/plain, */*'}, body: ${JSON.stringify(JSON.stringify(body))}});
  // presmerovanie API (údržba/prihlásenie) sa NENASLEDUJE – je to odmietnutie trasy, nie ponuka (precedens 302 Tipos).
  if (r.type === 'opaqueredirect' || (r.status >= 300 && r.status < 400)) return JSON.stringify({s: 'redirect', retry: r.headers.get('Retry-After')});
  if (r.headers.get('CF-Mitigated') === 'challenge') return JSON.stringify({s: 'challenge', retry: r.headers.get('Retry-After')});
  if (r.status === 401 && ${host === 'sport.synottip.sk'}) return JSON.stringify({s: 401, id: crypto.randomUUID(), at: Date.now()/1000, retry: r.headers.get('Retry-After'),
    mime: r.headers.get('Content-Type')?.split(';')[0], correlation: r.headers.get('X-Request-ID')});
  if (!r.ok) return JSON.stringify({s: r.status, retry: r.headers.get('Retry-After')});
  const t = await r.text();
  return t.length > 16e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

// SYNOTtip číta z tej istej stránky počty, strom aj ponuku typov. Dekóduj ju iba raz.
const bytes = value => Buffer.isBuffer(value) ? value : Buffer.from(value, 'base64');
// Počet zápasov v zozname: pole 3 (UnpaginatedEventCount) na vrchu odpovede – ostatné polia sa preskočia.
export function eventCount(b64, missing = 0) {
  try {
    const b = bytes(b64);
    let p = 0;
    const vi = () => {
      let r = 0, s = 1, x, n = 0;
      do {
        if (p >= b.length || ++n > 10) throw new Error('pb');
        x = b[p++];
        r += (x & 127) * s;
        s *= 128;
      } while (x & 128);
      if (!Number.isFinite(r)) throw new Error('pb');
      return r;
    };
    while (p < b.length) {
      const tag = vi(), f = Math.floor(tag / 8), w = tag & 7;
      if (f <= 0) return -1;
      if (w === 0) { const v = vi(); if (f === 3) return v; }
      else if (w === 2) { const len = vi(); if (!Number.isSafeInteger(len) || len < 0 || p + len > b.length) return -1; p += len; }
      else if (w === 5) { if (p + 4 > b.length) return -1; p += 4; }
      else if (w === 1) { if (p + 8 > b.length) return -1; p += 8; }
      else return -1;
    }
    return missing;
  } catch (_) { return -1; }
}

// Pole protobuf správy -> [[číslo poľa, Buffer | číslo]]; wire 5/1 sa preskočí (v schéme nie sú).
const fields = b => {
  if (!Buffer.isBuffer(b)) throw new Error('pb');
  const out = []; let p = 0;
  const vi = () => {
    let r = 0, s = 1, x, n = 0;
    do {
      if (p >= b.length || ++n > 10) throw new Error('pb');
      x = b[p++];
      r += (x & 127) * s;
      s *= 128;
    } while (x & 128);
    if (!Number.isFinite(r)) throw new Error('pb');
    return r;
  };
  while (p < b.length) {
    const tag = vi(), f = Math.floor(tag / 8), w = tag & 7;
    if (f <= 0) throw new Error('pb');
    if (w === 0) out.push([f, vi()]);
    else if (w === 2) { const n = vi(); if (!Number.isSafeInteger(n) || n < 0 || p + n > b.length) throw new Error('pb'); out.push([f, b.subarray(p, p + n)]); p += n; }
    else if (w === 5) { if (p + 4 > b.length) throw new Error('pb'); out.push([f, 0]); p += 4; }
    else if (w === 1) { if (p + 8 > b.length) throw new Error('pb'); out.push([f, 0]); p += 8; }
    else throw new Error('pb');
  }
  return out;
};

// Zápasy jednej stránky zoznamu (pole 5 „Events“ v Base každej úrovne stromu); null = nedá sa prečítať.
// Miesta, kde zápasy visia, sú tie isté, ktoré prechádza serverový `walk()`.
const kids = (m, f) => m.filter(x => x[0] === f).map(x => x[1]);
// Zápasy jedného stromu kategórií (zoznam aj detail zdieľajú rovnakú štruktúru EventTree); throw = nečitateľné.
function treeEvents(tree) {
  const events = node => {                 // zápasy jednej úrovne: Base (pole 1) -> Events (pole 5)*
    const base = kids(node, 1)[0];
    return Buffer.isBuffer(base) ? kids(fields(base), 5) : [];
  };
  const out = [];
  for (const sport of kids(fields(tree), 1)) {                    // L2 šport
    out.push(...events(fields(sport)));
    for (const country of kids(fields(sport), 4)) {               // L3 krajina
      out.push(...events(fields(country)));
      for (const league of kids(fields(country), 2)) out.push(...events(fields(league)));   // L4 súťaž
    }
  }
  return out;
}
function pageEventList(b64) {
  try {
    const tree = kids(fields(bytes(b64)), 1)[0];
    if (!Buffer.isBuffer(tree)) return null;
    return treeEvents(tree);
  } catch (_) { return null; }
}
// Iba diagnostika plného pokusu SYNOTtip. Pri výslovnej nule smie EventTree chýbať,
// ale poškodený strom ani náhradná nula z eventCount() nie sú prázdna kategória.
function explicitZeroPage(rv, data, n) {
  try {
    if (n > 0 || eventCount(data, -1) !== 0) return false;
    // Buffer toleruje chybnú base64. Over aj poslednú štvoricu bez kópie celej stránky.
    const tail = data.subarray(-(data.length % 3 || 3)).toString('base64');
    if (rv.length % 4 || !/^[A-Za-z0-9+/]+={0,2}$/.test(rv) || !rv.endsWith(tail)) return false;
    const top = fields(data);
    if (kids(top, 3).length !== 1 || kids(top, 1).length !== (n === 0 ? 1 : 0)) return false;
    for (const game of kids(top, 2)) fields(game); // nečitateľné AvailableGames
    return true;
  } catch (_) { return false; }
}
// Obsah detailu GetWebStandardEventExt pre cielenú revalidáciu: natívne ID zápasu, ID všetkých trhov/výberov
// a výbery zoskupené podľa natívneho ID trhu (výber patrí LEN svojmu trhu – krížové párovanie je chyba).
// Ext pole 1 = EventResp -> pole 1 EventTree (rovnaký strom ako zoznam); Event pole 6
// GameGroups -> pole 3 Games -> pole 6 Details; Detail pole 1 = ID (varint, v kontrakte desiatkový reťazec),
// pole 4 Odds -> pole 1 TipID (reťazec). null = nečitateľné alebo cudzie; stavy výberov sa tu neposudzujú
// (dôveryhodnosť a stavy kontroluje brána).
export function detailContents(b64) {
  try {
    const resp = kids(fields(Buffer.from(b64, 'base64')), 1)[0];
    if (!Buffer.isBuffer(resp)) return null;
    const tree = kids(fields(resp), 1)[0];
    if (!Buffer.isBuffer(tree)) return null;
    const events = treeEvents(tree);
    if (events.length !== 1) return null;
    const ev = fields(events[0]), eventId = kids(ev, 1)[0];
    if (!Number.isSafeInteger(eventId) || eventId <= 0) return null;
    const marketIds = [], selectionIds = [], selectionsByMarket = {};
    for (const group of kids(ev, 6)) for (const game of kids(fields(group), 3)) for (const det of kids(fields(game), 6)) {
      const df = fields(det), mid = kids(df, 1)[0];
      if (!Number.isSafeInteger(mid)) continue;
      const midS = String(mid);
      marketIds.push(midS);
      const mine = selectionsByMarket[midS] || (selectionsByMarket[midS] = []);
      for (const odd of kids(df, 4)) {
        const tid = kids(fields(odd), 1)[0];
        if (Buffer.isBuffer(tid)) { const s = tid.toString('utf8'); selectionIds.push(s); mine.push(s); }
      }
    }
    return {eventId, marketIds, selectionIds, selectionsByMarket};
  } catch (_) { return null; }
}
// Počet zápasov v jednej stránke zoznamu – podľa neho sa posúva Skip; -1 = nedá sa prečítať.
export function pageEvents(b64) {
  const list = pageEventList(b64);
  return list ? list.length : -1;
}
// Natívny Event: 1 = Id, 4 = Timestamp {1: milisekundy od epochy}.
function pageEventIds(events, from, to) {
  try {
    const ids = [];
    for (const event of events) {
      const f = fields(event), id = kids(f, 1)[0];
      if (!Number.isSafeInteger(id) || id <= 0) return null;
      if (to) {
        const ts = kids(f, 4)[0];
        const ms = Buffer.isBuffer(ts) && kids(fields(ts), 1)[0];
        if (!Number.isSafeInteger(ms) || ms < from || ms >= to) return null;
      }
      ids.push(id);
    }
    return ids;
  } catch (_) { return null; }
}
// Typy trhov, ktoré zápasy stránky naozaj nesú: Event pole 6 GameGroups -> pole 3 Games -> pole 1 ID („19d…“, typ pred „d“).
// Hlavný typ športu (napr. 19 „Zápas“) v AvailableGames nie je; zoznam bez GameIds ho vráti a tu sa naučí.
export function pageGames(b64) {
  return gamesIn(pageEventList(b64));
}
function gamesIn(events) {
  const out = new Set();
  try {
    for (const ev of events || []) for (const group of kids(fields(ev), 6)) for (const game of kids(fields(group), 3)) {
      const id = kids(fields(game), 1)[0];
      const head = Buffer.isBuffer(id) ? Number(id.toString('utf8').split('d', 1)[0]) : NaN;
      if (Number.isInteger(head) && head > 0 && head <= MAX_GAME_ID) out.add(head);
    }
  } catch (_) { return []; }
  return [...out].sort((a, b) => a - b);
}
// Športy z katalógu GetWebStandardCategories: pole 1 -> pole 1* (prvá úroveň: Base pole 1 {Id, Name}, podkategórie pole 4*).
// Berie sa len prvá úroveň s podkategóriami; skratky („NHL“, „Extraliga“) podkategórie nemajú. [] = nedá sa prečítať.
export function catalogueSports(b64) {
  try {
    const root = kids(fields(Buffer.from(b64, 'base64')), 1)[0];
    if (!Buffer.isBuffer(root)) return [];
    const out = [];
    for (const cat of kids(fields(root), 1)) {
      const f = fields(cat), base = kids(f, 1)[0];
      const id = Buffer.isBuffer(base) ? kids(fields(base), 1)[0] : null;
      const n = Buffer.isBuffer(id) ? Number(id.toString('utf8')) : NaN;
      if (kids(f, 4).length && Number.isInteger(n) && n > 0) out.push(n);
    }
    return [...new Set(out)];
  } catch (_) { return []; }
}

// Typy trhov z filtra športu: pole 2 = AvailableGames (GameFilterItem: pole 1 = Id). Syntetické „Zápasy“
// 18446744073709551517 a nulu vynechá – také id server v GameIds odmietne (HTTP 400). Prázdne pole = nedá sa prečítať.
export function availableGames(b64) {
  try {
    const out = new Set();
    for (const [f, item] of fields(bytes(b64))) {
      if (f !== 2 || !Buffer.isBuffer(item)) continue;
      const id = fields(item).find(x => x[0] === 1);
      if (id && typeof id[1] === 'number' && id[1] > 0 && id[1] <= MAX_GAME_ID) out.add(id[1]);
    }
    return [...out].sort((a, b) => a - b);
  } catch (_) { return []; }
}

// Meškanie, od ktorého sa práca hlási ako materiálna (rast tempa); pod ním sa tempo neučí nahor.
const MATERIAL_BACKLOG = 3;
// Prístupové odmietnutie (401/403/407/429/overovacia stránka) je pre obe stránky terminálne: nič sa neopakuje,
// relácia sa neobnovuje a stránka sa kvôli nemu nenačítava. Natívne pozorovanie zo 29. 11. 2026 (sporadické 401
// aj pri platnom anonymnom kľúči, natívna aplikácia na ne nereaguje) je zachytené v INTEGRATION.md ako história;
// prevádzka ho ako výnimku neakceptuje. Historické kľúče stavu `renewals`/`fresh401` sa ignorujú.
// Posledné rozboré detaily pre cielenú revalidáciu (najviac VERIFY_CACHE_MAX; LRU vloženie).
const VERIFY_CACHE_MAX = 128;
const F2_HOURS = 72;              // hodiny UTC, nie lokálne kalendárne dni
const F2_TTL = 300;               // kandidátsky TTL PREMATCH (C2 unified_300s), nezvyšovať kvôli F2
// Každá povolená kategória začína plným kolom; zúžené kolo musí potvrdiť brána.

// R10: p95 zoznamov 28 / ostatných 1517 / 120 ms. Spoločná EWMA závisí od podielu
// futbalu, nie iba od spomalenia. Mení sa len test latencie, nie rozpočet ani surové RTT.
class SynottipRate extends AdaptiveRate {
  constructor(...args) {
    super(...args);
    const saved = this.d.load?.()?.synottip_latency;
    this.references = {football: 1500, lists: 120, detail: this.baseline || 120};
    this.pendingSamples = {football: [], lists: [], detail: []};
    for (const key of Object.keys(this.references)) {
      const ms = saved?.[key];
      if (Number.isFinite(ms) && ms > 0 && ms <= FETCH_TIMEOUT * 1000) this.references[key] = ms;
    }
  }
  reset(now) {
    super.reset(now);
    this.samples = {football: [], lists: [], detail: [], unknown: []};
  }
  latencyClass(request) {
    if (!request || request.method !== 'POST') return;
    const prefix = SITES.synottip.origin + API;
    if (request.url === prefix + 'GetWebStandardEventExt') return 'detail';
    if (request.url !== prefix + 'GetWebStandardEvents' || !request.postData) return;
    try {
      const id = Number(JSON.parse(request.postData).CategoryID);
      if (Number.isSafeInteger(id) && id > 0) return id === 28 ? 'football' : 'lists';
    } catch { /* Neúplný POST: pôvodný prah. */ }
  }
  recordTransportTiming(queue, ms, key = 'unknown') {
    const before = this.timed;
    super.recordTransportTiming(queue, ms);
    if (this.timed > before) {
      const bucket = typeof key === 'string' && Object.hasOwn(this.samples, key) ? key : 'unknown';
      this.samples[bucket].push(ms);
    }
  }
  latencyExceeded(p95) {
    if (!this.transportTimed || this.samples.unknown.length === this.timed) return super.latencyExceeded(p95);
    let slow = 0;
    for (const [key, values] of Object.entries(this.samples)) {
      const n = values.length, base = this.references[key] ?? this.baseline;
      if (!n || !base) continue;
      const threshold = Math.max(1.8 * base, base + 150);
      let over = 0;
      for (const ms of values) if (ms > threshold) over++;
      // Menšinová trieda sa nesmie stratiť pod 5 % celku. Nestačí jediná odľahlá vzorka.
      if (key !== 'unknown' && over >= 2 && over * 20 > n) return true;
      slow += over;
    }
    // p95(latencia / vlastný prah) > 1, bez prepisu meraní pre Inspector a F2.
    return slow * 20 > this.timed;
  }
  learnLatency(p95, braked) {
    super.learnLatency(p95, braked);
    const next = {...this.references};
    for (const key of Object.keys(next)) {
      const values = this.samples[key];
      if (!values.length) continue;
      if (values.length >= 20) {
        const tail = Math.min(FETCH_TIMEOUT * 1000, values.slice().sort((a, b) => a - b)[Math.ceil(0.95 * values.length) - 1]);
        // Na minime musí do rozpočtu vojsť aj samotná menšinová trieda.
        if (!braked || tail * this.current <= 1000) {
          next[key] = 0.8 * next[key] + 0.2 * tail;
          this.pendingSamples[key] = [];
        }
      } else {
        const batchTail = Math.min(FETCH_TIMEOUT * 1000, values.slice().sort((a, b) => a - b)[Math.ceil(0.95 * values.length) - 1]);
        if (braked && batchTail * this.current > 1000) continue;
        const pend = this.pendingSamples[key];
        pend.push(...values);
        if (pend.length >= 20) {
          const tail = Math.min(FETCH_TIMEOUT * 1000, pend.slice().sort((a, b) => a - b)[Math.ceil(0.95 * pend.length) - 1]);
          if (!braked || tail * this.current <= 1000) next[key] = 0.8 * next[key] + 0.2 * tail;
          this.pendingSamples[key] = [];
        }
      }
    }
    this.references = next;
  }
  save(extra) {
    super.save({...extra, synottip_latency: this.references});
  }
}

export class TiposCollector {
  #fullAttempts;
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan() -> /api/ingest-wanted,
  //     say(...), cfg, load(), save(obj), api?}; load/save sú merge (main.mjs `collectorState`) a kľúč relácie v nich nikdy nie je.
  // `api` (fetch gateway, main.mjs) zapne C4 verify poller (len Synottip); `networkPaced` = sieťový permit
  // karty (main.mjs) už drží tempo – kolektor potom vlastné pace() nevolá, len zaznamenáva výsledky.
  constructor(d) {
    this.d = d;
    this.networkPaced = d.networkPaced === true;
    this.S = d.site || SITES.tipos;                 // ktorá stránka (Tipos / Synottip); nastavenia majú predponu podľa nej
    const c = d.cfg || {}, k = this.S.site;
    this.rpsMax = Math.min(10, Math.max(0.2, Number(c[k + '_rps']) || 5));
    // Jeden regulátor na stránku: učí sa z odpovedí (adaptive-rate.mjs) a spolu s ním sa ukladá legacy
    // `cap`/`blockedUntil`. Bez `"${site}_hard_max_rps"` je stropom pôvodné tempo. Autoritatívny hardLimit
    // sa odvodzuje z OVERENEJ centrálnej konfigurácie (bookmakers_central.effective_ceiling_rps, najviac
    // technický strop platformy 10/s); bez nej zostáva Synottip na bezpečnom 1/s (historický autorizovaný
    // rozpočet source_budgets.json `authorized_max_rps: 1.0`). Operátorský `synottip_hard_max_rps` môže
    // výsledný strop len znížiť (adaptive-rate.mjs clamp), nikdy ho nezvýši nad centrálny. Tipos: technický
    // strop 10/s rovnako cez centrálu, bez nej zachované 10 (doterajší produkčný strop).
    const centralCeiling = Number(d.cfg && d.cfg.bookmakers_central && d.cfg.bookmakers_central.effective_ceiling_rps);
    const hardLimit = k === 'synottip'
      ? (Number.isFinite(centralCeiling) && centralCeiling > 0 ? Math.min(10, centralCeiling) : 1)
      : (Number.isFinite(centralCeiling) && centralCeiling > 0 ? Math.min(10, centralCeiling) : 10);
    // legacyRps (implicitné tempo aj implicitný hard) nesmie byť stropom učenia: initial ostáva na
    // konzervatívnom rpsMax, ale implicitný hard je autoritatívny hardLimit – operátorský kľúč ho len zníži.
    // Preto sa regulátor dostáva s kópiou cfg, kde chýbajúci `${site}_hard_max_rps` doplní hardLimit.
    const rateCfg = {...c};
    if (!Number.isFinite(Number(rateCfg[k + '_hard_max_rps']))) rateCfg[k + '_hard_max_rps'] = hardLimit;
    const Rate = k === 'synottip' ? SynottipRate : AdaptiveRate;
    this.limiter = new Rate({...d, cfg: rateCfg}, k, this.rpsMax, 1, hardLimit, false, 0.2);
    this.listSec = Math.max(5, Number(c[k + '_list_sec']) || 10);
    this.hours = Math.min(168, Math.max(6, Number(c[k + '_hours']) || 32));
    const st = (d.load && d.load()) || {};
    this.paged = k === 'synottip';
    if (this.paged) this.#fullAttempts = new Map();
    // `"${site}_sports"` zúži zber na vymenované športy. Tipos: len doložené SITE_SPORTS. Synottip: posledný katalóg
    // (uložený v stave, inak SITE_SPORTS); typy trhov a hlavné typy športov sa tiež pamätajú cez nové načítanie stránky.
    this.only = Array.isArray(c[k + '_sports']) ? new Set(c[k + '_sports'].map(Number)) : null;
    const saved = o => (o && typeof o === 'object' && !Array.isArray(o) ? o : {});
    this.catAt = this.paged ? Number(st.catAt) || 0 : 0;
    this.sports = this.pick(this.paged && Array.isArray(st.catalogue) && st.catalogue.length ? st.catalogue : SITE_SPORTS[k]);
    this.mains = new Map(this.paged ? Object.entries(saved(st.mains)).map(([id, l]) => [Number(id), new Set(Array.isArray(l) ? l.map(Number) : [])]) : []);
    const games = this.paged ? saved(st.games) : {};
    this.games = new Map(this.sports.map(id => [id, (Array.isArray(games[id]) ? games[id].map(Number) : GAME_IDS[id] || []).slice()]));   // typy trhov, o ktoré sa žiada
    this.available = new Map(); this.noted = new Set();     // AvailableGames: dôkaz ponuky športu (ohlási sa raz)
    // Zoznam športu so všetkými čítanými trhmi naraz (GameIds). false = len hlavný trh ako predtým.
    this.full = c[k + '_full'] !== false;
    // Detaily zápasov: pri plných zoznamoch ich netreba (všetko je v zozname); true ich zapne navyše.
    this.details = c[k + '_details'] === true || !this.full;
    // Stránkovanie zoznamu: Synottip vracia najviac `Top` zápasov a ďalšie sa pýtajú cez Skip (archív synottip.js:278-302,
    // tam predvolene Top 500 / 6 strán). Tipos ostáva na jednej požiadavke Top 1000 ako doteraz.
    // Synottip: stránkovanie a katalóg športov.
    // Synottip so všetkými typmi trhov: futbal 500 zápasov = 16,5 MB (29. 11. 2026). 100 na stránku: pri 200 trvala
    // stránka futbalu 2,6–3,6 s (7,3 MB, pasívne CDP 30. 11. 2026), čo 15 % požiadaviek obehu posúvalo nad latenčnú
    // brzdu regulátora (p95 > 1,8 × baseline) a tempo uviazlo na 0,25/s.
    this.pageSize = this.paged ? Math.min(1000, Math.max(1, Number(c.synottip_page_size) || 100)) : 1000;
    this.maxPages = this.paged ? Math.min(30, Math.max(1, Number(c.synottip_max_pages) || 20)) : 1;
    // F2 (Synottip): explicitný opt-in športov so striedanou ohraničenou dávkou (`synottip_f2_sports`);
    // chýba/prázdne/neplatné = všetko nezfiltrované (pôvodné správanie). Overujú sa celé kladné ID.
    // Stav striedania je len v pamäti procesu – reštart znamená plnú dávku pre každú kategóriu.
    this.f2Sports = new Set(k === 'synottip' && Array.isArray(c.synottip_f2_sports)
      ? c.synottip_f2_sports.map(Number).filter(x => Number.isInteger(x) && x > 0 && x <= MAX_GAME_ID) : []);
    this.f2Last = new Map();      // id -> posledné celé kolo použiteľné ako základ nasledujúceho filtra
    this.f2Timing = new Map();   // id -> posledné celé stránkovanie, aj pri športoch bez filtra
    this.f2FullDue = new Map();   // id -> deadline plného kola (rezerva pre zdieľaný seriálový plánovač)
    this.f2BadCat = new Set();    // id s neprešlým filtrom (HTTP 400 / neoverené dátumy); najbližšie kolo plné
    this.f2Attempt = new Map();  // id -> posledný pokus a jeho zdrojové plné kolo
    this.f2Counts = new Map();
    this.blockedUntil = Number(st.blockedUntil) || 0;
    // tri načítania stránky po sebe skončili odmietnutým kľúčom -> 30 min stáť
    if ((Number(st.denied) || 0) >= 3 && d.now() - (Number(st.deniedAt) || 0) < 900) {
      this.blockedUntil = Math.max(this.blockedUntil, d.now() + 30 * 60);
      d.save && d.save({blockedUntil: this.blockedUntil, denied: 0});
      d.say && d.say(this.S.label + ': stránka opakovane odmieta požiadavky – zber 30 min stojí.');
    }
    this.deniedBefore = (Number(st.denied) || 0) < 3 ? (Number(st.denied) || 0) : 0;
    this.last = 0; this.listAt = new Map(); this.lastDetail = new Map(); this.attempt = new Map();
    this.detailInflight = new Map();               // EventID -> zdieľaná upstream požiadavka (dedup verify/bežného detailu)
    this.verifyWanted = new Map();                 // EventID -> počet aktívnych C4 verify žiadostí čakajúcich na receipt
    this.verifyCache = new Map();                  // EventID -> {at, detailContents} posledného čerstvého detailu
    this.verifyPollMs = Math.max(50, Number(d.verifyPollMs) || 1000);
    this._verifyTimer = null;
    this.verifyPoller = this.S.site === 'synottip' && d.api ? this.attachVerifyPoller() : null;
    this.counts = {}; this.denied = 0; this.session = null; this.bootAt = 0;
    if (this.S.site === 'synottip') {
      this.lastSuccess = new Map();
      this.refused = 0;
    }
    this.stat = {ok: 0, fail: 0, timeout: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, born: d.now(), err: '', lists: 0, details: 0,
      requests: 0, verifyOk: 0, verifyFail: 0};
    this.wrongHost = 0; this.pageFail = 0;
  }
  get rate() { return this.limiter.current; }
  blocked() { return this.d.auth401?.stopped || this.d.auth401?.paused || this.limiter.paused() || this.d.now() < this.blockedUntil || siteOff(this.d, this.S.site); }
  get events() { return Object.values(this.counts).reduce((a, b) => a + b, 0); }
  // Práca: `overdue` = ciele po termíne, `pending` = ciele vôbec (zoznamy športov + zápasy z plánu).
  // Tempo smie rásť len pri materiálnom meškaní (MATERIAL_BACKLOG).
  work() {
    const n = this.d.now(), hot = this.details ? new Set(this.ids('hot')) : new Set(), wanted = this.details ? this.ids('wanted') : [];
    // Jeden snapshot prekrytia na jedno work(): goal() ho inak alokuje pre každý zápas `wanted`.
    const snap = wanted.length ? overlapSnapshot(this.d.plan(), this.S.site) : null;
    let overdue = 0;
    for (const id of this.sports) if (n - (this.listAt.get(id) || 0) >= this.listSec) overdue++;
    for (const id of hot) if (this.due(id, this.hotSec)) overdue++;
    wanted.forEach((id, i) => { if (!hot.has(id) && this.due(id, this.goal(i, id, snap))) overdue++; });
    return {pending: this.sports.length + new Set([...hot, ...wanted]).size, overdue};
  }
  workload() { return this.work().overdue; }
  pressure() { return this.workload() >= MATERIAL_BACKLOG; }
  // Terminálny stav (401/403/407/429/overovacia stránka): 30 min stop (dlhší Retry-After platí), tempo na 75 %,
  // hlásenie bráne = trvalý miestny zákaz. Nič sa NEopakuje a stránka sa NEnačítava znova.
  async restrict(startedAt, kind, status, retry, context = null) {
    const n = this.d.now();
    if (n < this.blockedUntil) return;                     // prvá z rozbehnutých odpovedí hlási, ostatné len čakajú
    this.blockedUntil = n + Math.max(1800, retry);
    this.limiter.restrict(startedAt, kind, Math.max(0.2, this.rate * 0.75), this.blockedUntil);      // uloží cap+blockedUntil+adaptive_rate
    await this.d.upload({url: this.S.origin + '/__surebet_blocked', body: null, data: {status, until: this.blockedUntil * 1000, ...context}});
    this.stat.err = 'HTTP ' + status;
    this.d.say && this.d.say(`${this.S.label}: ${status === 'challenge' ? 'overovacia stránka' : 'HTTP ' + status}` +
      ` pri ${kind} – prístup zastavený, obnovu povoľuje operátor`);
  }
  // Transportné jadro jednej požiadavky (HTTP úroveň): pace drží sieťový permit karty; učenie výsledku
  // cez limiter rovnako ako doteraz. Vráti {j, settle} pri HTTP 200 s čitateľnou JSON obálkou – výsledkový
  // verdikt (ok/invalid) zaznamená volajúci. null = transient/redirect/challenge/zlý host/neodoslané.
  async _issue(ep, body, kind, demand, mode = null, capture = null) {
    const policy = this.d.auth401;
    if (policy && (this.blocked() || policy.held(ep, body))) return null;
    if (!this.networkPaced && !(await this.limiter.pace(() => this.blocked()))) return null;
    // Po čakaní na bootstrap/tempo už plán nemusí patriť tejto práci.
    if (capture && (this.blocked() || this._captureBinding() !== capture.binding)) return null;
    const startedAt = this.d.now();
    const admitted = this.admitted, refused = this.refused;
    const attempt = coopAttempt(this);
    const settle = (outcome, retry = 0) => this.limiter.observe(startedAt, outcome, kind, outcome === 'ok' && demand, retry);
    let r;
    try {
      const raw = await this.d.evalAsync(fetchExpression(ep, body, this.S.host));
      if (capture) capture.at = this.d.now(); // príjem z CDP, ešte pred rozborom a čakaním na upload
      r = JSON.parse(raw);
    } catch (error) {
      if (attempt?.unsent) {
        if (ep === INIT_API) this.bootAt = 0;
        return null;
      }
      // Požiadavka, ktorú CDP ani neodoslal (karta/relácia zanikla), nie je chyba zdroja – tempo sa z nej neučí.
      if (error?.code !== 'CDP_NOT_SENT') settle('transient');
      this.last = this.d.now(); this.stat.timeout++; this.stat.lastFail = this.d.now(); this.stat.lastStatus = -1; this.pageFail++;
      return null;
    } finally { attempt?.close(); }
    if (r.s === 0 && attempt?.unsent) {
      if (ep === INIT_API) this.bootAt = 0;
      return null;
    }
    // Fetch.failRequest aj strata spojenia vracajú s:0. Ak medzitým prešiel čo i len jeden
    // permit, výsledok môže patriť odoslanej požiadavke a nesmieme ho potlačiť.
    if (r.s === 0 && this.networkPaced && this.refused > refused && this.admitted === admitted) return null;
    this.last = this.d.now();
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }
    this.stat.requests++;      // požiadavka skutočne odišla zo stránky (rovnaké počítanie ako nike/stake/tipsport)
    const retry = retryAfter(r.retry, this.d.now());
    // Súbežný Retry-After počas brzdy nemení dôvod poslednej úpravy v AdaptiveRate.
    if (this.S.site === 'synottip' && retry > 0 && this.limiter.paused()) this.retryDuringPause = true;
    const meta = this.lastSuccess && {at: this.last, endpoint: apiPath(ep), operation: ep.split('/').pop(),
      method: 'POST', category: /^\d{1,10}$/.test(String(body.CategoryID)) ? Number(body.CategoryID) : null,
      skip: Number.isSafeInteger(body.Skip) ? body.Skip : null, top: Number.isSafeInteger(body.Top) ? body.Top : null,
      mode, game_ids: Array.isArray(body.GameIds) ? body.GameIds.length : 0, status: r.s};
    if (meta && r.s === 401) {
      const incident = {request: meta, last_success: this.lastSuccess.get(ep) ?? null,
        content_type: ['application/json', 'text/html', 'text/plain', 'application/problem+json'].includes(r.mime) ? r.mime : null,
        retry_after_sec: r.retry ? retry : null,
        correlation_id: /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(r.correlation) ? r.correlation : null};
      try {
        this.d.say?.(`Synottip: Upstream HTTP 401 — cause not established. ${JSON.stringify(incident)}`);
        this.d.save?.({last_upstream_401: incident});
      } catch { /* Zlyhanie diagnostiky nesmie oddialiť STOP. */ }
      if (policy) {
        this.stat.fail++; this.stat.lastFail = this.last;
        this.stat.err = 'auth_required: HTTP 401';
        let result;
        try {
          result = policy.record({...meta, id: r.id, at: r.at, scope: policy.scope(ep, body)}, retry,
            ep === 'GetWebStandardEvents' ? this.listSec : 15);
        } catch {
          this.d.say?.('Synottip: 401 sa nepodarilo bezpečne zaevidovať; zber zastavený.');
          await this.restrict(startedAt, kind, 'denied', retry);
          return null;
        }
        if (result === 'stop') {
          await this.restrict(startedAt, kind, 401, retry, {operation: meta.operation, category: meta.category, threshold: 10});
        } else if (result === 'observe') settle('other', retry);
        return null;
      }
    }
    if (r.s === 'redirect' || restrictedStatus(r.s)) {
      await this.restrict(startedAt, kind, r.s, retry, meta && r.s === 401 ? {operation: meta.operation, category: meta.category} : null);
      return null;
    }
    if (r.s !== 200) { settle(statusOf(r.s), retry); this.stat.fail++; this.stat.lastFail = this.d.now(); if (r.s === 0) this.pageFail++; return null; }
    let j;
    try { j = JSON.parse(r.t); }
    catch (_) {
      if (looksHtml(r.t)) { await this.restrict(startedAt, kind, 'challenge', 0); return null; }
      settle('invalid'); this.stat.fail++; this.stat.lastFail = this.d.now(); return null;
    }
    return {j, settle, meta};
  }
  // Bootstrap anonymného tokenu relácie vlastným fetchom stránky. Pri zakázaných skriptoch stránka sama
  // žiadne požiadavky nerobí (žiadne čítanie kľúča z jej prevádzky) – zberač si ho vydá rovnakým tvarom
  // ako natívny klient (api.py). Token žije len v pamäti kolektora a používa sa iba v tej istej stránke.
  // Neúspech vydania = odmietnutý kľúč (denied) a najskôr ďalší pokus až po SESSION_RETRY_SEC – žiadne
  // opakovanie v slučke. Prístupové odmietnutie (401/403/407/429/challenge/redirect) cez restrict ako doteraz.
  async _bootstrap(kind = 'discovery') {
    if (this.session) return this.session;
    const n = this.d.now();
    if (n < this.bootAt + SESSION_RETRY_SEC) return null;
    this.bootAt = n;
    const startedAt0 = this.d.now();
    const out = await this._issue(INIT_API, initBody(this.S.site), kind, false);
    if (!out) return null;               // transient/redirect/challenge – prístupové odmietnutie už hlási restrict, žiadne denied
    const j = out.j;
    if (!j || j.Result !== 1 || typeof j.Token !== 'string' || !j.Token) {
      // 200 bez platného anonymného kľúča (výzva/odmietnutie účtu, neznáma auth obálka) je odmietnutie
      // prístupu, NIE len vypršanie: STOP cez rovnakú terminálnu cestu ako 401/403/429 – žiadne opätovné
      // vydanie tokenu ani reinicializácia relácie. 'denied' = trvalý zákaz do obnovy operátorom (brána).
      out.settle('invalid');
      this.stat.fail++; this.stat.lastFail = this.d.now();
      if (this.paged) this.d.say?.(`Synottip: bootstrap denied; Result=${Number.isSafeInteger(j?.Result) ? j.Result : 'unknown'}`);
      await this.restrict(startedAt0, kind, 'denied', 0);
      return null;
    }
    out.settle('ok');
    if (out.meta) this.lastSuccess.set(INIT_API, out.meta);
    this.stat.ok++; this.stat.lastOk = this.d.now(); this.pageFail = 0; this.stat.err = '';
    this.session = {tok: j.Token, lang: 17};
    return this.session;
  }
  async get(ep, body, mode = null, renewed = false, capture = null) {
    if (this.blocked()) return null;
    if (capture && this._captureBinding() !== capture.binding) return null;
    const kind = ep === 'GetWebStandardEventExt' ? 'refresh' : 'discovery';
    const t = await this._bootstrap(kind);      // relácia sa vydáva v triede prvej skutočnej požiadavky
    if (!t) return null;
    const out = await this._issue(ep, {LanguageID: t.lang || 17, Token: t.tok, ...body}, kind, this.pressure(), mode, capture);
    if (!out) return null;
    const j = out.j;
    if (this.paged && j?.Result === 2) {
      out.settle('other');
      return null;  // Bez payloadu neobnovuj čerstvosť ani úplnosť stránky.
    }
    if (j?.Result !== 1 || typeof j.ReturnValue !== 'string' || !j.ReturnValue) {
      out.settle('invalid');
      this.stat.fail++; this.stat.lastFail = this.d.now();
      this.session = null;
      if (this.paged && !renewed && (j?.Result === 0 || j?.Result === 3)) {
        this.bootAt = -Infinity;  // Jedna obnova existujúcej relácie; _issue stále drží pacing a STOP.
        return this.get(ep, body, mode, true, capture);
      }
      if (this.paged) this.d.say?.(`Synottip: API envelope denied; Result=${Number.isSafeInteger(j?.Result) ? j.Result : 'unknown'}`);
      await this.restrict(this.d.now(), kind, 'denied', 0);
      return null;
    }
    out.settle('ok');
    if (out.meta) this.lastSuccess.set(ep, out.meta);
    if (this.deniedBefore) { this.deniedBefore = 0; this.d.save && this.d.save({denied: 0}); }
    this.denied = 0; this.stat.ok++; this.stat.lastOk = this.d.now(); this.pageFail = 0; this.stat.err = '';
    return j.ReturnValue;
  }
  // AvailableGames = dôkaz, ktoré typy trhov šport naozaj ponúka. Synottip ďalšou dávkou žiada GAME_IDS ∪ posledné
  // AvailableGames ∪ hlavné typy športu (typy v zápasoch, ktoré AvailableGames nemá – napr. 19 „Zápas“); dávka žiada
  // počas všetkých strán tie isté typy. Tipos žiada len GAME_IDS a nový typ raz ohlási.
  noteGames(id, adv, events) {
    this.available.set(id, adv.length);
    const known = this.games.get(id) || [];
    if (this.paged) {
      const mains = this.mains.get(id) || new Set();
      for (const g of gamesIn(events)) if (!adv.includes(g)) mains.add(g);
      this.mains.set(id, mains);
      const next = [...new Set([...(GAME_IDS[id] || []), ...adv, ...mains])].sort((a, b) => a - b);
      if (next.join() === known.join()) return;
      this.games.set(id, next);
      this.d.save && this.d.save({games: Object.fromEntries(this.games), mains: Object.fromEntries([...this.mains].map(([k, v]) => [k, [...v]]))});
      this.d.say && this.d.say(`${this.S.label}: šport ${id} ponúka ${adv.length} typov trhov – ďalšia dávka žiada ${next.length} (GAME_IDS ∪ AvailableGames ∪ hlavné typy)`);
      return;
    }
    if (!adv.length || !adv.some(g => !known.includes(g)) || this.noted.has(id)) return;
    this.noted.add(id);
    this.d.say && this.d.say(`${this.S.label}: šport ${id} ponúka typy trhov ${adv.join(', ')}; žiadame ${known.join(', ')}`);
  }
  // Športy, ktoré sa zbierajú: Tipos len doložené SITE_SPORTS; obe stránky zúži `"${site}_sports"`.
  pick(list) {
    return [...new Set(list.map(Number))].filter(x => (this.paged || SITE_SPORTS.tipos.includes(x)) && (!this.only || this.only.has(x)));
  }
  // Katalóg športov (Synottip, každých CATALOGUE_SEC): nové športy sa začnú zbierať, stiahnuté sa prestanú žiadať.
  async catalogue() {
    this.catAt = this.d.now();
    this.d.save && this.d.save({catAt: this.catAt});
    const rv = await this.get('GetWebStandardCategories', catalogueBody());
    if (!rv) return null;
    const found = catalogueSports(rv);
    if (!found.length) { this.stat.err = 'katalóg športov sa nedá prečítať'; return null; }
    const next = this.pick(found);
    if (next.join() !== this.sports.join()) {
      const added = next.filter(x => !this.sports.includes(x)), gone = this.sports.filter(x => !next.includes(x));
      this.d.say && this.d.say(`${this.S.label}: katalóg ponúka ${found.length} športov` + (added.length ? `, pridané ${added.join(', ')}` : '') + (gone.length ? `, stiahnuté ${gone.join(', ')}` : ''));
    }
    for (const id of next) if (!this.games.has(id)) this.games.set(id, (GAME_IDS[id] || []).slice());
    for (const id of this.sports) if (!next.includes(id)) {
      this.#fullAttempts?.delete(id);
      this.f2Timing.delete(id);
      this.f2Last.delete(id);
      this.f2FullDue.delete(id);
    }
    this.sports = next;
    this.d.save && this.d.save({catalogue: found});
    return rv;
  }
  f2eligible(id) { return this.paged && this.f2Sports.has(id) && !this.f2BadCat.has(id); }
  _fullAck(id, pass) { return (this.d.plan() || {}).full_pass?.synottip?.[id] === String(pass); }
  // Len pre lokálny status.json. Filter spotrebuje f2Last, výsledok plného pokusu tým nezaniká.
  #beginFull(id, pass) {
    const previous = this.#fullAttempts.get(id);
    if (!previous && (this.#fullAttempts.size >= 64 || !this.sports.includes(id))) return null;
    // Pri návrate hodín alebo kolízii milisekúnd sa starý ACK nedá odlíšiť od nového.
    const high = previous?.high ?? 0;
    const attempt = {high: Math.max(high, pass), ended: false,
      pass: Number.isSafeInteger(pass) && pass > high && !this._fullAck(id, pass) ? String(pass) : null};
    this.#fullAttempts.set(id, attempt);
    return attempt;
  }
  fullAttemptSnapshot() {
    const binding = this.captureBinding;
    if (!this.paged || this.disposed || !binding || this.d.off?.(this.S.site)) return null;
    // Generácia, epocha aj dôkaz musia pochádzať z jedného plánu. Čítanie nemení väzbu zberača.
    const plan = this.d.plan();
    if (plan?.generation?.synottip !== binding.generation ||
        plan?.capture_epoch?.synottip !== binding.capture_epoch) return null;
    const proof = plan.full_pass?.synottip;
    const counts = {confirmed: 0, unfinished: 0, unknown: 0, untracked: this.sports.length - this.#fullAttempts.size};
    for (const [id, attempt] of this.#fullAttempts) {
      if (!attempt.ended) counts.unfinished++;
      else if (attempt.pass && !Array.isArray(proof) && proof?.[id] === attempt.pass) counts.confirmed++;
      else counts.unknown++;
    }
    return counts;
  }
  _filteredAck(id) {
    const attempt = this.f2Attempt.get(id);
    const proof = (this.d.plan() || {}).filtered_pass?.synottip?.[id];
    return attempt && proof?.[0] === attempt ? proof[1] : null;
  }
  _f2Count(id, mode) {
    const counts = this.f2Counts.get(id) || {};
    counts[mode] = (counts[mode] || 0) + 1;
    this.f2Counts.set(id, counts);
  }
  filterPageCost() {
    if (this.blocked()) return 0;
    const limiter = this.limiter, sample = limiter.snapshot(), p95 = sample.latency_ms.p95;
    if (sample.sample_count < 20 || sample.success_rate < 0.98 || !p95 ||
        (limiter.n < 20 && limiter.n !== limiter.ok) ||
        (limiter.baseline && p95 > Math.max(limiter.baseline * 1.8, limiter.baseline + 150))) return 0;
    return limiter.margin / this.rate + p95 / 1000;
  }
  filterDeadline(id, now) {
    const last = this.f2Last.get(id);
    if (!last || !this.full || this.details || !this._fullAck(id, last.pass)) return 0;
    const pageCost = this.filterPageCost();
    if (!pageCost) return 0;
    // Odhad celej rotácie ako plnej, plus najviac jeden katalóg; sledovaný zápas musí vydržať ešte obnovu.
    let cycle = pageCost;
    for (const peer of this.sports) {
      const sample = this.f2Timing.get(peer);
      if (!sample || now - sample.start >= F2_TTL) return 0;
      cycle += Math.max(sample.duration, sample.pages * pageCost);
    }
    const due = last.start + F2_TTL - Math.max(last.duration, last.pages * pageCost) - FETCH_TIMEOUT;
    return now + Math.max(now - last.start, this.listSec, cycle) + FETCH_TIMEOUT < due ? due : 0;
  }
  uploadFull() {
    const q = this.d.uploadQueue;
    return q && (q.up.queue.length * 2 >= q.budget.keep || q.up.bytes * 2 >= q.budget.bytes);
  }
  // SYNOTtip: obe hodnoty z jedinej snímky plánu, aj pri generácii 0.
  // Hlásenie stavu iba číta plán, nesmie meniť rozpracované požiadavky.
  _plannedCapture() {
    const plan = this.d.plan?.();
    const generation = plan?.generation?.synottip, epoch = plan?.capture_epoch?.synottip;
    if (!Number.isSafeInteger(generation) || generation < 0 ||
        typeof epoch !== 'string' || !/^[0-9a-f]{12}$/.test(epoch)) return null;
    return {generation, capture_epoch: epoch};
  }
  // Pri rovnakej dvojici zostáva požiadavka zdieľaná. Rozpracovaná odpoveď si ponechá pôvodné značky.
  _captureBinding() {
    const planned = this._plannedCapture();
    if (!planned) return null;
    const prev = this.captureBinding;
    if (prev?.generation === planned.generation && prev.capture_epoch === planned.capture_epoch) return prev;
    if (prev) {
      this.detailInflight.clear();
      this.lastDetail.clear();
      this.attempt.clear();
      this.#fullAttempts.clear();
      this.f2Last.clear();
      this.f2FullDue.clear();
    }
    this.captureBinding = Object.freeze(planned);
    return this.captureBinding;
  }
  async list(id) {
    const binding = this.paged ? this._captureBinding() : null;
    if (this.paged && !binding) return null;
    const start = this.d.now(), pass = Math.round(start * 1000), dates = this.S.site === 'tipos';
    this.listAt.set(id, start);
    if (this._filteredAck(id) === 'fallback') this.f2BadCat.add(id);
    const base = this.f2Last.get(id);
    const enabled = this.f2eligible(id);
    const deadline = enabled && this.filterDeadline(id, start);
    const scoped = Boolean(deadline);
    const attempt = binding && !scoped && this.#beginFull(id, pass);
    let attemptTotal;
    if (this.paged && this.f2Sports.has(id)) {
      this.f2Last.delete(id);  // Po filtrovanom, nedokončenom alebo nepotvrdenom kole nasleduje plné.
      if (deadline) this.f2FullDue.set(id, deadline); else this.f2FullDue.delete(id);
      // f2BadCat (HTTP 400 / neoverené dátumy) sa nečistí sám: kategória ostáva plná do reštartu.
      // Inak by nepodporovaná kategória striedala plné/filtrované a opakovane pýtala nepodporovaný filter.
    }
    if (!scoped && this.f2Sports.size) this.f2Timing.delete(id);
    const end = scoped ? pass + F2_HOURS * 3600e3 : 0;
    if (scoped) {
      this.f2Attempt.set(id, String(base.pass));
      this._f2Count(id, 'attempts');
    }
    const games = this.games.get(id) || [];
    const seen = this.f2Sports.size ? new Set() : null;
    let skip = 0, declared = -1, consistent = true;
    for (let page = 0; page < this.maxPages; page++) {
      // Leave space for the next full page, verify receipts and an in-flight batch retry.
      while (this.uploadFull()) {
        if (this.disposed || this.blocked() || this.d.paused?.() || this.stopped?.()) return null;
        await this.d.sleep(100);
      }
      if (this.disposed || this.blocked() || this.d.paused?.() || this.stopped?.()) return null;
      if (scoped) {
        const pageCost = this.filterPageCost(), now = this.d.now();
        const remaining = Math.max(1, (declared < 0 ? base.pages : Math.ceil(declared / this.pageSize)) - page);
        const ownDue = base.start + F2_TTL - Math.max(base.duration, base.pages * pageCost) - FETCH_TIMEOUT;
        const fullDue = Math.min(deadline, ownDue);
        this.f2FullDue.set(id, fullDue);
        let nextDue = fullDue;
        for (const [peer, due] of this.f2FullDue) if (peer !== id) nextDue = Math.min(nextDue, due);
        if (!pageCost || now + Math.max(2 * FETCH_TIMEOUT, remaining * pageCost + FETCH_TIMEOUT) >= nextDue) {
          this.stat.err = 'F2: bez rezervy do expirácie alebo zhoršený stav – ďalšia dávka plná';
          this._f2Count(id, 'reserve_abort');
          return null;
        }
      }
      const body = listBody(id, scoped ? pass : this.d.now() * 1000, scoped ? F2_HOURS : this.hours,
        this.full, skip, this.pageSize, scoped || dates, games);
      const capture = binding && {binding};
      const rv = await this.get('GetWebStandardEvents', body, scoped ? 'F2' : 'full', false, capture);
      if (!rv) {
        if (scoped && this.stat.lastStatus === 400) {   // 400 = server nepodporuje filter pre TÚTO kategóriu,
          this.f2BadCat.add(id);                        // nie prístupový zákaz: žiadny 30-min stop, najbližšie plné
          this.stat.err = 'F2: HTTP 400 filtrovaného kola pre kategóriu ' + id + ' – ďalšie kolo plné';
        } else if (page) this.stat.err = 'zoznam prerušený na stránke ' + (page + 1) + '/' + this.maxPages;
        if (scoped) this._f2Count(id, 'response_abort');
        return null;
      }
      const captured = capture ? capture.at : this.d.now();
      const data = this.paged ? bytes(rv) : rv;
      const events = this.paged ? pageEventList(data) : null, n = events?.length ?? -1;
      if (!page) {
        this.stat.lists++;
        if (!scoped) this.noteGames(id, availableGames(data), events);
      }
      const total = eventCount(data, enabled ? -1 : 0);
      const done = n < this.pageSize || (total > 0 && skip + n >= total);
      if (seen) {
        const ids = events && pageEventIds(events, pass, end);
        if (!ids && scoped) {
          this.f2BadCat.add(id);   // neoverený dátum/ID: filter pre túto kategóriu do ďalšieho plného vypnutý
          this.stat.err = 'F2 vypnuté do ďalšieho plného kola: neoverený dátum alebo ID vo filtrovanej stránke';
          this.d.say && this.d.say(this.stat.err);
          this._f2Count(id, 'bounds_abort');
          return null;
        }
        if (!ids) consistent = false;
        for (const eventId of ids || []) {
          if (seen.has(eventId)) consistent = false;
          seen.add(eventId);
        }
        if (!page) declared = total;
        if (total < 0 || total !== declared || n > this.pageSize || skip + n > total ||
            (done && seen.size !== total)) consistent = false;
        if (scoped && !consistent) {
          this.stat.err = 'F2: neúplná filtrovaná dávka – ďalšia dávka plná';
          this._f2Count(id, 'pagination_abort');
          return null;
        }
      }
      if (!scoped && total >= 0) this.counts[id] = total;
      // Upload bez tokenu. Plné kolo má pass/page; From/To dokladá neautoritatívny rozsah.
      const meta = {CategoryID: body.CategoryID};
      if (this.paged) Object.assign(meta, {Skip: skip, Top: this.pageSize, GameIds: body.GameIds},
        scoped ? {From: body.From, To: body.To, full_pass: String(base.pass)} : {page, pass});
      // Lístky C4 vybavuj aj medzi stránkami, nie až po celom športe. Upload nečaká na poll.
      if (this.paged && !done) this.pollVerify();
      if (attempt && done && this._fullAck(id, pass)) attempt.pass = null; // ACK pred poslednou stranou
      await this.d.upload({url: this.S.origin + API + 'GetWebStandardEvents', ...binding, captured_at: this.paged ? captured : this.d.now(),
        data: {ReturnValue: rv}, body: JSON.stringify(meta)});
      if (binding && this._captureBinding() !== binding) return null;
      if (attempt) {
        // Aj bez F2 musí počet súhlasiť naprieč stránkami. Do stránkovania ani do f2Last nevstupuje.
        if (!page) attemptTotal = total;
        if (total !== attemptTotal || n > this.pageSize) attemptTotal = null;
        if (done) attempt.ended = total === 0 ? page === 0 && explicitZeroPage(rv, data, n)
          : consistent && n >= 0 && skip + n === attemptTotal;
      }
      if (!this.paged || done) {
        if (seen && !scoped && consistent && n >= 0) {
          const sample = {start, pass, pages: page + 1, duration: this.d.now() - start, seen};
          this.f2Timing.set(id, sample);
          // noteGames nahrádza pole pri zmene rozsahu. Brána uzná F2 len pre GameIds potvrdeného kola.
          if (enabled && games === this.games.get(id)) this.f2Last.set(id, sample);
          this.f2FullDue.delete(id);
        }
        return rv;
      }
      skip += n;
    }
    this.stat.err = 'zoznam nedokončený (' + this.maxPages + ' strán)';
    if (scoped) this._f2Count(id, 'pagination_abort');
    return null;
  }
  // Detail zápasu cez ten istý regulátor; súbežné žiadosti o ten istý EventID (verify + bežný zber)
  // zdieľajú jednu upstream požiadavku aj jeden upload na bránu (dedup podľa EventID počas letu).
  // Čas pozorovania sa zaznamená hneď pri prijatí (pred frontou uploadu) a protobuf sa rozborí raz
  // na skutočnú prácu – čakatelia len zdieľajú výsledok, nikdy neparzujú druhýkrát.
  async _fetchDetail(id, waitForReceipt, binding) {
    const capture = binding && {binding};
    const rv = await this.get('GetWebStandardEventExt', detailBody(id), null, false, capture);
    if (!rv) return null;
    const at = capture ? capture.at : this.d.now();
    const contents = detailContents(rv);
    const needReceipt = waitForReceipt || (this.verifyWanted.get(id) || 0) > 0;
    const payload = {url: this.S.origin + API + 'GetWebStandardEventExt', body: JSON.stringify({EventID: Number(id)}),
      data: {ReturnValue: rv}, ...binding, captured_at: at};
    const delivered = needReceipt
      ? await this.d.upload(payload, {waitForReceipt: true})
      : await this.d.upload(payload);
    if (needReceipt && delivered === false) return null;
    return {rv, at, contents, receiptConfirmed: needReceipt && delivered !== false};
  }
  async detail(id, opts) {
    const binding = this.paged ? this._captureBinding() : null;
    if (this.paged && !binding) return null;
    id = String(id);
    this.attempt.set(id, this.d.now());
    let job = this.detailInflight.get(id);
    if (!job) {
      job = this._fetchDetail(id, Boolean(opts?.waitForReceipt), binding).finally(() => {
        if (this.detailInflight.get(id) === job) this.detailInflight.delete(id);
      });
      this.detailInflight.set(id, job);
    }
    const out = await job;
    if (!out || (binding && this._captureBinding() !== binding)) return null;
    this.lastDetail.set(id, out.at); this.stat.details++;
    // Najnovší detail nahrádza čerstvosť nezávisle od obsahu: poškodený alebo cudzí záznam ruší
    // staré potvrdenie, aby ho nemohlo pokryť žiadne ďalšie verify. Ohraničené na VERIFY_CACHE_MAX.
    this.verifyCache.delete(id);
    if (out.contents) {
      this.verifyCache.set(id, {at: out.at, contents: out.contents});
      while (this.verifyCache.size > VERIFY_CACHE_MAX) this.verifyCache.delete(this.verifyCache.keys().next().value);
    }
    return out;
  }
  // Cielené overenie / revalidácia jedného zápasu pred publikáciou (C4 verify hook): detail cez ten istý
  // sériový rozpočet. ok = čerstvé pozorovanie obsahuje žiadané trhy a výbery konkrétne tohto zápasu;
  // dôveryhodnosť, stavy a TTL posudzuje brána z odovzdaného detailu (rovnaká cesta ako bežný zber).
  async verifyFixture(item, batch = null) {
    const id = String(item && item.fixture_id != null ? item.fixture_id : '');
    const fail = status => { this.stat.verifyFail++; return {ok: false, status, deduplicated: false}; };
    if (!/^\d+$/.test(id)) return fail('invalid_request');
    if (this.blocked()) return fail('source_unavailable');
    const now = this.d.now();
    const deadline = Number.isFinite(item && item.deadline_at) ? item.deadline_at : Infinity;
    if (now >= deadline) return fail('timeout');
    const maxAge = Number.isFinite(item && item.max_confirmed_age_sec) ? item.max_confirmed_age_sec : 15;
    const wantM = new Set((Array.isArray(item && item.market_ids) ? item.market_ids : []).map(String));
    const wantS = new Set((Array.isArray(item && item.selection_ids) ? item.selection_ids : []).map(String));
    // Krytie je striktne per-trh: žiadaný výber musí patriť niektorému žiadanému trhu, nie iba hocikde
    // v zápase (inak by trh 111 „pokryl“ výber, ktorý existuje len na trhu 222). Bez žiadaných trhov
    // platí len prítomnosť výberov kdekoľvek v zápase; trhy samotné musia byť pri žiadaní prítomné.
    const covers = c => {
      if (!c) return false;
      for (const m of wantM) if (!c.marketIds.includes(m)) return false;
      for (const sel of wantS) {
        if (wantM.size) {
          if (![...wantM].some(m => (c.selectionsByMarket[m] || []).includes(sel))) return false;
        } else if (!c.selectionIds.includes(sel)) return false;
      }
      return true;
    };
    if (!batch && !(item && item.force_fresh)) {
      const prev = this.lastDetail.get(id) || 0, cached = this.verifyCache.get(id);
      if (prev && now - prev <= maxAge && cached && now - cached.at <= maxAge && cached.contents.eventId === Number(id) && covers(cached.contents)) {
        this.stat.verifyOk++;
        return {ok: true, status: 'fresh_enough', confirmed_at: prev, deduplicated: false};
      }
    }
    // Gateway vyžaduje capture po dispatchi a synchrónne prijatie detailu (`waitForReceipt: true`)
    // skôr než odošleme `/api/ingest-verify-result`. Len lístky v tom istom GET môžu zdieľať nový detail.
    const dedup = this.detailInflight.has(id) || !!batch?.has(id);
    let out = batch?.get(id);
    if (out === undefined || (out && now - out.at > maxAge) || (out && !out.receiptConfirmed)) {
      this.verifyWanted.set(id, (this.verifyWanted.get(id) || 0) + 1);
      try {
        out = await this.detail(id, {waitForReceipt: true}).catch(() => null);
        // Súbežný bežný detail mohol nahrať položku asynchrónne pred príchodom verify: opakuj s receiptom.
        if (out && !out.receiptConfirmed && !this.blocked() && this.d.now() < deadline) {
          out = await this.detail(id, {waitForReceipt: true}).catch(() => null);
        }
      } finally {
        const left = (this.verifyWanted.get(id) || 1) - 1;
        if (left <= 0) this.verifyWanted.delete(id); else this.verifyWanted.set(id, left);
      }
      if (batch) batch.set(id, out && {at: out.at, contents: out.contents, receiptConfirmed: out.receiptConfirmed});
    }
    const fin = (ok, status) => {
      if (ok) this.stat.verifyOk++; else this.stat.verifyFail++;
      return {ok, status, confirmed_at: out?.at ?? null, deduplicated: dedup};
    };
    if (this.blocked()) return fin(false, 'source_unavailable');
    if (!out || !out.receiptConfirmed) return fin(false, this.d.now() >= deadline ? 'timeout' : 'fetch_failed');
    if (this.d.now() >= deadline) return fin(false, 'timeout');
    if (this.d.now() - out.at > maxAge) return fin(false, 'timeout');
    const contents = out.contents;
    if (!contents || contents.eventId !== Number(id)) return fin(false, 'mismatched_fixture');
    if (!covers(contents)) return fin(false, 'missing_markets');
    return fin(true, 'refreshed');
  }
  // Zdieľaný C4 poller (plan.mjs): položky brány z /api/ingest-verify, výsledok na /api/ingest-verify-result.
  attachVerifyPoller() {
    this.verifyPoller = createVerifyPoller({
      api: this.d.api, site: this.S.site,
      onVerify: async item => (await this.verifyFixture(item, this.verifyBatch)).ok,
      isOff: () => this.disposed || this.blocked(),
      now: () => this.d.now(),
    });
    return this.verifyPoller;
  }
  async pollVerify() {
    if (!this.verifyPoller || this.verifyBatch) return;
    this.verifyBatch = new Map();
    try { await this.verifyPoller.pollOnce(); }
    catch { /* Nedostupná brána nesmie prerušiť stránkovanie. */ }
    finally { this.verifyBatch = null; }
  }
  ids(kind) {
    const p = this.d.plan() || {};
    if (kind === 'hot' && !(Number.isFinite(p.at) && this.d.now() - p.at < 60)) return [];
    const w = p[kind];
    const l = w && w[this.S.site];
    return Array.isArray(l) ? [...new Set(l.map(String))].filter(x => /^\d+$/.test(x)) : [];
  }
  due(id, sec) { const n = this.d.now(); return n - (this.lastDetail.get(id) || 0) >= sec && n - (this.attempt.get(id) || 0) >= 5; }
  // Rovnaké ciele ako zberač Niké: zápasy blízko surebetu každých 6 s, prvých 60 spárovaných (server ich radí od najbližších
  // k surebetu) každých 20 s, ostatné 60 s. Poradie: 1. zoznam športu (každých listSec), 2. horúce, 3. spárované – vždy ten,
  // ktorý najviac mešká voči svojmu cieľu (pri plnom tempe sa tak meškanie rozloží rovnomerne).
  get hotSec() { return 6; }
  goal(i, id, snap = overlapSnapshot(this.d.plan(), this.S.site)) {
    const base = i < 60 ? 20 : 60;
    if (id === undefined) return base;
    // Per-fixture akcelerácia cez overlap signál brány (kanonický server multiplier, verified-only);
    // prerozdeľuje len meškanie v rámci toho istého limitera – žiadne požiadavky navyše.
    if (!snap.stale && !refreshPriority(snap, id)) return 240;
    return Math.max(15, base * overlapFactor(snap, String(id)));
  }
  next() {
    const n = this.d.now();
    // Plné kolo, ktorému sa míňa rezerva, dostane prednosť pred ďalšou naplánovanou požiadavkou.
    let dueId = null;
    for (const [id, due] of this.f2FullDue) if (n + FETCH_TIMEOUT >= due && this.sports.includes(id) && (!dueId || due < this.f2FullDue.get(dueId))) dueId = id;
    if (dueId) return ['list', dueId];
    let best = null, oldest = null;
    if (this.paged && n - this.catAt >= CATALOGUE_SEC) return ['cats'];
    const snap = overlapSnapshot(this.d.plan(), this.S.site);
    for (const id of this.sports) {
      const age = n - (this.listAt.get(id) || 0);
      if (age < this.listSec) continue;
      // SYNOTtip: od polovice TTL má prednosť najstarší pokus aj bez platnej vzorky F2.
      // Neúplná dávka tak príde znova na rad, ale nemôže okamžite obsadiť ďalší grant.
      if (this.paged && age >= F2_TTL / 2) {
        if (!oldest || age > oldest.age) oldest = {id, age};
        continue;
      }
      let factor = 1;
      const sample = this.paged && this.f2Timing.get(id);
      let priority = 0;
      if (sample && n - sample.start < F2_TTL && (!snap.stale || snap.boostSet.size)) {
        for (const fid of sample.seen) {
          priority = Math.max(priority, refreshPriority(snap, fid));
          factor = Math.min(factor, overlapFactor(snap, fid));
        }
      }
      const score = age + Math.min(this.listSec, 10) * (1 - factor);
      if (!best || priority > best[2] || (priority === best[2] && score > best[1])) best = [id, score, priority];
    }
    if (oldest) return ['list', oldest.id];
    if (best) return ['list', best[0]];
    if (!this.details) return null;                 // plné zoznamy: detaily netreba
    const hot = this.ids('hot'), hs = new Set(hot);
    for (const id of hot) if (this.due(id, this.hotSec)) return ['detail', id];
    let pick = null, top = 0, rank = 0;
    this.ids('wanted').forEach((id, i) => {
      if (hs.has(id)) return;
      const g = this.goal(i, id, snap);
      if (!this.due(id, g)) return;
      const late = (n - (this.lastDetail.get(id) || 0)) / g;
      const priority = refreshPriority(snap, id);
      if (priority > rank || (priority === rank && late > top)) { top = late; pick = id; rank = priority; }
    });
    return pick ? ['detail', pick] : null;
  }
  async step() {
    if (this.blocked() || this.uploadFull()) return false;
    if (this.paged && !this._captureBinding()) return false;
    const job = this.next();
    if (!job) return false;
    try { if (job[0] === 'cats') await this.catalogue(); else if (job[0] === 'list') await this.list(job[1]); else await this.detail(job[1]); }
    catch (_) { this.stat.err = 'zlyhalo spracovanie odpovede alebo odovzdanie bráne'; }
    this.stat.rounds++;
    for (const m of [this.lastDetail, this.attempt]) while (m.size > 5000) m.delete(m.keys().next().value);
    return true;
  }
  state() {
    const n = this.d.now(), ago = t => t ? Math.round(n - t) : -1, s = this.stat, work = this.work();
    const f2slot = {};
    for (const id of [...this.sports].sort((a, b) => a - b).slice(0, 64)) {
      if (!this.f2Sports.has(id)) continue;
      const last = this.f2Last.get(id), due = this.f2FullDue.get(id);
      f2slot[id] = {last_full_at: last ? Math.round(last.start) : 0, full_due: due ? Math.round(due) : 0,
        ack: last ? this._fullAck(id, last.pass) : false, bad: this.f2BadCat.has(id) ? 1 : 0,
        filtered_ack: this._filteredAck(id), ...this.f2Counts.get(id)};
    }
    const blocked = this.blocked();
    return {site: this.S.site, tab: 'automat', born: ago(s.born), collect: true, rps: +this.rate.toFixed(2), hidden: false, leader: true, lock_other_age: -1,
      ...(this.d.auth401 && {auth401: this.d.auth401.snapshot()}),
      ...(this.paged && {waiting_for_current_plan: !blocked && !this._plannedCapture()}),
      adaptive_rate: this.limiter.snapshot(work),
      blocked_for: blocked ? Math.max(0, Math.round(Math.max(this.blockedUntil, this.limiter.backoff) - n)) : 0, wanted: this.ids('wanted').length, hot: this.ids('hot').length, hybrid: false, fill: 0,
      games: Object.fromEntries(this.games), available: Object.fromEntries(this.available),
      f2: f2slot, f2_sports: [...this.f2Sports].sort((a, b) => a - b),
      rounds: s.rounds, round_start: ago(this.last), round_end: ago(this.last), running: true, ok: s.ok, fail: s.fail, timeout: s.timeout,
      last_ok: ago(s.lastOk), last_fail: ago(s.lastFail), last_status: s.lastStatus, tick: 0, err: s.err || '',
      requests: s.requests, verify_ok: s.verifyOk, verify_fail: s.verifyFail};
  }
  stop() {
    this.disposed = true;
    if (this._verifyTimer) { clearInterval(this._verifyTimer); this._verifyTimer = null; }
  }
  async run(stopped) {
    this.stopped = stopped;
    let stateAt = 0, waitedForLatency = false;
    // Nezávislý 1s C4 verify poller (ako nike.mjs): lístky nečakajú 1–3 s za pomalými stranami zoznamu.
    const timer = this.verifyPoller ? setInterval(() => {
      if (!stopped() && !this.disposed && !this.blocked() && !this.d.paused?.()) void this.pollVerify();
    }, this.verifyPollMs) : null;
    this._verifyTimer = timer;
    try {
      for (;;) {
        if (stopped() || this.retryDuringPause) return 'stopped';
        // Iba SYNOTtip prečká latenčnú brzdu v tej istej karte. Sieťový permit ostáva zatvorený.
        if (this.d.paused?.()) {
          if (this.S.site !== 'synottip' || this.d.now() < this.blockedUntil ||
              this.limiter.adjustments.at(-1)?.reason !== 'latency') return 'stopped';
          waitedForLatency = true;
          await this.d.sleep(1000);
          continue;
        }
        if (this.wrongHost >= 3 || this.pageFail >= 8) return 'page';
        const n = this.d.now();
        if (this.denied >= 3) {          // tri odmietnutia kľúča za sebou (bootstrap aj vypršanie) -> epizóda končí
          this.d.save && this.d.save({denied: this.deniedBefore + 1, deniedAt: n});
          return 'page';
        }
        if (n - stateAt >= 20) { stateAt = n; try { await this.d.upload({url: this.S.origin + '/__surebet_state', body: null, data: this.state()}); } catch (_) {} }
        // Blok (miestny zákaz, 30 min stop, pauza z Retry-After): čakať a nič nežiadať; kartu NEotvárať znova.
        if (this.blocked()) { await this.d.sleep(Math.min(30, Math.max(1, this.blockedUntil - n)) * 1000); continue; }
        // Ako pri novej karte: meraj celé aktívne okno, nie čas čakania. Učenie ani tempo sa nemenia.
        if (waitedForLatency) {
          this.limiter.reset(this.d.now());
          waitedForLatency = false;
        }
        // Token relácie bootstrapuje get() lenivosťou (_bootstrap); žiadne čakanie na prevádzku stránky.
        // Verify poller beží mimo step() aj cez 1s časovač: obslúži položky brány bez blokovania zberu;
        // dedup detailov zaručuje najviac jednu upstream požiadavku na zápas v tom istom rozpočte.
        if (this.verifyPoller) this.pollVerify();
        if (!(await this.step())) await this.d.sleep(500);
      }
    } finally {
      if (timer) clearInterval(timer);
      if (this._verifyTimer === timer) this._verifyTimer = null;
      this.stopped = null;
    }
  }
}

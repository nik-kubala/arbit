// Jeden AdaptiveRate povoľuje požiadavky zachytené cez CDP Fetch. Zahŕňa vlastné API aj zachytené pozadie;
// networkPaced preskočí druhé čakanie v kolektore. Výsledok vlastnej požiadavky učí iba kolektor (`observe`).
// Zamietnutý permit zastaví zachytenú požiadavku. Nezaručuje však, že Fetch vidí každý worker alebo HTTP
// handshake WebSocketu. `admitted` je počet povolení, nie nezávislé meranie všetkej komunikácie na sieti.
import {Socket} from 'node:net';

// Keep the gate in the existing browser bundle: a disabled collector must
// also work with the existing explicit production file manifest.
const OK = Buffer.from('ok\n');
const TIMEOUT_MS = 150;
const PATH_BYTES = process.platform === 'linux' ? 108 : 104;

// Jedno spojenie na požiadavku. Limit zahŕňa pripojenie, celú odpoveď aj EOF.
function coopPermit(path, site, op = 'permit') {
  if (!path.startsWith('/') || path.includes('\0') ||
      Buffer.byteLength(path) >= PATH_BYTES) return false;
  const deadline = performance.now() + TIMEOUT_MS;
  return new Promise(resolve => {
    const socket = new Socket();
    const timer = setTimeout(() => finish(false), TIMEOUT_MS);
    let received = 0, finished = false;
    function finish(granted) {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      socket.destroy();
      resolve(granted);
    }
    socket.once('error', () => finish(false));
    socket.once('close', () => finish(false));
    socket.on('data', chunk => {
      if (!chunk.equals(OK.subarray(received, received + chunk.length))) return finish(false);
      received += chunk.length;
    });
    socket.once('end', () => finish(received === OK.length && performance.now() < deadline));
    try {
      socket.connect({path});
      socket.write(`${op} ${site}\n`);
    } catch {
      finish(false);
    }
  });
}

// Zdroje so sieťovým rozpočtom. Bet365 nie je v zozname: nemá per-source rozpočet (source_budgets.json
// reference_only, authorized/technical strop je null) a jeho karty riadia minGap plánovače kariet –
// zákaz mu vynucuje plán brány a miestny zákaz ako doteraz. Chance je v zozname od PR #13: ownTabRaw
// z neho odvodzuje izolovaný BrowserContext aj zákaz skriptov stránky (inak by karta bežala v zdieľanom
// profile so skriptami, mimo rozpočtu).
export const BUDGET_SITES = new Set(['nike', 'doxxbet', 'fortuna', 'tipsport', 'tipos', 'synottip', 'stake', 'chance']);

// Boot may wait on standby before claiming a generation or opening a tab.
// Readiness is never a grant: Fetch must still pace and pay for every send.
export async function coopReady(site) {
  const path = process.env.SUREBET_COOP_SOCKET;
  if (path === undefined) return true;
  const key = site === 'doxx' ? 'doxxbet' : site;
  return BUDGET_SITES.has(key) && coopPermit(path, key, 'ready');
}

export function coopBootRefused(col, ledger) {
  return !!(col?.coopRefused && !col.admitted && ledger?.ready && !ledger.incomplete && !ledger.documentOK);
}

// Fetch is intercepted inside evaluate(). With concurrent evaluations the
// earliest grant in the interval is a conservative lower bound on dispatch.
// A later grant can never move an earlier request's evidence forward.
const observing = new WeakMap();
export function coopAttempt(col) {
  if (!col.networkPaced || process.env.SUREBET_COOP_SOCKET === undefined) return null;
  if (!observing.has(col)) observing.set(col, new Set());
  const active = observing.get(col);
  const attempt = {at: null, refused: false, close: () => active.delete(attempt),
    get unsent() { return this.refused && this.at === null; }};
  active.add(attempt);
  return attempt;
}

// Permit pre attachProxyAuth (proxy.mjs): vracia true = požiadavka smie odísť. Čísla idú na kolektor:
// `admitted` = všetky admitnuté požiadavky (vlastné aj pozadie); vlastné počíta kolektor v `stat.requests`.
// `lost()` = koniec epizódy karty (zákaz, zatvorená karta, výmena kolektora) – zlyhá okamžite, bez čakania.
// Strop `cap` čakajúcich: nad ním sa požiadavky zahadzujú, inak by pri pomalom tempe rástlo čakanie stránky.
// `ledger` (resource-ledger.mjs) = spoločné účtovníctvo kontextov karty; bez potvrdeného a úplného účtovníctva
// permit nič nepustí (fail closed) a povolenú požiadavku započíta ako grant (`http.granted`).
export function createBudgetPermit({col, lost, cap = 256, ledger = null, site}) {
  let waiting = 0;
  return async () => {
    if (lost()) return false;
    if (ledger && (!ledger.ready || ledger.incomplete)) return false;
    if (waiting >= cap) return false;
    waiting++;
    try {
      const rate = col && (col.adaptive || col.limiter);
      if (!rate || typeof rate.pace !== 'function') return false;
      const off = () => lost() || !!(ledger && (!ledger.ready || ledger.incomplete)) || !!(col.blocked && col.blocked());
      if (!await rate.pace(off)) return false;
      if (off()) return false;
      const path = process.env.SUREBET_COOP_SOCKET;
      if (path !== undefined) {
        const key = site === 'doxx' ? 'doxxbet' : site;
        if (!BUDGET_SITES.has(key)) return false;
        const deadline = performance.now() + TIMEOUT_MS;
        if (!await coopPermit(path, key)) {
          col.coopRefused = (col.coopRefused || 0) + 1;
          for (const attempt of observing.get(col) || []) attempt.refused = true;
          return false;
        }
        const active = observing.get(col);
        // Date.now() rounds down to milliseconds. Cross the tick before
        // releasing Fetch, staying inside the original admission window.
        if (active?.size) await new Promise(resolve => setTimeout(resolve, 1));
        if (off() || performance.now() >= deadline) return false;
        if (active?.size) {
          const at = col.d.now();
          for (const attempt of active) attempt.at ??= at;
        }
      }
      col.admitted = (col.admitted || 0) + 1;
      if (ledger) ledger.grant();
      return true;
    } catch (_) {
      return false;                       // bez povolenia nič neodoslať (fail closed)
    } finally { waiting--; }
  };
}

// Brána typov priamo pri intercepte (pred permitom): cez rozpočet môže ísť len navigácia hlavného rámcu
// (Document hlavnej stránky) a API volania kolektora (XHR/Fetch). Všetko ostatné – podzdroje statického
// obsahu, iframe dokumenty, prefetch/prerender, ping, EventSource, WebSocket upgrade, neznáme typy –
// zlyhá ešte pred odoslaním a NESPOTREBUJE permit: nie sú potrebné pre zber a každý povolený byte zbytočne
// zožiera rozpočet zdroja. Skripty stránky sú pri kontrolovanom zdroji zakázané (cdp.mjs prepare), preto
// za behu žiadne ďalšie typy vznikať nemajú; ak sa predsa objavia, je to dôkaz nekontrolovanej emisie.
// `mainFrameId` zdieľa resource-ledger (rovnaká relácia karty); v child relácii rámca sa volá bez neho –
// žiadny dokument v rámci nie je potrebný. Neznámy resourceType = fail closed.
export function admitType(params, mainFrameId) {
  const type = params && params.resourceType;
  if (type === 'XHR' || type === 'Fetch') return true;
  if (type === 'Document') {
    const frameId = params.frameId;
    return Boolean(frameId && mainFrameId && frameId === mainFrameId);
  }
  return false;
}

// Kolektor, ktorý dostal `networkPaced: true`, musí implementáciu potvrdiť (`this.networkPaced = true`).
// Bez potvrdenia by jeho vlastné pace() + sieťový permit čakali dvakrát (zakázané dvojité tempo) – preto
// sa taká karta neotvorí vôbec. Je to kontrakt zbierky, nie konfigurácia: starý kolektor = chyba nasadenia.
export function networkPacedConfirmed(col) {
  return !!(col && col.networkPaced === true);
}

// Oddelené meranie: celkový admitnutý tok (vlastné + pozadie) a z neho podiel pozadia stránky
// (jej natívne časovače) = admitted − vlastné požiadavky kolektora (`stat.requests`).
// Výsledok sa zapisuje na kolektor (`actualRps`, `backgroundRps`); len telemetria, rozpočet sa ním neriadi –
// pacing už pozadie priamo admittuje cez ten istý regulátor, takže žiadny `setBackground` odhad netreba
// (bol by druhým započítaním toho istého prenosu). Vzorka sedí na `holder.budgetSample` a zomiera s kolektorom.
export function feedBackground(holder, col, now) {
  if (!col) return;
  const n = now(), all = col.admitted || 0, own = Number(col.stat && col.stat.requests) || 0;
  const s = holder.budgetSample;
  if (s && s.col === col && n > s.at) {
    const dt = n - s.at;
    col.actualRps = Math.max(0, all - s.all) / dt;
    col.backgroundRps = Math.max(0, (all - s.all) - (own - s.own)) / dt;
  }
  holder.budgetSample = {col, at: n, all, own};
}

// Efektívna centrálna konfigurácia zdroja premietnutá do plochých kľúčov, ktoré číta AdaptiveRate
// (`<site>_hard_max_rps`, `<site>_initial_rps`, `<site>_adaptive_ceiling_rps`). Kolektory, ktoré centrálnu
// položku nečítajú priamo (doxxbet/fortuna cez NikeCollector len pre nike, tipos/synottip vôbec), tak dostanú
// stropy centrály rovnako ako nike – bez zásahu do ich kódu. Legacy režim (bez centrály) číta config.json priamo.
// Kľúč položky v centrále je vždy 'doxxbet', ale DoxxCollector sa v AdaptiveRate pýta na rateKey 'doxx' –
// preto sa kľúče vypĺňajú pre obe podoby.
export function centralRateCfg(central, site, raw) {
  if (!central) return raw;
  const key = site === 'doxx' ? 'doxxbet' : site;
  const b = central[key];
  if (!b) return raw;
  const eff = Number(b.effective_ceiling_rps), init = Number(b.initial_rps);
  if (!(Number.isFinite(eff) && eff > 0)) return raw;
  const out = {...raw};
  for (const k of new Set(key === 'doxxbet' ? [site, 'doxx', 'doxxbet'] : [site, key])) {
    out[`${k}_hard_max_rps`] = eff;
    out[`${k}_adaptive_ceiling_rps`] = eff;
    if (Number.isFinite(init) && init > 0) out[`${k}_initial_rps`] = Math.min(init, eff);
  }
  return out;
}

// Prístup zdroja podľa centrálnej konfigurácie načítanej pri štarte (zmena súboru reštartuje program –
// zoznam SELF v main.mjs): vypnutý zdroj alebo nulový efektívny strop = zákaz. Zdroj bez položky
// v centrálnej konfigurácii nemá schválenú trasu ani rozpočet = zákaz (fail closed, žiadny legacy fallback).
export function centralBlocked(central, site) {
  if (!central || typeof central !== 'object') return true;
  const key = site === 'doxx' ? 'doxxbet' : site;
  const b = central[key];
  return !b || b.enabled === false || !(Number(b.effective_ceiling_rps) > 0);
}

// Nezávislé per-bookmaker rozpočty fronty odosielania (R20 Objective 1):
// každá stávkovka má vlastnú ohraničenú frontu, batch bajtový strop a chránenú spodnú hranicu RAM
// (`minSiteBytes`), pričom celková pamäť všetkých front je ohraničená `globalMaxBytes` (ochrana hosta / Guard).
const MIB = 1024 * 1024;
export const DEFAULT_SITE_QUEUE_BUDGET = Object.freeze({
  keep: 120,
  size: 30,
  bytes: 24 * MIB,
  synottipBytes: 32 * MIB,
  // Keep multi-item batches below Gateway HEAVY_DECOMPRESSED_BYTES (4 MiB) and
  // HEAVY_BODY_BYTES (512 KiB gzip) so normal batches use per-site normal slots
  // instead of colliding on MAX_PARSE=2 (2.0s timeout -> HTTP 503 busy).
  batchMaxBytes: 3 * MIB,
  synottipBatchMaxBytes: 1536 * 1024,
  minSiteBytes: 16 * MIB,
  globalMaxBytes: 128 * MIB,
});

function clampInt(raw, fallback, lo, hi) {
  const n = Number(raw);
  if (!Number.isFinite(n)) return fallback;
  return Math.min(hi, Math.max(lo, Math.floor(n)));
}

export function siteQueueBudget(site, rawCfg = {}) {
  const key = String(site || 'other').trim().toLowerCase() || 'other';
  const cfg = rawCfg && typeof rawCfg === 'object' ? rawCfg : {};
  const defaultBytes = key === 'synottip' ? DEFAULT_SITE_QUEUE_BUDGET.synottipBytes : DEFAULT_SITE_QUEUE_BUDGET.bytes;
  const defaultBatchMaxBytes = key === 'synottip'
    ? DEFAULT_SITE_QUEUE_BUDGET.synottipBatchMaxBytes
    : DEFAULT_SITE_QUEUE_BUDGET.batchMaxBytes;
  const bytes = clampInt(cfg[`${key}_upload_bytes`] ?? cfg.upload_bytes, defaultBytes, MIB, 64 * MIB);
  const keep = clampInt(cfg[`${key}_upload_keep`] ?? cfg.upload_keep, DEFAULT_SITE_QUEUE_BUDGET.keep, 16, 1000);
  const size = clampInt(cfg[`${key}_upload_batch_size`] ?? cfg.upload_batch_size, DEFAULT_SITE_QUEUE_BUDGET.size, 1, 100);
  const batchMaxBytes = Math.min(
    bytes,
    clampInt(cfg[`${key}_upload_batch_bytes`] ?? cfg.upload_batch_bytes, defaultBatchMaxBytes, 256 * 1024, 32 * MIB),
  );
  return {keep, size, bytes, batchMaxBytes};
}

export function globalQueueBudget(rawCfg = {}) {
  const cfg = rawCfg && typeof rawCfg === 'object' ? rawCfg : {};
  const globalMaxBytes = clampInt(cfg.upload_global_bytes, DEFAULT_SITE_QUEUE_BUDGET.globalMaxBytes, 32 * MIB, 256 * MIB);
  const maxFloor = Math.max(MIB, Math.floor(globalMaxBytes / 6));
  const minSiteBytes = clampInt(cfg.upload_min_site_bytes, Math.min(DEFAULT_SITE_QUEUE_BUDGET.minSiteBytes, maxFloor), MIB, maxFloor);
  return {globalMaxBytes, minSiteBytes};
}

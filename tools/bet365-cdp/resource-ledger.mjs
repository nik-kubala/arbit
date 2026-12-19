// Účtovníctvo siete vlastnej karty zdroja (nie Bet365): normalizuje, čo karta skutočne urobila, do jedného
// spoločného prehľadu. Kontrolovaný zdroj beží so ZAKÁZANÝMI skriptami stránky (cdp.mjs prepare) a s bránou
// typov pri intercepte (browser-budget.mjs admitType) – primárna kontrola je preventívna: žiadne pozadie
// vôbec nevzniká a povolené sú len navigácia hlavného rámcu a XHR/Fetch. Tento modul je druhá, reaktívna
// vrstva fail-closed dokazovania: čokoľvek, čo by model vypnutých skriptov nemalo byť možné, je porušenie:
//   - objavenie sa AKÉHOKOĽVEK worker targetu (dedicated/shared/service/worklet) zdroja = nekontrolovaný
//     kontext; nespustí sa a karta zlyhá (detekcia + fail closed, nie kontrola worker HTTP),
//   - WebSocket vykazovaný Network doménou = nekontrolovaná emisia mimo HTTP rozpočtu (upgrade Fetch
//     neinterceptuje) = porušenie, zdroj sa nesmie zbierať,
//   - HTTP z child relácie iného rámcu ako známeho OOPIF = nekontrolované.
// Preto `ready:true, incomplete:null` znamená „žiadne porušenie modelu sa neobjavilo a známe HTTP kontexty
// sú pokryté“. Tento modul NIKDY netempuje a nepridáva druhý regulátor: jediný rozpočet zostáva AdaptiveRate
// zdroja cez `createBudgetPermit` (browser-budget.mjs); `grant()` len počíta skutočné povolenia.
//
// Kompletnosť merania HTTP: `Target.setAutoAttach(waitForDebuggerOnStart: true, flatten: true)` pripája detské
// targety ešte pred ich štartom, `Network.enable` na nich zachytí ich požiadavky; OOPIF rámec dostáva Fetch
// permit a rekurzívny auto-attach. Bajty WS: `traffic.frameBytes` (payload + odhad hlavičky rámca, nie TLS).
import {frameBytes, NETWORK_PARAMS} from './traffic.mjs';
import {admitType} from './browser-budget.mjs';
import {retryAfter} from './adaptive-rate.mjs';
const HTTP_RE = /^https?:/i;
// Child targety, ktoré za vypnutých skriptov nemajú ako vzniknúť; každý je dôkaz úniku mimo kontrolu.
// Výslovne nepomenúvame len niektoré typy: čokoľvek iné ako OOPIF rámec je porušenie.
const KNOWN_WORKER_TYPES = new Set(['worker', 'service_worker', 'shared_worker', 'worklet']);

export class ResourceLedger {
  constructor() {
    this.reset();
  }

  reset() {
    this.ready = false;
    this.incomplete = null;
    this.attached = false;
    this.mainFrameId = null;
    this.types = new Map();          // sessionId -> targetInfo.type (worker/iframe/service_worker)
    this.pending = new Set();
    this.evaluating = this.resets = this.resetAt = 0;
    this.barrier = this.drained = null;
    this.http = {attempted: 0, completed: 0, failed: 0, granted: 0, main: 0, timers: 0, frames: 0, workers: 0, uncontrolled: 0};
    this.ws = {connections: 0, open: 0, closed: 0, handshakes: 0, frames_rx: 0, frames_tx: 0, rx_bytes: 0, tx_bytes: 0,
      failed: 0, bytes_unit: 'payload+frame_header_estimate'};
    this.failedIds = new Set();      // jedna požiadavka = najviac jedno zlyhanie (4xx/5xx aj loadingFailed)
  }

  // Volá ho permit po skutočnom povolení požiadavky (nie pri čakaní ani odmietnutí).
  grant() { this.http.granted++; }

  fail(reason) {
    if (!this.incomplete) this.incomplete = String(reason || 'incomplete');
    return false;
  }

  snapshot() {
    return {ready: this.ready, incomplete: this.incomplete, http: {...this.http}, ws: {...this.ws},
      network_resets: this.resets};
  }

  // Blink drží metadáta požiadaviek aj s nulovým bufferom tiel. Na bezskriptovej karte
  // zastav iba vstup do evaluate; Fetch, permit, Target aj kumulatívne merače ostávajú.
  async evaluate(tab, expr, timeout) {
    if (!this.barrier && this.http.attempted - this.resetAt >= 2048)
      this.barrier = this.flushNetwork().finally(() => { this.barrier = null; });
    if (this.barrier) await this.barrier;
    if (!this.ready || this.incomplete) throw Error(this.incomplete || 'network_not_ready');
    this.evaluating++;
    try { return await tab.evaluateAsync(expr, timeout); }
    finally { this.evaluating--; this.checkDrain(); }
  }

  checkDrain() {
    if (this.drained && !this.evaluating && !this.pending.size) this.drained();
  }

  async flushNetwork() {
    let timer;
    try {
      if (this.evaluating || this.pending.size) {
        await new Promise((resolve, reject) => {
          this.drained = resolve;
          timer = setTimeout(() => reject(Error('drain_timeout')), 45000);
        });
      }
      if (!this.attached) throw Error('detached');
      if (this.incomplete || this.pending.size || this.evaluating) throw Error('network_busy');
      // Zavri aj vstup Fetch permitov vrátane rozbehnutého pace(), nielen evaluate.
      this.ready = false;
      await this.session.send('Network.disable', {}, 3000);
      await this.session.send('Network.enable', NETWORK_PARAMS, 3000);
      if (!this.attached || this.incomplete || this.pending.size) throw Error('network_busy');
      this.ready = true;
      this.resetAt = this.http.attempted;
      this.resets++;
    } catch {
      if (!this.attached) throw Error('detached');
      this.fail('network_reset');
      throw Error(this.incomplete);
    } finally {
      clearTimeout(timer);
      this.drained = null;
    }
  }

  // Pripojenie k relácii karty pred prvou navigáciou. `permit` je ten istý createBudgetPermit ako pre stránku;
  // inštaluje sa na OOPIF rámce, aby aj ich HTTP išlo cez jediný rozpočet zdroja. `origin` (napr.
  // 'https://www.stake.com') ohraničuje objavovanie targetov: zdieľaný/service worker nášho zdroja sa
  // nepripája, ale jeho existenciu musíme vidieť – Fetch jeho HTTP nevie zastaviť, preto sa zdroj vypne.
  async attach(session, {permit = null, origin = null} = {}) {
    if (this.attached) throw new Error('účtovníctvo už je pripojené');
    this.attached = true;
    this.session = session;
    this.origin = origin || null;
    session.on('Network.requestWillBeSent', (p, sid) => this.countRequest(p, sid));
    session.on('Network.responseReceived', p => this.countResponse(p));
    const finish = (p, sid) => {
      if (!sid && this.pending.delete(p?.requestId)) this.checkDrain();
    };
    session.on('Network.loadingFinished', (p, sid) => { this.http.completed++; finish(p, sid); });
    session.on('Network.loadingFailed', (p, sid) => { this.countFailure(p); finish(p, sid); });
    session.on('Network.webSocketCreated', () => { this.ws.connections++; this.ws.open++; this.fail('uncontrolled_websocket'); });
    session.on('Network.webSocketClosed', () => { this.ws.open = Math.max(0, this.ws.open - 1); this.ws.closed++; });
    session.on('Network.webSocketHandshakeResponseReceived', () => { this.ws.handshakes++; });
    session.on('Network.webSocketFrameReceived', p => { this.ws.frames_rx++; this.ws.rx_bytes += frameBytes(p.response, false); });
    session.on('Network.webSocketFrameSent', p => { this.ws.frames_tx++; this.ws.tx_bytes += frameBytes(p.response, true); });
    session.on('Network.webSocketFrameError', () => { this.ws.failed++; });
    session.on('Target.attachedToTarget', (p, sid) => this.onAttach(p, permit));
    session.on('Target.detachedFromTarget', p => { if (p && p.sessionId) this.types.delete(p.sessionId); });
    // SharedWorker sa cez auto-attach stránky nepripája vôbec (overené na localhoste) – bez objavovania by
    // jeho HTTP bolo neviditeľné. Target domain na relácii stránky ho vidí; existenciu berieme ako neúplnú
    // kontrolu a zdroj sa nesmie zbierať.
    session.on('Target.targetCreated', ({targetInfo}) => this.checkTarget(targetInfo));
    session.on('Target.targetInfoChanged', ({targetInfo}) => this.checkTarget(targetInfo));
    // Verdikt hlavného dokumentu z response-stage pauzy na relácii stránky (attachProxyAuth len prepúšťa):
    // pri intercepte sa 302/4xx dokumentu ako Network.responseReceived nespoľahlivo objaví.
    session.on('Fetch.requestPaused', (p, sid) => {
      if (!sid && p && p.responseStatusCode && p.resourceType === 'Document' && this.mainFrameId && p.frameId === this.mainFrameId) {
        const hs = {};
        for (const e of Array.isArray(p.responseHeaders) ? p.responseHeaders : []) hs[String(e.name || '').toLowerCase()] = String(e.value || '');
        this.checkMainDocument(Number(p.responseStatusCode), hs);
      }
      if (!sid) return;                                   // stránku obsluhuje attachProxyAuth
      // Brána typov aj v rámci: iframe dokumenty ani iné typy sa nepotrebujú (skripty sú zakázané) – cez
      // permit ide len XHR/Fetch rámca. Čokoľvek iné zlyhá pred odoslaním bez čerpania rozpočtu.
      if (!admitType(p, null)) {
        session.send('Fetch.failRequest', {requestId: p.requestId, errorReason: 'Aborted'}, 15000, sid).catch(() => {});
        return;
      }
      const ok = permit ? Promise.resolve(permit({url: p.request && p.request.url, resourceType: p.resourceType})).catch(() => false) : Promise.resolve(false);
      ok.then(granted => session.send(granted ? 'Fetch.continueRequest' : 'Fetch.failRequest',
        granted ? {requestId: p.requestId} : {requestId: p.requestId, errorReason: 'Aborted'}, 15000, sid).catch(() => {}));
      if (!permit) this.fail('permit_missing:iframe');
    });
    try {
      await session.send('Network.enable', NETWORK_PARAMS, 3000);
      await session.send('Page.enable', {}, 3000);
      const tree = await session.send('Page.getFrameTree', {}, 3000);
      this.mainFrameId = tree && tree.frameTree && tree.frameTree.frame ? tree.frameTree.frame.id : null;
      if (!this.mainFrameId) this.fail('frame_tree');
      if (this.origin) {
        await session.send('Target.setDiscoverTargets', {discover: true}, 3000);
        const {targetInfos} = await session.send('Target.getTargets', {}, 3000);
        for (const info of targetInfos || []) this.checkTarget(info);
      }
      await session.send('Target.setAutoAttach', {autoAttach: true, waitForDebuggerOnStart: true, flatten: true}, 3000);
      this.ready = !this.incomplete;
    } catch (e) {
      this.fail('attach:' + ((e && e.message) || 'error'));
    }
    return this;
  }

  // Target nášho zdroja, ktorý za vypnutých skriptov nemá ako vzniknúť: akýkoľvek worker/worklet. Fetch ich
  // HTTP nevie spoľahlivo admittovať (service/shared worker vôbec), preto ich existencia = nekontrolovaný
  // kontext a zdroj sa nesmie zbierať.
  checkTarget(info) {
    const type = info && info.type;
    if (!this.origin || !KNOWN_WORKER_TYPES.has(type)) return;
    let origin = '';
    try { origin = new URL(info.url).origin; } catch (_) { return; }
    if (origin === this.origin) this.fail('uncontrolled_context:' + type);
  }

  detach() {
    this.attached = false;
    this.ready = false;
    this.drained?.();
    this.pending.clear();
  }

  // Detský target sa pripája pred štartom (waitForDebuggerOnStart): najprv Network, pri OOPIF rámci aj Fetch
  // permit a rekurzívny auto-attach (worker vnútri rámca), až potom ho pustíme. Chyba ktoréhokoľvek kroku =
  // neúplná kontrola, karta sa nesmie zbierať.
  onAttach({targetInfo, sessionId} = {}, permit) {
    const type = targetInfo && targetInfo.type;
    if (!sessionId || !type || type === 'page') return;   // auto-attach hlási aj samotnú stránku
    this.types.set(sessionId, type);
    // Worker ľubovoľného druhu: za vypnutými skriptami nemá ako vzniknúť a Fetch jeho HTTP nevie spoľahlivo
    // zastaviť (service/shared worker vôbec). Nekontrolovaný kontext nesmieme ani spustiť – target ostane
    // pozastavený a karta sa zavrie; žiadna jeho požiadavka tak neodíde bez povolenia.
    const uncontrolled = type !== 'iframe';
    if (uncontrolled) this.fail('uncontrolled_context:' + type);
    (async () => {
      try { await this.session.send('Network.enable', NETWORK_PARAMS, 5000, sessionId); }
      catch (e) { this.fail('network_enable:' + type + ':' + String((e && e.message) || 'error').slice(0, 80)); }
      if (type === 'iframe') {
        if (!permit) this.fail('permit_missing:iframe');
        else {
          try { await this.session.send('Fetch.enable', {handleAuthRequests: false}, 5000, sessionId); }
          catch (_) { this.fail('fetch_enable:iframe'); }
        }
        // Rámec má vlastné deti (worker, vnorený rámec): bez ich pripojenia by účtovníctvo bolo neúplné.
        try {
          await this.session.send('Target.setAutoAttach',
            {autoAttach: true, waitForDebuggerOnStart: true, flatten: true}, 5000, sessionId);
        } catch (_) { this.fail('autoattach:iframe'); }
      }
      if (uncontrolled) return;                  // neúplný kontext sa nespúšťa
      try { await this.session.send('Runtime.runIfWaitingForDebugger', {}, 5000, sessionId); } catch (_) {}
    })().catch(() => {});
  }

  countRequest(p, sid) {
    const url = p && p.request && p.request.url || '';
    if (!HTTP_RE.test(url) || p.type === 'WebSocket') return;   // WS má vlastné počítadlá
    // Presmerovaný hop hlavného dokumentu: Network hlási predchádzajúcu odpoveď v redirectResponse.
    // Údržba/prihlásenie sa nenasleduje ako ponuka (precedens 302 Tipos) – zber stojí pred prvým API fetchom.
    const rr = p.redirectResponse;
    if (rr && p.type === 'Document' && this.mainFrameId && p.frameId === this.mainFrameId)
      this.checkMainDocument(Number(rr.status), rr.headers || {});
    this.http.attempted++;
    if (!sid && p.requestId != null) this.pending.add(p.requestId);
    const type = sid ? this.types.get(sid) : null;
    if (sid) {
      if (type === 'iframe') this.http.frames++;
      else this.http.workers++;
      // Normálna HTTP požiadavka z kontextu iného ako známeho OOPIF rámcu (worker/worklet alebo nepoznaný
      // child) = nekontrolovaná; zdroj sa nesmie zbierať.
      if (type !== 'iframe') {
        this.http.uncontrolled++;
        this.fail('uncontrolled_http:' + (type || 'unknown'));
      }
    } else if (this.mainFrameId && p.frameId && p.frameId !== this.mainFrameId) this.http.frames++;
    else if (p.initiator && p.initiator.type === 'script') this.http.timers++;
    else this.http.main++;
  }

  countResponse(p) {
    const status = Number(p && p.response && p.response.status);
    if (status >= 400) this.countFailure(p);
    // Hlavný dokument: presmerovanie (údržba/prihlásenie sa nenasleduje ako ponuka – precedens 302 Tipos)
    // aj prístupové odmietnutie (401/403/407/429) zastavia zberač ešte pred prvým API fetchom; zberač
    // stránky pri zakázaných skriptoch žiadne legitímne presmerovanie nevydáva. XHR/Fetch samotné si
    // svoje stavy učia v kolektore – tu ich netreba počítať dvakrát.
    if (!this.mainFrameId || !p.frameId || p.frameId !== this.mainFrameId) return;
    if (p.type !== 'Document') return;
    this.checkMainDocument(Number(p.response && p.response.status), (p.response && p.response.headers) || {});
  }

  // Verdikt prístupu nad hlavným dokumentom z HTTP stavu a hlavičiek (Network responseReceived aj
  // response-stage pauza Fetchu – pri intercepte sa redirect reťaz ako responseReceived neobjaví).
  // Presmerovanie (údržba/prihlásenie sa nenasleduje ako ponuka – precedens 302 Tipos), 401/403/407/429
  // a CF-Mitigated overenie zastavia zberač ešte pred prvým API fetchom. Hlavičky sa nelogujú –
  // jediný údaj je stav a číselný Retry-After (žiadne poverenia ani telo).
  checkMainDocument(status, headers) {
    this.documentOK = status >= 200 && status < 300;
    const hdr = n => { for (const k of Object.keys(headers || {})) if (k.toLowerCase() === n) return String(headers[k] || ''); return ''; };
    const retry = retryAfter(hdr('retry-after'), Date.now() / 1000);
    const reason = hdr('cf-mitigated').trim().toLowerCase() === 'challenge' ? 'challenge' : status;
    if (reason === 'challenge' || (status >= 300 && status < 400) || [401, 403, 407, 429].includes(status))
      this.fail('main_document_status:' + reason + (retry ? ':' + retry : ''));
  }

  countFailure(p) {
    const id = p && p.requestId;
    if (!id || this.failedIds.has(id)) return;
    if (this.failedIds.size >= 8192) this.failedIds.clear();   // pamäť epizódy je ohraničená; dedupe nie je presný po pretečení
    this.failedIds.add(id);
    this.http.failed++;
  }
}

// Malý klient Chrome DevTools Protocol bez závislostí (Node 22+: vstavané fetch a WebSocket).
// Pripája sa LEN na Chrome, ktorý si používateľ sám spustil s ladiacim portom na 127.0.0.1.
import {createIsolatedContextTarget} from './proxy.mjs';

export async function version(base) {
  const r = await fetch(base + '/json/version');
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}
export async function listTabs(base) {
  const r = await fetch(base + '/json/list');
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return (await r.json()).filter(t => t.type === 'page');
}
export async function newTab(base, url = 'about:blank') {
  const r = await fetch(base + '/json/new?' + encodeURIComponent(url), {method: 'PUT'});
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

// Vlastná karta vo VLASTNOM okne (ako doterajší automat): karta na pozadí iného okna sa v Chrome nevykresľuje spoľahlivo.
// background = okno sa otvorí na pozadí (výmena karty počas behu nesmie používateľovi brať okno, v ktorom práve pracuje).
// isolate = izolovaný BrowserContext aj bez proxy (čisté úložisko/service workre; smerovanie sa nemení).
// Izolované kontexty majú disposeOnDetach:true a tvoriaca browser relácia sa NEPREDANE zatvára – drží ju
// volajúci na vrátenej hodnote (`browserSession`) a zavrie až po potvrdenom zániku targetu; inak by kontext
// s kartou zanikol hneď pri vytvorení. Chyba izolácie je fail-closed (žiadny fallback na zdieľaný profil).
export async function newWindowTab(base, background = false, proxySpec = null, {isolate = false} = {}) {
  const useProxy = Boolean(proxySpec?.enabled || proxySpec?.effectiveRoute === 'explicit-direct');
  try {
    const s = await new Session((await version(base)).webSocketDebuggerUrl).open();
    let keep = false;
    try {
      const {targetId, browserContextId, effectiveRoute} =
        await createIsolatedContextTarget(s, proxySpec, {background, isolate, disposeOnDetach: true});
      try {
        const {windowId} = await s.send('Browser.getWindowForTarget', {targetId});
        await s.send('Browser.setWindowBounds', {windowId, bounds: {width: 1000, height: 850}});
      } catch (_) {}
      for (let i = 0; i < 20; i++) {
        const t = (await listTabs(base)).find(x => x.id === targetId);
        if (t) {
          keep = Boolean(browserContextId);
          return {...t, browserContextId, effectiveRoute, browserSession: browserContextId ? s : null};
        }
        await new Promise(r => setTimeout(r, 200));
      }
      if (useProxy || isolate) throw new Error('Izolovaná karta sa nenašla v zozname kariet (fail-closed)');
    } finally { if (!keep) s.close(); }
  } catch (e) {
    // Ak má bookmaker zapnutú proxy alebo povinnú izoláciu, NIKDY nespadni na priamu/zdieľanú kartu (`newTab(base)`).
    if (useProxy || isolate) throw e;
  }
  return newTab(base);
}
export async function closeTab(base, id) {
  const r = await fetch(base + '/json/close/' + encodeURIComponent(id), {signal: AbortSignal.timeout(2000)});
  if (!r.ok && r.status !== 404) throw new Error('HTTP ' + r.status);
}

export class Session {
  constructor(wsUrl) { this.wsUrl = wsUrl; this.id = 0; this.wait = new Map(); this.closed = true; this.handlers = new Map(); }
  // Udalosti CDP (napr. Network.webSocketFrameReceived) – len čítanie toho, čo stránka sama dostáva.
  // Viac poslucháčov tej istej udalosti (meranie prenosu + vlastná logika zberača).
  on(method, fn) { const a = this.handlers.get(method); if (a) a.push(fn); else this.handlers.set(method, [fn]); }
  open(timeout = 10000) {
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(this.wsUrl);
      const timer = setTimeout(() => { try { ws.close(); } catch (_) {} reject(new Error('Spojenie s kartou sa nepodarilo')); }, timeout);
      ws.addEventListener('open', () => { clearTimeout(timer); this.ws = ws; this.closed = false; resolve(this); });
      ws.addEventListener('error', () => { clearTimeout(timer); reject(new Error('Spojenie s kartou zlyhalo')); });
      ws.addEventListener('close', () => {
        this.closed = true;
        for (const w of this.wait.values()) { clearTimeout(w.timer); w.reject(new Error('Karta bola zatvorená')); }
        this.wait.clear();
      });
      ws.addEventListener('message', ev => {
        let m; try { m = JSON.parse(typeof ev.data === 'string' ? ev.data : Buffer.from(ev.data).toString('utf8')); } catch (_) { return; }
        // Ploché relácie (worker/iframe/SW child targety): druhý argument nesie sessionId, aby si poslucháč
        // vedel rozlíšiť, z ktorého kontextu udalosť prišla, a mohol odpovedať na tú istú reláciu.
        if (m.method) { for (const h of this.handlers.get(m.method) || []) { try { h(m.params || {}, m.sessionId || null); } catch (_) {} } return; }
        const w = m.id && this.wait.get(m.id);
        if (!w) return;
        this.wait.delete(m.id); clearTimeout(w.timer);
        if (m.error) w.reject(new Error(m.error.message || 'Chyba CDP')); else w.resolve(m.result || {});
      });
    });
  }
  // `sessionId` = plochá child relácia (Target.setAutoAttach flatten); príkazy pre ňu majú ísť tou istou WS.
  send(method, params = {}, timeout = 15000, sessionId = null) {
    if (this.closed || this.ws.readyState !== WebSocket.OPEN)
      return Promise.reject(Object.assign(new Error('Karta nie je pripojená'), {code: 'CDP_NOT_SENT'}));
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.wait.delete(id); reject(new Error(method + ': bez odpovede')); }, timeout);
      this.wait.set(id, {resolve, reject, timer});
      try { this.ws.send(JSON.stringify({id, method, params, ...(sessionId ? {sessionId} : {})})); }
      catch (e) {
        this.wait.delete(id); clearTimeout(timer);
        reject(Object.assign(new Error('Príkaz CDP nebol odoslaný', {cause: e}), {code: 'CDP_NOT_SENT'}));
      }
    });
  }
  close() { try { this.ws?.close(); } catch (_) {} this.closed = true; }
}

// Jedna vlastná karta: otvorenie adresy a čítanie stránky. Žiadne klikanie na kurzy, tiket ani účet.
export class Tab {
  constructor(session) { this.s = session; }
  get closed() { return this.s.closed; }
  // scripts:false = sieťovo kontrolovaný zdroj (browser-budget.mjs): skripty stránky sa zakážu LEN pre túto kartu.
  // Bez nich nemôže vzniknúť žiadne pozadie – časovače, workre, WebSockety ani dynamické dotahovanie; jediné
  // sieťové požiadavky potom sú navigácia, statické podzdroje (intercept ich zlyhá cez bránu typov) a fetch
  // z Runtime.evaluate kolektora (overené Chrome 149: evaluate funguje aj so zakázanými skriptami, pretože
  // beží v inspektorovom kontexte, nie ako skript stránky). Zákaz prežije navigáciu aj cross-process prechod.
  // Zlyhanie príkazu NIE JE tiché – bez potvrdeného zákazu sa karta nesmie používať (fail closed).
  async prepare({scripts = true} = {}) {
    await this.s.send('Page.enable').catch(() => {});
    if (!scripts) await this.s.send('Emulation.setScriptExecutionDisabled', {value: true});
    // Karta sa správa ako zobrazená aj v okne na pozadí (rovnaké ako „Emulate a focused page“ v DevTools,
    // rovnako to robí rozšírenie). Len vykresľovanie – žiadne požiadavky navyše.
    await this.s.send('Emulation.setFocusEmulationEnabled', {enabled: true}).catch(() => {});
    await this.s.send('Page.setWebLifecycleState', {state: 'active'}).catch(() => {});
    // Stránka sa vykresľuje vo veľkosti 1100×1500 bez ohľadu na veľkosť okna (11. 11. naživo: v malom okne 500×288
    // Bet365 vykreslil len hlavičku a kurzy ázijského handicapu nie). Okno tak môže byť malé alebo prekryté.
    await this.s.send('Emulation.setDeviceMetricsOverride', {width: 1100, height: 1500, deviceScaleFactor: 1, mobile: false}).catch(() => {});
    // Menej animácií = menej práce pre procesor a grafiku (okná sú aj tak prekryté). Bežné nastavenie prístupnosti prehliadača.
    await this.s.send('Emulation.setEmulatedMedia', {features: [{name: 'prefers-reduced-motion', value: 'reduce'}]}).catch(() => {});
  }
  // Bet365 je jedna stránka s adresou za #: zmena adresy samotného # stránku nenačíta nanovo a SPA ju niekedy vráti späť
  // (10. 11. naživo: karta po navigate zostala na predošlej adrese). Preto vždy cez prázdnu stránku -> vždy čisté načítanie.
  // `stop()` (zákaz plánu / miestny / ukončenie) sa overí tesne pred cieľovou adresou – prázdna stránka a pauza
  // trvajú, zákaz mohol prísť medzitým. Vráti false = stránka kancelárie sa neotvorila.
  async navigate(url, stop = null) {
    const blank = await this.s.send('Page.navigate', {url: 'about:blank'}, 15000);
    if (blank.errorText) throw new Error(blank.errorText);
    await new Promise(r => setTimeout(r, 150));
    if (stop && stop()) return false;
    const r = await this.s.send('Page.navigate', {url}, 30000);
    if (r.errorText) throw new Error(r.errorText);
    return true;
  }
  // Kliknutie myšou na miesto v stránke (len nadpis zavretého trhu – rozbalenie; nikdy kurz, tiket ani účet).
  async click(x, y) {
    await this.s.send('Input.dispatchMouseEvent', {type: 'mouseMoved', x, y}, 5000);
    await new Promise(r => setTimeout(r, 60));
    for (const type of ['mousePressed', 'mouseReleased']) await this.s.send('Input.dispatchMouseEvent', {type, x, y, button: 'left', buttons: type === 'mousePressed' ? 1 : 0, clickCount: 1}, 5000);
  }
  // Kláves Enter na prvku, ktorý má práve zameranie (len nadpis zavretého trhu – rozbalenie; nikdy kurz, tiket ani účet).
  async key() {
    const p = {key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13};
    await this.s.send('Input.dispatchKeyEvent', {type: 'keyDown', text: '\r', ...p}, 5000);
    await new Promise(r => setTimeout(r, 60));
    await this.s.send('Input.dispatchKeyEvent', {type: 'keyUp', ...p}, 5000);
  }
  // Upratanie nepoužívanej pamäte stránky (garbage collection). 11. 11. 2026 naživo: okno po 40 min držalo ~1,6 GB,
  // po uprataní ~0,8 GB (JS halda 200 -> 20 MB, trvá ~0,7 s). Nič sa neposiela na web, stránka sa nemení.
  async gc() { await this.s.send('HeapProfiler.collectGarbage', {}, 10000).catch(() => {}); }
  // Výraz, ktorý vracia Promise (napr. fetch v stránke) – počká na výsledok.
  async evaluateAsync(expression, timeout = 30000) {
    const r = await this.s.send('Runtime.evaluate', {expression, returnByValue: true, awaitPromise: true}, timeout);
    if (r.exceptionDetails) throw new Error('Požiadavka v stránke zlyhala');
    return r.result ? r.result.value : undefined;
  }
  async evaluate(expression) {
    const r = await this.s.send('Runtime.evaluate', {expression, returnByValue: true}, 10000);
    if (r.exceptionDetails) throw new Error('Čítanie stránky zlyhalo');
    return r.result ? r.result.value : undefined;
  }
}

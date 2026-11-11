// Malý klient Chrome DevTools Protocol bez závislostí (Node 22+: vstavané fetch a WebSocket).
// Pripája sa LEN na Chrome, ktorý si používateľ sám spustil s ladiacim portom na 127.0.0.1.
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
export async function newWindowTab(base) {
  try {
    const s = await new Session((await version(base)).webSocketDebuggerUrl).open();
    try {
      const {targetId} = await s.send('Target.createTarget', {url: 'about:blank', newWindow: true});
      try {
        const {windowId} = await s.send('Browser.getWindowForTarget', {targetId});
        await s.send('Browser.setWindowBounds', {windowId, bounds: {width: 1000, height: 850}});
      } catch (_) {}
      for (let i = 0; i < 20; i++) {
        const t = (await listTabs(base)).find(x => x.id === targetId);
        if (t) return t;
        await new Promise(r => setTimeout(r, 200));
      }
    } finally { s.close(); }
  } catch (_) {}
  return newTab(base);
}

export class Session {
  constructor(wsUrl) { this.wsUrl = wsUrl; this.id = 0; this.wait = new Map(); this.closed = true; this.handlers = new Map(); }
  // Udalosti CDP (napr. Network.webSocketFrameReceived) – len čítanie toho, čo stránka sama dostáva.
  on(method, fn) { this.handlers.set(method, fn); }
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
        if (m.method) { const h = this.handlers.get(m.method); if (h) { try { h(m.params || {}); } catch (_) {} } return; }
        const w = m.id && this.wait.get(m.id);
        if (!w) return;
        this.wait.delete(m.id); clearTimeout(w.timer);
        if (m.error) w.reject(new Error(m.error.message || 'Chyba CDP')); else w.resolve(m.result || {});
      });
    });
  }
  send(method, params = {}, timeout = 15000) {
    if (this.closed) return Promise.reject(new Error('Karta nie je pripojená'));
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.wait.delete(id); reject(new Error(method + ': bez odpovede')); }, timeout);
      this.wait.set(id, {resolve, reject, timer});
      try { this.ws.send(JSON.stringify({id, method, params})); }
      catch (e) { this.wait.delete(id); clearTimeout(timer); reject(e); }
    });
  }
  close() { try { this.ws?.close(); } catch (_) {} this.closed = true; }
}

// Jedna vlastná karta: otvorenie adresy a čítanie stránky. Žiadne klikanie na kurzy, tiket ani účet.
export class Tab {
  constructor(session) { this.s = session; }
  get closed() { return this.s.closed; }
  async prepare() {
    await this.s.send('Page.enable').catch(() => {});
    // Karta sa správa ako zobrazená aj v okne na pozadí (rovnaké ako „Emulate a focused page“ v DevTools,
    // rovnako to robí rozšírenie). Len vykresľovanie – žiadne požiadavky navyše.
    await this.s.send('Emulation.setFocusEmulationEnabled', {enabled: true}).catch(() => {});
    await this.s.send('Page.setWebLifecycleState', {state: 'active'}).catch(() => {});
    // Stránka sa vykresľuje vo veľkosti 1100×1500 bez ohľadu na veľkosť okna (11. 11. naživo: v malom okne 500×288
    // Bet365 vykreslil len hlavičku a kurzy ázijského handicapu nie). Okno tak môže byť malé alebo prekryté.
    await this.s.send('Emulation.setDeviceMetricsOverride', {width: 1100, height: 1500, deviceScaleFactor: 1, mobile: false}).catch(() => {});
  }
  // Bet365 je jedna stránka s adresou za #: zmena adresy samotného # stránku nenačíta nanovo a SPA ju niekedy vráti späť
  // (10. 11. naživo: karta po navigate zostala na predošlej adrese). Preto vždy cez prázdnu stránku -> vždy čisté načítanie.
  async navigate(url) {
    const blank = await this.s.send('Page.navigate', {url: 'about:blank'}, 15000);
    if (blank.errorText) throw new Error(blank.errorText);
    await new Promise(r => setTimeout(r, 150));
    const r = await this.s.send('Page.navigate', {url}, 30000);
    if (r.errorText) throw new Error(r.errorText);
  }
  // Kliknutie myšou na miesto v stránke (len nadpis zavretého trhu – rozbalenie; nikdy kurz, tiket ani účet).
  async click(x, y) {
    await this.s.send('Input.dispatchMouseEvent', {type: 'mouseMoved', x, y}, 5000);
    await new Promise(r => setTimeout(r, 60));
    for (const type of ['mousePressed', 'mouseReleased']) await this.s.send('Input.dispatchMouseEvent', {type, x, y, button: 'left', buttons: type === 'mousePressed' ? 1 : 0, clickCount: 1}, 5000);
  }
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

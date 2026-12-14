// Kaukálne časovanie transportu vlastných API požiadaviek karty z CDP. Stena evalAsync zahŕňa čakanie
// rozpočtu, slot wait prehliadača, telo a parsovanie – nič z toho nie je latencia zdroja. Overené sondou
// na localhoste: timing.requestTime sa razítkuje až pri pokračovaní interceptu (za rozpočtovým čakaním)
// a zdieľa monotonickú stopu s timestamp z requestWillBeSent – celý rozklad je z jednej hodiny,
// bez wall hodín automatu. Zriadenie spojenia (proxy/dns/connect/ssl) patrí do latencie, čakanie pred
// ním do queue waitu:
//   queueWaitMs      = (requestTime - timestamp) * 1000 + min kladných(proxyStart, dnsStart, connectStart, sendStart)
//   requestLatencyMs = receiveHeadersEnd - ten istý offset   (bez tela a parsovania)
// Meria sa len úspešná (2xx) odpoveď XHR/Fetch hlavnej relácie stránky. Vylučuje sa: redirect reťazec
// (hopy zdieľajú requestId – nejednoznačné), cache/service worker/worker zásah (žiadna reálna sieť),
// chýbajúce alebo nekonzistentné timing. Neznáme sa nikdy nevymýšľa – vzorka sa preskočí. Observer
// nemení admission: zamietnuté požiadavky nemajú odpoveď, takže sa nemeria nikdy. Sledovanie je
// ohraničené stropom a zmazaním pri odpovedi/zlyhaní.
const HTTP_RE = /^https?:/i;
const MAX_PENDING = 512;

export class TransportTimer {
  constructor() {
    this.requests = new Map();   // requestId -> {timestamp, redirect}
    this.onMeasurement = null;   // (queueWaitMs, requestLatencyMs) – raz za meranú odpoveď
    this.measurements = 0;
  }

  pendingCount() { return this.requests.size; }

  attach(session) {
    if (!session || session.closed) return false;
    session.on('Network.requestWillBeSent', (p, sid) => { try { this.onRequest(p, sid); } catch (_) {} });
    session.on('Network.responseReceived', (p, sid) => { try { this.onResponse(p, sid); } catch (_) {} });
    session.on('Network.loadingFailed', (p, sid) => { try { this.onEnd(p, sid); } catch (_) {} });
    session.on('Network.loadingFinished', (p, sid) => { try { this.onEnd(p, sid); } catch (_) {} });
    return true;
  }

  onRequest(p, sid) {
    if (sid || !p || !p.requestId) return;
    if (p.redirectResponse) {           // hop redirect reťazca pod tým istým requestId: celý nejednoznačný
      const e = this.requests.get(p.requestId);
      if (e) e.redirect = true;
      return;
    }
    if (p.type !== 'XHR' && p.type !== 'Fetch') return;
    if (!HTTP_RE.test((p.request && p.request.url) || '') || !Number.isFinite(p.timestamp)) return;
    const entry = {timestamp: p.timestamp, redirect: false};
    // Uchovávaj iba triedu, nikdy URL, telo ani kľúč relácie. Súbežné odpovede môžu prísť naopak.
    if (this.classify) entry.latencyClass = this.classify(p.request);
    this.requests.set(p.requestId, entry);
    if (this.requests.size > MAX_PENDING) this.requests.delete(this.requests.keys().next().value);
  }

  onEnd(p, sid) {
    if (sid || !p) return;
    this.requests.delete(p.requestId);  // zamietnutie/zlyhanie: žiadna odpoveď, žiadne meranie, žiadny leak
  }

  onResponse(p, sid) {
    if (sid || !p) return;
    const e = this.requests.get(p.requestId);
    if (!e) return;
    this.requests.delete(p.requestId);
    if (e.redirect) return;
    const resp = p.response || {};
    if (resp.fromDiskCache || resp.fromServiceWorker) return;
    const status = Number(resp.status);
    if (!(status >= 200 && status < 300)) return;
    const t = resp.timing;
    if (!t || !Number.isFinite(t.requestTime)) return;
    if ([t.workerStart, t.workerReady, t.workerFetchStart, t.workerRespondWithSettled].some(v => Number.isFinite(v) && v >= 0)) return;
    const headers = t.receiveHeadersEnd;
    if (!Number.isFinite(headers) || headers < 0) return;
    const starts = [t.proxyStart, t.dnsStart, t.connectStart, t.sendStart].filter(v => Number.isFinite(v) && v >= 0);
    if (!starts.length) return;
    const offset = Math.min(...starts);
    const latencyMs = headers - offset;
    const queueWaitMs = (t.requestTime - e.timestamp) * 1000 + offset;
    if (!(latencyMs >= 0) || !(queueWaitMs >= 0)) return;   // nekonzistentné časovanie = neznáme
    this.measurements++;
    if (this.onMeasurement) {
      try { this.onMeasurement(queueWaitMs, latencyMs, e.latencyClass); } catch (_) {}
    }
  }
}

// Zapojenie pre epizódu sieťovo kontrolovanej karty (networkPaced): regulátor prejde do meracieho
// režimu vždy – wall-clock fallback sa v CDP epizóde nepoužije ani keby pripojenie zlyhalo (potom len
// neprídu vzorky; stavové/chybové/429 väzby ostávajú aktívne). Každé merané dokončenie ide raz do
// rate.recordTransportTiming a raz nakŕmi worker RTT (recordRtt v sekundách) – žiadne zdieľanie vzorky
// medzi súbežnými dokončeniami. Endpointy sú prirodzene úzke: len XHR/Fetch hlavnej relácie stránky.
export function wireTransportTiming({session, col} = {}) {
  const rate = col && (col.adaptive || col.limiter);
  if (!rate || typeof rate.useTransportTiming !== 'function') return null;
  rate.useTransportTiming();
  const timer = new TransportTimer();
  if (rate.latencyClass) timer.classify = request => rate.latencyClass(request);
  timer.onMeasurement = (queueWaitMs, requestLatencyMs, latencyClass) => {
    try { rate.recordTransportTiming(queueWaitMs, requestLatencyMs, latencyClass); } catch (_) {}
    if (typeof col.recordRtt === 'function') {
      try { col.recordRtt(requestLatencyMs / 1000); } catch (_) {}
    }
  };
  if (!timer.attach(session)) return null;
  return timer;
}

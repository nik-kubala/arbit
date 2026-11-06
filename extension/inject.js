// Beží v stránke stávkovky. Len ČÍTA odpovede, ktoré si stránka sama vyžiadala (fetch/XHR) – nič nemení,
// nič navyše nesťahuje. Relevantné JSON odpovede pošle content skriptu cez window.postMessage.
(() => {
  const RULES = [
    /ifortuna\.sk\/offer\/(structure\/api\/v1_0\/(sport|tournament)\/[^?]*\/matches|markets\/api\/v1_0\/(fixtures\/markets\/overview|fixture\/[^/?]+\/markets))/,
    /nike\.sk\/api-gw\/nikeone\/v1\/(boxes\/|init-data\/)/,
    /doxxbet\.sk\/offer\/(GetOfferList|GetOfferListByEvents|GetOfferEventDetail|GetTopBetting)/,
  ];
  const wanted = (u) => RULES.some((r) => r.test(u));
  const send = (url, body, text) => {
    try {
      if (!text || text.length > 6e6) return;
      const data = JSON.parse(text);
      let b = null;
      try { b = typeof body === "string" ? JSON.parse(body) : null; } catch (e) { b = null; }
      window.postMessage({ __surebet: 1, url, body: b, data }, "*");
    } catch (e) { /* nie JSON – ignorovať */ }
  };
  const origFetch = window.fetch;
  window.fetch = async function (input, init) {
    const res = await origFetch.apply(this, arguments);
    try {
      const url = new URL(typeof input === "string" ? input : input.url, location.href).href;
      if (wanted(url)) res.clone().text().then((t) => send(url, init && init.body, t)).catch(() => {});
    } catch (e) {}
    return res;
  };
  const OX = XMLHttpRequest.prototype;
  const open = OX.open, sendX = OX.send;
  OX.open = function (m, u) { this.__sbUrl = new URL(u, location.href).href; return open.apply(this, arguments); };
  OX.send = function (body) {
    if (this.__sbUrl && wanted(this.__sbUrl)) {
      this.addEventListener("load", () => {
        try { if (this.responseType === "" || this.responseType === "text") send(this.__sbUrl, body, this.responseText); } catch (e) {}
      });
    }
    return sendX.apply(this, arguments);
  };

  // Živé správy (WebSocket): stránka ich dostáva pri každej zmene kurzu. Len ich čítame (aj čo stránka
  // sama odoslala – prihlásenie na odber), posielame dávkovo na server. Nič neposielame za stránku.
  const WS_HOSTS = /(nike\.sk|doxxbet\.sk|ifortuna\.sk)/;
  const OrigWS = window.WebSocket;
  let wsBuf = [];
  const flushWs = () => {
    if (!wsBuf.length) return;
    const frames = wsBuf; wsBuf = [];
    const byUrl = {};
    for (const f of frames) (byUrl[f.u] = byUrl[f.u] || []).push({ t: f.t, d: f.d, o: f.o });
    for (const u in byUrl) window.postMessage({ __surebet: 1, url: u, ws: 1, data: { frames: byUrl[u] } }, "*");
  };
  setInterval(flushWs, 1000);
  const textOf = (d) => (typeof d === "string" ? d : null);
  function WrappedWS(url, protocols) {
    const ws = protocols !== undefined ? new OrigWS(url, protocols) : new OrigWS(url);
    try {
      const u = String(url);
      if (WS_HOSTS.test(u)) {
        ws.addEventListener("message", (e) => {
          const t = textOf(e.data);
          if (t && t.length < 2e6) wsBuf.push({ u, t: Date.now(), d: t });
          else if (e.data instanceof Blob && e.data.size < 2e6) e.data.text().then((x) => wsBuf.push({ u, t: Date.now(), d: x })).catch(() => {});
        });
        const origSend = ws.send;
        ws.send = function (d) { const t = textOf(d); if (t && t.length < 1e5) wsBuf.push({ u, t: Date.now(), d: t, o: 1 }); return origSend.apply(this, arguments); };
        if (wsBuf.length > 5000) wsBuf = wsBuf.slice(-5000);
      }
    } catch (e) {}
    return ws;
  }
  WrappedWS.prototype = OrigWS.prototype;
  for (const k of ["CONNECTING", "OPEN", "CLOSING", "CLOSED"]) WrappedWS[k] = OrigWS[k];
  window.WebSocket = WrappedWS;
})();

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
})();

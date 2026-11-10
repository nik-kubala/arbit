// Beží v stránke stávkovky. Len ČÍTA odpovede, ktoré si stránka sama vyžiadala (fetch/XHR) – nič nemení,
// nič navyše nesťahuje. Relevantné JSON odpovede pošle content skriptu cez window.postMessage.
(() => {
  const RULES = [
    /ifortuna\.sk\/offer\/(structure\/api\/v1_0\/(sport|tournament)\/[^?]*\/matches|markets\/api\/v1_0\/(fixtures\/markets\/overview|fixture\/[^/?]+\/markets))/,
    /nike\.sk\/api-gw\/nikeone\/v1\/boxes\//,
    /doxxbet\.sk\/offer\/(GetOfferList|GetOfferListByEvents|GetOfferEventDetail|GetTopBetting)/,
    /tipsport\.sk\/rest\/offer\/v3\/matches\/\d+/,
  ];
  const wanted = (u) => RULES.some((r) => r.test(u));
  // Orezanie odpovede na to, čo server porovnáva (menej dát na upload; server oreže ešte raz)
  const pick = (o, keys) => { const r = {}; for (const k of keys) if (o && o[k] !== undefined) r[k] = o[k]; return r; };
  const NIKE_KEEP = new Set(["Zápas", "1.set", "Stávka bez remízy", "Počet gólov dom.", "Počet gólov hos.", "Počet gólov v zápase", "Počet gólov 1.polčas", "Handicap", "Obaja dajú gól", "Víťaz zápasu",
    "Víťaz zápasu do rozhodnutia", "Počet gólov do rozhodnutia", "Počet setov", "Handicap sety"]);
  const FORT_KEEP = ["Výsledok zápasu", "Výsledok zápasu - dvojtip", "Počet gólov", "Počet gólov v 1. polčase", "Handicap", "Víťaz zápasu", "Každý z tímov dá gól", "Počet setov"];
  const DOXX_SP = new Set([1, 4, 5, 23]);
  const CT_F = ["EventID", "EventName", "EventDate", "BetradarSportID", "EventChanceTypeID", "ChanceTypeID", "ChanceTypeName",
    "EventChanceTypeStatus", "LiveBetting", "ParamLimit"];
  const OD_F = ["EventChanceTypeID", "TipType", "OddsRate", "Status"];
  function trim(url, d) {
    try {
      if (/nikeone\/v1\/boxes\//.test(url) && d && Array.isArray(d.markets)) {
        const keep = new Set(d.markets.filter((m) => NIKE_KEEP.has((m.name || "").trim())).map((m) => String(m.marketId)));
        return { hasMoreBets: d.hasMoreBets, maxBoxOrder: d.maxBoxOrder,
          sportEvents: (d.sportEvents || []).map((e) => pick(e, ["sportEventId", "participants", "expiration", "isLive", "sportId", "tournamentName"])),
          markets: d.markets.filter((m) => keep.has(String(m.marketId))).map((m) => pick(m, ["marketId", "name"])),
          bets: (d.bets || []).filter((b) => keep.has(String(b.marketId))).map((b) => pick(b, ["betId", "marketId", "sportEventId", "header", "selectionGrid"])) };
      }
      if (/doxxbet\.sk\/offer\/GetOffer/.test(url) && d && d.EventChanceTypes) {
        const detail = d.Event && typeof d.Event === "object";
        let cts = Array.isArray(d.EventChanceTypes) ? d.EventChanceTypes : Object.values(d.EventChanceTypes);
        cts = cts.filter((c) => detail ? (c.ChanceTypeName === "Výsledok" || ["uf:16", "uf:18", "uf:29", "uf:68"].includes(c.ChanceTypeID))
          : (DOXX_SP.has(c.BetradarSportID) && c.ChanceTypeName === "Výsledok")).map((c) => pick(c, CT_F));
        const ids = new Set(cts.map((c) => c.EventChanceTypeID));
        const odds = (Array.isArray(d.Odds) ? d.Odds : Object.values(d.Odds || {})).filter((o) => o && ids.has(o.EventChanceTypeID)).map((o) => pick(o, OD_F));
        return detail ? { Event: { EventID: d.Event.EventID }, EventChanceTypes: cts, Odds: odds } : { EventChanceTypes: cts, Odds: odds };
      }
      if (/tipsport\.sk\/rest\/offer\/v3\/matches\//.test(url) && d && d.match) {
        const keep = new Set(["Výsledok zápasu", "Víťaz zápasu", "Počet gólov v zápase", "Počet gólov v 1. polčase", "Handicap v zápase", "Každý tím dá v zápase"]);
        return { match: { id: d.match.id, nameFull: d.match.nameFull, dateClosed: d.match.dateClosed,
          eventTables: (d.match.eventTables || []).filter((t) => keep.has((t.name || "").trim())) } };
      }
      if (/markets\/api\/v1_0\/fixture\/[^/?]+\/markets/.test(url) && Array.isArray(d))
        return d.filter((m) => FORT_KEEP.some((k) => ((m.marketTypeName || m.name || "").trim()).startsWith(k)));
      if (/fixtures\/markets\/overview/.test(url) && d && typeof d === "object") {
        const r = {};
        for (const k in d) r[k] = (d[k] || []).filter((m) => FORT_KEEP.some((x) => ((m.marketTypeName || m.name || "").trim()).startsWith(x)));
        return r;
      }
    } catch (e) {}
    return d;
  }
  const send = (url, body, text) => {
    try {
      if (!text || text.length > 6e6) return;
      const data = trim(url, JSON.parse(text));
      let b = null;
      try { b = typeof body === "string" ? JSON.parse(body) : null; } catch (e) { b = null; }
      window.postMessage({ __surebet: 1, url, body: b, data, captured_at: Date.now() / 1000 }, "*");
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

  // ------------------------------------------------------------------ automatický zber (prematch)
  // Na stránke stávkovky si postupne vyžiada TIE ISTÉ verejné dáta, aké stránka načítava sama pri
  // prezeraní ponuky (zoznam zápasov a kurzy), max. 1 požiadavka za sekundu, raz za ~2 min. Odpovede
  // zachytí wrapper vyššie a pošlú sa na server. Beží len v jednej karte na stávkovku. Len prematch.
  let CFG = { collect: true, hours: 32, fortunaHours: 168, rps: 1, roundSec: 120 };
  let WANTED = [];        // ID zápasov, ku ktorým server chce detail (najbližšie prvé)
  let HOT = [];           // 9. 11.: zápasy blízko surebetu – detail každých ~6 s (DOXXbet ~10 s) mimo bežného kola
  let HYBRID = { enabled: false, fresh: new Set(), fill: [], fillMs: 60000, at: 0 };
  // Hybrid: zápas s čerstvými kurzami z PulseScore (Fortuna, DOXXbet) Chrome nesťahuje. Niké nie je na PulseScore.
  const needsChrome = (id) => !((site === "fortuna" || site === "doxxbet") && HYBRID.enabled && Date.now() - HYBRID.at < 30000
    && HYBRID.fresh.has(String(id)));
  window.addEventListener("message", (e) => {
    if (e.source !== window || !e.data) return;
    if (e.data.__surebetCfg) CFG = Object.assign(CFG, e.data.__surebetCfg);
    if (Array.isArray(e.data.__surebetWanted)) WANTED = e.data.__surebetWanted.map(String);
    if (Array.isArray(e.data.__surebetHot)) HOT = e.data.__surebetHot.map(String);
    if (e.data.__surebetHybrid) HYBRID = { enabled: !!e.data.__surebetHybrid.enabled,
      fresh: new Set(((site === "doxxbet" ? e.data.__surebetHybrid.doxxbet_fresh : e.data.__surebetHybrid.fortuna_fresh) || []).map(String)),
      fill: ((site === "doxxbet" ? e.data.__surebetHybrid.doxxbet_fill : e.data.__surebetHybrid.fortuna_fill) || []).map(String),
      fillMs: 1000 * Math.max(10, Number(e.data.__surebetHybrid.fill_sec) || 60), at: Date.now() };
  });
  // Detaily zápasov tak rýchlo, ako dovolí tempo: vždy najdlhšie neobnovené prvé (blízke zápasy najskôr
  // po 30 s, ostatné po 60 s), max. 60 za kolo. Pri tempe 3/s sa celý zoznam (300) obehne za ~1,5–2 min.
  const lastDetail = {};
  const detailAttempts = {};
  const detailPending = new Map();
  const detailDue = (id, ms) => !detailPending.has(String(id))
    && Date.now() - (lastDetail[id] || 0) >= ms
    && Date.now() - (detailAttempts[id] || 0) >= 5000;
  // Jeden detail môžu chcieť bežné kolo, horúci zoznam aj Fortuna navyše.
  // Zdieľať rozbehnutú požiadavku a čerstvosť rátať až od úspešnej odpovede.
  function fetchDetail(id, fetchOne) {
    id = String(id);
    if (detailPending.has(id)) return detailPending.get(id);
    detailAttempts[id] = Date.now();
    const task = Promise.resolve().then(() => fetchOne(id)).then((data) => {
      if (data) lastDetail[id] = Date.now();
      return data;
    }).finally(() => detailPending.delete(id));
    detailPending.set(id, task);
    return task;
  }
  // Súbežne max. k požiadaviek naraz (tempo začiatkov stráži pace) – odpovede trvajú 0,1–1 s, takže
  // bez súbežnosti by sme tempo nikdy nevyužili.
  async function pool(items, fn, k) {
    const q = items.slice();
    const worker = async () => { while (q.length) { const it = q.shift(); try { await fn(it); } catch (e) {} } };
    await Promise.all(Array.from({ length: Math.max(1, Math.min(k, q.length)) }, worker));
  }
  const K = () => Math.max(1, Math.min(10, Math.ceil(Number(CFG.rps) || 1)));
  const lists = {};      // kedy naposledy stiahnutý zoznam ponuky (Niké/DOXX podľa "Nové kolo", Fortuna zoznam zápasov 1 min)
  const listMs = () => 1000 * Math.max(5, Number(CFG.roundSec) || 120) - 500;
  const due = (name, ms) => { if (Date.now() - (lists[name] || 0) < ms) return false; lists[name] = Date.now(); return true; };
  async function details(fetchOne, ids = WANTED) {
    const now = Date.now();
    // Niké (10. 11., používateľ: "vylepšiť Niké"): prvých 60 hľadaných zápasov každých 20 s (bolo 30 s), ostatné po 60 s
    const near = site === "nike" ? 20000 : 30000;
    const todo = [...new Set(ids)].map((id, i) => [id, now - (lastDetail[id] || 0), i])
      .filter(([id, , i]) => detailDue(id, i < 60 ? near : 60000))
      // Naliehavosť = vek / cieľový interval. Pevná prednosť prvých 60 pri pomalom zdroji
      // nedala zvyšku zoznamu nikdy žiadnu šancu; vážené poradie zachová prioritu aj postup ďalej.
      .sort((a, b) => b[1] / (b[2] < 60 ? near : 60000)
        - a[1] / (a[2] < 60 ? near : 60000) || a[2] - b[2]).slice(0, 60);
    await pool(todo, ([id, , i]) => {
      // Počas čakania vo fronte ho už mohla obnoviť horúca slučka.
      if (detailDue(id, i < 60 ? near : 60000)) return fetchDetail(id, fetchOne);
    }, K());
    return todo.length;
  }
  // Chrome karty na pozadí brzdí časovače (setTimeout najviac raz za 1 s, po 5 min skrytia raz za minútu).
  // Preto čakanie odpočítavajú aj "tiky" z pozadia rozšírenia (každých 100 ms) – tie brzdené nie sú.
  const waiters = [];
  const wake = () => { const now = Date.now(); for (let i = waiters.length - 1; i >= 0; i--) if (waiters[i][0] <= now) { waiters[i][1](); waiters.splice(i, 1); } };
  window.addEventListener("message", (e) => { if (e.source === window && e.data && e.data.__surebetTick) { if (typeof DIAG !== "undefined") DIAG.tickAt = Date.now(); wake(); } });
  const sleep = (ms) => new Promise((r) => { waiters.push([Date.now() + ms, r]); setTimeout(wake, ms); });
  let last = 0;
  // Tipsport (10. 11., na žiadosť používateľa): len cielené žiadosti, strop 3/s (bolo 1/s); ďalej platí aj nastavenie rps v rozšírení.
  // Strop na stávkovku: DOXXbet blokoval pri 5/s -> 3/s; ostatné podľa nastavenia (max. 10/s).
  // Po zablokovaní (403/429) sa strop pre túto kartu zníži na 75 % (na žiadosť používateľa).
  // 8. 11. 22:46 DOXXbet blokoval (403) už pri ~1,9 požiadavky/s -> strop 1,2/s
  let doxxCap = 1.2, siteCap = 10;
  // Tipsport (10. 11., používateľ: "rob aj viac, po zablokovaní pôjdeme nižšie po 30 min pauze"): strop 2/s (pôvodne 5/s), po 403/429 ×0.75
  // (min. 1/s) a uložené v localStorage, aby ho reload karty nevrátil na pôvodnú hodnotu.
  // 10. 11. 16:18: pri 5/s aj 3,75/s Tipsport vrátil 429 (dva bloky) -> predvolene 2/s (nový kľúč, uložený starší strop sa ignoruje).
  // 10. 11. 16:55: tretí blok o 16:44 aj pri 2/s a 60/min -> späť na pôvodné 1/s (bolo bez blokov, ~20-35 žiadostí/min); nový kľúč.
  const TCAP_KEY = "__surebet_tipsport_cap3";
  let tipsportCap = 1; try { tipsportCap = Number(localStorage.getItem(TCAP_KEY)) || 1; } catch (e) {}
  let paceChain = Promise.resolve();   // začiatky požiadaviek po rade (aj pri súbežných), max. rps za sekundu
  const pace = () => (paceChain = paceChain.then(async () => {
    const rate = site === "tipsport" ? tipsportCap   // Tipsport: vlastný strop, nezávisle od rps (len cielené obnovy)
      : Math.min(site === "doxxbet" ? doxxCap : siteCap, Math.max(0.2, Number(CFG.rps) || 1));
    const w = 1100 / rate - (Date.now() - last);
    if (w > 0) await sleep(w);
    last = Date.now();
  }));
  // Keď stávkovka odpovie 403/429 (blokuje / príliš veľa požiadaviek), zber na nej na 30 min zastaviť.
  // Blokovanie sa ukladá do localStorage stránky: reload karty (každých 15 min) ho inak vynuloval
  // a zber by hneď narazil na ten istý 403/429 (10. 11.).
  const BLOCK_KEY = "__surebet_blocked_until";
  let blockedUntil = 0;
  try { blockedUntil = Number(localStorage.getItem(BLOCK_KEY)) || 0; } catch (e) {}
  const FETCH_TIMEOUT_MS = 20000;
  // Diagnostika zberača (10. 11.): prečo karta nezbiera – posiela sa serveru každých 20 s (URL /__surebet_state).
  const DIAG = { ok: 0, fail: 0, timeout: 0, lastOk: 0, lastFail: 0, lastStatus: 0, roundAt: 0, roundEnd: 0, rounds: 0, tickAt: 0, born: Date.now() };
  const TIMEOUT = {};
  const getJ = async (url, init) => {
    if (Date.now() < blockedUntil) return null;
    await pace();
    if (Date.now() < blockedUntil) return null;  // blok mohla dostať požiadavka pred nami vo fronte
    const ctl = typeof AbortController === "function" ? new AbortController() : null;
    const work = (async () => {
      const r = await window.fetch(url, ctl ? Object.assign({}, init, { signal: ctl.signal }) : init);
      if (r.status === 403 || r.status === 429) {
        blockedUntil = Date.now() + 30 * 60000;
        try { localStorage.setItem(BLOCK_KEY, String(blockedUntil)); } catch (e) {}
        doxxCap = Math.max(0.5, doxxCap * 0.75);
        siteCap = Math.max(1, Math.min(siteCap, Number(CFG.rps) || 1) * 0.75);
        tipsportCap = Math.max(1, tipsportCap * 0.75);
        try { localStorage.setItem(TCAP_KEY, String(tipsportCap)); } catch (e) {}
        window.postMessage({ __surebet: 1, url: location.origin + "/__surebet_blocked", body: null, data: { status: r.status, until: blockedUntil } }, "*");
        return null;
      }
      DIAG.lastStatus = r.status;
      if (r.ok) { DIAG.ok++; DIAG.lastOk = Date.now(); } else { DIAG.fail++; DIAG.lastFail = Date.now(); }
      return r.ok ? r.json() : null;
    })();
    // Časový limit: požiadavka, na ktorú stávkovka neodpovie, inak zasekne celé kolo aj horúcu slučku
    // (a detail zápasu ostane navždy "rozbehnutý"). Čas odmeriava sleep (tiky z pozadia), nie setTimeout.
    const res = await Promise.race([work, sleep(FETCH_TIMEOUT_MS).then(() => TIMEOUT)]);
    if (res === TIMEOUT) { DIAG.timeout++; DIAG.lastFail = Date.now(); DIAG.lastStatus = -1; work.catch(() => {}); if (ctl) { try { ctl.abort(); } catch (e) {} } return null; }
    return res;
  };
  const site = /tipsport\.sk$/.test(location.hostname) ? "tipsport" : /ifortuna\.sk$/.test(location.hostname) ? "fortuna" : /nike\.sk$/.test(location.hostname) ? "nike"
    : /doxxbet\.sk$/.test(location.hostname) ? "doxxbet" : null;
  const tabId = Math.random().toString(36).slice(2);
  const LOCK = "__surebet_lock";
  const iAmLeader = () => {
    try {
      const l = JSON.parse(localStorage.getItem(LOCK) || "null");
      if (!l || l.id === tabId || Date.now() - l.t > 30000) { localStorage.setItem(LOCK, JSON.stringify({ id: tabId, t: Date.now() })); return true; }
    } catch (e) { return true; }
    return false;
  };
  const ymd = (d) => d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");

  let fFx = [];
  async function roundFortuna() {
    const B = "https://api.ifortuna.sk/offer", H = { headers: { Accept: "application/json" } };
    const lim = Date.now() + CFG.fortunaHours * 3600e3, soon = Date.now() + 24 * 3600e3;
    const near = Date.now() + 32 * 3600e3;
    if (due("fortuna-matches", 60000)) {       // zoznam zápasov (bez kurzov): raz za minútu, aj keď je prázdny
      const fx = [];
      // Fortuna: futbal, tenis, volejbal a hokej do 7 dní; ostatné stávkovky majú pôvodný horizont.
      for (const [sid, pages] of [["ufo:sprt:00", 10], ["ufo:sprt:0x", 5], ["ufo:sprt:0m", 3], ["ufo:sprt:0w", 3]]) {
        for (let page = 0; page < pages; page++) {
          const d = await getJ(`${B}/structure/api/v1_0/sport/${sid}/matches?timeFilter=all&pageSize=200&page=${page}`, H);
          if (!d) break;
          for (const f of d.fixtures || []) {
            if (f.startDatetime > lim) continue;            // dlhodobé / ďaleké zápasy môžu byť aj na prvej strane
            if (f.kind === "PREMATCH" && f.startDatetime > Date.now()) fx.push({ id: f.id, s: f.startDatetime, soccer: sid !== "ufo:sprt:0x" });   // detail: futbal, hokej, volejbal
          }
          // 8. 11.: 1. strana futbalu mala 0 zápasov v okne (dlhodobé), zápasy boli až na 2.–3. strane -> nekončiť
          // pri prázdnej strane, len keď už ďalšia strana nie je
          if (!(d.pagingInfo || {}).hasNext) break;
        }
      }
      fFx = fx;
    }
    const fx = fFx.filter((f) => f.s > Date.now() && needsChrome(f.id));
    const byId = new Map(fx.map((f) => [String(f.id), f]));
    const fDet = (id) => getJ(`${B}/markets/api/v1_0/fixture/${encodeURIComponent(id)}/markets`, H);
    // Kolo beží každú 1 s – prehľad blízkych zápasov len raz za interval kola (roundSec).
    if (due("fortuna-overview", listMs())) {
      const chunks = [];
      const nearFx = fx.filter((f) => f.s <= near);
      for (let i = 0; i < nearFx.length; i += 60) chunks.push(nearFx.slice(i, i + 60).map((f) => f.id).join(","));
      await pool(chunks, (ids) => getJ(`${B}/markets/api/v1_0/fixtures/markets/overview?fixtureIds=${encodeURIComponent(ids)}`, H), K());
    }
    if (WANTED.length) await details(fDet, WANTED.filter((id) => byId.has(String(id)) && byId.get(String(id)).s <= near));
    // navyše všetky trhy (góly, handicap, oba dajú gól) aj pre ostatné futbalové zápasy – najbližšie najprv,
    // každý raz za 2 min, max. 150 za kolo (8. 11.: používateľ súhlasil s vyšším počtom požiadaviek)
    const cand = fx.filter((f) => f.soccer && f.s <= soon && detailDue(f.id, 120000))
      .sort((a, b) => a.s - b.s).slice(0, 150);   // 9. 11.: 80 -> 150 (kvalita ako Tipsport)
    await pool(cand, (f) => { if (detailDue(f.id, 120000)) return fetchDetail(f.id, fDet); }, K());
    // Vzdialené hlavné trhy len raz za 5 min; blízka ponuka má vždy prednosť.
    if (due("fortuna-far-overview", 300000)) {
      const far = fx.filter((f) => f.s > near);
      const farChunks = [];
      for (let i = 0; i < far.length; i += 60) farChunks.push(far.slice(i, i + 60).map((f) => f.id).join(","));
      await pool(farChunks, (ids) => getJ(`${B}/markets/api/v1_0/fixtures/markets/overview?fixtureIds=${encodeURIComponent(ids)}`, H), K());
    }
    // Detaily vzdialených zápasov po menších dávkach (max. 20 za kolo), najstaršie prvé.
    const farDetails = fx.filter((f) => f.soccer && f.s > near && detailDue(f.id, 300000))
      .sort((a, b) => (lastDetail[a.id] || 0) - (lastDetail[b.id] || 0) || a.s - b.s).slice(0, 20);
    await pool(farDetails, (f) => { if (detailDue(f.id, 300000)) return fetchDetail(f.id, fDet); }, K());
  }
  async function roundNike() {
    const days = [], mid = new Date(); mid.setHours(0, 0, 0, 0);
    for (let k = 0; k < 3; k++) { const d = new Date(mid.getTime() + k * 86400e3); if (d.getTime() <= Date.now() + CFG.hours * 3600e3) days.push(ymd(d)); }
    if (due("nike-lists", listMs())) {
      // každý deň a šport je samostatný "reťazec" strán (order) – idú súbežne, v rámci reťazca po rade
      const chains = [];
      for (const day of days) for (const menu of ["%2Ffutbal", "%2Ftenis", "%2Fvolejbal", "%2Fhokej"]) chains.push([day, menu]);
      await pool(chains, async ([day, menu]) => {
        let order = "";
        for (let page = 0; page < 20; page++) {
          const d = await getJ(`/api-gw/nikeone/v1/boxes/search/portal?date=${day}&limit=50&live=false&menu=${menu}&minutes&order=${order}&prematch=true&results=false`);
          if (!d || !d.hasMoreBets || !d.maxBoxOrder || String(d.maxBoxOrder) === order) break;
          order = String(d.maxBoxOrder);
        }
      }, K());
    }
      await details((id) => getJ(`/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=${encodeURIComponent(id)}`));
  }

  async function roundDoxx() {
    if (due("doxx-lists", listMs())) for (const date of ["TD", "TM"])
      await getJ("/offer/GetOfferList", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sportEvent: -1, sport: -1, region: -1, leaugeCup: -1, live: 0, date, top: 0 }) });
    // 10. 11.: zoznam po zajtrajšku. Skúška v prehliadači: GetOfferList s dátumom (yyyy-mm-dd) mimo TD/TM vráti okno od toho dňa
    // (11. 11. 12.–15. 11., ~1 260 zápasov, ~2 MB) – jedna požiadavka raz za 5 min, len keď horizont presahuje 48 h.
    if (Math.max(Number(CFG.hours) || 0, Number(CFG.fortunaHours) || 0) > 48 && due("doxx-far", 300000)) {
      const d2 = new Date(); d2.setHours(0, 0, 0, 0); d2.setDate(d2.getDate() + 2);
      await getJ("/offer/GetOfferList", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sportEvent: -1, sport: -1, region: -1, leaugeCup: -1, live: 0, date: ymd(d2), top: 0 }) });
    }
    await details((id) => getJ("/offer/GetOfferEventDetail", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ eventId: Number(id) }) }));
  }
  const ROUND = { fortuna: roundFortuna, nike: roundNike, doxxbet: roundDoxx };
  const DETAIL = {
    fortuna: (id) => getJ(`https://api.ifortuna.sk/offer/markets/api/v1_0/fixture/${encodeURIComponent(id)}/markets`, { headers: { Accept: "application/json" } }),
    nike: (id) => getJ(`/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=${encodeURIComponent(id)}`),
    doxxbet: (id) => getJ("/offer/GetOfferEventDetail", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ eventId: Number(id) }) }),
  };
  // Horúce zápasy: samostatná rýchla slučka (každé 2 s pozrie, čo treba obnoviť). Tempo stráži spoločný pace.
  async function hotLoop() {
    const every = site === "doxxbet" ? 10000 : 6000;
    for (;;) {
      await sleep(2000);
      if (!CFG.collect || Date.now() < blockedUntil || !HOT.length || !iAmLeader()) continue;
      const todo = [...new Set(HOT)].filter((id) => needsChrome(id) && detailDue(id, every));
      try { await pool(todo, (id) => {
        if (detailDue(id, every)) return fetchDetail(id, DETAIL[site]);
      }, Math.min(3, K())); } catch (e) {}
    }
  }
  // Hybrid (10. 11.): doplňanie starých kurzov z PulseScore. Server pošle zápasy, ktorých PS kurzy sú staré, zoradené podľa
  // blízkosti k surebetu; ich detail sa obnovuje prednostne (každých fillMs). Tempo stráži spoločný pace aj strop stávkovky.
  async function fillLoop() {
    for (;;) {
      await sleep(2000);
      if (!CFG.collect || Date.now() < blockedUntil || !HYBRID.enabled || Date.now() - HYBRID.at > 30000
          || !HYBRID.fill.length || !iAmLeader()) continue;
      const todo = HYBRID.fill.filter((id) => needsChrome(id) && detailDue(id, HYBRID.fillMs)).slice(0, 20);
      try { await pool(todo, (id) => {
        if (detailDue(id, HYBRID.fillMs)) return fetchDetail(id, DETAIL[site]);
      }, Math.min(3, K())); } catch (e) {}
    }
  }
  // Tipsport: žiadny zber, len overenie konkrétneho zápasu tesne pred odoslaním tipu (1 požiadavka)
  const verified = {};
  if (site === "tipsport") window.addEventListener("message", (e) => {
    if (e.source !== window || !e.data || !Array.isArray(e.data.__surebetVerify)) return;
    for (const [id, at] of e.data.__surebetVerify) {
      if (verified[id] === at) continue;
      verified[id] = at;
      getJ(`/rest/offer/v3/matches/${encodeURIComponent(id)}?fromResults=false`).catch(() => {});
    }
  });
  if (site && ROUND[site]) (async () => {
    for (;;) {                                            // stav zberača pre panel – nezávisle od hlavnej slučky
      await sleep(20000);
      let lock = null; try { lock = JSON.parse(localStorage.getItem(LOCK) || "null"); } catch (e) {}
      const now = Date.now(), ago = (t) => t ? Math.round((now - t) / 1000) : -1;
      window.postMessage({ __surebet: 1, url: location.origin + "/__surebet_state", body: null, data: {
        site, tab: tabId, born: ago(DIAG.born), collect: !!CFG.collect, rps: Number(CFG.rps) || 0, hidden: typeof document !== "undefined" && document.visibilityState === "hidden",
        leader: !!lock && lock.id === tabId, lock_other_age: lock && lock.id !== tabId ? ago(lock.t) : -1,
        blocked_for: blockedUntil > now ? Math.round((blockedUntil - now) / 1000) : 0,
        wanted: WANTED.length, hot: HOT.length, hybrid: !!HYBRID.enabled, fill: (HYBRID.fill || []).length,
        rounds: DIAG.rounds, round_start: ago(DIAG.roundAt), round_end: ago(DIAG.roundEnd), running: DIAG.roundAt > DIAG.roundEnd,
        ok: DIAG.ok, fail: DIAG.fail, timeout: DIAG.timeout, last_ok: ago(DIAG.lastOk), last_fail: ago(DIAG.lastFail),
        last_status: DIAG.lastStatus, tick: ago(DIAG.tickAt), err: DIAG.err || "" } }, "*");
    }
  })();
  if (site && ROUND[site]) (async () => {
    await sleep(8000);                                   // nech sa stránka najprv sama načíta
    hotLoop();
    if (site === "fortuna" || site === "doxxbet") fillLoop();
    setInterval(() => { try { const l = JSON.parse(localStorage.getItem(LOCK) || "null"); if (l && l.id === tabId) localStorage.setItem(LOCK, JSON.stringify({ id: tabId, t: Date.now() })); } catch (e) {} }, 10000);
    for (;;) {
      if (CFG.collect && Date.now() >= blockedUntil && iAmLeader()) { DIAG.roundAt = Date.now(); try { await ROUND[site](); } catch (e) { DIAG.err = String(e && e.message || e).slice(0, 80); } DIAG.roundEnd = Date.now(); DIAG.rounds++; }
      // Ponuka má vlastné intervaly (due). Detaily sa nesmú zaseknúť za pauzou
      // celého kola (predtým až 120 s napriek naplánovanej čerstvosti 30/60 s).
      await sleep(1000);
    }
  })();
})();


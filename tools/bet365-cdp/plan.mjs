// Spoločné pravidlá plánu a odpovedí pre všetky zberače (jeden súbor, aby sa oprava prejavila všade):
//  - plan.disabled = stránky, ktoré brána zakázala (403/429/prihlásenie/overenie) → zberač ich nechá tak a nič nežiada,
//  - HTML namiesto JSON = overovacia alebo prihlasovacia stránka → hlásime bráne, nič sa neobchádza,
//  - bez čerstvého plánu brány sa nezbiera (`createPlanGate`), odmietnutie sa pamätá aj po reštarte
//    (`createDenialStore`) a hlásenie sa doručí s potvrdením (`createMarkerPoster`) – potvrdenie fronta s kurzami nedá.
import fs from 'node:fs';

export const planOff = (plan, site) => gatewayPlan(plan) && plan.disabled.map(String).includes(String(site));

// Zákaz pre bežiaci zberač: plán (brány alebo starého panela) a spoločný `off()` z main.mjs (miestny zákaz,
// ukončenie programu). `off` sa inak kontroluje len na začiatku slučky, takže bežiaci zberač by posielal ďalej.
export const siteOff = (d, site) => planOff(d.plan && d.plan(), site) || !!(d.off && d.off(site));

// Plán brány (nie starého panela): nesie zoznam zakázaných stránok. Podľa neho sa pozná, či server rozumie `via`.
export const gatewayPlan = plan => Array.isArray(plan && plan.disabled);

// Odpoveď, ktorá mala byť JSON, ale je HTML (typicky výzva na overenie alebo prihlásenie).
export const looksHtml = t => typeof t === 'string' && /^\s*<(?:!doctype\s+html|html|head|body)[\s>]/i.test(t.slice(0, 400));

// Hlásenie `__surebet_blocked` so stavom „challenge“: najviac raz za 5 min, aby sa neopakovalo pri každej požiadavke.
export const reportChallenge = async (d, origin, via = null) => {
  // Hlásenie pomocného kanála (via) ide len bráne: starý panel `via` nepozná a zastavil by celý Tipsport.
  if (via && !gatewayPlan(d.plan())) return;
  const n = d.now();
  if (n - (d.challengeAt || 0) < 300) return;
  d.challengeAt = n;
  await d.upload({url: origin + '/__surebet_blocked', body: null, data: {status: 'challenge', until: (n + 1800) * 1000}, ...(via ? {via} : {})});
  d.say && d.say('Stránka vrátila HTML namiesto JSON (overenie alebo prihlásenie) – nahlásené bráne; zber čaká na povolenie.');
};

// Platnosť plánu. Brána posiela `at` pri každej požiadavke a zoznam zakázaných stránok (`disabled`); jej plán bez
// čerstvého `at` je chybný a nič nepovolí (`requirePlan` = vopred vieme, že server je brána – SUREBET_REQUIRE_PLAN=1).
// Starý panel (`disabled` neposiela) sa správa presne ako doteraz: plán sa prijme tak, ako prišiel, `off` je vždy false.
export function createPlanGate({now, ttl = 30, requirePlan = false}) {
  let gw = !!requirePlan, plan = null, okAt = 0, error = '';
  // Platnosť plánu brány sa ráta z jeho `at` (čas brány), nie z času prijatia: oneskorená odpoveď súbežnej
  // požiadavky by inak predĺžila život starému zoznamu zakázaných stránok.
  const valid = () => {
    if (!plan) return false;
    const n = now();
    if (gw) {
      const at = Number(plan.at);
      return Number.isFinite(at) && n - at <= ttl && at <= n + 2;
    }
    return n - okAt <= ttl && okAt <= n + 2;
  };
  const apply = body => {
    if (!body || typeof body !== 'object' || Array.isArray(body)) { error = 'odpoveď servera nie je plán'; return false; }
    const gateway = Array.isArray(body.disabled);
    if (gateway) gw = true;
    else if (gw) { error = 'plán brány bez zoznamu `disabled`'; return false; }     // brána, ktorá zoznam neposlala = chyba
    if (gateway && (!Number.isFinite(body.at) || body.at <= 0 || now() - body.at > ttl || body.at > now() + 2)) {
      error = 'plán brány nemá platný čas (`at`)'; return false;
    }
    // Odpoveď staršia, než plán, ktorý už platí (pretek dvoch požiadaviek), nesmie prepísať novší zoznam zákazov.
    if (gateway && valid() && body.at < Number(plan.at)) { error = ''; return false; }
    plan = body; okAt = now(); error = '';
    return true;
  };
  return {
    apply, valid,
    gateway: () => gw,
    // Smie zberač začať? Kým brána nepošle platný plán, nevie sa, čo je zakázané – nič sa neotvára.
    ready: () => !gw || valid(),
    // Bez čerstvého plánu brány platí zákaz pre všetko.
    off: site => gw && (!valid() || planOff(plan, site)),
    state: () => ({mode: gw ? 'gateway' : 'panel', age: plan ? Math.round(now() - okAt) : null, valid: valid(), error}),
  };
}

// Trvalý miestny zákaz: stránku, ktorú sme videli odmietnutú, nezbiera ani po reštarte programu, kým ju brána neuvidí.
// Malý JSON v pamäti, zápis naraz (sync = žiadne preteky medzi kartami).
export function createDenialStore({file, now = () => Date.now() / 1000}) {
  let mem = {};
  try {
    const j = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (j && typeof j === 'object' && !Array.isArray(j)) {
      for (const [k, v] of Object.entries(j)) {
        if (v && typeof v === 'object' && !Array.isArray(v)) mem[k] = v;
        else if (v) mem[k] = {status: String(v), at: 0};   // fail closed: poškodený pravdivý záznam zostáva zákazom
      }
    }
  } catch (_) {}
  const write = () => { try { fs.writeFileSync(file + '.tmp', JSON.stringify(mem)); fs.renameSync(file + '.tmp', file); } catch (_) {} };
  return {
    all: () => ({...mem}),
    has: site => !!mem[String(site)],
    // Zákazy, ktorých hlásenie brána ešte neprevzala (tvrdé ukončenie programu) – po reštarte sa pošlú znova.
    unsent: () => Object.entries(mem).filter(([, v]) => v && typeof v === 'object' && !v.sent).map(([site, v]) => ({site, ...v})),
    // Adresa hlásenia sa pamätá, aby sa nedoručené hlásenie dalo po reštarte poslať znova; `via` (pomocný kanál,
    // napr. Chance na adrese Tipsportu) musí ostať, inak by brána po reštarte zakázala celý Tipsport.
    ban: (site, status, url = null, via = null, generation = undefined) => {
      mem[String(site)] = {status: String(status), at: Math.round(now()), ...(url ? {url: String(url)} : {}),
        ...(via ? {via: String(via)} : {}), ...(site === 'nike' && Number.isSafeInteger(generation) ? {generation} : {})};
      write();
    },
    // Brána hlásenie prijala (`accepted` v odpovedi = jej `_block` ho uložil do sites.json).
    confirm: site => {
      const rec = mem[String(site)];
      if (rec && typeof rec === 'object') { rec.sent = now(); write(); }
    },
    // Miestny zákaz sa ruší, len keď ho brána naozaj prevzala (`sent`) a jej plán je postavený až po prevzatí:
    // vtedy už zákaz vedie ona. Prítomnosť stránky v `disabled` na to nestačí – hlásenie mohlo ostať nedoručené
    // a zrušením zákazu by sa stránka začala zbierať bez toho, aby o zákaze brána vôbec vedela.
    // shortcut: `plan.at` (hodiny brány) sa porovnáva s časom potvrdenia (miestne hodiny) – v nasadení bežia
    // obe na tom istom stroji; pri oddelených hodinách sa zákaz drží dlhšie (fail closed), čo je bezpečnejšie.
    settle: (at = 0) => {
      const drop = Object.keys(mem).filter(s => mem[s] && typeof mem[s] === 'object' && mem[s].sent && at > mem[s].sent);
      if (!drop.length) return [];
      for (const s of drop) delete mem[s];
      write();
      return drop;
    },
  };
}

// Stránka, ktorej patrí hlásenie `__surebet_blocked` (podľa `via`, inak podľa hostiteľa adresy).
const MARKER_HOSTS = [['bet365.com', 'bet365'], ['365365104.com', 'bet365'], ['nike.sk', 'nike'], ['doxxbet.sk', 'doxxbet'],
  ['ifortuna.sk', 'fortuna'], ['tipsport.sk', 'tipsport'], ['chance.sk', 'chance'], ['etipos.sk', 'tipos'],
  ['synottip.sk', 'synottip'], ['stake.com', 'stake']];
export function markerSite(url, via = null) {
  if (via) return String(via);       // pomocný kanál (Chance) hlási seba, nie celý Tipsport
  let host = '';
  try { host = new URL(String(url)).hostname.toLowerCase(); } catch (_) { return null; }
  const hit = MARKER_HOSTS.find(([h]) => host === h || host.endsWith('.' + h));
  return hit ? hit[1] : null;
}

// Doručenie hlásenia blokácie: vlastná položka (prijatie sa pozná z odpovede, preto nie fronta s kurzami) a potvrdenie z odpovede brány
// (`accepted`/`rejected`). Opakuje sa, kým brána položku neprijme; `site_disabled` znamená, že zákaz už dávno platí.
export function createMarkerPoster({api, now, say = () => {}, sleep = ms => new Promise(r => setTimeout(r, ms)), keep = 50, hold = 120, onok = () => {}}) {
  const q = [];
  let run = null, deadline = 0;      // 0 = nič sa nedoručuje, kým sa nepošle hlásenie alebo nezačne ukončenie
  // Tvrdý koniec ukončenia programu: raz nastavený `hard` už `post` ani `kick` nesmie predĺžiť. Bez neho by každý
  // úspešný plán (main.mjs volá `kick()` pri každom GET) posunul koniec o `hold` a proces by čakal až na SIGKILL.
  let hard = 0, wake = null;
  // Čakanie na ďalší pokus sa dá prerušiť (inak by rozbehnutý sleep(30 s) držal koniec programu za `hard`).
  const nap = ms => new Promise(res => { const r = () => { if (wake === r) wake = null; res(); }; wake = r; sleep(ms).then(r, r); });
  const rise = hold => { deadline = Math.max(deadline, now() + hold); if (hard) deadline = Math.min(deadline, hard); };
  async function once(item) {
    // Požiadavka nesmie prežiť `hold` – inak by ukončenie programu čakalo na nedostupnú bránu.
    const left = Math.max(1, Math.floor((deadline - now()) * 1000));      // ms – zaokrúhlenie nahor na sekundy by `hard` prekročilo
    const site = markerSite(item && item.url, item && item.via);
    const headers = {'Content-Type': 'application/json', ...(site ? {'X-Surebet-Site': site} : {})};
    const r = await api('/api/ingest', {method: 'POST', headers, body: JSON.stringify({items: [item]}), signal: AbortSignal.timeout(left)});
    if (!r.ok) return r.status === 413 || r.status === 429 || r.status >= 500 ? 'retry' : 'drop';
    let j = null;
    try { j = JSON.parse(await r.text()); } catch (_) {}
    if (!j) return 'retry';                                  // bez odpovede brány prijatie nevieme
    const rej = j.rejected || {};
    if (Number(j.accepted) >= 1 || Number(rej.site_disabled) >= 1) return 'ok';
    if (Object.keys(rej).length) return 'drop';               // brána položku odmietla natrvalo (napr. bad_url)
    return 'retry';
  }
  const loop = () => {
    if (run) return run;
    run = (async () => {
      let wait = 0;
      while (q.length && now() < deadline) {
        if (wait) await nap(Math.min(wait * 1000, Math.max(0, (deadline - now()) * 1000)));
        if (now() >= deadline) break;                         // čakanie na opakovanie už presiahlo `hold`
        const item = q[0];
        let r = 'retry';
        try { r = await once(item); } catch (_) {}
        if (r === 'retry') { wait = Math.min(30, (wait || 1) * 2); continue; }
        q.shift(); wait = 0;
        if (r === 'ok') { try { onok(item); } catch (_) {} }
        else say('Hlásenie blokácie brána neprijala – zahodené (opakovanie by nepomohlo).');
      }
    })().catch(() => {}).finally(() => { run = null; });
    return run;
  };
  return {
    pending: () => q.length,
    // Doručenie beží na pozadí (zberač naň nečaká – nedostupná brána nesmie zablokovať zber); čakanie je
    // ohraničené `hold`. Nedoručená položka ostáva vo fronte a skúsi sa pri ďalšom hlásení alebo pri ukončení.
    post(item) { q.push(item); while (q.length > keep) q.shift(); rise(hold); return loop(); },
    // Pri ukončení programu: ešte `sec` sekúnd skúšať doručiť, potom skončiť (to je tvrdý koniec – nič ho nepredĺži).
    flush(sec = 20) { hard = now() + sec; deadline = hard; if (wake) wake(); return loop(); },
    // Obnovené spojenie s bránou: fronta po výpadku inak ostane nedoručená až do ďalšieho hlásenia alebo ukončenia.
    kick() { if (!q.length) return Promise.resolve(); rise(hold); return loop(); },
  };
}

// Blokácie z /status receivera rozšírenia: ukončený zber karty (`finished`) nesie stav a vek svojho konca.
// Vráti len nové (novší koniec, než sme už nahlásili) – `seen` sa ukladá do súboru, aby reštart neposielal to isté.
export function receiverBlocks(status, now, seen = {}) {
  const out = [];
  for (const f of Array.isArray(status && status.finished) ? status.finished : []) {
    if (!f || f.state !== 'blocked' || f.tab == null || !Number.isFinite(f.age)) continue;
    const at = Math.round(now - f.age);
    if (at > (Number(seen[String(f.tab)]) || 0)) out.push({tab: String(f.tab), at});
  }
  return out;
}

// Zdieľaný hook pre cielenú revalidáciu cez `GET /api/ingest-verify` a `POST /api/ingest-verify-result` (C4).
// Zberač dodá callback `onVerify(item) -> Promise<boolean>`, ktorý použije vlastný `AdaptiveRate.pace`
// a nikdy neobchádza `siteOff` ani `ACCESS-STOP`.
export function createVerifyPoller({
  api,
  site,
  generation,
  onVerify,
  isOff = () => false,
  now = () => Date.now() / 1000,
}) {
  const active = new Set();
  const rejected = new Map();
  async function pollOnce() {
    if (isOff()) return {polled: false, handled: 0};
    const tNow = now();
    for (const [k, exp] of rejected) if (tNow > exp) rejected.delete(k);
    const res = await api('/api/ingest-verify', {method: 'GET'});
    if (!res || !res.ok) return {polled: false, handled: 0};
    let body = null;
    try { body = JSON.parse(await res.text()); } catch (_) { return {polled: false, handled: 0}; }
    const list = Array.isArray(body && body.by_site && body.by_site[site])
      ? body.by_site[site]
      : (Array.isArray(body && body.items) ? body.items.filter(x => x && x.site === site) : []);
    let handled = 0;
    for (const item of list) {
      if (!item || typeof item !== 'object') continue;
      if ((generation !== undefined || item.generation !== undefined) && item.generation !== generation) continue;
      const rid = String(item.request_id || '');
      if (!rid || active.has(rid) || rejected.has(rid)) continue;
      if (Number.isFinite(item.deadline_at) && now() > Number(item.deadline_at)) continue;
      if (isOff()) break;
      active.add(rid);
      let ok = false, err = null;
      try {
        ok = Boolean(await onVerify(item));
      } catch (e) {
        ok = false;
        err = String((e && e.message) || e || 'verify_error');
      } finally {
        active.delete(rid);
      }
      try {
        const ack = await api('/api/ingest-verify-result', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({request_id: rid, ok, ...(generation === undefined ? {} : {generation}), ...(err ? {error: err} : {})}),
        });
        if (ack && ack.status === 409) {
          if (rejected.size >= 512) rejected.delete(rejected.keys().next().value);
          rejected.set(rid, Number.isFinite(item.deadline_at) ? Number(item.deadline_at) : now() + 60);
        }
      } catch (_) {}
      handled++;
    }
    return {polled: true, handled};
  }
  return {pollOnce, inflightCount: () => active.size};
}

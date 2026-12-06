// Sieťový rozpočet vlastnej karty (C7/C9): JEDEN AdaptiveRate kolektora admittuje cez CDP Fetch.requestPaused
// VŠETKY požiadavky stránky – navigáciu, podzdroje, jej vlastné časovače (pozadie) aj API volania kolektora.
// Pozadie teda nemôže obísť rozpočet zdroja; druhý regulátor sa nepridáva. Kolektor pri `networkPaced` sám
// nepace-uje (žiadne dvojité čakanie) – jeho `pace()` preskočí len pri networkPaced, učenie výsledkov
// (`observe`) ostáva v kolektore a len pre vlastné požiadavky; permit nikdy nevolá `observe`.
// Fail-closed: chyba permitu, chýbajúci regulátor alebo kolektor bez potvrdeného networkPaced = požiadavka
// zlyhá (Aborted) resp. karta sa vôbec neotvorí. WebSocket rámce CDP Fetch nezachytáva – kryté sú požiadavky,
// ktoré vieme riadiť; otvorenie WS samotné permitom prejde.

// Zdroje so sieťovým rozpočtom. Bet365 nie je v zozname: nemá per-source rozpočet (source_budgets.json
// reference_only, authorized/technical strop je null) a jeho karty riadia minGap plánovače kariet –
// zákaz mu vynucuje plán brány a miestny zákaz ako doteraz.
export const BUDGET_SITES = new Set(['nike', 'doxxbet', 'fortuna', 'tipsport', 'tipos', 'synottip', 'stake']);

// Permit pre attachProxyAuth (proxy.mjs): vracia true = požiadavka smie odísť. Čísla idú na kolektor:
// `admitted` = všetky admitnuté požiadavky (vlastné aj pozadie); vlastné počíta kolektor v `stat.requests`.
// `lost()` = koniec epizódy karty (zákaz, zatvorená karta, výmena kolektora) – zlyhá okamžite, bez čakania.
// Strop `cap` čakajúcich: nad ním sa požiadavky zahadzujú, inak by pri pomalom tempe rástlo čakanie stránky.
// `ledger` (resource-ledger.mjs) = spoločné účtovníctvo kontextov karty; bez potvrdeného a úplného účtovníctva
// permit nič nepustí (fail closed) a povolenú požiadavku započíta ako grant (`http.granted`).
export function createBudgetPermit({col, lost, cap = 256, ledger = null}) {
  let waiting = 0;
  return async () => {
    if (lost()) return false;
    if (ledger && (!ledger.ready || ledger.incomplete)) return false;
    if (waiting >= cap) return false;
    waiting++;
    try {
      const rate = col && (col.adaptive || col.limiter);
      if (!rate || typeof rate.pace !== 'function') return false;
      const off = () => lost() || !!(col.blocked && col.blocked());
      if (!await rate.pace(off)) return false;
      if (off()) return false;
      col.admitted = (col.admitted || 0) + 1;
      if (ledger) ledger.grant();
      return true;
    } catch (_) {
      return false;                       // bez povolenia nič neodoslať (fail closed)
    } finally { waiting--; }
  };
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
    col.actualRps = (all - s.all) / dt;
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
  const key = site === 'doxx' ? 'doxxbet' : site;
  const b = central[key];
  return !b || b.enabled === false || !(Number(b.effective_ceiling_rps) > 0);
}

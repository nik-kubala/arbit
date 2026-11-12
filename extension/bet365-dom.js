// Iba otvorený futbalový PREMATCH detail. Žiadne kliknutia na kurzy, vlastné API ani údaje účtu.
// Overené DOM selektory 9.11.2026 na www.365365104.com; pri zmene rozloženia zlyhať uzavreto.
(() => {
  function enabled(plan, now, collect) {
    return !!collect && plan?.bet365?.enabled === true && Number.isFinite(plan.at)
      && plan.at > 0 && plan.at <= now + 2 && now - plan.at <= 60;
  }
  function read(doc, url, now, previous = new Map()) {
    let route;
    try { route = new URL(url); } catch (_) { return null; }
    if (!['www.365365104.com','365365104.com','www.bet365.com','bet365.com'].includes(route.hostname)) return null;
    const id = /^\/AC\/B1\/(?:[A-Z]\d+\/)*E(\d+)\/(?:[A-Z]\d+\/)*$/.exec(route.hash.slice(1));
    if (!id) return null;
    const root = doc.querySelector('[role="main"]');
    if (!root || !doc.defaultView?.navigator.onLine) return null;   // 10. 11.: aj prekryté/skryté okno – automat stránku práve načítal
    const text = e => (e?.textContent || '').trim();
    // Bet365 má dva overené varianty hlavičky: spoločný názov alebo dve mená.
    // Nepoužívame názvy z kurzových kariet ako náhradu identity detailu.
    const title = text(root.querySelector('.mrb-713450'));
    const splitNames = [...root.querySelectorAll('.mrb-7b3bbb .mrb-c101f4')].map(text);
    const names = title ? title.split(' v ') : splitNames;
    const date = text(root.querySelector('.mrb-383c54')) || text(root.querySelector('.mrb-625d96 .mrb-0f39a5'));
    if (title && splitNames.length && (splitNames.length !== 2 || splitNames.some((n,i) => n !== names[i]))) return null;
    if (names.length !== 2 || !names.every(Boolean) || !date) return null;
    const context = [id[1], ...names, date].join('|');
    const markets = [], seen = new Map();
    let headerConfirmed = false;
    function remember(key, prices) {
      if (Object.values(prices).some(p => !Number.isFinite(p) || p <= 1)) return true;
      const signature = JSON.stringify(prices), cacheKey = context + '|' + key;
      // Rovnaká čiara môže byť aj v hlavnom aj alternatívnom trhu. Iba zhodné celé páry.
      if (seen.has(key)) return seen.get(key) === signature;
      seen.set(key, signature);
      if (key === 'h2h' || key.startsWith('ah_')) headerConfirmed = true;
      const old = previous.get(cacheKey);
      const observed = old?.signature === signature ? old.at : now;
      previous.set(cacheKey, {signature, at:observed});
      if (now - observed <= 120) markets.push({key, outcomes:prices, observed_at:observed});
      return true;
    }
    // Góly nad/pod ako tabuľka: stĺpec čiar (bez nadpisu) + stĺpce Nad/Pod s rovnakým počtom riadkov; hlavná čiara aj alternatívne.
    const TOTALS = ['Góly - nad/pod', 'Goals Over/Under', 'Alternatívne stávky - Celkový počet gólov', 'Alternative Total Goals'];
    let broken = false;
    function totalsTable(card) {
      const cols = [...card.querySelectorAll('.rgl-0230d9')];
      const label = c => text(c.querySelector('.rgl-9de85c'));
      const lineCol = cols.find(c => !label(c)), over = cols.find(c => ['Nad', 'Over'].includes(label(c))), under = cols.find(c => ['Pod', 'Under'].includes(label(c)));
      if (cols.length !== 3 || !lineCol || !over || !under) return false;
      const lines = [...lineCol.children].filter(e => !e.matches('.rgl-9de85c')).map(text);
      const oc = [...over.children].filter(e => !e.matches('.rgl-9de85c')), uc = [...under.children].filter(e => !e.matches('.rgl-9de85c'));
      if (!lines.length || oc.length !== lines.length || uc.length !== lines.length) return false;
      let any = false;
      lines.forEach((ln, i) => {
        if (!/^\d+\.5$/.test(ln) || Number(ln) > 10) return;
        if ([oc[i], uc[i]].some(c => !c.matches('.rgl-43895c') || c.matches('[aria-disabled="true"], [disabled]'))) return;
        const pr = {over: Number(text(oc[i].querySelector('.rgl-4a5de5'))), under: Number(text(uc[i].querySelector('.rgl-4a5de5')))};
        if (!remember('totals_' + Number(ln).toFixed(1), pr)) broken = true;
        any = true;
      });
      return any;
    }
    for (const card of root.querySelectorAll('.rrb-48')) {
      if (card.querySelector('.pgu-0ab524')?.style?.height === '0px') continue;
      const name = text(card.querySelector('.rrb-e638'));
      let key, prices = {};
      if (name === 'Ázijský hendikep' || name === 'Asian Handicap' || name === 'Alternatívne stávky - Ázijský hendikep' || name === 'Alternative Asian Handicap') {
        const columns = [...card.querySelectorAll('.rgl-0230d9')];
        if (columns.length !== 2) continue;
        const sides = {};
        let invalid = false;
        for (const col of columns) {
          const label = text(col.querySelector('.rgl-9de85c'));
          const side = label === names[0] ? 'home' : label === names[1] ? 'away' : null;
          const cells = [...col.querySelectorAll('.rgl-43895c')];
          if (!side || side in sides) { invalid = true; break; }
          sides[side] = new Map();
          for (const cell of cells) {
            if (cell.matches('[aria-disabled="true"], [disabled]')) continue;
            const line = text(cell.querySelector('.rgl-5e581e')).replace(/−/g,'-');
            if (!/^[+-]?\d+\.5$/.test(line) || Math.abs(Number(line)) > 10) continue;
            const number = Number(line), price = Number(text(cell.querySelector('.rgl-4a5de5')));
            if (sides[side].has(number)) { invalid = true; break; }
            if (Number.isFinite(price) && price > 1) sides[side].set(number, price);
          }
        }
        if (invalid || !sides.home || !sides.away) continue;
        for (const [line, price] of sides.home) {
          if (!sides.away.has(-line)) continue;
          key = 'ah_' + (line > 0 ? '+' : '') + line.toFixed(1);
          if (!remember(key, {home:price, away:sides.away.get(-line)})) return null;
        }
        continue;
      } else if ((name === 'Konečný výsledok' || name === 'Full Time Result')) {
        key = 'h2h';
        const cells = [...card.querySelectorAll('.rrb-b0')];
        if (cells.length !== 3) continue;
        for (const cell of cells) {
          const label = text(cell.querySelector('.rgl-c1e976'));
          const side = label === names[0] ? 'home' : (label === 'Remíza' || label === 'Draw') ? 'draw' : label === names[1] ? 'away' : null;
          if (!side || side in prices || cell.matches('[aria-disabled="true"], [disabled]')) { prices = {}; break; }
          prices[side] = Number(text(cell.querySelector('.rgl-4a5de5')));
        }
        if (Object.keys(prices).length !== 3) continue;
      } else if (['Obidva tímy skórujú', 'Both Teams to Score', 'Stávka bez remízy', 'Draw No Bet'].includes(name)) {
        // 11. 11. 2026: dva výsledky v jednom riadku (áno/nie alebo mená tímov). Kľúče mimo zoznamu servera sa na serveri zahodia.
        const btts = name === 'Obidva tímy skórujú' || name === 'Both Teams to Score';
        const cells = [...card.querySelectorAll('.rgl-43895c')];
        if (cells.length !== 2 || cells.some(c => c.matches('[aria-disabled="true"], [disabled]'))) continue;
        const labels = cells.map(c => text(c.querySelector('.rgl-c1e976')));
        const sides = btts ? labels.map(l => (l === 'Áno' || l === 'Yes') ? 'yes' : (l === 'Nie' || l === 'No') ? 'no' : null)
          : labels.map(l => l === names[0] ? 'home' : l === names[1] ? 'away' : null);
        if (sides.some(x => !x) || sides[0] === sides[1]) continue;
        key = btts ? 'btts' : 'dnb';
        cells.forEach((c, i) => { prices[sides[i]] = Number(text(c.querySelector('.rgl-4a5de5'))); });
      } else if (name === 'Dvojitá šanca' || name === 'Double Chance') {
        // Tri bunky; popis obsahuje dve z trojice (domáci, Remíza, hostia) -> 1X / X2 / 12.
        const cells = [...card.querySelectorAll('.rgl-43895c')];
        if (cells.length !== 3 || cells.some(c => c.matches('[aria-disabled="true"], [disabled]'))) continue;
        for (const c of cells) {
          const l = text(c.querySelector('.rgl-c1e976'));
          const h = l.includes(names[0]), a = l.includes(names[1]), d = /remíza|draw/i.test(l);      // naživo 11. 11.: „Turecko alebo remíza“ (malé r)
          const side = h && d && !a ? '1X' : a && d && !h ? 'X2' : h && a && !d ? '12' : null;
          if (!side || side in prices) { prices = {}; break; }
          prices[side] = Number(text(c.querySelector('.rgl-4a5de5')));
        }
        if (Object.keys(prices).length !== 3) continue;
        key = 'dc';
      } else if (TOTALS.includes(name) && totalsTable(card)) {
        continue;
      } else if ((name === 'Góly - nad/pod' || name === 'Goals Over/Under')) {
        const lines = [...card.querySelectorAll('.rrd-5d, .rrd-d09')];
        if (lines.length !== 1 || !/^\d+\.5$/.test(text(lines[0]))) continue;
        const line = Number(text(lines[0]));
        if (line > 10) continue;
        key = 'totals_' + line.toFixed(1);
        for (const col of card.querySelectorAll('.rgl-0230d9')) {
          const label = text(col.querySelector('.rgl-9de85c'));
          const side = (label === 'Nad' || label === 'Over') ? 'over' : (label === 'Pod' || label === 'Under') ? 'under' : null;
          if (!side) continue;
          const cells = [...col.querySelectorAll('.rgl-43895c')];
          if (side in prices || cells.length !== 1 || cells[0].matches('[aria-disabled="true"], [disabled]')) { prices = {}; break; }
          prices[side] = Number(text(cells[0].querySelector('.rgl-4a5de5')));
        }
        if (Object.keys(prices).length !== 2) continue;
      } else continue;
      if (!remember(key, prices)) return null;
    }
    if (broken) return null;
    // Zmiznutie/uzamknutie nesmie omladiť starý otvorený trh po opätovnom zobrazení.
    while (previous.size > 200) previous.delete(previous.keys().next().value);
    // Pri SPA navigácii sa nesmú góly zo starého detailu priradiť novému nadpisu.
    // Mená v 1/X/2 alebo dvoch stĺpcoch ázijského handicapu musia súhlasiť s nadpisom.
    if (!headerConfirmed) markets.length = 0;
    return {schema:'bet365-dom-v1', event_id:id[1], sport:'soccer', home:names[0], away:names[1], date_label:date, markets};
  }
  // Tenis (10. 11. 2026): detail zápasu pred začiatkom – iba „víťaz zápasu“ (2 výsledky), na overenie tipu pred odoslaním.
  // Adresa #/AC/B13/C<súťaž>/D8/E<zápas>/F8/I0/; nadpis „A vs B“; prvá karta s presne dvoma bunkami pomenovanými ako hráči.
  function readTennis(doc, url, now, previous = new Map()) {
    let route;
    try { route = new URL(url); } catch (_) { return null; }
    if (!['www.365365104.com','365365104.com','www.bet365.com','bet365.com'].includes(route.hostname)) return null;
    let id = /^\/AC\/B13\/C\d+\/D8\/E(\d+)\/F8\/I0\/(?:[PH]\d+\/)*$/.exec(route.hash.slice(1)), sport = 'tennis';
    // volejbal: #/AC/B91/C<súťaž>/D19/E<zápas>/F19/ – karta „Game Lines“: stĺpec popisov + stĺpec každého tímu, prvá bunka = víťaz
    if (!id) { id = /^\/AC\/B91\/C\d+\/D19\/E(\d+)\/F19\/(?:[PH]\d+\/)*$/.exec(route.hash.slice(1)); sport = 'volleyball'; }
    if (!id) return null;
    const root = doc.querySelector('[role="main"]');
    if (!root || !doc.defaultView?.navigator.onLine) return null;
    const text = e => (e?.textContent || '').trim();
    const names = text(root.querySelector('.mrb-713450')).split(/ vs? /);
    const date = text(root.querySelector('.mrb-383c54')) || text(root.querySelector('.mrb-625d96 .mrb-0f39a5'));
    if (names.length !== 2 || !names.every(Boolean) || names[0] === names[1] || !date) return null;
    const markets = [];
    const push = prices => {
      const outcomes = {home:prices[0], away:prices[1]}, signature = JSON.stringify(outcomes);
      const cacheKey = ['T', id[1], names[0], names[1], date].join('|'), old = previous.get(cacheKey);
      const observed = old?.signature === signature ? old.at : now;
      previous.delete(cacheKey); previous.set(cacheKey, {signature, at:observed});
      markets.push({key:'h2h', outcomes, observed_at:observed});
    };
    if (sport === 'volleyball') for (const card of root.querySelectorAll('.rrb-48')) {
      if (card.querySelector('.pgu-0ab524')?.style?.height === '0px') continue;
      const cols = [...card.querySelectorAll('.rgl-0230d9')].filter(c => [names[0], names[1]].includes(text(c.querySelector('.rgl-9de85c'))));
      if (cols.length !== 2 || text(cols[0].querySelector('.rgl-9de85c')) !== names[0] || text(cols[1].querySelector('.rgl-9de85c')) !== names[1]) continue;
      const firsts = cols.map(c => c.querySelector('.rgl-43895c'));
      // víťaz = prvý riadok bez čiary (handicap a body majú pri kurze čiaru)
      if (firsts.some(c => !c || c.querySelector('.rgl-5e581e') || c.matches?.('[aria-disabled="true"], [disabled]'))) break;
      const prices = firsts.map(c => Number(text(c.querySelector('.rgl-4a5de5')) || NaN));
      if (!prices.some(p => !Number.isFinite(p) || p <= 1 || p > 1000)) push(prices);
      break;
    }
    else for (const card of root.querySelectorAll('.rrb-48')) {
      if (card.querySelector('.pgu-0ab524')?.style?.height === '0px') continue;
      const cells = [...card.querySelectorAll('.rgl-43895c')];
      if (cells.length !== 2) continue;
      const labels = cells.map(c => text(c.querySelector('.rgl-c1e976')));
      if (labels[0] !== names[0] || labels[1] !== names[1]) continue;      // iný trh (handicap, sety…) má iné popisy
      if (cells.some(c => c.matches?.('[aria-disabled="true"], [disabled]'))) break;
      const prices = cells.map(c => Number(text(c.querySelector('.rgl-4a5de5')) || NaN));
      if (prices.some(p => !Number.isFinite(p) || p <= 1 || p > 1000)) break;
      const outcomes = {home:prices[0], away:prices[1]}, signature = JSON.stringify(outcomes);
      const cacheKey = ['T', id[1], names[0], names[1], date].join('|'), old = previous.get(cacheKey);
      const observed = old?.signature === signature ? old.at : now;
      previous.delete(cacheKey); previous.set(cacheKey, {signature, at:observed});
      markets.push({key:'h2h', outcomes, observed_at:observed});
      break;                                                               // len prvá taká karta = víťaz zápasu
    }
    while (previous.size > 1200) previous.delete(previous.keys().next().value);
    return {schema:'bet365-dom-v1', event_id:id[1], sport, home:names[0], away:names[1], date_label:date, markets};
  }
  // Zoznam zápasov (prehľad regiónu alebo ligy) – iba 1/X/2. ID zápasu v ňom nie je; server páruje podľa mien a času.
  const LIST_G = {'40':'h2h', '981':'totals', '10150':'btts', '10114':'dc'};
  function listId(url, wantMarket) {
    let route, hash;
    try { route = new URL(url); hash = decodeURIComponent(route.hash.slice(1)); } catch (_) { return null; }
    if (!['www.365365104.com','365365104.com','www.bet365.com','bet365.com'].includes(route.hostname)) return null;
    let m = /^\/AC\/B1\/C1\/D1002\/G(\d{1,6})\/J(\d{1,4})\/(?:I\d{1,3}\/)?Q1\/F\^(\d{1,5})\/$/.exec(hash);
    if (m) return LIST_G[m[1]] ? (wantMarket ? LIST_G[m[1]] : 'J' + m[2]) : null;
    m = /^\/AC\/B13\/C1\/D1002\/E(\d{1,12})\/F1\/G83\/$/.exec(hash);
    if (m) return wantMarket ? 'h2h' : 'T' + m[1];          // tenis: stránka turnaja, víťaz zápasu (nadpis skupiny „Str 11 nov - 1. kolo“)
    // hokej (B17) a volejbal (B91): stránka súťaže „Stávky na zápas“ – v riadku víťaz, celkový počet a hendikep (11. 11. 2026)
    // Hokej má na tej istej stránke záložku „3 možnosti“ (adresa …/E170008/F20/N0/): výsledok v RIADNOM čase 1/X/2 – trh 'regtime'.
    m = /^\/AC\/B(17|91)\/C(\d{1,12})\/D48\/E(\d{1,9})\/F(\d{1,4})\/(?:N\d{1,3}\/)?$/.exec(hash);
    if (m) return wantMarket ? (m[1] === '17' && m[3] === '170008' && m[4] === '20' ? 'regtime' : 'h2h') : (m[1] === '17' ? 'H' : 'V') + m[2];
    m = /^\/AC\/B1\/C1\/D1002\/E(\d{1,12})\/G(\d{1,6})\/$/.exec(hash);
    return m && LIST_G[m[2]] ? (wantMarket ? LIST_G[m[2]] : 'E' + m[1]) : null;
  }
  // Stránka súťaže hokeja / volejbalu. Riadok zápasu = dva tímy, hodina a bunky s cenou; bunka môže mať nad cenou čiaru:
  // „O 6.5“/„U 6.5“ = celkový počet (nad/pod), „-1.5“/„+1.5“ = hendikep (nečíta sa), bez čiary = víťaz (prvá bunka domáci).
  // Hokej: víťaz aj góly sú vrátane predĺženia a nájazdov (rovnako ako ich berie scanner z PulseScore). Volejbal: len víťaz
  // (celkový počet bodov scanner neporovnáva). Zápasy naživo (bez hodiny začiatku) sa vynechajú.
  // Záložka „3 možnosti“ (trh 'regtime', len hokej): v riadku je navyše „Remíza“ a v stĺpci víťaza tri ceny (domáci, hostia, remíza)
  // = výsledok v riadnom čase (kľúč h2h_regtime, ako Tipsport). Góly a hendikep sú tam na celé čiary s tretím výsledkom – nečítajú sa.
  const US_TEAM = /^([A-Z]{2,3}) (\S.*)$/;
  const US_CITY = {ANA:'Anaheim', BOS:'Boston', BUF:'Buffalo', CGY:'Calgary', CAR:'Carolina', CHI:'Chicago', COL:'Colorado', CLB:'Columbus', DAL:'Dallas',
    DET:'Detroit', EDM:'Edmonton', FLA:'Florida', LA:'Los Angeles', MIN:'Minnesota', MTL:'Montreal', NSH:'Nashville', NJ:'New Jersey', NY:'New York',
    OTT:'Ottawa', PHI:'Philadelphia', PIT:'Pittsburgh', SJ:'San Jose', SEA:'Seattle', STL:'St. Louis', TB:'Tampa Bay', TOR:'Toronto', UTA:'Utah',
    VAN:'Vancouver', VGS:'Vegas', WAS:'Washington', WPG:'Winnipeg',
    ABB:'Abbotsford', HER:'Hershey', LAV:'Laval', SYR:'Syracuse', PRO:'Providence', CHA:'Charlotte', MTB:'Manitoba', TEX:'Texas', SD:'San Diego',
    HND:'Henderson', HAM:'Hamilton', BAK:'Bakersfield', BEL:'Belleville', BRI:'Bridgeport', CLE:'Cleveland', CV:'Coachella Valley', GR:'Grand Rapids',
    HFD:'Hartford', IA:'Iowa', LV:'Lehigh Valley', MIL:'Milwaukee', ONT:'Ontario', RFD:'Rockford', ROC:'Rochester', SPR:'Springfield', TUC:'Tucson',
    UTI:'Utica', WBS:'Wilkes-Barre/Scranton'};
  function readLines(doc, url, now, previous, id, market = 'h2h') {
    const root = doc.querySelector('[role="main"]');
    if (!root || !doc.defaultView?.navigator.onLine) return null;
    const text = e => (e?.textContent || '').trim();
    const TEAM = '.ycl-e1bd80, .ycl-4e3329', TIME = '.ycl-324e57, .ycl-0eff40', PRICE = '.rgl-4a5de5, .rgl-f8e95e';
    const DAY = /^[^\s\d]{2,4}\.? \d{1,2}\.? \S{3,}$/, hockey = id[0] === 'H';
    const count = e => e.querySelectorAll(TEAM).length;
    const league = text(root.querySelector('header')).slice(0, 120);
    const days = [...root.querySelectorAll('*')].filter(e => !e.children.length && DAY.test(text(e)));
    const rows = [], seen = new Set();
    let g = -1, lastDay = null;
    for (const t of root.querySelectorAll(TEAM)) {
      let el = t;
      while (el.parentElement && el.parentElement !== root && count(el.parentElement) <= 2 && !days.some(d => el.parentElement.contains(d))) el = el.parentElement;
      if (seen.has(el) || count(el) !== 2 || rows.length >= 400) continue;
      seen.add(el);
      const names = [...el.querySelectorAll(TEAM)].map(text), times = [...el.querySelectorAll(TIME)].map(text);
      if (!names.every(Boolean) || names[0] === names[1] || times.length !== 1 || !/^(?:[01]?\d|2[0-3]):[0-5]\d$/.test(times[0])) continue;
      // Severoamerický hokej (NHL, AHL): Bet365 píše „COL Avalanche – OTT Senators“ = skratka mesta + prezývka a HOSTIA sú prví
      // (naživo 12. 11. 2026: 6 zo 6 zápasov AHL opačne ako u ostatných stávkoviek, žiadny zápas NHL/AHL sa nespároval).
      // Skratka sa rozpíše na mesto a poradie sa otočí (domáci prví) – ceny sa otočia s ním.
      // Len známe skratky miest: „HC Odeschyna – HC Šeršni“ (Ukrajina) vyzerá rovnako, ale nie je to severoamerický zápis.
      const us = hockey && names.every(n => { const m = US_TEAM.exec(n); return !!m && Object.prototype.hasOwnProperty.call(US_CITY, m[1]); });
      if (us) { names.forEach((n, i) => { const m = US_TEAM.exec(n); names[i] = (US_CITY[m[1]] || m[1]) + ' ' + m[2]; }); names.reverse(); }
      let day = null;
      for (const d of days) if (typeof d.compareDocumentPosition === 'function' && (d.compareDocumentPosition(el) & 4)) day = d;
      if (!day) continue;
      if (day !== lastDay) { lastDay = day; g++; }
      // riadok s tretím výsledkom „Remíza“ patrí záložke riadneho času; na bežnej stránke byť nesmie (a naopak)
      // (určuje to adresa stránky – popis „Remíza“ chodí v rôznych jazykoch, naživo 11. 11. aj po maďarsky)
      const threeWay = market === 'regtime';
      const winner = [], totals = {};
      let bad = false;
      for (const span of el.querySelectorAll(PRICE)) {
        const cell = span.parentElement, price = Number(text(span) || NaN);
        if (!cell || cell.closest?.('[aria-disabled="true"], [disabled]') || !Number.isFinite(price) || price <= 1 || price > 1000) { bad = true; break; }
        const line = [...cell.children].filter(c => c !== span).map(text).filter(Boolean).join(' ').replace(/−/g, '-');
        if (!line) { winner.push(price); continue; }
        const m = /^([OU]) (\d{1,2}\.5)$/.exec(line);
        if (m && hockey && !threeWay && Number(m[2]) <= 10) { const side = m[1] === 'O' ? 'over' : 'under', k = 'totals_' + Number(m[2]).toFixed(1); (totals[k] = totals[k] || {})[side] = side in (totals[k] || {}) ? NaN : price; }
      }
      if (bad) continue;
      const add = (key, outcomes) => {
        const signature = JSON.stringify(outcomes), cacheKey = ['L', id, key, names[0], names[1], text(day), times[0]].join('|');
        const old = previous.get(cacheKey), observed = old?.signature === signature ? old.at : now;
        previous.delete(cacheKey); previous.set(cacheKey, {signature, at:observed});
        rows.push({g, league, home:names[0].slice(0, 160), away:names[1].slice(0, 160), date_label:text(day).slice(0, 40), time_label:times[0], ...(key === 'h2h' ? {} : {key}), outcomes, observed_at:observed});
      };
      const [hi, ai] = us ? [1, 0] : [0, 1];       // po otočení poradia tímov patrí prvá cena hosťom
      if (threeWay) { if (hockey && winner.length === 3) add('h2h_regtime', {home:winner[hi], draw:winner[2], away:winner[ai]}); }
      else if (winner.length === 2) add('h2h', {home:winner[hi], away:winner[ai]});
      for (const [k, o] of Object.entries(totals)) if (Number.isFinite(o.over) && Number.isFinite(o.under)) add(k, {over:o.over, under:o.under});
    }
    while (previous.size > 1200) previous.delete(previous.keys().next().value);
    return {schema:'bet365-list-v1', sport:hockey ? 'icehockey' : 'volleyball', list:id, ...(market === 'h2h' ? {} : {market}), rows, groups:g + 1, closed:0};
  }
  // 11. 11. 2026: ten istý zoznam vie Bet365 ukázať pre iný trh (kód G v adrese) – jedna stránka = celý trh pre všetky zápasy.
  const listMarket = url => listId(url, true);
  function readList(doc, url, now, previous = new Map()) {
    const id = listId(url), market = listMarket(url);
    if (!id || !market) return null;
    if (id[0] === 'H' || id[0] === 'V') return readLines(doc, url, now, previous, id, market);
    const root = doc.querySelector('[role="main"]');
    if (!root || !doc.defaultView?.navigator.onLine) return null;   // 10. 11.: aj prekryté/skryté okno – automat stránku práve načítal
    const text = e => (e?.textContent || '').trim();
    const is1x2 = cells => cells.length === 3 && text(cells[0]) === '1' && text(cells[1]).toUpperCase() === 'X' && text(cells[2]) === '2';
    const rows = [];
    const page = id[0] !== 'J';        // stránka jednej ligy / turnaja: liga z hlavičky, nadpis skupiny = dátum
    let league = page ? text(root.querySelector('header')).slice(0, 120) : '', date = '', labels = false, group = -1, groups = 0, closed = 0;
    // Poradie v dokumente: nadpis ligy / dátumu, potom jej riadky.
    for (const el of (market === 'h2h' ? root.querySelectorAll('.rrc-b3, .rrc-232, .rrc-5') : [])) {
      const head = el.querySelector('.rrc-650'), day = el.querySelector('.ycl-0b89c4');
      if (head) {           // skupina ligy v prehľade regiónu
        league = text(head).slice(0, 120); date = ''; group++; groups++;
        labels = is1x2([...el.querySelectorAll('.rrc-f87')]);
        if (!el.querySelector('.rrc-5')) closed++;
        continue;
      }
      if (day) {            // riadok s dátumom na stránke jednej ligy
        date = text(day).slice(0, 40); group++;
        labels = is1x2([...el.querySelectorAll('.ycl-98b2fc')]);
        continue;
      }
      if (!labels || rows.length >= 400) continue;
      const names = [...el.querySelectorAll('.ycl-e1bd80')].map(text);
      const times = [...el.querySelectorAll('.ycl-324e57')].map(text);
      const cells = [...el.querySelectorAll('.rrc-c')];
      // Iba prematch riadok s hodinou začiatku; LIVE (minúta, skóre) má iný tvar a vynechá sa.
      if (names.length !== 2 || !names.every(Boolean) || names[0] === names[1] || times.length !== 1
          || !/^(?:[^\s\d]{2,4}\.? )?(?:[01]?\d|2[0-3]):[0-5]\d$/.test(times[0]) || cells.length !== 3) continue;
      const prices = cells.map(c => c.querySelector('[aria-disabled="true"], [disabled]') ? NaN : Number(text(c.querySelector('.rgl-4a5de5')) || NaN));
      if (prices.some(p => !Number.isFinite(p) || p <= 1 || p > 1000)) continue;
      const outcomes = {home:prices[0], draw:prices[1], away:prices[2]};
      const signature = JSON.stringify(outcomes), cacheKey = ['L', id, names[0], names[1], date, times[0]].join('|');
      const old = previous.get(cacheKey);
      const observed = old?.signature === signature ? old.at : now;
      previous.delete(cacheKey); previous.set(cacheKey, {signature, at:observed});
      rows.push({g:group, league, home:names[0].slice(0, 160), away:names[1].slice(0, 160), date_label:date, time_label:times[0], outcomes, observed_at:observed});
    }
    // 10. 11. 2026: Bet365 má iné názvy tried podľa rozloženia stránky (úzke okno: riadok .rrc-a, bunka .rrc-7 namiesto
    // .rrc-5/.rrc-c) -> zoznam sa „nenačítal“. Keď staré triedy nič nenájdu, čítať podľa ŠTRUKTÚRY: stabilné sú len
    // tím (.ycl-e1bd80), čas (.ycl-324e57) a cena (.rgl-4a5de5).
    const tennis = id[0] === 'T', nPrices = market === 'h2h' ? (tennis ? 2 : 3) : market === 'dc' ? 3 : 2;
    const HEADS = {totals:[['Nad', 'Over'], ['Pod', 'Under']], btts:[['Áno', 'Yes'], ['Nie', 'No']]}, DC = ['1X', 'X2', '12'];
    if (!rows.length && typeof root.querySelectorAll === 'function') {
      // 11. 11. 2026 (naživo): stránka zoznamu má nové názvy tried – tím .ycl-4e3329, čas .ycl-0eff40, cena .rgl-f8e95e –
      // a nové rozloženie: nadpis ligy, pod ním riadok dňa („Str 11 nov“ + 1 X 2), potom zápasy. Staré názvy ostávajú.
      const TEAM = '.ycl-e1bd80, .ycl-4e3329', TIME = '.ycl-324e57, .ycl-0eff40', PRICE = '.rgl-4a5de5, .rgl-f8e95e';
      const count = e => e.querySelectorAll(TEAM).length;
      // Riadok nesmie pohltiť hlavičku skupiny (liga s jediným zápasom): stúpať len po prvok bez hlavičky stĺpcov.
      const HEADLEAF = market === 'h2h' ? /^x$/i : market === 'dc' ? /^(?:1X|X2|12)$/ : market === 'totals' ? /^(?:Nad|Over|Pod|Under)$/ : /^(?:Áno|Yes|Nie|No)$/;
      const hasHead = e => [...e.querySelectorAll('*')].some(x => !x.children.length && HEADLEAF.test(text(x)));
      const DAY = /^[^\s\d]{2,4}\.? \d{1,2}\.? \S{3,}$/;
      const rowEls = [], seen = new Set();
      for (const t of root.querySelectorAll(TEAM)) {
        let r = t;
        while (r.parentElement && r.parentElement !== root && count(r.parentElement) <= 2 && !hasHead(r.parentElement)) r = r.parentElement;
        if (!seen.has(r) && count(r) === 2) { seen.add(r); rowEls.push(r); }
      }
      const info = new Map();       // prvok skupiny -> {league, date, ok, g}
      const groupOf = r => {
        for (let a = r.parentElement; a && a !== root; a = a.parentElement) {
          if (info.has(a)) return info.get(a);
          const leafEls = [...a.querySelectorAll('*')].filter(e => !e.children.length && text(e)), leaves = leafEls.map(text);
          const isHead = (v, k) => market === 'h2h' ? v === '1' && (tennis ? leaves[k + 1] === '2' : (leaves[k + 1] || '').toUpperCase() === 'X' && leaves[k + 2] === '2')
            : market === 'dc' ? [v, leaves[k + 1], leaves[k + 2]].every(x => DC.includes(x)) && new Set([v, leaves[k + 1], leaves[k + 2]]).size === 3
            : HEADS[market][0].includes(v) && HEADS[market][1].includes(leaves[k + 1]);
          const i = leaves.findIndex(isHead);
          if (i < 0) { if (count(a) > 2 && leaves.length) { /* skupina s inými stĺpcami (iný trh) */ if (leaves.some(v => /^(?:over|under|viac|menej)/i.test(v))) { const bad = {ok:false}; info.set(a, bad); return bad; } } continue; }
          const head = i > 0 ? leaves[i - 1].slice(0, 120) : '';
          // Stránka turnaja/ligy môže mať viac dní v jednom bloku („Str 11 nov - 1. kolo“, „Štv 12 nov - 2. kolo“):
          // dátum riadka = posledný nadpis dňa PRED ním v poradí dokumentu (overené naživo 10. 11. 2026, M15 Antalya).
          // Prehľad regiónu v novom rozložení: nadpis pred 1 X 2 je deň, liga je prvý text najbližšieho vyššieho bloku.
          const dayHead = !page && DAY.test(head);
          let lg = head;
          if (dayHead) for (let b = a.parentElement; b && b !== root; b = b.parentElement) {
            const f = [...b.querySelectorAll('*')].find(e => !e.children.length && text(e));
            if (f && text(f) !== leaves[0]) { lg = text(f).slice(0, 120); break; }
          }
          const dated = page || dayHead;
          const days = dated ? leaves.map((v, k) => isHead(v, k) && k > 0 ? {el:leafEls[k], date:leaves[k - 1].split(' - ')[0].slice(0, 40)} : null).filter(Boolean) : [];
          const g = {ok:true, g:info.size, league:page ? league : lg, date:dated ? head.split(' - ')[0].slice(0, 40) : '', days,
            cols:market === 'dc' ? leaves.slice(i, i + 3) : null, line:market === 'totals' && /^\d+\.5$/.test(leaves[i + 2] || '') ? leaves[i + 2] : ''};
          info.set(a, g); groups++; return g;
        }
        return null;
      };
      group = -1; groups = 0; closed = 0;
      for (const el of rowEls) {
        if (rows.length >= 400) break;
        const g = groupOf(el);
        if (!g || !g.ok) continue;
        const names = [...el.querySelectorAll(TEAM)].map(text);
        const times = [...el.querySelectorAll(TIME)].map(text);
        const spans = [...el.querySelectorAll(PRICE)];
        if (names.length !== 2 || !names.every(Boolean) || names[0] === names[1] || times.length !== 1
            || !/^(?:[^\s\d]{2,4}\.? )?(?:[01]?\d|2[0-3]):[0-5]\d$/.test(times[0]) || spans.length !== nPrices
            || el.querySelector('[aria-disabled="true"], [disabled]')) continue;
        const prices = spans.map(c => Number(text(c) || NaN));
        if (prices.some(p => !Number.isFinite(p) || p <= 1 || p > 1000)) continue;
        let day = g.date;
        if (g.days && g.days.length > 1 && typeof el.compareDocumentPosition === 'function')
          for (const d of g.days) if (d.el.compareDocumentPosition(el) & 4) day = d.date;       // 4 = riadok nasleduje za nadpisom
        const date = /^\D/.test(times[0]) ? '' : day;
        let key = 'h2h', outcomes;
        if (market === 'h2h') outcomes = tennis ? {home:prices[0], away:prices[1]} : {home:prices[0], draw:prices[1], away:prices[2]};
        else if (market === 'btts') { key = 'btts'; outcomes = {yes:prices[0], no:prices[1]}; }
        else if (market === 'dc') { key = 'dc'; outcomes = {[g.cols[0]]:prices[0], [g.cols[1]]:prices[1], [g.cols[2]]:prices[2]}; }
        else {        // góly: čiara v riadku (ak ju má), inak spoločná čiara skupiny; len .5
          const own = [...el.querySelectorAll('*')].filter(e => !e.children.length && !e.matches(PRICE)).map(text).filter(v => /^\d+\.5$/.test(v));
          const line = own.length === 1 ? own[0] : own.length ? '' : g.line;
          if (!line || Number(line) > 10) continue;
          key = 'totals_' + Number(line).toFixed(1); outcomes = {over:prices[0], under:prices[1]};
        }
        const signature = JSON.stringify(outcomes), cacheKey = ['L', id, key, names[0], names[1], date, times[0]].join('|');
        const old = previous.get(cacheKey);
        const observed = old?.signature === signature ? old.at : now;
        previous.delete(cacheKey); previous.set(cacheKey, {signature, at:observed});
        rows.push({g:g.g, league:g.league, home:names[0].slice(0, 160), away:names[1].slice(0, 160), date_label:date, time_label:times[0], ...(market === 'h2h' ? {} : {key}), outcomes, observed_at:observed});
      }
    }
    while (previous.size > 1200) previous.delete(previous.keys().next().value);
    return {schema:'bet365-list-v1', sport:tennis ? 'tennis' : 'soccer', list:id, ...(market === 'h2h' ? {} : {market}), rows, groups, closed};
  }
  function unavailablePage(text) {
    return /táto stránka už nie je k dispozícii|stávkovanie bolo ukončené alebo pozastavené/i.test(text || '');
  }
  function blockedPage(text) {
    // Bežná právna pätička obsahuje reCAPTCHA; samotné slovo nie je výzva.
    return /access denied|too many requests|verify you are human|complete the captcha|prístup (?:bol )?odmietnutý|potvrďte,? že nie ste robot/i.test(text || '');
  }
  function refreshDue(data, verifiedContext, loadedAt, now) {
    return !!data && verifiedContext === [data.event_id, data.home, data.away, data.date_label].join('|')
      && now - loadedAt >= 90;
  }
  // Riadky zoznamu ako text (mená + čas) a test „stránka ešte ukazuje predošlý zoznam“.
  const listKeyOf = list => list.rows.map(r => r.home + '|' + r.away + '|' + r.time_label).join(';');
  const staleList = (seen, lid, list) => !!(list && list.rows.length && seen.id && seen.id !== lid && seen.key === listKeyOf(list));
  if (typeof module !== 'undefined' && module.exports) { module.exports = {read, readTennis, enabled, refreshDue, blockedPage, unavailablePage, listId, listMarket, readList, staleList, listKeyOf}; return; }
  const previous = new Map();
  const openedAsian = new Set(), loadedAt = Date.now()/1000;
  let busy = false, last = '', verifiedContext = '', reloading = false;
  let seenList = {id:'', key:''}, staleFor = '', staleSince = 0;
  async function capture() {
    if (busy) return;
    busy = true;
    try {
      const {collect = true} = await chrome.storage.local.get(['collect']);
      if (!collect) return;
      const plan = await chrome.runtime.sendMessage({type:'wanted'});
      if (!enabled(plan, Date.now()/1000, collect)) return;
      const run = plan.bet365_run;
      if (run && !run.active) return;
      const lid = listId(location.href);
      if (lid) {
        // Zoznam iba čítame. Zbalené ligy NErozbaľujeme: pri rozbaľovaní za sebou Bet365 celý zoznam zhodí
        // (ochrana proti nadmerným požiadavkám, overené 10. 11. 2026) – neobchádzať.
        let list = readList(document, location.href, Date.now()/1000, previous);
        const pending = 0;
        // 10. 11. 2026: po prepnutí na iný zoznam (zmena adresy bez načítania stránky) Bet365 chvíľu – pri tenise aj natrvalo –
        // necháva na stránke riadky PREDOŠLÉHO zoznamu: všetkých 7 tenisových okruhov vrátilo tých istých 6 zápasov.
        // Rovnaké riadky ako pri predošlom zozname = ešte stará stránka -> nečítať; po 6 s raz stránku načítať nanovo.
        const stale = staleList(seenList, lid, list);
        if (stale) {
          if (staleFor !== lid) { staleFor = lid; staleSince = Date.now()/1000; }
          let reloaded = '';
          try { reloaded = sessionStorage.getItem('__surebet_list_reload') || ''; } catch (_) {}
          if (Date.now()/1000 - staleSince >= 6 && reloaded !== lid && !reloading) {
            try { sessionStorage.setItem('__surebet_list_reload', lid); } catch (_) {}
            reloading = true; location.reload(); return;
          }
          list = null;
        } else if (list && list.rows.length) seenList = {id:lid, key:listKeyOf(list)};
        if (run) {
          const mainText = document.querySelector('[role="main"]')?.textContent || '';
          await chrome.runtime.sendMessage({type:'bet365-page', generation:run.generation, data:null,
            list:{id:lid, rows:list ? list.rows.length : 0, pending, groups:list ? list.groups : 0, closed:list ? list.closed : 0},
            blocked:!list?.rows.length && blockedPage(mainText || document.body?.textContent || ''),
            unavailable:!stale && !list?.rows.length && unavailablePage(mainText), hidden:!stale && !list?.rows.length && document.visibilityState === 'hidden'});
        }
        if (!list || !list.rows.length) return;
        const signature = JSON.stringify(list);
        if (signature === last) return;
        await chrome.runtime.sendMessage({type:'capture', url:location.href, captured_at:Date.now()/1000, data:list});
        last = signature;
        return;
      }
      const data = read(document, location.href, Date.now()/1000, previous) || readTennis(document, location.href, Date.now()/1000, previous);
      if (run) {
        const blocked = !data && blockedPage(document.querySelector('[role="main"]')?.textContent || document.body?.textContent || '');
        const unavailable = !data && unavailablePage(document.querySelector('[role="main"]')?.textContent || '');
        await chrome.runtime.sendMessage({type:'bet365-page', generation:run.generation, data, blocked, unavailable, hidden:!data && document.visibilityState === 'hidden'});        // 10. 11.: „stránka už nie je k dispozícii“ = Bet365 zápas neponúka -> server tip s týmto zápasom nepošle.
        const gone = unavailable && /\/E(\d{1,12})\//.exec(location.hash);
        if (gone && last !== 'gone|' + location.hash) {
          await chrome.runtime.sendMessage({type:'capture', url:location.href, captured_at:Date.now()/1000, data:{schema:'bet365-unavailable-v1', event_id:gone[1]}});
          last = 'gone|' + location.hash;
        }
      }
      if (!data) return;
      const context = [data.event_id, data.home, data.away, data.date_label].join('|');
      if (data.markets.length) verifiedContext = context;
      // Nové načítanie stránky potvrdí ceny znova; neposúvame čas starému DOM.
      // Iba overený viditeľný detail a čerstvý plán, nikdy blokovaná/neznáma stránka.
      if (!run && !reloading && document.visibilityState !== 'hidden' && refreshDue(data, verifiedContext, loadedAt, Date.now()/1000)) {
        reloading = true;
        location.reload();
        return;
      }
      // Po obnove zostane dostupný aj alternatívny AH. Klikáme iba na nadpis trhu.
      for (const card of document.querySelectorAll('[role="main"] .rrb-48')) {
        const heading = card.querySelector('.rrb-e638');
        if (!['Alternatívne stávky - Ázijský hendikep','Alternative Asian Handicap'].includes(heading?.textContent.trim())
            || openedAsian.has(context)) continue;
        openedAsian.add(context);
        // Zavretý trh už môže obsahovať prázdne stĺpce (kostru), nie ceny.
        if (card.querySelector('.pgu-0ab524')?.style?.height === '0px' || !card.querySelector('.rgl-43895c')) heading.click();
      }
      const signature = JSON.stringify(data);
      if (signature === last) return; // rovnaké ceny sa neoznačujú stále novým časom
      await chrome.runtime.sendMessage({type:'capture', url:location.href, captured_at:Date.now()/1000, data});
      last = signature;
    } catch (_) { /* staré rozšírenie/stratené spojenie nesmie poškodiť stránku */ }
    finally { busy = false; }
  }
  // Tik pozadia nie je spomalený ako interval v neaktívnej karte.
  chrome.runtime.onMessage?.addListener(msg => { if (msg?.type === 'tick') capture(); });
  setInterval(capture, 1000);
  capture();
})();

// Iba otvorený futbalový PREMATCH detail. Žiadne kliknutia na kurzy, vlastné API ani údaje účtu.
// Overené DOM selektory 9.11.2026 na www.365365104.com; pri zmene rozloženia zlyhať uzavreto.
(() => {
  function enabled(plan, now, collect) {
    return !!collect && plan?.bet365?.enabled === true && Number.isFinite(plan.at)
      && plan.at > 0 && plan.at <= now + 2 && now - plan.at <= 30;
  }
  function read(doc, url, now, previous = new Map()) {
    let route;
    try { route = new URL(url); } catch (_) { return null; }
    if (!['www.365365104.com','365365104.com','www.bet365.com','bet365.com'].includes(route.hostname)) return null;
    const id = /^\/AC\/B1\/(?:[A-Z]\d+\/)*E(\d+)\/(?:[A-Z]\d+\/)*$/.exec(route.hash.slice(1));
    if (!id) return null;
    const root = doc.querySelector('[role="main"]');
    if (!root || doc.visibilityState === 'hidden' || !doc.defaultView?.navigator.onLine) return null;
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
    // Zmiznutie/uzamknutie nesmie omladiť starý otvorený trh po opätovnom zobrazení.
    while (previous.size > 200) previous.delete(previous.keys().next().value);
    // Pri SPA navigácii sa nesmú góly zo starého detailu priradiť novému nadpisu.
    // Mená v 1/X/2 alebo dvoch stĺpcoch ázijského handicapu musia súhlasiť s nadpisom.
    if (!headerConfirmed) markets.length = 0;
    return {schema:'bet365-dom-v1', event_id:id[1], sport:'soccer', home:names[0], away:names[1], date_label:date, markets};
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
  if (typeof module !== 'undefined' && module.exports) { module.exports = {read, enabled, refreshDue, blockedPage, unavailablePage}; return; }
  const previous = new Map();
  const openedAsian = new Set(), loadedAt = Date.now()/1000;
  let busy = false, last = '', verifiedContext = '', reloading = false;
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
      const data = read(document, location.href, Date.now()/1000, previous);
      if (run) {
        const blocked = !data && blockedPage(document.querySelector('[role="main"]')?.textContent || document.body?.textContent || '');
        const unavailable = !data && unavailablePage(document.querySelector('[role="main"]')?.textContent || '');
        await chrome.runtime.sendMessage({type:'bet365-page', generation:run.generation, data, blocked, unavailable, hidden:document.visibilityState === 'hidden'});
      }
      if (!data) return;
      const context = [data.event_id, data.home, data.away, data.date_label].join('|');
      if (data.markets.length) verifiedContext = context;
      // Nové načítanie stránky potvrdí ceny znova; neposúvame čas starému DOM.
      // Iba overený viditeľný detail a čerstvý plán, nikdy blokovaná/neznáma stránka.
      if (!run && !reloading && refreshDue(data, verifiedContext, loadedAt, Date.now()/1000)) {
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

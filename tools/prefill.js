// Executed once, in a new guest context. Only an unobscured price control may be clicked.
leg => {
  const one = (root, selector) => {
    const nodes = root.querySelectorAll(selector);
    return nodes.length === 1 ? nodes[0] : null;
  };
  // SYNOTtip renders the native odd key on the component, not in the DOM.
  function props(node, field) {
    const key = Object.keys(node).find(k => /^__react(Fiber|InternalInstance)\$/.test(k));
    let fiber = key && node[key];
    for (let i = 0; fiber && i < 16; i++, fiber = fiber.return) {
      if (fiber.memoizedProps?.[field] != null) return fiber.memoizedProps;
    }
  }
  const observed = text => {
    const price = Number(text?.replace(',', '.'));
    return /^\d+[.,]\d{2}$/.test(text) && price > 1 ? {price} : false;
  };
  const exposed = element => {
    const r = element.getBoundingClientRect();
    return r.width > 0 && r.height > 0 &&
      element.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
  };
  const editable = (field, row) => {
    if (!row?.checkVisibility() || !field?.checkVisibility({visibilityProperty:true, opacityProperty:true}) ||
        !field.matches('input:enabled:read-write') || field.closest('[inert],[aria-disabled=true],[aria-readonly=true]')) return false;
    if (!exposed(field)) field.scrollIntoView({block:'center', behavior:'instant'});
    return exposed(field) && exposed(row);
  };
  const clickPrice = button => {
    if (!button?.checkVisibility({visibilityProperty:true, opacityProperty:true}) ||
        button.closest('form,[form],[type=submit],[inert],[hidden],[aria-disabled=true],.disabled,:disabled')) return false;
    button.scrollIntoView({block:'center', behavior:'instant'});
    if (!exposed(button) || !(Date.now() < Math.min(leg.until, leg.native_start) * 1000)) return false;
    if (leg.mode !== 'select') return leg.mode === 'preview';
    button.click();
    return 'clicked';
  };
  function detailStart() {
    const parts = Object.fromEntries(new Intl.DateTimeFormat('sk-SK', {timeZone:'Europe/Bratislava',
      day:'2-digit', month:'2-digit', year:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23'})
      .formatToParts(new Date(leg.native_start * 1000)).map(p => [p.type, p.value]));
    return `${parts.day}.${parts.month}.${parts.year} ${parts.hour}:${parts.minute}`;
  }
  const teamsText = leg.event_name?.replace(' – ', ' - ');
  const market = leg.bookmaker === 'NikeSK' && leg.market_name?.startsWith(teamsText + ' ')
    ? leg.market_name.slice(teamsText.length + 1) : leg.market_name;
  const atEvent = location.href === leg.deep_link?.event_url || (leg.bookmaker === 'Tipos' &&
    /^\?gameGroup=\d+$/.test(location.search) && location.origin + location.pathname === leg.deep_link?.event_url && !location.hash);
  // Only selection modes reach clickPrice, never page observations or the HUD.
  function offer(select = false) {
    const priceFor = (button, text) => {
      const quote = observed(text);
      if (!quote || (select && leg.bookmaker === 'NikeSK' && quote.price !== leg.native_price)) return false;
      if (!select || leg.mode === 'quote') return quote;
      return quote.price === leg.price && clickPrice(button);
    };
    if (!atEvent || !(Date.now() < leg.native_start * 1000) ||
        ![leg.event_name,leg.market_name,leg.selection_name,leg.native_competition].every(s => typeof s === 'string' && s.trim()) ||
        ![leg.fixture, leg.market_id, leg.selection_id].every(id => /^\d+$/.test(id))) return false;
    const visible = el => el?.checkVisibility({visibilityProperty:true, opacityProperty:true}) &&
      !el.closest('[inert],[aria-disabled=true],.disabled,:disabled');
    const norm = s => s.trim().normalize().replace(/\s+/g,' ').replace(/−/g,'-').replace(/(\d),(\d)/g,'$1.$2');
    if (leg.bookmaker === 'NikeSK') {
      const selector = `[data-atid=bet-group-view][data-match-id="${leg.fixture}"] ` +
        '[data-game-state=PREMATCH] a[data-atid=n1-bet-box]';
      const cells = [...document.querySelectorAll(selector)].filter(a => {
        const group = a.closest('[data-match-id]');
        const row = a.closest('[data-game-state]');
        if (!group.matches('[data-atid=bet-group-view]') || group.dataset.matchId !== leg.fixture ||
            row.dataset.gameState !== 'PREMATCH') return false;
        const titles = row.title.split('\n').filter(t => t.includes('Bet ID:'));
        const label = one(a,'.bet-left');
        return group.dataset.participants === leg.event_name.replace(' – ',' - ') &&
          group.dataset.tournament?.trim() === leg.native_competition &&
          titles.length === 1 && [market, leg.market_name].some(name => titles[0].startsWith(`${name} | `)) &&
          titles[0].endsWith(`| Bet ID: ${leg.market_id}`) && label &&
          norm(label.textContent) === norm(leg.selection_name);
      });
      if (cells.length !== 1) return false;
      const label = one(cells[0],'.bet-left');
      if (!visible(label) || norm(label.innerText) !== norm(leg.selection_name) ||
          (label.title && norm(label.title) !== norm(leg.selection_name))) return false;
      const odd = one(cells[0], '[data-atid=n1-bet-odd]');
      if (select && !cells[0].matches('a[href=""]')) return false;
      return visible(odd) && priceFor(cells[0], odd.innerText.trim());
    }
    if (leg.bookmaker !== 'Tipos' || !/^\d+$/.test(leg.type_id)) return false;
    const page = one(document,'.event-detail-page');
    if (!page || one(page,'.event-detail-title')?.innerText.trim() !== leg.event_name) return false;
    const lines = page.innerText.split('\n').slice(0,6);
    const league = leg.native_competition.split(' / ').at(-1);
    if (!league || !lines.includes(detailStart()) || !lines.some(l => l.endsWith(` - ${league}`))) return false;
    const keys = [leg.type_id, `${leg.type_id}d${leg.market_id}`].map(game =>
      `${leg.fixture}-0-${game}-${leg.market_id}_${leg.selection_id}`);
    const matches = [...page.querySelectorAll('.event-detail-content div.rate-btn[data-test-role=rate]')].filter(b => {
      const key = props(b, 'oddKey')?.oddKey;
      const ids = [...b.querySelectorAll('[id^="tooltip_eventDetail_"]')].map(e => e.id.slice('tooltip_eventDetail_'.length));
      if (key != null) ids.push(key);
      return ids.length && keys.includes(ids[0]) && ids.every(id => id === ids[0]);
    });
    if (matches.length !== 1) return false;
    const [button] = matches;
    if (!visible(button) || !button.matches('.selectable') || button.closest('a,button')) return false;
    let block = button.parentElement;
    while (!block.querySelector('.game-label-wrapper') && !block.matches('.event-detail-content')) block = block.parentElement;
    const header = one(block,'.game-label-wrapper');
    if (!visible(header) || norm(header.innerText) !== norm(leg.market_name)) return false;
    const parts = button.innerText.trim().split('\n');
    const teams = (teamsText || '').split(' - ');
    if (teams.length !== 2) return false;
    const name = leg.market_name === 'Zápas'
      ? {'1':teams[0], 'X':'Remíza', '0':'Remíza', '2':teams[1]}[leg.selection_name] : leg.selection_name;
    return parts.length === 2 && name && norm(parts[0]) === norm(name) && priceFor(button, parts[1]);
  }
  // HUD: pure slip observation. Never clicks, scrolls or reads account/session
  // state; only this leg is judged, no other slip data is ever returned.
  function hudObs() {
    const unknown = {state: 'unknown'};
    try {
      if (top !== window || document.visibilityState !== 'visible') return unknown;
      if (leg.bookmaker === 'NikeSK') {
        const rows = [...document.querySelectorAll('[data-atid=ts-pick-view]')];
        if (rows.length !== 1) return unknown;
        const row = rows[0];
        if (row.id !== `te-pick-simple-${leg.market_id}-${leg.selection_id}`)
          return /^te-pick-simple-\d+-\d+$/.test(row.id) ? {state: 'mismatch'} : unknown;
        const parts = row.innerText.split('\n');
        const quote = parts.length === 5 ? observed(parts[4]) : false;
        const teams = leg.event_name.replace(' – ', ' - ');
        const headers = [market, leg.market_name];
        if (leg.type_id === '3675' && market === 'Počet gólov') headers.push('Počet gólov v zápase');
        return parts.length === 5 && parts[0] === teams.replace(' - ', 'vs') &&
          headers.some(name => parts[1] === name + leg.selection_name) &&
          parts[2].replace(/^\d+ /, '').trim() === leg.native_competition && quote
          ? {state: 'match', price: quote.price} : unknown;
      }
      if (leg.bookmaker === 'FortunaSK') {
        const ids = /^ufo:opt:([a-z0-9]+-[a-z0-9]+)-([a-z0-9]+)-[a-z0-9]+$/.exec(leg.selection_id);
        if (!ids || leg.fixture !== `ufo:mtch:${ids[1]}` || leg.market_id !== `ufo:mkt:${ids[1]}-${ids[2]}` ||
            !leg.selection_long) return unknown;
        const tickets = [...document.querySelectorAll('[data-test="betslip-leg"]')];
        if (tickets.length !== 1) return unknown;
        const sel = one(tickets[0], '[data-selection-id]')?.dataset.selectionId;
        if (!sel) return unknown;
        if (sel !== leg.selection_id) return {state: 'mismatch'};
        const heading = leg.market_name.replace(/ [+-]?\d+(?:\.\d+)?$/, suffix =>
          leg.selection_long.endsWith(suffix) ? '' : suffix);
        const parts = tickets[0].innerText.split('\n').map(s => s.trim());
        if (!parts.includes(leg.event_name) ||
            ![leg.market_name, heading].some(m => parts.includes(`${m} : ${leg.selection_long}`))) return unknown;
        const prices = [...new Set(parts.map(x => observed(x)).filter(Boolean).map(x => x.price))];
        return prices.length === 1 ? {state: 'match', price: prices[0]} : unknown;
      }
      if (leg.bookmaker === 'Stake') {
        const rows = [...document.querySelectorAll('[data-testid=betslip-odds-payout]')];
        if (rows.length !== 1) return unknown;
        const item = rows[0].parentElement?.parentElement?.parentElement?.parentElement?.parentElement;
        if (!item) return unknown;
        const [event, ...pick] = item.innerText.split('\n').filter(Boolean);
        if (!event || !pick.length) return unknown;
        const link = one(item, 'a[href]');
        const eventOk = event === leg.event_name ||
          (link?.href === leg.deep_link.event_url && link.innerText === event);
        if (!eventOk || pick[0] !== leg.label || (pick[1] !== undefined && pick[1] !== leg.market_name))
          return {state: 'mismatch'};
        const quote = pick.length === 3 ? observed(pick[2]) : false;
        return pick[1] !== undefined &&
          one(document, '[data-testid=neo-betslip-count]')?.innerText === '1' && quote
          ? {state: 'match', price: quote.price} : unknown;
      }
      if (leg.bookmaker === 'TipsportSK') {
        const heading = ({WINNER_WHOLE_MATCH:'Výsledok zápasu', WINNER_FIRST_GAME_PART:'Výsledok 1. tretiny',
          WINNER_FINAL_DECISION:'Víťaz zápasu do rozhodnutia', DRAW_NO_BET:'Výsledok zápasu bez remízy',
          ASIAN_TOTAL_15_FIRST_GAME_PART:'Počet gólov v 1. tretine', ASIAN_TOTAL_55:'Počet gólov v zápase'})[leg.type_id];
        const title = leg.type_id === 'WINNER_WHOLE_MATCH' && ['10','02'].includes(leg.selection_name)
          ? 'Výsledok zápasu - Dvojtip' : heading;
        const rows = [...document.querySelectorAll('[data-atid^="oppRow||"]')];
        if (rows.length !== 1) return unknown;
        const seg = rows[0].dataset.atid.split('||');
        if (seg.length !== 5 || seg[0] !== 'oppRow') return unknown;
        if (seg[1] !== leg.selection_id || seg[2] !== leg.market_id || seg[4] !== leg.fixture)
          return {state: 'mismatch'};
        const lines2 = rows[0].innerText.split('\n');
        const quote = observed(seg[3]);
        return quote && lines2.includes(leg.event_name) && lines2.at(-1) === seg[3] &&
          lines2.includes(`${title || leg.market_name}: ${leg.label}`)
          ? {state: 'match', price: quote.price} : unknown;
      }
      if (leg.bookmaker === 'Tipos' || leg.bookmaker === 'Synottip') {
        const slip = one(document, '.ticket-main-wrapper');
        const rows = slip ? [...slip.querySelectorAll('[data-test-role="tips__item"]')] : [];
        if (rows.length !== 1) return unknown;
        const row = rows[0];
        if (row.querySelector('.live-selection-flag,.tip-error')) return unknown;
        const teams = (teamsText || '').split(' - ');
        const index = ['1', 'X', '2'].indexOf(leg.selection_name === '0' ? 'X' : leg.selection_name);
        const names = [teams[0], 'Remíza', teams[1]];
        const eventEl = one(row, '.event-name');
        const gameEl = one(row, '.game-name');
        const name = market === 'Zápas' ? names[index] : leg.selection_name;
        if (teams.length !== 2 || !name || !eventEl || !gameEl) return unknown;
        if (eventEl.innerText.trim() !== leg.event_name ||
            gameEl.innerText.split('\n').map(x => x.trim()).join('|') !== market + '|Tip: ' + name)
          return {state: 'mismatch'};
        const quote = observed(one(row, 'div.tip-rate')?.innerText.trim());
        return quote ? {state: 'match', price: quote.price} : unknown;
      }
      return unknown;
    } catch {
      return unknown;
    }
  }
  if (leg?.mode === 'page') return top === window && document.visibilityState === 'visible' && offer();
  if (leg?.mode === 'hud' && ['NikeSK','Tipos'].includes(leg.bookmaker) &&
      top === window && document.visibilityState === 'visible') {
    const slip = hudObs();
    if (slip.state !== 'unknown' || document.querySelector('[data-atid=ts-pick-view],[data-test-role="tips__item"]')) return slip;
    let offerPrice;
    try { offerPrice = offer(); } catch { return slip; }
    return offerPrice ? {state:'page', price:offerPrice.price} : slip;
  }
  if (leg?.mode === 'hud') return hudObs();
  const lines = document.body.innerText.split('\n');
  if (top !== window || document.visibilityState !== 'visible') return false;
  if (leg.bookmaker === 'NikeSK' || leg.bookmaker === 'FortunaSK') {
    if (location.href !== leg.deep_link.event_url) return false;
    const price = leg.price.toFixed(2);
    if (leg.bookmaker === 'NikeSK') {
      if (Date.now() >= leg.native_start * 1000) return false;
      if (!lines.includes('Prihlásiť sa') || Date.parse(leg.expiration) !== leg.native_start*1000) return false;
      if (leg.verify) {
        const row = one(document,'[data-atid=ts-pick-view]');
        const field = one(document,'input[data-atid=te-simple-stake-input]');
        const slip = hudObs();
        return editable(field, row) && slip.state === 'match' && slip.price === leg.price;
      }
      const empty = one(document,'.te-empty .te-empty-text');
      if (!empty?.checkVisibility() || empty.innerText.trim() !== 'Váš tiket je prázdny' ||
          document.querySelector('[data-atid=ts-pick-view]')) return false;
      return offer(true);
    }
    const ids = /^ufo:opt:([a-z0-9]+-[a-z0-9]+)-([a-z0-9]+)-[a-z0-9]+$/.exec(leg.selection_id);
    if (!ids || leg.fixture !== `ufo:mtch:${ids[1]}` || leg.market_id !== `ufo:mkt:${ids[1]}-${ids[2]}` ||
        !leg.selection_long || !(teamsText || '').split(' - ').every(team=>lines.includes(team)) ||
        !lines.includes(leg.native_competition) || !lines.includes('PRIHLÁSIŤ')) return false;
    const heading = leg.market_name.replace(/ [+-]?\d+(?:\.\d+)?$/, suffix =>
      leg.selection_long.endsWith(suffix) ? '' : suffix);
    if (leg.verify) {
      const ticket = one(document,'[data-test="betslip-leg"]');
      const parts = ticket?.innerText.split('\n').map(s=>s.trim());
      return !!(editable(one(document,'input[data-test="betslip-payin-input"]'), ticket) &&
        one(ticket,'[data-selection-id]')?.dataset.selectionId === leg.selection_id &&
        parts.includes(leg.event_name) && parts.includes(price) &&
        [leg.market_name,heading].some(m=>parts.includes(`${m} : ${leg.selection_long}`)));
    }
    const b = one(document, `button.odds-button[data-id="${CSS.escape(leg.selection_id)}"]`);
    if (!b || !lines.includes('Tiket je prázdny') || b.matches('[aria-pressed=true]') ||
        ![leg.market_name,heading].includes(one(b.closest('div:has(h2)') || document,'h2')?.innerText.trim())) return false;
    const o = JSON.parse(b.dataset.outcome || 'null');
    const [label,value,...rest] = b.innerText.trim().split('\n');
    const quote = observed(value);
    if (rest.length || !quote || ![leg.selection_long,leg.selection_name].includes(label) ||
        o?.id !== leg.selection_id || o.marketId !== leg.market_id || o.name !== leg.selection_name ||
        o.longName !== leg.selection_long || o.displayType !== 'OPEN' || o.odds !== quote.price) return false;
    return leg.mode === 'quote' ? quote : quote.price === leg.price && clickPrice(b);
  }
  if (leg.bookmaker === 'Stake' || leg.bookmaker === 'TipsportSK') {
    const stake = leg.bookmaker === 'Stake';
    const half = ({75:'1st Half',95:'2nd Half'})[leg.type_id];
    const suffix = half ? '/markets/1st2ndhalfmarkets' : leg.type_id === '419' ? '/markets/all' : '';
    const url = leg.deep_link.event_url + (stake ? suffix : '/co-sa-tipuje');
    if (location.href !== url || !lines.includes(stake ? 'Sign In' : 'Prihlásiť')) return false;
    const price = leg.price.toFixed(2);
    if (Number(price) !== leg.price) return false;
    const key = `${leg.selection_id}||${leg.market_id}||${price}||${leg.fixture}`;
    const row = stake ? '[data-testid=betslip-odds-payout]' : '[data-atid^="oppRow||"]';
    const heading = ({WINNER_WHOLE_MATCH:'Výsledok zápasu', WINNER_FIRST_GAME_PART:'Výsledok 1. tretiny',
      WINNER_FINAL_DECISION:'Víťaz zápasu do rozhodnutia', DRAW_NO_BET:'Výsledok zápasu bez remízy',
      ASIAN_TOTAL_15_FIRST_GAME_PART:'Počet gólov v 1. tretine', ASIAN_TOTAL_55:'Počet gólov v zápase'})[leg.type_id];
    const title = leg.type_id === 'WINNER_WHOLE_MATCH' && ['10','02'].includes(leg.selection_name)
      ? 'Výsledok zápasu - Dvojtip' : heading;
    if (leg.verify) {
      const field = one(document, stake ? 'input[aria-label=Stake][type=number]' : 'input[data-atid=txtAmountPaid]');
      const ticket = one(document, row);
      if (!editable(field, ticket)) return false;
      if (!stake) return ticket.dataset.atid === 'oppRow||' + key &&
        ticket.innerText.split('\n').includes(leg.event_name) && ticket.innerText.split('\n').at(-1) === price &&
        ticket.innerText.split('\n').includes(`${title || leg.market_name}: ${leg.label}`);
      const item = ticket.parentElement?.parentElement?.parentElement?.parentElement?.parentElement;
      const [event, ...pick] = item?.innerText.split('\n').filter(Boolean) || [];
      // Sponsor names in the ticket may differ from the event slug. Bind the row to its own event link.
      const link = item && one(item,'a[href]');
      return one(document, '[data-testid=neo-betslip-count]')?.innerText === '1' &&
        (event === leg.event_name || (link?.href === leg.deep_link.event_url && link.innerText === event)) &&
        pick.join('\n') === [leg.label, leg.market_name, price].join('\n');
    }
    if (document.querySelector(row)) return false;
    let button;
    if (stake) {
      const slip = one(document, '[data-testid=neo-mobile-betslip][aria-label="Bet Slip"]');
      if (slip?.textContent.trim() !== '' || document.querySelector('[data-testid=neo-betslip-count],[data-testid=betslip-bet-remove]') ||
          !lines.some(line => line.endsWith(`: ${leg.event_name} | Sports Betting`))) return false;
      const candidates = [...document.querySelectorAll('button[data-testid=fixture-outcome]')].filter(b => {
        if (b.getAttribute('aria-label') !== leg.label) return false;
        const group = b.parentElement?.parentElement?.parentElement?.parentElement;
        const header = leg.type_id === '412' ? group?.parentElement : group;
        if (half) {
          const active = one(b.parentElement.parentElement,'button[aria-pressed=true]');
          return header?.firstElementChild?.innerText.split('\n')[0] === 'Half - Both Teams to Score' &&
            active?.innerText === half;
        }
        return header?.firstElementChild?.innerText.split('\n')[0] === leg.market_name;
      });
      if (candidates.length !== 1) return false;
      button = candidates[0];
      const label = leg.type_id === '412' ? leg.label.split(' ')[1] : leg.label;
      if (leg.mode === 'quote') {
        const [name, value, ...rest] = button.innerText.split('\n');
        return !rest.length && name === label && observed(value);
      }
      if (button.innerText !== `${label}\n${price}`) return false;
    } else {
      if (!lines.includes('Tiket je prázdny.')) return false;
      button = one(document, `[data-id="${leg.selection_id}"][data-event-id="${leg.market_id}"]`);
      if (!button || (heading && button.parentElement?.parentElement?.parentElement?.parentElement?.parentElement
          ?.innerText.split('\n')[0] !== heading)) return false;
      const [name, value, ...rest] = button.innerText.split('\n');
      if (rest.length || name !== leg.label ||
          button.dataset.atid !== `content||ODD||${leg.selection_id}||${leg.market_id}||${value}||${leg.fixture}`) return false;
      if (leg.mode === 'quote') return observed(value);
      if (value !== price) return false;
    }
    return !button.closest('a') && clickPrice(button);
  }
  if (!['Tipos','Synottip'].includes(leg.bookmaker) || !atEvent ||
      Date.now() >= leg.native_start * 1000) return false;
  const slip = one(document, '.ticket-main-wrapper');
  if (!slip?.offsetWidth) return false;
  const teams = (teamsText || '').split(' - ');
  const index = ['1', 'X', '2'].indexOf(leg.selection_name);
  const names = [teams[0], 'Remíza', teams[1]];
  if (leg.verify) {
    const row = one(slip, '[data-test-role="tips__item"]');
    const proof = hudObs();
    return !!(editable(one(slip,'input[data-test-role="summary__total-stake"]'), row) &&
      proof.state === 'match' && proof.price === leg.price);
  }
  if (slip.querySelector('[data-test-role="tips__item"]') ||
      !slip.innerText.trim().endsWith('Váš tiket neobsahuje žiadne tipy.')) return false;
  const wrapper = props(slip, 'ticketWrapper')?.ticketWrapper;
  if (!wrapper?.tickets?.length || wrapper.activeTicketIndex !== 0 || !wrapper.tickets.every(x =>
      x.isLoggedUser === false && x.isOTBSettingSet === false && x.selections?.length === 0)) return false;
  const page = one(document, '.event-detail-page');
  const league = leg.native_competition.split(' / ').at(-1);
  const sport = leg.sport_label;
  const start = detailStart();
  if (!page || teams.length !== 2 || !league || one(page, '.event-detail-title')?.innerText.trim() !== leg.event_name ||
      !page.innerText.split('\n').slice(0, 6).includes(start) ||
      !sport || !page.innerText.split('\n').slice(0, 6).includes(`${sport} - ${league}`)) return false;
  if (leg.bookmaker === 'Tipos' && market !== 'Zápas') return offer(true);
  const labels = [...page.querySelectorAll('.event-detail-content .game-label-wrapper')]
    .filter(x => x.innerText.trim() === 'Zápas');
  if (labels.length !== 1) return false;
  const buttons = labels[0].parentElement.querySelectorAll('div.rate-btn[data-test-role="rate"]');
  if (index < 0 || buttons.length !== 3 || ![...buttons].every((b,i) => b.innerText.split('\n')[0] === names[i])) return false;
  const button = buttons[index];
  const key = `${leg.fixture}-0-19d${leg.market_id}-${leg.market_id}_${leg.selection_id}`;
  if (leg.bookmaker === 'Tipos') return offer(true);
  const field = ['odd1','oddX','odd2'][index];
  const odd = props(button, field)?.[field];
  if (props(button, 'oddKey')?.oddKey !== key || odd?.key !== key || odd.isSuspended !== false || odd.name !== names[index]) return false;
  if (leg.mode === 'quote') return observed(button.innerText.split('\n')[1]);
  if (button.innerText !== `${names[index]}\n${leg.price.toFixed(2).replace('.', ',')}`) return false;
  return button.matches('.selectable') && !button.closest('a,button') && clickPrice(button);
}

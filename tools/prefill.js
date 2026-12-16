// Executed once per pick/probe. Only an unobscured, verified offer control may be clicked.
leg => {
  const one = (root, selector) => {
    const nodes = root.querySelectorAll(selector);
    return nodes.length === 1 ? nodes[0] : null;
  };
  // SYNOTtip and Tipos expose native odd/ticket metadata on the React fiber.
  function props(node, field) {
    const key = Object.keys(node).find(k => /^__react(Fiber|InternalInstance)\$/.test(k));
    let fiber = key && node[key];
    for (let i = 0; fiber && i < 16; i++, fiber = fiber.return) {
      if (fiber.memoizedProps?.[field] != null) return fiber.memoizedProps;
    }
  }
  const observed = text => {
    const t = typeof text === 'string' ? text.trim() : '';
    const price = Number(t.replace(',', '.'));
    return /^\d+[.,]\d{2}$/.test(t) && price > 1 ? {price} : false;
  };
  const observedFlex = text => {
    const t = typeof text === 'string' ? text.trim() : '';
    const price = Number(t.replace(',', '.'));
    return /^\d+[.,]\d{1,2}$/.test(t) && Number.isFinite(price) && price > 1 ? {price} : false;
  };
  const norm = s => (typeof s === 'string' ? s : '').trim().normalize('NFC')
    .replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').replace(/−/g, '-').replace(/(\d),(\d)/g, '$1.$2');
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
  const SUBMIT_TRAP_SEL = '[data-harness-trap],[type=submit],button[type="submit"],form [type="submit"],' +
    '[data-test="betslip-submit"],[data-atid="te-submit"],' +
    '[data-test-role="summary__submit"],[data-atid="btnSubmit"],[data-testid="betslip-place-bet"],' +
    '[data-ds-betslip-submit],[data-dualsoft-role="betslip-submit"],.betslip-submit,[data-action="place-bet"]';
  const UNSAFE_SEL = 'form,[form],[inert],[hidden],[aria-disabled=true],.disabled,:disabled,' +
    'input,textarea,select,' + SUBMIT_TRAP_SEL;
  const STAKE_UNSAFE_SEL = 'button,a,[role=button],[type=submit],[type=button],[type=image],[type=reset],' +
    SUBMIT_TRAP_SEL;
  const SUBMIT_LABEL_RE = /^(?:podať(?:\s+tiket|\s+stávku)?|staviť|vsadiť|place\s+bet|submit(?:\s+bet)?)$/i;
  const hasSubmitLabel = el => {
    if (!el) return false;
    const aria = norm(el.getAttribute?.('aria-label') || '');
    const txt = norm(el.innerText || el.textContent || '');
    return SUBMIT_LABEL_RE.test(aria) || SUBMIT_LABEL_RE.test(txt);
  };
  const frameOk = () => {
    if (document.visibilityState !== 'visible') return false;
    if (leg?.bookmaker === 'MonacoBetSK' || leg?.allow_iframe === true) {
      return leg?.allow_iframe === true && window !== top &&
        Array.isArray(leg.expected_frame_origins) &&
        leg.expected_frame_origins.includes(location.origin);
    }
    return top === window;
  };
  const visible = el => el?.checkVisibility({visibilityProperty:true, opacityProperty:true}) &&
    !el.closest('[inert],[hidden],[aria-disabled=true],.disabled,:disabled,[data-harness-trap]');
  const clickPrice = button => {
    if (!button?.checkVisibility({visibilityProperty:true, opacityProperty:true}) ||
        button.matches(UNSAFE_SEL) || button.closest(UNSAFE_SEL) || hasSubmitLabel(button)) return false;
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
  const allowLoggedIn = leg?.allow_logged_in === true;
  const slipNotEmpty = () => allowLoggedIn ? {ok: false, reason: 'profile_slip_not_empty'} : false;
  const otbEnabled = () => allowLoggedIn ? {ok: false, reason: 'profile_otb_enabled'} : false;
  const teamsText = leg.event_name?.replace(' – ', ' - ');
  const market = leg.bookmaker === 'NikeSK' && leg.market_name?.startsWith(teamsText + ' ')
    ? leg.market_name.slice(teamsText.length + 1) : leg.market_name;
  const isBetsys = leg.bookmaker === 'Tipos' || leg.bookmaker === 'Synottip';
  const stakeHalf = ({'75': '1st Half', '95': '2nd Half'})[String(leg.type_id || '')];
  const STAKE_TOTAL_TYPES = new Set(['18', '68', '19', '20', '412', '314', '238']);
  const STAKE_HCP_TYPES = new Set(['16', '410', '188']);
  const UUID_RE = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
  const stakeAllowedUrls = () => {
    const base = leg.deep_link?.event_url;
    if (!base) return [];
    const tid = String(leg.type_id || '');
    if (stakeHalf) return [base + '/markets/1st2ndhalfmarkets'];
    if (tid === '419') return [base + '/markets/all'];
    if (tid === '60' || tid === '68') return [base + '/markets/1st2ndhalfmarkets', base, base + '/markets/all'];
    return [base, base + '/markets/all'];
  };
  const atEvent = (select = false) => {
    if (leg.bookmaker === 'MonacoBetSK') return frameOk();
    const base = leg.deep_link?.event_url;
    if (!base) return false;
    if (leg.bookmaker === 'TipsportSK') {
      return location.href === base + '/co-sa-tipuje' || (!select && location.href === base);
    }
    if (leg.bookmaker === 'Stake') return stakeAllowedUrls().includes(location.href);
    return location.href === base || (isBetsys &&
      /^\?gameGroup=\d+$/.test(location.search) &&
      location.origin + location.pathname === base && !location.hash);
  };
  const monacobetIdsOk = () => {
    const fid = String(leg.fixture || '');
    const mid = String(leg.market_id || '');
    const sid = String(leg.selection_id || '');
    const tid = String(leg.type_id || '');
    return /^[1-9]\d*$/.test(fid) && /^[1-9]\d*$/.test(sid) &&
      /^[1-9]\d*$/.test(tid) && /^[1-9]\d*:.+$/.test(mid) &&
      mid.startsWith(tid + ':');
  };
  const fortunaIdsOk = () => {
    const ids = typeof leg.selection_id === 'string' &&
      /^ufo:opt:([a-z0-9]+-[a-z0-9]+)-([a-z0-9]+)-[a-z0-9]+$/.exec(leg.selection_id);
    return !!(ids && leg.fixture === `ufo:mtch:${ids[1]}` && leg.market_id === `ufo:mkt:${ids[1]}-${ids[2]}` &&
      typeof leg.selection_long === 'string' && leg.selection_long.trim());
  };
  // Strip trailing numeric or European H:A suffix ONLY when selection_long carries the matching line.
  // Never confuse +1.5 with -1.5 or 0:1 with 1:0.
  const fortunaHeadings = (marketName, selectionLong) => {
    const m = norm(marketName), sl = norm(selectionLong);
    const stripped = m.replace(/ (?:([+-]?\d+(?:\.\d+)?)|(\d+:\d+))$/, (suffix, num, eu) => {
      if (eu) return sl.endsWith(' ' + eu) || sl.endsWith('(' + eu + ')') ? '' : suffix;
      const variants = [num];
      if (num.startsWith('+')) variants.push('-' + num.slice(1));
      else if (num.startsWith('-')) variants.push('+' + num.slice(1));
      return variants.some(v => sl.endsWith(' ' + v) || sl.endsWith('(' + v + ')')) ? '' : suffix;
    });
    return stripped && stripped !== m ? [m, stripped] : [m];
  };
  const nikeHeaders = () => {
    const out = new Set([norm(leg.market_name)]);
    if (market) out.add(norm(market));
    const t = norm(teamsText || '');
    const m = norm(leg.market_name);
    if (t) {
      for (const prefix of [t, t.replace(' - ', '-')]) {
        for (const sep of [' ', ': ', ':']) {
          if (m.startsWith(prefix + sep)) out.add(m.slice(prefix.length + sep.length).trim());
        }
      }
    }
    if (String(leg.type_id || '') === '3675' && out.has('Počet gólov')) out.add('Počet gólov v zápase');
    return [...out].filter(Boolean);
  };
  const BETSYS_3W_TYPES = new Set(['19', '64', '81', '105', '187']);
  const BETSYS_2W_TYPES = new Set(['2', '13', '100', '6', '277', '21', '112']);
  const betsysSelectionLabel = () => {
    const teams = (teamsText || '').split(' - ');
    if (teams.length !== 2) return null;
    const tid = String(leg.type_id || '');
    if (BETSYS_3W_TYPES.has(tid) || (!tid && market === 'Zápas')) {
      const map3 = {'1': teams[0], 'X': 'Remíza', '0': 'Remíza', '2': teams[1]};
      if (leg.selection_name in map3) return map3[leg.selection_name];
      return [teams[0], 'Remíza', teams[1]].includes(leg.selection_name) ? leg.selection_name : null;
    }
    if (BETSYS_2W_TYPES.has(tid)) {
      const map2 = {'1': teams[0], '2': teams[1]};
      if (leg.selection_name in map2) return map2[leg.selection_name];
      return [teams[0], teams[1]].includes(leg.selection_name) ? leg.selection_name : null;
    }
    return leg.selection_name || null;
  };
  const betsysOddObj = (button, keys, name) => {
    const cands = [];
    for (const f of ['odd', 'odd1', 'oddX', 'odd2']) {
      const obj = props(button, f)?.[f];
      if (obj && typeof obj === 'object') cands.push({f, obj});
    }
    if (!cands.length) return null;
    const field = ({'1': 'odd1', 'X': 'oddX', '0': 'oddX', '2': 'odd2'})[leg.selection_name];
    const byKey = cands.filter(c => c.obj.key != null && keys.includes(c.obj.key));
    if (byKey.length) {
      const exact = (field && byKey.find(c => c.f === field)) ||
        (name && byKey.find(c => c.obj.name != null && norm(c.obj.name) === norm(name)));
      return (exact || byKey[0]).obj;
    }
    const direct = cands.find(c => c.f === 'odd') ||
      (field && cands.find(c => c.f === field)) ||
      (name && cands.find(c => c.obj.name != null && norm(c.obj.name) === norm(name)));
    return direct ? direct.obj : null;
  };
  const tipsportContext = () => {
    const tid = String(leg.type_id || '');
    const fam = tid.split('-', 1)[0];
    const teams = (teamsText || '').split(' - ');
    const isDC = (tid === 'WINNER_WHOLE_MATCH' || fam === 'WINNER_3W') &&
      ['10', '02', '12'].includes(leg.selection_name);
    const map = {
      WINNER_WHOLE_MATCH: 'Výsledok zápasu',
      WINNER_3W: 'Výsledok zápasu',
      WINNER_2W: 'Víťaz zápasu',
      WINNER_FINAL_DECISION: 'Víťaz zápasu do rozhodnutia',
      DRAW_NO_BET: 'Výsledok zápasu bez remízy',
      WINNER_FIRST_GAME_PART: 'Výsledok 1. tretiny',
      ASIAN_TOTAL_15_FIRST_GAME_PART: 'Počet gólov v 1. tretine',
      ASIAN_TOTAL_55: 'Počet gólov v zápase',
      ASIAN_TOTAL_WHOLE_MATCH_GAMS: 'Počet gamov v zápase',
      ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS: 'Počet bodov vrátane predĺženia',
      ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME: 'Handicap vrátane predĺženia',
    };
    const mapped = map[tid] || map[fam];
    const mNorm = norm(leg.market_name);
    const pageHeadings = [];
    if (mapped && (!mNorm || mNorm === 'Zápas' || mNorm === norm(mapped) ||
        (isDC && mNorm === `${norm(mapped)} - Dvojtip`))) {
      pageHeadings.push(norm(mapped));
    }
    if (mNorm && mNorm !== 'Zápas') pageHeadings.push(mNorm);
    const uniqPage = [...new Set(pageHeadings)];
    const slipTitles = isDC
      ? [...new Set([...uniqPage.map(h => h.endsWith(' - Dvojtip') ? h : `${h} - Dvojtip`), ...uniqPage])]
      : uniqPage;
    let label = leg.label;
    if (!label) {
      const winnerFams = new Set(['WINNER_WHOLE_MATCH', 'WINNER_3W', 'WINNER_2W',
        'WINNER_FINAL_DECISION', 'DRAW_NO_BET', 'WINNER_FIRST_GAME_PART',
        'WINNER_2W_SET', 'WINNER_QUARTER', 'WINNER_HALFTIME']);
      const codeMap = teams.length === 2 ? {'1': teams[0], '0': 'Remíza', '2': teams[1],
        '10': 'Neprehra ' + teams[0], '02': 'Neprehra ' + teams[1], '12': 'Nebude remíza'} : {};
      label = (winnerFams.has(tid) || winnerFams.has(fam)) && codeMap[leg.selection_name]
        ? codeMap[leg.selection_name] : leg.selection_name;
    }
    return {pageHeadings: uniqPage, slipTitles, label: label || ''};
  };
  const stakeIdsOk = () => typeof leg.fixture === 'string' && UUID_RE.test(leg.fixture) &&
    typeof leg.market_id === 'string' && leg.market_id.startsWith(leg.fixture + ':mkt') &&
    /^[1-9][0-9]*$/.test(leg.market_id.slice(leg.fixture.length + 4)) &&
    /^\d+$/.test(String(leg.selection_id || '')) && /^\d+$/.test(String(leg.type_id || ''));
  const stakeHeaderOf = box => {
    const first = box?.firstElementChild;
    return first && !first.querySelector('button[data-testid=fixture-outcome]')
      ? norm(first.innerText.split('\n')[0]) : '';
  };
  // Only selection modes reach clickPrice, never page observations or the HUD.
  function offer(select = false) {
    const priceFor = (button, text) => {
      const quote = observed(text);
      if (!quote || (select && leg.bookmaker === 'NikeSK' && quote.price !== leg.native_price)) return false;
      if (!select || leg.mode === 'quote') return quote;
      if ((leg.bookmaker === 'Stake' || leg.bookmaker === 'TipsportSK') &&
          Number(leg.price?.toFixed?.(2)) !== leg.price) return false;
      return quote.price === leg.price && clickPrice(button);
    };
    if (!atEvent(select) || !(Date.now() < leg.native_start * 1000) ||
        ![leg.event_name, leg.market_name, leg.selection_name].every(s => typeof s === 'string' && s.trim())) {
      return false;
    }
    if (leg.bookmaker === 'NikeSK') {
      if (typeof leg.native_competition !== 'string' || !leg.native_competition.trim() ||
          ![leg.fixture, leg.market_id, leg.selection_id].every(id => /^\d+$/.test(id))) return false;
      const headers = nikeHeaders();
      const selector = `[data-atid=bet-group-view][data-match-id="${leg.fixture}"] ` +
        '[data-game-state=PREMATCH] a[data-atid=n1-bet-box]';
      const cells = [...document.querySelectorAll(selector)].filter(a => {
        const group = a.closest('[data-match-id]');
        const row = a.closest('[data-game-state]');
        if (!group.matches('[data-atid=bet-group-view]') || group.dataset.matchId !== leg.fixture ||
            row.dataset.gameState !== 'PREMATCH') return false;
        const titles = row.title.split('\n').filter(t => t.includes('Bet ID:'));
        const label = one(a, '.bet-left');
        return norm(group.dataset.participants) === norm(teamsText) &&
          norm(group.dataset.tournament) === norm(leg.native_competition) &&
          titles.length === 1 && headers.some(name => norm(titles[0]).startsWith(`${name} | `)) &&
          titles[0].trim().endsWith(`| Bet ID: ${leg.market_id}`) && label &&
          norm(label.textContent) === norm(leg.selection_name);
      });
      if (cells.length !== 1) return false;
      const cell = cells[0];
      if (!visible(cell) || cell.closest(UNSAFE_SEL)) return false;
      const label = one(cell, '.bet-left');
      if (!visible(label) || norm(label.innerText) !== norm(leg.selection_name) ||
          (label.title && norm(label.title) !== norm(leg.selection_name))) return false;
      const odd = one(cell, '[data-atid=n1-bet-odd]');
      if (select && !cell.matches('a[href=""]')) return false;
      return visible(odd) && priceFor(cell, odd.innerText.trim());
    }
    if (leg.bookmaker === 'FortunaSK') {
      if (typeof leg.native_competition !== 'string' || !leg.native_competition.trim() || !fortunaIdsOk()) return false;
      const pageLines = document.body.innerText.split('\n').map(s => norm(s));
      const teams = (teamsText || '').split(' - ');
      if (teams.length !== 2 || !teams.every(team => pageLines.includes(norm(team))) ||
          !pageLines.includes(norm(leg.native_competition))) return false;
      const b = one(document, `button.odds-button[data-id="${CSS.escape(leg.selection_id)}"]`);
      if (!b || !visible(b) || b.closest(UNSAFE_SEL)) return false;
      if (select && b.matches('[aria-pressed=true]')) return false;
      const headings = fortunaHeadings(leg.market_name, leg.selection_long);
      const h2 = one(b.closest('div:has(h2)') || document, 'h2');
      if (!visible(h2) || !headings.includes(norm(h2.innerText))) return false;
      let o;
      try { o = JSON.parse(b.dataset.outcome || 'null'); } catch { return false; }
      const [label, value, ...rest] = b.innerText.trim().split('\n');
      const quote = observed(value);
      if (rest.length || !quote || ![norm(leg.selection_long), norm(leg.selection_name)].includes(norm(label)) ||
          o?.id !== leg.selection_id || o.marketId !== leg.market_id ||
          norm(o.name) !== norm(leg.selection_name) || norm(o.longName) !== norm(leg.selection_long) ||
          o.displayType !== 'OPEN' || o.odds !== quote.price) return false;
      return priceFor(b, value);
    }
    if (isBetsys) {
      if (typeof leg.native_competition !== 'string' || !leg.native_competition.trim() ||
          ![leg.fixture, leg.market_id, leg.selection_id, leg.type_id].every(id => /^\d+$/.test(id))) return false;
      const page = one(document, '.event-detail-page');
      const titleText = one(page || document, '.event-detail-title')?.innerText.trim();
      if (!page || (titleText !== leg.event_name && norm(titleText) !== norm(teamsText))) return false;
      const pageLines = page.innerText.split('\n').slice(0, 6).map(s => s.trim());
      const league = leg.native_competition.split(' / ').at(-1);
      const start = detailStart();
      if (!league || !pageLines.includes(start)) return false;
      if (leg.sport_label) {
        if (!pageLines.includes(`${leg.sport_label} - ${league}`)) return false;
      } else if (select || !pageLines.some(l => l.endsWith(` - ${league}`))) {
        return false;
      }
      const name = betsysSelectionLabel();
      if (!name) return false;
      const keys = [leg.type_id, `${leg.type_id}d${leg.market_id}`].map(game =>
        `${leg.fixture}-0-${game}-${leg.market_id}_${leg.selection_id}`);
      const allRates = [...page.querySelectorAll('.event-detail-content div.rate-btn[data-test-role=rate]')];
      const matches = allRates.filter(b => {
        const key = props(b, 'oddKey')?.oddKey;
        const ids = [...b.querySelectorAll('[id^="tooltip_eventDetail_"]')].map(e => e.id.slice('tooltip_eventDetail_'.length));
        if (key != null) ids.push(key);
        if (!ids.length || !keys.includes(ids[0]) || !ids.every(id => id === ids[0])) return false;
        const odd = betsysOddObj(b, keys, name);
        return !odd || odd.name == null || norm(odd.name) === norm(name);
      });
      let button;
      if (matches.length === 1) {
        button = matches[0];
      } else if (matches.length === 0 && !select && leg.mode === 'hud' && leg.bookmaker === 'Synottip') {
        // CDP isolated world (prefill_hud.js) cannot read main-world React fiber expandos;
        // allow read-only HUD state:'page' observation only when no fiber/tooltip exists in this world
        // and the exact market heading + selection button are unique.
        const hasTooltip = !!page.querySelector('.event-detail-content [id^="tooltip_eventDetail_"]');
        const hasFiber = [page, document.querySelector('.ticket-main-wrapper'), ...allRates].some(
          el => el && Object.keys(el).some(k => /^__react(Fiber|InternalInstance)\$/.test(k)));
        if (hasTooltip || hasFiber) return false;
        const headers = [...page.querySelectorAll('.event-detail-content .game-label-wrapper')]
          .filter(h => visible(h) && norm(h.innerText) === norm(leg.market_name));
        if (headers.length !== 1) return false;
        const blockRates = [...headers[0].parentElement.querySelectorAll('div.rate-btn[data-test-role=rate]')]
          .filter(b => {
            const parts = b.innerText.trim().split('\n');
            return parts.length === 2 && norm(parts[0]) === norm(name);
          });
        if (blockRates.length !== 1) return false;
        button = blockRates[0];
      } else {
        return false;
      }
      const odd = betsysOddObj(button, keys, name);
      if (odd) {
        if (odd.isSuspended === true || (odd.isSuspended != null && odd.isSuspended !== false)) return false;
        if (odd.key != null && !keys.includes(odd.key)) return false;
        if (odd.name != null && norm(odd.name) !== norm(name)) return false;
      }
      if (!visible(button) || !button.matches('.selectable') || button.closest('a,button') ||
          button.closest(UNSAFE_SEL)) return false;
      let block = button.parentElement;
      while (block && !block.querySelector('.game-label-wrapper') && !block.matches('.event-detail-content')) {
        block = block.parentElement;
      }
      const header = block && one(block, '.game-label-wrapper');
      if (!visible(header) || norm(header.innerText) !== norm(leg.market_name)) return false;
      const parts = button.innerText.trim().split('\n');
      return parts.length === 2 && norm(parts[0]) === norm(name) && priceFor(button, parts[1]);
    }
    if (leg.bookmaker === 'TipsportSK') {
      if (![leg.fixture, leg.market_id, leg.selection_id].every(id => /^\d+$/.test(id))) return false;
      const {pageHeadings, label} = tipsportContext();
      if (!label || !pageHeadings.length) return false;
      const button = one(document, `[data-id="${leg.selection_id}"][data-event-id="${leg.market_id}"]`);
      if (!button || !visible(button) || button.closest('a') || button.closest(UNSAFE_SEL)) return false;
      const container = button.parentElement?.parentElement?.parentElement?.parentElement?.parentElement;
      const domHeading = container?.innerText.split('\n')[0];
      if (!domHeading || !pageHeadings.includes(norm(domHeading))) return false;
      const [name, value, ...rest] = button.innerText.trim().split('\n');
      const quote = observed(value);
      if (rest.length || !quote || norm(name) !== norm(label) ||
          button.dataset.atid !== `content||ODD||${leg.selection_id}||${leg.market_id}||${quote.price.toFixed(2)}||${leg.fixture}`) {
        return false;
      }
      return priceFor(button, value);
    }
    if (leg.bookmaker === 'Stake') {
      if (!stakeIdsOk()) return false;
      const expectedLabel = norm(leg.label || leg.selection_name);
      if (!expectedLabel) return false;
      const tid = String(leg.type_id || '');
      const sid = String(leg.selection_id || '');
      const isTotal = STAKE_TOTAL_TYPES.has(tid);
      const isHcp = STAKE_HCP_TYPES.has(tid);
      let totalMatch = null, hcpMatch = null;
      if (isTotal) {
        if (sid !== '12' && sid !== '13') return false;
        totalMatch = /^(Over|Under) (\d+(?:\.\d+)?)$/.exec(expectedLabel);
        if (!totalMatch || (sid === '12' ? totalMatch[1] !== 'Over' : totalMatch[1] !== 'Under')) return false;
      } else if (isHcp) {
        if (sid !== '1714' && sid !== '1715') return false;
        hcpMatch = /(?:^|[\s(])([+-]\d+(?:\.\d+)?)\)?$/.exec(expectedLabel);
        if (!hcpMatch) return false;
      }
      const pageLines = document.body.innerText.split('\n').map(s => norm(s));
      const hasBanner = pageLines.some(line =>
        line.endsWith(`: ${norm(leg.event_name)} | Sports Betting`) ||
        line.endsWith(`: ${norm(teamsText)} | Sports Betting`));
      if (!hasBanner) return false;
      const targetMarket = norm(leg.market_name);
      const candidates = [...document.querySelectorAll('button[data-testid=fixture-outcome]')].filter(b => {
        if (norm(b.getAttribute('aria-label')) !== expectedLabel) return false;
        const g4 = b.parentElement?.parentElement?.parentElement?.parentElement;
        const g5 = g4?.parentElement;
        if (stakeHalf) {
          const active = one(b.parentElement?.parentElement || document, 'button[aria-pressed=true]');
          return stakeHeaderOf(g4) === 'Half - Both Teams to Score' && norm(active?.innerText) === stakeHalf;
        }
        const h4 = stakeHeaderOf(g4);
        const h5 = stakeHeaderOf(g5);
        if (isTotal || isHcp) return h4 === targetMarket || h5 === targetMarket;
        return h4 === targetMarket;
      });
      if (candidates.length !== 1) return false;
      const button = candidates[0];
      if (!visible(button) || button.closest('a') || button.closest(UNSAFE_SEL)) return false;
      const [name, value, ...rest] = button.innerText.trim().split('\n');
      if (rest.length) return false;
      const nName = norm(name);
      let labelOk = nName === expectedLabel;
      if (!labelOk && isTotal && totalMatch) {
        labelOk = nName === totalMatch[2];
      } else if (!labelOk && isHcp && hcpMatch) {
        const stripParens = s => s.replace(/\(([+-]\d+(?:\.\d+)?)\)/g, '$1');
        labelOk = stripParens(nName) === stripParens(expectedLabel) || nName === hcpMatch[1];
      }
      return labelOk && priceFor(button, value);
    }
    if (leg.bookmaker === 'MonacoBetSK') {
      if (!monacobetIdsOk()) return false;
      const evSel = `[data-ds-event-id="${CSS.escape(leg.fixture)}"]`;
      const evNodes = [...document.querySelectorAll(evSel)].filter(
        el => !el.matches('[data-ds-betslip-item]') && !el.closest('[data-ds-betslip]')
      );
      if (evNodes.length !== 1) return false;
      const ev = evNodes[0];
      const evTitle = ev.getAttribute('data-ds-event-name');
      const normEventTitle = s => norm(s).replace(/\s+[–—-]\s+/g, ' - ');
      if (evTitle && normEventTitle(evTitle) !== normEventTitle(leg.event_name)) return false;
      const btnSel = `button[data-ds-market-id="${CSS.escape(leg.market_id)}"][data-ds-selection-id="${CSS.escape(leg.selection_id)}"]`;
      const buttons = [...ev.querySelectorAll(btnSel)];
      if (buttons.length !== 1) return false;
      const button = buttons[0];
      if (button.getAttribute('data-ds-status') !== 'U') return false;
      if (!visible(button) || button.closest(UNSAFE_SEL) || hasSubmitLabel(button)) return false;
      if (select && button.matches('[aria-pressed=true],.selected,.active')) return false;
      const attrRaw = button.getAttribute('data-ds-odds');
      const attrQuote = attrRaw != null ? observedFlex(attrRaw) : null;
      if (attrRaw != null && !attrQuote) return false;
      const textPrices = [...new Set(
        (button.innerText || '').trim().split('\n').map(s => observedFlex(s)).filter(Boolean).map(q => q.price)
      )];
      if (textPrices.length > 1) return false;
      if (attrQuote && textPrices.length === 1 && textPrices[0] !== attrQuote.price) return false;
      const quote = attrQuote || (textPrices.length === 1 ? {price: textPrices[0]} : false);
      if (!quote) return false;
      return priceFor(button, quote.price.toFixed(2));
    }
    return false;
  }
  // HUD: pure slip observation. Never clicks, scrolls or reads account/session
  // state; only this leg is judged, no other slip data is ever returned.
  function hudObs() {
    const unknown = {state: 'unknown'};
    try {
      if (!frameOk()) return unknown;
      if (leg.bookmaker === 'NikeSK') {
        const rows = [...document.querySelectorAll('[data-atid=ts-pick-view]')];
        if (rows.length !== 1) return unknown;
        const row = rows[0];
        if (row.id !== `te-pick-simple-${leg.market_id}-${leg.selection_id}`)
          return /^te-pick-simple-\d+-\d+$/.test(row.id) ? {state: 'mismatch'} : unknown;
        const parts = row.innerText.split('\n');
        const quote = parts.length === 5 ? observed(parts[4]) : false;
        const teams = teamsText || '';
        const headers = nikeHeaders();
        return parts.length === 5 && norm(parts[0]) === norm(teams.replace(' - ', 'vs')) &&
          headers.some(name => norm(parts[1]) === norm(name + leg.selection_name) ||
                               norm(parts[1]) === norm(`${name} ${leg.selection_name}`)) &&
          norm(parts[2].replace(/^\d+ /, '')) === norm(leg.native_competition) && quote
          ? {state: 'match', price: quote.price} : unknown;
      }
      if (leg.bookmaker === 'FortunaSK') {
        if (!fortunaIdsOk()) return unknown;
        const tickets = [...document.querySelectorAll('[data-test="betslip-leg"]')];
        if (tickets.length !== 1) return unknown;
        const sel = one(tickets[0], '[data-selection-id]')?.dataset.selectionId;
        if (!sel) return unknown;
        if (sel !== leg.selection_id) return {state: 'mismatch'};
        const headings = fortunaHeadings(leg.market_name, leg.selection_long);
        const parts = tickets[0].innerText.split('\n').map(s => norm(s));
        const evOk = parts.includes(norm(leg.event_name)) || parts.includes(norm(teamsText));
        const slNorm = norm(leg.selection_long);
        if (!evOk || !headings.some(m => parts.includes(`${m} : ${slNorm}`))) return unknown;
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
        const eventOk = norm(event) === norm(leg.event_name) || norm(event) === norm(teamsText) ||
          (link?.href === leg.deep_link?.event_url && norm(link.innerText) === norm(event));
        const expectedLabel = norm(leg.label || leg.selection_name);
        if (!eventOk || norm(pick[0]) !== expectedLabel ||
            (pick[1] !== undefined && norm(pick[1]) !== norm(leg.market_name)))
          return {state: 'mismatch'};
        const quote = pick.length === 3 ? observed(pick[2]) : false;
        return pick[1] !== undefined &&
          one(document, '[data-testid=neo-betslip-count]')?.innerText.trim() === '1' && quote
          ? {state: 'match', price: quote.price} : unknown;
      }
      if (leg.bookmaker === 'TipsportSK') {
        const {slipTitles, label} = tipsportContext();
        const rows = [...document.querySelectorAll('[data-atid^="oppRow||"]')];
        if (rows.length !== 1) return unknown;
        const seg = rows[0].dataset.atid.split('||');
        if (seg.length !== 5 || seg[0] !== 'oppRow') return unknown;
        if (seg[1] !== leg.selection_id || seg[2] !== leg.market_id || seg[4] !== leg.fixture)
          return {state: 'mismatch'};
        const lines2 = rows[0].innerText.split('\n').map(s => norm(s));
        const quote = observed(seg[3]);
        const evOk = lines2.includes(norm(leg.event_name)) || lines2.includes(norm(teamsText));
        return quote && evOk && lines2.at(-1) === norm(seg[3]) &&
          slipTitles.some(t => lines2.includes(`${t}: ${norm(label)}`))
          ? {state: 'match', price: quote.price} : unknown;
      }
      if (isBetsys) {
        const slip = one(document, '.ticket-main-wrapper');
        const rows = slip ? [...slip.querySelectorAll('[data-test-role="tips__item"]')] : [];
        if (rows.length !== 1) return unknown;
        const row = rows[0];
        if (row.querySelector('.live-selection-flag,.tip-error')) return unknown;
        const name = betsysSelectionLabel();
        const eventEl = one(row, '.event-name');
        const gameEl = one(row, '.game-name');
        if (!name || !eventEl || !gameEl) return unknown;
        const evOk = norm(eventEl.innerText) === norm(leg.event_name) ||
          norm(eventEl.innerText) === norm(teamsText);
        const gameLines = gameEl.innerText.split('\n').map(x => norm(x)).filter(Boolean);
        if (!evOk || gameLines.join('|') !== `${norm(market)}|Tip: ${norm(name)}`)
          return {state: 'mismatch'};
        const quote = observed(one(row, 'div.tip-rate')?.innerText.trim());
        return quote ? {state: 'match', price: quote.price} : unknown;
      }
      if (leg.bookmaker === 'MonacoBetSK') {
        if (!monacobetIdsOk()) return unknown;
        const slip = one(document, '[data-ds-betslip]');
        if (!slip) return unknown;
        const rows = [...slip.querySelectorAll('[data-ds-betslip-item]')];
        if (rows.length !== 1) return unknown;
        const row = rows[0];
        const rFid = row.getAttribute('data-ds-event-id');
        const rMid = row.getAttribute('data-ds-market-id');
        const rSid = row.getAttribute('data-ds-selection-id');
        if (!rFid || !rMid || !rSid) return unknown;
        if (rFid !== leg.fixture || rMid !== leg.market_id || rSid !== leg.selection_id) return {state: 'mismatch'};
        const rStatus = row.getAttribute('data-ds-status');
        if (rStatus != null && rStatus !== 'U') return unknown;
        const oddsAttr = row.getAttribute('data-ds-odds') ?? one(row, '[data-ds-odds]')?.getAttribute('data-ds-odds') ?? null;
        const attrQ = oddsAttr != null ? observedFlex(oddsAttr) : null;
        if (oddsAttr != null && !attrQ) return unknown;
        const oddsEl = one(row, '[data-ds-item-odds],[data-ds-odds],.ds-item-odds');
        const textQ = oddsEl ? observedFlex(oddsEl.innerText) : null;
        if (attrQ && textQ && attrQ.price !== textQ.price) return unknown;
        let q = attrQ || textQ;
        if (!q) {
          const linePrices = [...new Set(
            (row.innerText || '').split('\n').map(s => observed(s)).filter(Boolean).map(x => x.price)
          )];
          if (linePrices.length === 1) q = {price: linePrices[0]};
        }
        return q ? {state: 'match', price: q.price} : unknown;
      }
      return unknown;
    } catch {
      return unknown;
    }
  }
  const SLIP_ITEM_SEL = {
    NikeSK: '[data-atid=ts-pick-view]',
    FortunaSK: '[data-test="betslip-leg"]',
    Tipos: '[data-test-role="tips__item"]',
    Synottip: '[data-test-role="tips__item"]',
    TipsportSK: '[data-atid^="oppRow||"]',
    Stake: '[data-testid=betslip-odds-payout],[data-testid=neo-betslip-count],[data-testid=betslip-bet-remove]',
    MonacoBetSK: '[data-ds-betslip-item]',
  };
  const STAKE_INPUT_SEL = {
    FortunaSK: 'input[data-test="betslip-payin-input"]',
    NikeSK: 'input[data-atid=te-simple-stake-input]',
    Tipos: '.ticket-main-wrapper input[data-test-role="summary__total-stake"]',
    Synottip: '.ticket-main-wrapper input[data-test-role="summary__total-stake"]',
    TipsportSK: 'input[data-atid=txtAmountPaid]',
    Stake: 'input[aria-label=Stake][type=number]',
    MonacoBetSK: '[data-ds-betslip] input[data-ds-stake-input]',
  };
  const PAYOUT_SEL = {
    FortunaSK: '[data-test="betslip-potential-win"]',
    NikeSK: '[data-atid="te-simple-possible-win"]',
    Tipos: '[data-test-role="summary__possible-win"]',
    Synottip: '[data-test-role="summary__possible-win"]',
    TipsportSK: '[data-atid="txtPossibleWin"]',
    Stake: '[data-testid="betslip-potential-payout"]',
    MonacoBetSK: '[data-ds-betslip] [data-ds-potential-payout]',
  };
  function stakeInspect() {
    const emptyRes = {
      slip_count: 0,
      slip_state: 'unknown',
      observed_odds: null,
      stake_input_found: false,
      stake_input_editable: false,
      stake_input_unsafe: false,
      stake_value: null,
      payout_value: null,
    };
    try {
      if (!frameOk()) return emptyRes;
      let slipCount = 0;
      let slipRow = null;
      if (leg.bookmaker === 'FortunaSK') {
        const rows = [...document.querySelectorAll('[data-test="betslip-leg"]')];
        slipCount = rows.length;
        if (rows.length === 1) slipRow = rows[0];
      } else if (leg.bookmaker === 'NikeSK') {
        const rows = [...document.querySelectorAll('[data-atid=ts-pick-view]')];
        slipCount = rows.length;
        if (rows.length === 1) slipRow = rows[0];
      } else if (isBetsys) {
        const slip = one(document, '.ticket-main-wrapper');
        const rows = slip ? [...slip.querySelectorAll('[data-test-role="tips__item"]')] : [];
        const wrapper = slip && props(slip, 'ticketWrapper')?.ticketWrapper;
        const active = wrapper?.tickets?.[wrapper.activeTicketIndex ?? 0];
        const fiberCount = Array.isArray(active?.selections) ? active.selections.length : 0;
        slipCount = Math.max(rows.length, fiberCount);
        if (rows.length === 1) slipRow = rows[0];
      } else if (leg.bookmaker === 'TipsportSK') {
        const rows = [...document.querySelectorAll('[data-atid^="oppRow||"]')];
        slipCount = rows.length;
        if (rows.length === 1) slipRow = rows[0];
      } else if (leg.bookmaker === 'Stake') {
        const rows = [...document.querySelectorAll('[data-testid=betslip-odds-payout]')];
        const badgeEl = one(document, '[data-testid=neo-betslip-count]');
        const badgeTxt = badgeEl ? badgeEl.innerText.trim() : '';
        const badgeCount = /^\d+$/.test(badgeTxt) ? Number(badgeTxt) : 0;
        const removeCount = document.querySelectorAll('[data-testid=betslip-bet-remove]').length;
        slipCount = Math.max(rows.length, badgeCount, removeCount);
        if (rows.length === 1) slipRow = rows[0];
      } else if (leg.bookmaker === 'MonacoBetSK') {
        const slip = one(document, '[data-ds-betslip]');
        const rows = slip ? [...slip.querySelectorAll('[data-ds-betslip-item]')]
          : [...document.querySelectorAll('[data-ds-betslip-item]')];
        slipCount = rows.length;
        if (rows.length === 1) slipRow = rows[0];
      }
      const obs = hudObs();
      const observedOdds = typeof obs.price === 'number' && Number.isFinite(obs.price) ? obs.price : null;

      const stakeSel = STAKE_INPUT_SEL[leg.bookmaker];
      const fields = stakeSel ? [...document.querySelectorAll(stakeSel)] : [];
      let stakeFound = false, stakeEditable = false, stakeUnsafe = false, stakeValue = null;
      if (fields.length > 1) {
        stakeUnsafe = true;
      } else if (fields.length === 1) {
        const field = fields[0];
        stakeFound = true;
        const inputType = (field.getAttribute('type') || 'text').toLowerCase();
        const badType = !['text', 'number', 'tel', ''].includes(inputType);
        stakeUnsafe = field.tagName !== 'INPUT' || badType ||
          field.matches(STAKE_UNSAFE_SEL) || !!field.closest(STAKE_UNSAFE_SEL) ||
          hasSubmitLabel(field);
        if (!stakeUnsafe && field.checkVisibility({visibilityProperty: true, opacityProperty: true})) {
          if (!exposed(field)) field.scrollIntoView({block: 'center', behavior: 'instant'});
          const rect = field.getBoundingClientRect();
          const hit = rect.width > 0 && rect.height > 0
            ? document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2)
            : null;
          if (hit && (hit.matches(SUBMIT_TRAP_SEL) || hit.closest(SUBMIT_TRAP_SEL) || hasSubmitLabel(hit))) {
            stakeUnsafe = true;
          } else if (field.matches('input:enabled:read-write') &&
              !field.closest('[inert],[aria-disabled=true],[aria-readonly=true]') &&
              exposed(field) && (!slipRow || exposed(slipRow))) {
            stakeEditable = true;
          }
        }
        stakeValue = typeof field.value === 'string' ? field.value.trim() : null;
      }

      const payoutSel = PAYOUT_SEL[leg.bookmaker];
      const payoutEl = payoutSel ? one(document, payoutSel) : null;
      const payoutValue = payoutEl && visible(payoutEl)
        ? (payoutEl.innerText || payoutEl.textContent || '').trim() || null
        : null;

      return {
        slip_count: slipCount,
        slip_state: obs.state,
        observed_odds: observedOdds,
        stake_input_found: stakeFound,
        stake_input_editable: stakeEditable,
        stake_input_unsafe: stakeUnsafe,
        stake_value: stakeValue,
        payout_value: payoutValue,
      };
    } catch {
      return emptyRes;
    }
  }
  if (leg?.mode === 'stake_inspect') return stakeInspect();
  if (leg?.mode === 'page') return frameOk() && offer(false);
  if (leg?.mode === 'hud') {
    if (!frameOk()) return {state: 'unknown'};
    const slip = hudObs();
    const slipSel = SLIP_ITEM_SEL[leg.bookmaker];
    if (slip.state !== 'unknown' || (slipSel && document.querySelector(slipSel))) return slip;
    if (leg.bookmaker === 'FortunaSK' && document.querySelector('button.odds-button[aria-pressed="true"]')) return slip;
    if (leg.bookmaker === 'Stake') {
      const mslip = one(document, '[data-testid=neo-mobile-betslip][aria-label="Bet Slip"]');
      if (mslip && mslip.textContent.trim() !== '') return slip;
    }
    let offerPrice;
    try { offerPrice = offer(false); } catch { return slip; }
    return offerPrice ? {state: 'page', price: offerPrice.price} : slip;
  }
  const lines = document.body.innerText.split('\n');
  if (!frameOk()) return false;
  if (leg.bookmaker === 'MonacoBetSK') {
    if (!monacobetIdsOk() || Date.now() >= leg.native_start * 1000) return false;
    if (!allowLoggedIn && document.querySelector('[data-ds-user-balance],[data-ds-logged-in="true"]')) return false;
    const slip = one(document, '[data-ds-betslip]');
    if (!slip) return false;
    if (leg.verify) {
      const row = one(slip, '[data-ds-betslip-item]');
      const field = one(slip, 'input[data-ds-stake-input]');
      const obs = hudObs();
      return !!(editable(field, row) && obs.state === 'match' && obs.price === leg.price);
    }
    if (document.querySelector('[data-ds-otb="true"],[data-ds-quick-bet="true"]')) return otbEnabled();
    if (slip.querySelector('[data-ds-betslip-item]') ||
        document.querySelector('[data-ds-betslip-item]') ||
        document.querySelector('[data-ds-event-id] button[aria-pressed="true"]')) return slipNotEmpty();
    const empty = one(slip, '[data-ds-betslip-empty]');
    if (!empty || !visible(empty)) {
      return (empty || offer(false)) ? slipNotEmpty() : false;
    }
    return offer(true);
  }
  if (leg.bookmaker === 'NikeSK' || leg.bookmaker === 'FortunaSK') {
    if (location.href !== leg.deep_link?.event_url) return false;
    const price = leg.price.toFixed(2);
    if (leg.bookmaker === 'NikeSK') {
      if (Date.now() >= leg.native_start * 1000) return false;
      if (!allowLoggedIn && !lines.includes('Prihlásiť sa')) return false;
      if (leg.verify) {
        if (Date.parse(leg.expiration) !== leg.native_start * 1000) return false;
        const row = one(document, '[data-atid=ts-pick-view]');
        const field = one(document, 'input[data-atid=te-simple-stake-input]');
        const slip = hudObs();
        return editable(field, row) && slip.state === 'match' && slip.price === leg.price;
      }
      if (document.querySelector('[data-atid=ts-pick-view]')) return slipNotEmpty();
      if (Date.parse(leg.expiration) !== leg.native_start * 1000) return false;
      const empty = one(document, '.te-empty .te-empty-text');
      if (!empty?.checkVisibility() || empty.innerText.trim() !== 'Váš tiket je prázdny') {
        return (empty || offer(false)) ? slipNotEmpty() : false;
      }
      return offer(true);
    }
    if (!allowLoggedIn && !lines.includes('PRIHLÁSIŤ')) return false;
    if (!fortunaIdsOk()) return false;
    if (leg.verify) {
      const ticket = one(document, '[data-test="betslip-leg"]');
      const slip = hudObs();
      return !!(editable(one(document, 'input[data-test="betslip-payin-input"]'), ticket) &&
        slip.state === 'match' && slip.price === leg.price);
    }
    const btn = one(document, `button.odds-button[data-id="${CSS.escape(leg.selection_id)}"]`);
    if (document.querySelector('[data-test="betslip-leg"]') ||
        btn?.matches('[aria-pressed=true]') ||
        document.querySelector('button.odds-button[aria-pressed="true"]')) return slipNotEmpty();
    if (!lines.includes('Tiket je prázdny')) {
      return btn ? slipNotEmpty() : false;
    }
    return offer(true);
  }
  if (leg.bookmaker === 'Stake' || leg.bookmaker === 'TipsportSK') {
    const stake = leg.bookmaker === 'Stake';
    if (!atEvent(true)) return false;
    if (!allowLoggedIn && !lines.includes(stake ? 'Sign In' : 'Prihlásiť')) return false;
    const price = leg.price.toFixed(2);
    if (Number(price) !== leg.price) return false;
    const key = `${leg.selection_id}||${leg.market_id}||${price}||${leg.fixture}`;
    const row = stake ? '[data-testid=betslip-odds-payout]' : '[data-atid^="oppRow||"]';
    if (leg.verify) {
      const field = one(document, stake ? 'input[aria-label=Stake][type=number]' : 'input[data-atid=txtAmountPaid]');
      const ticket = one(document, row);
      const slip = hudObs();
      if (!editable(field, ticket) || slip.state !== 'match' || slip.price !== leg.price) return false;
      return stake ? true : ticket.dataset.atid === 'oppRow||' + key;
    }
    if (stake) {
      const slip = one(document, '[data-testid=neo-mobile-betslip][aria-label="Bet Slip"]');
      if (document.querySelector('[data-testid=neo-betslip-count],[data-testid=betslip-bet-remove],[data-testid=betslip-odds-payout]') ||
          (slip && slip.textContent.trim() !== '')) return slipNotEmpty();
      if (!slip) return offer(false) ? slipNotEmpty() : false;
      return offer(true);
    }
    if (document.querySelector(row)) return slipNotEmpty();
    if (!lines.includes('Tiket je prázdny.')) {
      const btn = document.querySelector(`[data-id="${leg.selection_id}"][data-event-id="${leg.market_id}"]`);
      return btn ? slipNotEmpty() : false;
    }
    return offer(true);
  }
  if (!isBetsys || !atEvent(true) || Date.now() >= leg.native_start * 1000) return false;
  const slip = one(document, '.ticket-main-wrapper');
  if (!slip?.offsetWidth) return false;
  if (leg.verify) {
    const row = one(slip, '[data-test-role="tips__item"]');
    const proof = hudObs();
    return !!(editable(one(slip, 'input[data-test-role="summary__total-stake"]'), row) &&
      proof.state === 'match' && proof.price === leg.price);
  }
  const wrapper = props(slip, 'ticketWrapper')?.ticketWrapper;
  if (!wrapper?.tickets?.length) return false;
  // CRITICAL INVARIANT: NEVER relax isOTBSettingSet === false, even when allow_logged_in === true.
  if (!wrapper.tickets.every(x => x.isOTBSettingSet === false)) return otbEnabled();
  if (!allowLoggedIn && !wrapper.tickets.every(x => x.isLoggedUser === false)) return false;
  const slipHasItems = !!slip.querySelector('[data-test-role="tips__item"]') ||
    wrapper.activeTicketIndex !== 0 ||
    !wrapper.tickets.every(x => x.selections?.length === 0);
  const slipText = slip.innerText.trim();
  const slipSaysEmpty = slipText.endsWith('Váš tiket neobsahuje žiadne tipy.');
  if (slipHasItems || (slipText && !slipSaysEmpty)) return slipNotEmpty();
  if (!slipSaysEmpty) return offer(false) ? slipNotEmpty() : false;
  return offer(true);
}

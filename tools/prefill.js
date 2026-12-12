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
  if (leg.bookmaker === 'Stake' || leg.bookmaker === 'TipsportSK') {
    const stake = leg.bookmaker === 'Stake';
    const url = leg.deep_link.event_url + (stake ? '' : '/co-sa-tipuje');
    const lines = document.body.innerText.split('\n');
    if (top !== window || document.visibilityState !== 'visible' || location.href !== url ||
        !lines.includes(stake ? 'Sign In' : 'Prihlásiť')) return false;
    const price = leg.price.toFixed(2);
    if (Number(price) !== leg.price) return false;
    const key = `${leg.selection_id}||${leg.market_id}||${price}||${leg.fixture}`;
    const row = stake ? '[data-testid=betslip-odds-payout]' : '[data-atid^="oppRow||"]';
    if (leg.verify) {
      const field = one(document, stake ? 'input[aria-label=Stake][type=number]' : 'input[data-atid=txtAmountPaid]');
      const ticket = one(document, row);
      if (!ticket?.checkVisibility() || !field?.checkVisibility() || !field.matches(':read-write:enabled') ||
          field.closest('[inert],[aria-disabled=true]')) return false;
      if (!stake) return ticket.dataset.atid === 'oppRow||' + key &&
        ticket.innerText.split('\n').includes(leg.event_name) && ticket.innerText.split('\n').at(-1) === price;
      const text = ticket.parentElement?.parentElement?.parentElement?.parentElement?.parentElement?.innerText;
      return one(document, '[data-testid=neo-betslip-count]')?.innerText === '1' &&
        text?.split('\n').filter(Boolean).join('\n') === [leg.event_name, leg.label, leg.market_name, price].join('\n');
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
        return header?.firstElementChild?.innerText.split('\n')[0] === leg.market_name;
      });
      if (candidates.length !== 1) return false;
      button = candidates[0];
      const label = leg.type_id === '412' ? leg.label.split(' ')[1] : leg.label;
      if (button.innerText !== `${label}\n${price}`) return false;
    } else {
      if (!lines.includes('Tiket je prázdny.')) return false;
      button = one(document, `[data-atid="content||ODD||${key}"]`);
      if (button?.dataset.id !== leg.selection_id || button.dataset.eventId !== leg.market_id ||
          button.innerText !== `${leg.label}\n${price}`) return false;
    }
    if (button.matches(':disabled') || button.closest('form,a,[inert],[aria-disabled=true]')) return false;
    button.scrollIntoView({block:'center', behavior:'instant'});
    const r = button.getBoundingClientRect();
    if (!button.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)) ||
        Date.now() >= Math.min(leg.until, leg.native_start) * 1000) return false;
    if (leg.mode !== 'select') return leg.mode === 'preview';
    button.click();
    return 'clicked';
  }
  if (top !== window || document.visibilityState !== 'visible' || location.href !== leg.deep_link.event_url ||
      Date.now() >= leg.native_start * 1000) return 'target';
  const slip = one(document, '.ticket-main-wrapper');
  if (!slip?.offsetWidth || !slip.innerText.trim().endsWith('Váš tiket neobsahuje žiadne tipy.')) return 'not-empty';
  const wrapper = props(slip, 'ticketWrapper')?.ticketWrapper;
  if (!wrapper?.tickets?.length || wrapper.activeTicketIndex !== 0 || !wrapper.tickets.every(x =>
      x.isLoggedUser === false && x.isOTBSettingSet === false && x.selections?.length === 0)) return 'guest';
  const page = one(document, '.event-detail-page');
  const teams = leg.event_name.split(' - ');
  const league = leg.native_competition.split(' / ').at(-1);
  const parts = Object.fromEntries(new Intl.DateTimeFormat('sk-SK', {timeZone:'Europe/Bratislava',
    day:'2-digit', month:'2-digit', year:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23'})
    .formatToParts(new Date(leg.native_start * 1000)).map(p => [p.type, p.value]));
  const start = `${parts.day}.${parts.month}.${parts.year} ${parts.hour}:${parts.minute}`;
  if (!page || teams.length !== 2 || !league || one(page, '.event-detail-title')?.innerText.trim() !== leg.event_name ||
      !page.innerText.split('\n').slice(0, 6).includes(start) ||
      !page.innerText.split('\n').slice(0, 6).includes(`Futbal - ${league}`)) return 'event';
  const labels = [...page.querySelectorAll('.event-detail-content .game-label-wrapper')]
    .filter(x => x.innerText.trim() === 'Zápas');
  if (labels.length !== 1) return 'market';
  const buttons = labels[0].parentElement.querySelectorAll('div.rate-btn[data-test-role="rate"]');
  const index = ['1', 'X', '2'].indexOf(leg.selection_name);
  const names = [teams[0], 'Remíza', teams[1]];
  if (index < 0 || buttons.length !== 3 || ![...buttons].every((b,i) => b.innerText.split('\n')[0] === names[i])) return 'market';
  const button = buttons[index];
  const key = `${leg.fixture}-0-19d${leg.market_id}-${leg.market_id}_${leg.selection_id}`;
  if (leg.bookmaker === 'Tipos') {
    if (!one(button, `#tooltip_eventDetail_${key}`)) return 'identity';
  } else {
    const field = ['odd1','oddX','odd2'][index];
    const odd = props(button, field)?.[field];
    if (props(button, 'oddKey')?.oddKey !== key || odd?.key !== key || odd.isSuspended !== false || odd.name !== names[index]) return 'identity';
  }
  if (button.innerText !== `${names[index]}\n${leg.price.toFixed(2).replace('.', ',')}`) return 'price';
  const r = button.getBoundingClientRect();
  if (!button.matches('.selectable') || button.closest('form,a,button,[aria-disabled="true"],[inert]') ||
      !button.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))) return 'blocked';
  if (Date.now() >= leg.until * 1000) return 'expired';
  button.click();
  return 'clicked';
}

// Runs in a CDP isolated world. No DOM bridge, network, URLs or account data.
(leg, others, probe, initialObs) => {
  const host = document.createElement('aside');
  const root = host.attachShadow({mode:'closed'});
  const node = (parent, tag, text, css) => {
    const el = document.createElement(tag);
    el.textContent = text;
    el.style.cssText = css || '';
    parent.append(el);
    return el;
  };
  const panel = node(root, 'section', '', 'all:initial;display:block;position:fixed;left:16px;bottom:16px;z-index:2147483647;width:min(318px,90vw);font:14px/1.45 system-ui;color:#17233b;background:white;box-shadow:0 6px 32px #07163844;border:1px solid #8591aa;border-radius:12px;overflow:auto;max-height:70vh');
  const top = node(panel, 'header', '', 'display:flex;align-items:center;padding:8px 12px;gap:6px;background:#102441;color:white');
  const title = node(top, 'b', (leg.demo ? 'Ukážka · ' : 'Kontrola · ') + leg.bookmaker, 'flex:1');
  const toggle = node(top, 'button', 'Zbaliť', 'border:0;background:#ffffff1a;color:white;padding:6px;cursor:pointer');
  const close = node(top, 'button', '×', 'font-size:20px;border:0;background:none;color:white;cursor:pointer');
  close.setAttribute('aria-label','Zavrieť kontrolu');
  const body = node(panel, 'div', '', 'padding:14px;overflow-wrap:anywhere');
  node(body, 'strong', leg.event_name, 'font-size:16px');
  const pick = l => `${l.market_name} › ${l.selection_name} · ${l.price}`;
  node(body, 'div', pick(leg));
  const quote = node(body, 'div', '', 'margin:10px 0;padding:9px;font-weight:650;border-radius:6px');
  const amount = l => l.stake.toFixed(2).replace('.', ',') + ' €';
  const stake = node(body, 'b', '', 'font-size:17px');
  if (typeof leg.profile_click_note === 'string' && leg.profile_click_note.trim()) {
    const note = node(body, 'p', leg.profile_click_note.trim(),
      'margin:8px 0;padding:7px 9px;font-size:12px;line-height:1.4;border-radius:6px;background:#fff4db;color:#7a4b00;border:1px solid #f0c975');
    note.setAttribute('role', 'status');
    note.dataset.hudNotice = 'profile-click';
  }
  let stakeNoticeEl = null;
  const applyStakeNotice = (note, status) => {
    const text = typeof note === 'string' ? note.trim() : '';
    if (!text) {
      if (stakeNoticeEl) { stakeNoticeEl.remove(); stakeNoticeEl = null; }
      return;
    }
    if (!stakeNoticeEl) {
      stakeNoticeEl = document.createElement('p');
      stakeNoticeEl.setAttribute('role', 'status');
      stakeNoticeEl.dataset.hudNotice = 'stake-prefill';
      const anchor = body.querySelector('[data-hud-notice="profile-click"]') || stake;
      anchor.insertAdjacentElement('afterend', stakeNoticeEl);
    }
    const st = status === 'filled' || status === 'aborted' || status === 'skipped' ? status : 'skipped';
    const colors = st === 'filled'
      ? 'background:#dcf6e8;color:#065a3a;border:1px solid #8bd4ae'
      : st === 'aborted'
        ? 'background:#fee2df;color:#971b16;border:1px solid #f2a39b'
        : 'background:#eef2f8;color:#435575;border:1px solid #c5cfe0';
    stakeNoticeEl.style.cssText = 'margin:8px 0;padding:7px 9px;font-size:12px;line-height:1.4;border-radius:6px;' + colors;
    stakeNoticeEl.dataset.stakeStatus = st;
    if (stakeNoticeEl.textContent !== text) stakeNoticeEl.textContent = text;
  };
  if (typeof leg.stake_prefill_note === 'string' && leg.stake_prefill_note.trim()) {
    applyStakeNotice(leg.stake_prefill_note, leg.stake_prefill_status);
  }
  for (const l of others) node(body, 'div', `${l.bookmaker} · ${pick(l)} · ${amount(l)}`, 'margin:8px 0;color:#435575');
  const ordered = globalThis.Assisted?.ordered([leg, ...others]) || [];
  for (const l of ordered) node(body, 'div', `${l.bookmaker} · ${l.instruction}. ${l.storno}`, 'margin:5px 0;font-size:12px');
  const local = ordered.findIndex(l => l.index === 0);
  const calc = ordered.length === 2 && leg.execution && globalThis.SurebetExecution.mount(body, ordered, leg.execution);
  let observed = leg.price;
  const record = others.length && node(body, 'button', 'Ručný záznam v BetTrackeri', 'width:100%;padding:10px;color:white;background:#19499b;border:0;border-radius:6px;font-weight:600;cursor:pointer');
  node(body, 'small', leg.demo ? 'Otvorí len ukážku formulára bez možnosti uloženia.' : 'Nič nepodáva ani neukladá. Skontroluj tiket.', 'display:block;margin-top:8px');
  let requested = false;
  const update = (externalObs, stakeNotice) => {
    if (stakeNotice !== undefined) {
      if (stakeNotice && typeof stakeNotice === 'object') {
        applyStakeNotice(stakeNotice.note, stakeNotice.status);
      } else if (typeof stakeNotice === 'string') {
        applyStakeNotice(stakeNotice, 'skipped');
      } else if (stakeNotice === null) {
        applyStakeNotice('', '');
      }
    }
    if (leg.demo) {
      quote.textContent = 'Ukážkové kurzy · bez skutočného tiketu';
      stake.textContent = `Príklad vkladu: ${amount(leg)}`;
      return;
    }
    const expired = Date.now() >= leg.until * 1000;
    const route = ['Tipos', 'Synottip'].includes(leg.bookmaker)
      ? location.href.replace(/\?gameGroup=\d+$/, '') : location.href;
    const onRoute = (Array.isArray(leg.routes) && leg.routes.includes(route)) ||
      (leg.bookmaker === 'MonacoBetSK' && /^https:\/\/kurzy\.monacobet\.sk\/kurzy(?:\/[a-z0-9_/-]+)?$/.test(route));
    let r;
    if (!onRoute) {
      r = {state: 'unknown'};
    } else if (externalObs !== undefined) {
      r = externalObs && typeof externalObs === 'object' && typeof externalObs.state === 'string'
        ? externalObs : {state: 'unknown'};
    } else {
      r = typeof probe === 'function' ? probe(leg) : {state: 'unknown'};
    }
    const hasPrice = typeof r.price === 'number' && Number.isFinite(r.price) && r.price > 1;
    const mismatch = r.state !== 'match' || !hasPrice || r.price !== leg.price;
    if (calc) {
      if (['match','page'].includes(r.state) && hasPrice && observed !== r.price && !calc.snapshot().fixed[local]) {
        calc.update(local, r.price);
        observed = r.price;
      }
      calc.allow(!expired && !mismatch && leg.verified && !leg.manual_review &&
        !ordered.some(l => l.bookmaker === 'Stake') && Assisted.hours(leg.execution, Date.now()/1000));
    }
    const label = r.state === 'page' && hasPrice ? (r.price === leg.price ? 'Tiket nepotvrdený' :
      'Kurz sa zmenil · tiket nepotvrdený') : r.state === 'mismatch' ? 'Iný výber' :
      r.state !== 'match' || !hasPrice ? 'Tiket neoverený' : mismatch ? 'Kurz sa zmenil' : 'Kurz sa zhoduje';
    const shown = r.state === 'page' && hasPrice ? `na stránke ${r.price.toFixed(2)}` :
      r.state === 'match' && hasPrice ? `tiket ${r.price}` : 'bez potvrdeného kurzu';
    const text = `Inspector ${leg.price} · ${shown}\n${expired ? 'Návrh Inspectora vypršal · ' : ''}${label}`;
    if (quote.textContent !== text) {
      quote.textContent = text;
      quote.style.whiteSpace = 'pre-line';
      quote.style.background = expired || mismatch ? '#fee2df' : '#dcf6e8';
      quote.style.color = expired || mismatch ? '#971b16' : '#065a3a';
      if (Number.isFinite(leg.stake)) stake.textContent = `${expired || mismatch ? 'Pôvodný návrh' : 'Odporúčaný vklad'}: ${amount(leg)}`;
      title.textContent = expired ? 'Návrh vypršal' : mismatch ? label : 'Kontrola · ' + leg.bookmaker;
    }
  };
  toggle.onclick = () => { body.hidden = !body.hidden; toggle.textContent = body.hidden ? 'Rozbaliť' : 'Zbaliť'; };
  close.onclick = () => host.remove();
  if (record) record.onclick = e => { if (e.isTrusted && navigator.userActivation.isActive) requested = true; };
  document.documentElement.append(host);
  update(initialObs);
  return (externalObs, stakeNotice) => {
    if (!host.isConnected) return 'closed';
    update(externalObs, stakeNotice);
    if (requested) { requested = false; return 'record'; }
    return 'watch';
  };
}

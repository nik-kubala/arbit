import { btn, h } from './core.js';

// Only original Inspector lane A observations. Never construct a key from a Scanner row or sig.
function identity(row) {
  if (row?.lane !== 'A' || row.live !== false || row.state !== 'active' ||
      typeof row.key !== 'string' || !row.key.trim() || row.key !== row.key.trim() ||
      typeof row.sig !== 'string' || !row.sig.trim() ||
      !Number.isFinite(row.active_since) || row.active_since <= 0 || !Array.isArray(row.legs) || row.legs.length < 2) return null;
  const legs = row.legs.map(l => ['bookmaker', 'source', 'fixture', 'market_id', 'selection_id', 'outcome'].map(k => l?.[k]));
  if (!legs.every(l => l.every(v => typeof v === 'string' && v.trim()))) return null;
  const ids = legs.map(l => JSON.stringify(l)).sort();
  return new Set(ids).size === ids.length ? JSON.stringify([row.key, row.sig, row.active_since, ids]) : null;
}

// inspectorOrigin is trusted deployment configuration, never a URL parameter or an inferred origin.
export function mountArbControls(root, { inspectorOrigin } = {}) {
  const panel = h('section', { 'aria-label': 'Ovládanie pôvodného Inspectora' });
  root.replaceChildren(panel);
  const abort = new AbortController();
  const unmount = () => { abort.abort(); panel.remove(); };
  if (!['http:', 'https:'].includes(location.protocol) || inspectorOrigin !== location.origin) {
    panel.textContent = 'Ovládanie je dostupné len na autorizovanom pôvodnom Inspectore.';
    return unmount;
  }
  const notice = h('p', {role: 'status'});
  const picker = h('select', {'aria-label': 'Aktívna príležitosť Inspectora'});
  const box = h('fieldset', null, h('legend', null, 'Hľadanie v pôvodnom Inspectore'));
  let busy = false, choices = [], running = null;
  const selected = () => choices.find(x => x.token === picker.value);
  const sync = () => {
    box.disabled = busy; start.disabled = running === true; stop.disabled = running === false;
    verify.disabled = !selected(); picker.disabled = !choices.length;
  };
  async function request(action, body) {
    // Absolute same-origin URL: a document's <base> cannot redirect these mutations.
    let r;
    try { r = await fetch(`${inspectorOrigin}/api/arb${action}`, {
      method: body === undefined ? 'GET' : 'POST', mode: 'same-origin', credentials: 'same-origin',
      redirect: 'error', cache: 'no-store', signal: abort.signal,
      ...(body === undefined ? {} : {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}),
    }); } catch {
      throw new Error('Inspector neodpovedal. Výsledok úkonu nie je známy.');
    }
    const d = await r.json();
    if (action === '/revalidate' && r.status === 404 && d?.error === 'opportunity_not_found')
      throw new Error('Inspector vybratú príležitosť nenašiel.');
    if (!r.ok || (body !== undefined && d?.ok !== true)) throw new Error(d?.error || d?.message || `HTTP ${r.status}`);
    return d;
  }
  function update(s) {
    if (typeof s?.running !== 'boolean' || !Array.isArray(s.opportunities)) throw new Error('Inspector neposkytol aktuálny stav.');
    running = s.running;
    const seen = new Set(), duplicate = new Set();
    for (const r of s.opportunities) { if (seen.has(r?.key)) duplicate.add(r?.key); seen.add(r?.key); }
    choices = [];
    for (const r of running ? s.opportunities : []) {
      const token = identity(r);
      if (token && !duplicate.has(r.key)) choices.push({
        token, key: r.key, since: r.active_since,
        label: `${r.event?.home || '?'} – ${r.event?.away || '?'} · ${r.label || r.market} · ${r.legs.map(l => `${l.bookmaker}: ${l.outcome}`).join(', ')}`,
      });
    }
    picker.replaceChildren(h('option', {value: ''}, 'Vyberte príležitosť'), ...choices.map(x => h('option', {value: x.token}, x.label)));
  }
  async function act(action) {
    if (busy || abort.signal.aborted) return;
    const pick = selected();
    busy = true; sync(); notice.textContent = 'Čakám na Inspector…';
    try {
      if (action === 'load' || action === 'verify' || action === 'start') update(await request(''));
      if (action === 'load') notice.textContent = running ? `Hľadanie beží. Na výber: ${choices.length}.` : 'Hľadanie je zastavené.';
      else if (action === 'verify') {
        if (!pick || !choices.some(x => x.token === pick.token)) throw new Error('Príležitosť sa zmenila alebo už nie je aktívna. Vyberte ju znova.');
        const d = await request('/revalidate', {key: pick.key, force: true});
        update(d.state);
        const rv = d.revalidation;
        if (d.key !== pick.key || rv?.key !== pick.key) throw new Error('Výsledok nepatrí vybratej príležitosti.');
        if (rv?.episode_since !== pick.since) throw new Error('Inspector nepotvrdil epizódu vybratej príležitosti.');
        if (!choices.some(x => x.token === pick.token)) {
          notice.textContent = 'Kurzy nepotvrdené: príležitosť už nie je aktuálna.';
          return;
        }
        notice.textContent = rv.status === 'confirmed' && rv.quotes_fresh === true ? 'Kurzy potvrdené.' :
          rv.status === 'estimated' && rv.quotes_fresh === true ? 'Čerstvé kurzy, výsledok je len odhad.' :
          `Kurzy nepotvrdené: ${rv.reason || 'overenie neprešlo'}.`;
      } else {
        if (action === 'start' && running) throw new Error('Hľadanie už beží.');
        const d = await request('/' + action, {});
        update(d.state);
        if (running !== (action === 'start')) throw new Error('Inspector nepotvrdil požadovanú zmenu stavu.');
        notice.textContent = running ? 'Hľadanie spustené.' : 'Hľadanie zastavené.';
      }
    } catch (e) {
      if (!abort.signal.aborted) { choices = []; picker.replaceChildren(); running = null; notice.textContent = e.message; }
    } finally { busy = false; sync(); }
  }
  const button = (text, action) => btn(text, {onClick: () => act(action)});
  const start = button('Spustiť hľadanie', 'start'), stop = button('Zastaviť hľadanie', 'stop');
  const load = button('Načítať príležitosti', 'load'), verify = button('Overiť kurzy', 'verify');
  picker.addEventListener('change', sync);
  box.append(start, stop, load, picker, verify); panel.append(box, notice); sync();
  return unmount;
}

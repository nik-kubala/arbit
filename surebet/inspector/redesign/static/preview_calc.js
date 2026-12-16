import { api, btn, fmt, h, ico, render, shared, toast } from './core.js';
import { evaluate, fromCents, idealStakes, linkedStakes, suggest, toCents, validPrices } from './optimizer.js';

const euros = cents => fmt.eur(fromCents(cents));
const field = (label, value, max = 1000000) => h('input', { type: 'number', inputmode: 'decimal',
  min: 0.01, max, step: 0.01, value, 'aria-label': label });

function split(prices, budgetC) {
  const ideal = idealStakes(prices, { budgetC });
  const stakes = ideal.map(Math.floor);
  const remaining = budgetC - stakes.reduce((a, b) => a + b, 0);
  const order = ideal.map((v, i) => ({ i, fraction: v - stakes[i] })).sort((a, b) => b.fraction - a.fraction);
  for (const { i } of order.slice(0, remaining)) stakes[i]++;
  return stakes;
}

async function record(button, row, result) {
  if (row.deadline <= Date.now() / 1000 || button.disabled) return;
  button.disabled = true;
  const raw = row.scannerRow;
  const payload = {
    client_request_id: crypto.randomUUID(), stakes_eur: result.stakes.map(fromCents),
    calc: { basis: 'market_outcomes', payouts_eur: result.payouts.map(fromCents), total_eur: result.total / 100,
      worst_eur: result.worst / 100, profit_eur: result.profit / 100, roi_pct: result.roi },
    opportunity: { key: raw.key, episode: raw.first_seen, market: raw.market, start: raw.start, legs: raw.legs, raw },
  };
  try {
    const data = await api.post('/api/app/bets', payload);
    if (data.bet?.client_request_id !== payload.client_request_id) throw new Error();
    shared.set({ balances: data.balances });
    toast('Stávka je v BetTrackeri. Výsledok doplníte ručne.', 'ok');
    location.hash = 'tracker';
  } catch (e) {
    if (e.body?.error === 'insufficient_balance') toast('V Zostatkoch doplňte voľné prostriedky pre vybrané stávkovky.', 'warn');
    else toast(e.body?.message || 'Zápis sa nepodarilo potvrdiť. Skontrolujte BetTracker.', 'error');
    button.disabled = false;
  }
}

// Standalone mode has editable odds, never a tracker action or bookmaker links.
export function calculator(root, row = null, trackerEnabled = false) {
  const budget = field('Celkový vklad v eurách', row ? row.legs.reduce((s, l) => s + toCents(l.stake), 0) / 100 : 100);
  const lines = h('div', { class: 'calc-lines' });
  const summary = h('div', { class: 'result', 'aria-live': 'polite' });
  const alternatives = h('div', { class: 'variants' });
  const linked = h('input', { type: 'checkbox', checked: true });
  const picks = row ? row.legs.map(l => l.price) : [2.1, 2.05];
  const odds = [], stakes = [], payouts = [];
  let result;
  const save = row && trackerEnabled && btn('Pridať do BetTrackera', { icon: 'ticket', cls: 'primary block',
    onClick: () => record(save, row, result) });
  const variants = btn('Navrhnúť zaokrúhlenie', { icon: 'sliders', onClick: () => {
    if (alternatives.childElementCount) return render(alternatives);
    const choices = suggest({ prices: prices(), budgetEur: result.total / 100, limit: 4 }).ranked || [];
    render(alternatives, h('p', { class: 'muted' }, choices.length ? 'Návrhy menia celkový vklad. Vyberte sumu a zisk.' : 'Na návrhy treba aspoň 1 € na výber.'),
      choices.map(c => h('button', { class: 'btn', onclick: () => apply(c.stakes) }, c.tierLabel,
        h('b', euros(c.total)), h('span', { class: c.profitable ? 'pos' : 'neg' }, euros(c.profit)))));
  } });
  const prices = () => row ? picks : odds.map(n => n.valueAsNumber);
  function update(error = '') {
    render(alternatives);
    result = error ? null : evaluate(prices(), stakes.map(n => toCents(n.valueAsNumber)));
    if (save) save.disabled = !result?.profitable;
    variants.disabled = !result?.covered;
    payouts.forEach((p, i) => { p.textContent = result?.covered ? euros(result.payouts[i]) : '–'; });
    if (!result?.covered) return render(summary, h('span', { class: 'warn' }, error || 'Zvýšte vklad, aby každý výber dostal aspoň cent.'));
    const metric = (label, value) => h('div', h('small', label), h('strong', value));
    render(summary, h('div', { class: 'allocation', 'aria-hidden': 'true' }, result.stakes.map(s => h('i', { style: { flex: s } }))),
      h('div', { class: 'metrics ' + (result.profitable ? 'positive' : 'negative') },
        metric('Min. výplata', euros(result.worst)), metric('Min. zisk', euros(result.profit)), metric('Výnos', fmt.pct(result.roi))));
  }
  function apply(values, anchor = -1) {
    stakes.forEach((n, i) => { if (i !== anchor) n.value = (values[i] / 100).toFixed(2); });
    budget.value = (values.reduce((a, b) => a + b, 0) / 100).toFixed(2);
    update();
  }
  function recalc(anchor = -1) {
    if (!validPrices(prices()) || odds.some(n => !n.validity.valid)) return update('Zadajte všetky kurzy vyššie ako 1.');
    const valid = n => n.value && n.validity.valid;
    if (anchor < 0) {
      if (!valid(budget)) return update('Zadajte kladný vklad do 1 000 000 € na centy.');
      const values = split(prices(), toCents(budget.value));
      stakes.forEach((n, i) => { n.value = (values[i] / 100).toFixed(2); });
      return update();
    }
    if (!valid(stakes[anchor])) return update('Zadajte kladný vklad na centy.');
    if (linked.checked) {
      const proposal = linkedStakes(prices(), anchor, stakes[anchor].valueAsNumber).applied;
      if (!proposal || proposal.total > 100000000) return update('Prepojené vklady musia byť aspoň 1 € a spolu najviac 1 000 000 €.');
      return apply(proposal.stakes, anchor);
    }
    if (!stakes.every(valid)) return update('Doplňte vklady pre všetky výbery.');
    budget.value = stakes.reduce((s, n) => s + toCents(n.value), 0) / 100;
    if (!valid(budget)) return update('Celkový vklad presahuje limit.');
    update();
  }
  function draw() {
    odds.length = stakes.length = payouts.length = 0;
    render(lines, h('div', { class: 'calc-row muted' }, h('span', row ? 'Výber' : 'Kurz'), h('span', 'Vklad (€)'), h('span', 'Výplata')),
      picks.map((price, i) => {
        const stake = field(`Vklad ${i + 1}`, row?.legs[i].stake ?? '');
        stake.oninput = () => recalc(i);
        stakes.push(stake);
        const payout = h('b');
        payouts.push(payout);
        let name;
        if (row) name = h('span', row.legs[i].selection_name || row.legs[i].outcome);
        else {
          name = field(`Kurz ${i + 1}`, price, 100000);
          name.step = 'any';
          name.oninput = () => { picks[i] = name.value; recalc(); };
          odds.push(name);
        }
        return h('div', { class: 'calc-row' }, name, stake, payout);
      }));
    if (row) update(); else recalc();
  }
  budget.oninput = () => recalc();
  linked.onchange = () => linked.checked ? recalc() : recalc(0);
  const count = h('select', { 'aria-label': 'Počet výberov' }, [2,3,4].map(n => h('option', { value: n }, `${n} výbery`)));
  count.onchange = () => { picks.splice(+count.value); while (picks.length < +count.value) picks.push(''); draw(); };
  render(root, h('div', { class: 'calc' },
    h('div', { class: 'bar' }, h('h3', row ? 'Upraviť vklady' : 'Rozdelenie vkladu'), !row && count),
    h('label', { class: 'budget' }, 'Celkový vklad (€)', budget), lines,
    h('label', { class: 'sync' }, linked, ico('link', { size: 15 }), 'Prepojiť vklady'), summary, variants, alternatives, save,
    h('small', save ? 'Iba lokálny záznam. Stávku musíte podať sami.' : 'Výpočet predpokladá, že vyhrá práve jeden výber. Nezahŕňa poplatky ani vrátené stávky.')));
  draw();
}

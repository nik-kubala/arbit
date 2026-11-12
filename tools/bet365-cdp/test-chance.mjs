// Testy druhého kanála Tipsportu (chance.sk) bez siete a bez Chrome.
import assert from 'node:assert/strict';
import {ChanceCollector, CHANCE_HOME} from './chance.mjs';
import {TipsportCollector, TIPSPORT_ORIGIN} from './tipsport.mjs';

const detail = id => ({match: {id: Number(id), nameFull: 'A - B', dateClosed: 'x', eventTables: [{name: 'Výsledok zápasu', boxes: []}, {name: 'Rohy', boxes: []}]}});
function world(handler, cfg = {}, state = {}) {
  const w = {t: 1000, sent: [], calls: [], saved: [], busy: 0, maxBusy: 0, said: [], primary: {blocked: () => false},
    plan: {at: 1000, wanted: {tipsport: []}, hot: {tipsport: []}}};
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); }, plan: () => w.plan, primary: () => w.primary,
    say: (...a) => w.said.push(a.join(' ')), cfg, load: () => state, save: o => { w.saved.push(o); },
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      w.busy++; w.maxBusy = Math.max(w.maxBusy, w.busy);
      w.calls.push({path, t: w.t, host: /chance\\\.sk/.test(expr), post: /method: 'POST'/.test(expr)});
      w.t += 0.1;
      const r = await handler(path, w);
      w.busy--;
      return JSON.stringify(typeof r === 'number' ? {s: r} : {s: 200, t: JSON.stringify(r)});
    }};
  return w;
}
const idOf = p => /matches\/(\d+)/.exec(p)[1];
const ok = p => detail(idOf(p));
const ids = Array.from({length: 60}, (_, i) => String(8000001 + i));      // 8000001 je nepárne

assert.equal(CHANCE_HOME, 'https://www.chance.sk/kurzy');
// delenie: len nepárne čísla zápasov od 16. miesta; prvých 15, horúce a párne ostávajú na Tipsporte
let w = world(ok); w.plan = {at: w.t, wanted: {tipsport: ids}, hot: {tipsport: [ids[20]]}};
let c = new ChanceCollector(w.d);
assert.ok(Math.abs(c.rate - 1 / 3) < 1e-9); assert.equal(c.from, 15); assert.equal(c.goal, 120);
assert.ok(!c.takes(ids[0], 0) && !c.takes(ids[14], 14), 'prvých 15 nie');
assert.ok(c.takes(ids[16], 16) && !c.takes(ids[15], 15) && !c.takes(ids[17], 17), 'od 16. miesta len nepárne čísla');
for (let i = 0; i < 40; i++) { w.plan.at = w.t; if (!(await c.step())) break; }      // plán zo servera je stále čerstvý
const got = w.calls.map(x => idOf(x.path));
const mineIds = ids.filter((id, i) => i >= 15 && Number(id) % 2 === 1 && id !== ids[20]);
assert.deepEqual([...got].sort(), [...mineIds].sort(), 'každý vlastný zápas raz, horúci nie');
assert.ok(w.calls.every(x => x.host && !x.post && /^\/rest\/offer\/v3\/matches\/\d+\?fromResults=false$/.test(x.path)), 'len čítanie detailu, v stránke chance.sk');
assert.equal(w.maxBusy, 1);
for (let i = 1; i < w.calls.length; i++) assert.ok(w.calls[i].t - w.calls[i - 1].t >= 3 - 1e-9, 'najviac 1 požiadavka za 3 s');
assert.equal(await c.step(), false, 'znova až po 120 s');
w.t += 121; assert.equal(await c.step(), true);
// na server ide pod adresou Tipsportu, orezané rovnako ako z Tipsportu
assert.equal(w.sent.length, w.calls.length);
assert.ok(w.sent.every(x => x.url.startsWith(TIPSPORT_ORIGIN + '/rest/offer/v3/matches/') && x.body === null && x.captured_at > 0 && x.data.match.eventTables.length === 1));
assert.equal(w.sent[0].url, TIPSPORT_ORIGIN + '/rest/offer/v3/matches/' + got[0]);

// Tipsport vynechá zápasy, ktoré berie druhý kanál – a vezme si ich späť, keď druhý kanál stojí
const tw = {t: 5000, calls: [], plan: {at: 5000, wanted: {tipsport: ids}, hot: {tipsport: []}}, partner: null};
const td = {now: () => tw.t, sleep: async ms => { tw.t += ms / 1000; }, upload: async () => {}, plan: () => tw.plan, verify: () => ({}), partner: () => tw.partner, cfg: {tipsport_list_sec: 100000, tipsport_sports: []}, load: () => ({}), save: () => {},
  evalAsync: async expr => { const p = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]); tw.calls.push(idOf(p)); tw.t += 0.1; return JSON.stringify({s: 200, t: JSON.stringify(detail(idOf(p)))}); }};
tw.partner = {takes: (id, i) => i >= 15 && Number(id) % 2 === 1};
let tc = new TipsportCollector(td);
for (let i = 0; i < 200; i++) if (!(await tc.step())) break;
assert.deepEqual([...tw.calls].sort(), ids.filter((id, i) => !(i >= 15 && Number(id) % 2 === 1)).sort(), 'Tipsport: všetko okrem zápasov druhého kanála');
tw.partner = {takes: () => false}; tw.calls = [];
for (let i = 0; i < 200; i++) if (!(await tc.step())) break;
assert.ok(ids.filter((id, i) => i >= 15 && Number(id) % 2 === 1).every(id => tw.calls.includes(id)), 'keď druhý kanál stojí, Tipsport si jeho zápasy vezme');
tw.partner = null; tw.calls = []; tc = new TipsportCollector(td);
for (let i = 0; i < 200; i++) if (!(await tc.step())) break;
assert.equal(new Set(tw.calls).size, 60, 'bez druhého kanála ako doteraz – všetky zápasy');

// blok Tipsportu = stojí aj druhý kanál (blok sa neobchádza); bez zberača Tipsportu tiež
w = world(ok); w.plan.wanted.tipsport = ids; c = new ChanceCollector(w.d);
w.primary = {blocked: () => true};
assert.ok(!c.healthy() && !c.takes(ids[16], 16)); assert.equal(await c.step(), false); assert.equal(w.calls.length, 0);
w.primary = null; assert.equal(await c.step(), false); assert.equal(w.calls.length, 0);
w.primary = {blocked: () => false}; assert.equal(await c.step(), true);

// 429 na chance.sk: 30 min stop, tempo 75 %, žiadne hlásenie bloku Tipsportu na server; zápasy sa vracajú Tipsportu
w = world(() => 429); w.plan.wanted.tipsport = ids; c = new ChanceCollector(w.d);
await c.step();
assert.ok(c.blocked() && !c.takes(ids[16], 16)); assert.ok(Math.abs(c.rate - 0.25) < 1e-9);
assert.deepEqual(w.saved.at(-1), {cap: 0.25, blockedUntil: c.blockedUntil}); assert.equal(w.sent.length, 0);
assert.ok(w.said.some(s => /Chance: HTTP 429/.test(s)));
const n = w.calls.length; w.t += 600; assert.equal(await c.step(), false); assert.equal(w.calls.length, n);
c = new ChanceCollector(world(ok, {}, {cap: 0.25, blockedUntil: 1000 + 900}).d); assert.ok(c.blocked() && c.rate === 0.25, 'blok aj nižšie tempo prežijú reštart');

// odpoveď o inom zápase sa neposiela; tri chyby za sebou = kanál sa vzdá zápasov, po minúte skúsi znova
w = world(p => detail(1)); w.plan.wanted.tipsport = ids; c = new ChanceCollector(w.d);
for (let i = 0; i < 3; i++) await c.step();
assert.equal(w.sent.length, 0); assert.equal(c.stat.mismatch, 3); assert.ok(!c.healthy()); assert.equal(await c.step(), false);
let res; const stop = () => w.t > 1000 + 200;
res = await c.run(stop); assert.equal(res, 'stopped'); assert.ok(w.calls.length >= 4 && w.calls.length <= 7, 'po minúte jeden pokus, nie stále: ' + w.calls.length);
assert.ok(!c.healthy(), 'po skončení slučky kanál nič neberie');
// stránka neodpovedá / iná adresa -> nové načítanie stránky
w = world(() => { throw new Error('x'); }, {chance_rps: 1}); w.plan.wanted.tipsport = ids; c = new ChanceCollector(w.d);
c.failStreak = -100; assert.equal(await c.run(() => false), 'page'); assert.equal(c.pageFail, 8);
// nastavenie: strop 1/s, vlastné miesto a interval
c = new ChanceCollector(world(ok, {chance_rps: 9, chance_from: 0, chance_goal_sec: 10}).d);
assert.equal(c.rate, 1); assert.equal(c.from, 0); assert.equal(c.goal, 60);

console.log('chance: všetky testy prešli ✅');

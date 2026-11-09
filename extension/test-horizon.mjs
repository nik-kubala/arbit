// node extension/test-horizon.mjs – žiadny Chrome, server ani stávkovky.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import vm from 'node:vm';
const source = await fs.readFile(new URL('./inject.js', import.meta.url), 'utf8');
let now = 1_000_000;
const calls = [];
const fixtures = [{ id: 'near', startDatetime: now + 2 * 3600e3, kind: 'PREMATCH' },
  ...Array.from({length:25}, (_, i) => ({id:'far'+i,startDatetime:now + 72 * 3600e3,kind:'PREMATCH'})),
  {id:'beyond',startDatetime:now + 8 * 86400e3,kind:'PREMATCH'}];
const window = {
  fetch: async (url) => {
    calls.push(url);
    const data = url.includes('/sport/ufo:sprt:00/') ? {fixtures} : {};
    return {ok:true,status:200,json:async()=>data,clone:()=>({text:async()=>JSON.stringify(data)})};
  },
  addEventListener:()=>{},postMessage:()=>{},WebSocket:class {},
};
vm.runInNewContext(source.replace(/\}\)\(\);\s*$/, `
  window.test={roundFortuna,wake,CFG,setWanted:ids=>WANTED=ids};
})();`), {window,URL,location:{hostname:'tipsport.sk',origin:'https://tipsport.sk',href:'https://tipsport.sk/'},
  XMLHttpRequest:class {open(){}send(){}},
  Date:class extends Date {static now(){return now;}},
  localStorage:{getItem:()=>null,setItem:()=>{}},setInterval:()=>{},setTimeout:()=>{},
});
const h=window.test;h.CFG.rps=10;h.setWanted(['near','far0']);
async function drive(task) {
  let done=false;task.finally(()=>done=true);
  for(let i=0;i<2000&&!done;i++){now+=100;h.wake();for(let k=0;k<50;k++)await Promise.resolve();}
  assert.ok(done);await task;
}
await drive(h.roundFortuna());
const first=calls.slice();
assert.equal(h.CFG.fortunaHours,168);
assert.equal(h.CFG.hours,32,'horizont ostatných stávkoviek sa nemení');
const overviews=first.filter(u=>u.includes('/markets/overview'));
assert.equal(overviews.length,2);
assert.equal(new URL(overviews[0]).searchParams.get('fixtureIds'),'near','blízke hlavné kurzy majú prednosť');
assert.ok(new URL(overviews[1]).searchParams.get('fixtureIds').includes('far24'));
assert.ok(!first.some(u=>u.includes('beyond')));
assert.equal(first.filter(u=>u.includes('/fixture/far')).length,20,'najviac 20 vzdialených detailov za kolo');
assert.equal(first.filter(u=>u.includes('/fixture/near/')).length,1,'nezdvojovať blízky wanted detail');
await drive(h.roundFortuna());
assert.equal(calls.filter(u=>u.includes('/fixture/far')).length,25,'ďalšie kolo spracuje zvyšok');
assert.equal(calls.filter(u=>u.includes('/markets/overview')&&new URL(u).searchParams.get('fixtureIds').includes('far')).length,1);
console.log('OK: Fortuna 7 dní, 32 h pre ostatné zdroje, priorita blízkych, vzdialené dávky 20 a obnova 5 min.');

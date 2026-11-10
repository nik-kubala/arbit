// node extension/test-hybrid.mjs – bez siete a živého Chrome.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import vm from 'node:vm';
const source=await fs.readFile(new URL('./inject.js',import.meta.url),'utf8');
let now=1_000_000;const calls=[],listeners=[];
const fixture=(id,h)=>({id,startDatetime:1_000_000+h*3600e3,kind:'PREMATCH'});
const window={fetch:async url=>{calls.push(url);const d=url.includes('/sport/ufo:sprt:00/')
 ?{fixtures:[fixture('fresh',2),fixture('stale',3),fixture('missing',72)]}:{};
 return {ok:true,status:200,json:async()=>d,clone:()=>({text:async()=>JSON.stringify(d)})};},
 addEventListener:(t,fn)=>{if(t==='message')listeners.push(fn);},postMessage:()=>{},WebSocket:class {}};
vm.runInNewContext(source.replace(/\}\)\(\);\s*$/,`window.test={roundFortuna,wake,CFG,needsChrome,setWanted:ids=>WANTED=ids};})();`),{
 window,URL,location:{hostname:'ifortuna.sk',origin:'https://ifortuna.sk',href:'https://ifortuna.sk/'},
 XMLHttpRequest:class {open(){}send(){}},Date:class extends Date{static now(){return now;}},
 localStorage:{getItem:()=>null,setItem:()=>{}},setInterval:()=>{},setTimeout:()=>{},
});
const h=window.test;h.CFG.rps=10;h.CFG.collect=false;h.setWanted(['fresh','stale','missing']);
function message(data){for(const fn of listeners)fn({source:window,data});}
async function drive(task){let done=false;task.finally(()=>done=true);for(let i=0;i<1000&&!done;i++){
 now+=100;h.wake();for(let k=0;k<60;k++)await Promise.resolve();}assert.ok(done);await task;}
message({__surebetHybrid:{enabled:true,fortuna_fresh:['fresh']}});
assert.equal(h.needsChrome('fresh'),false);
await drive(h.roundFortuna());
const priceCalls=calls.filter(u=>u.includes('/markets'));
assert.ok(priceCalls.length>0);
assert.ok(priceCalls.every(u=>!u.includes('fresh')),'čerstvé PS zápasy nemajú ďalšie cenové requesty');
assert.ok(priceCalls.some(u=>u.includes('stale')));
assert.ok(priceCalls.some(u=>u.includes('missing')),'chýbajúci vzdialený zápas sa zbiera');
now+=31000;h.wake();for(let i=0;i<60;i++)await Promise.resolve();
assert.equal(h.needsChrome('fresh'),true,'po výpadku serverového plánu sa obnoví bežný zber');
message({__surebetHybrid:{enabled:false}});
assert.equal(h.needsChrome('fresh'),true);
console.log('OK: Chrome zbiera staré/chýbajúce zápasy, čerstvé PS vynechá, pri starom pláne obnoví zber.');

// 10. 11.: DOXXbet je na PulseScore – hybrid platí aj pre kartu doxxbet.sk (podľa doxxbet_fresh, nie fortuna_fresh).
{
  const ls=[];const w={fetch:async()=>({ok:true,status:200,json:async()=>({}),clone:()=>({text:async()=>'{}'})}),
    addEventListener:(t,fn)=>{if(t==='message')ls.push(fn);},postMessage:()=>{},WebSocket:class {}};
  vm.runInNewContext(source.replace(/\}\)\(\);\s*$/,`window.test={needsChrome};})();`),{
    window:w,URL,location:{hostname:'www.doxxbet.sk',origin:'https://www.doxxbet.sk',href:'https://www.doxxbet.sk/'},
    XMLHttpRequest:class {open(){}send(){}},Date:class extends Date{static now(){return now;}},
    localStorage:{getItem:()=>null,setItem:()=>{}},setInterval:()=>{},setTimeout:()=>{}});
  for(const fn of ls)fn({source:w,data:{__surebetHybrid:{enabled:true,fortuna_fresh:['f1'],doxxbet_fresh:['d1']}}});
  assert.equal(w.test.needsChrome('d1'),false,'čerstvý DOXXbet z PulseScore sa z Chrome nesťahuje');
  assert.equal(w.test.needsChrome('f1'),true,'Fortuna ID nemá ovplyvniť DOXXbet');
  assert.equal(w.test.needsChrome('d2'),true);
  console.log('OK: hybrid aj pre DOXXbet.');
}

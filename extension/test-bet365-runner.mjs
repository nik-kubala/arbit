import fs from 'node:fs';import vm from 'node:vm';import assert from 'node:assert/strict';
const box={module:{exports:{}}};vm.runInNewContext(fs.readFileSync(new URL('./bet365-runner.js',import.meta.url),'utf8'),box);
const {Runner,nameKey,route,fresh,matchesRoute}=box.module.exports;
let now=1000,collect=true,tab=null,created=0,reloaded=0,navigated=[];
const t={event_id:'123',home:'FC Botosani',away:'Otelul Galati',home_key:'botosani',away_key:'galati otelul',date_label:'9 nov 19:00',start:2000,priority:0,markets:['h2h','ah_-0.5'],url:'https://evil.test'};
let p={at:now,bet365:{enabled:true,version:2,targets:[t,{...t,event_id:'124',priority:1}]}};
const api={storage:{local:{get:async()=>({collect})},session:{get:async()=>({}),set:async()=>{}}},
 windows:{create:async ({url})=>{created++;tab={id:7,url,status:'complete'};return {tabs:[tab]};}},
 tabs:{get:async()=>{if(!tab)throw Error('closed');return {...tab};},update:async(id,{url})=>{assert.equal(id,7);tab.url=url;navigated.push(url);},reload:async()=>{reloaded++;}}};
const r=new Runner(api,()=>p,()=>now);await r.restore();await r.start();assert.equal(created,1);assert.equal(r.s.phase,'main');
assert.equal(tab.url,'https://www.365365104.com/#/AC/B1/C1/D8/E123/F3/I1/','URL cieľa sa nikdy nepreberá zo serverového textu');
const sender=()=>({tab:{id:7,url:tab.url}});
const page=()=>({generation:r.s.generation,data:{event_id:r.s.target.event_id,home:t.home,away:t.away,date_label:t.date_label,markets:[{key:r.s.phase==='main'?'h2h':'ah_-0.5'}]}});
now=1004;p.at=now;await r.page(page(),{tab:{id:8,url:tab.url}});await r.tick();assert.equal(r.s.phase,'main','cudzia karta nerozhoduje o postupe');
await r.page({...page(),generation:999},sender());await r.tick();assert.equal(r.s.phase,'main');
await r.page({...page(),data:{...page().data,home:'Other Team'}},sender());assert.equal(r.s.matched,false);
await r.page(page(),sender());await r.tick();assert.equal(r.s.phase,'asian');assert.equal(reloaded,0,'reload nesmie predbehnúť commit novej adresy');
const pendingAsianUrl=tab.url;tab.url=route(t,'main');await r.tick();assert.equal(r.s.active,true,'Chrome môže po update ešte vracať starú adresu');assert.equal(reloaded,0);tab.url=pendingAsianUrl;
await r.tick();assert.equal(reloaded,1);
now=1008;p.at=now;await r.page(page(),sender());await r.tick();assert.equal(r.s.target.event_id,'124');assert.equal(r.s.done,1);assert.equal(created,1,'stále iba jedna vlastná karta');
p.at=900;const n=navigated.length;await r.tick();assert.equal(navigated.length,n,'starý plán nedovolí navigáciu');
p.at=now;collect=false;await r.tick();assert.equal(r.s.active,false);
collect=true;await r.start();tab.url='https://example.org/';now+=6;p.at=now;await r.tick();assert.equal(r.s.active,false,'ručná navigácia zastaví automat');assert.equal(tab.url,'https://example.org/');
tab=null;await r.start();assert.equal(created,2);await r.page({...page(),blocked:true},sender());assert.equal(r.s.active,false,'CAPTCHA/blokácia zastaví automat');
tab=null;await r.start();tab=null;await r.tick();assert.equal(r.s.active,false,'zatvorenie karty zastaví automat');
assert.equal(nameKey('FC Botoșani'),'botosani');assert.notEqual(nameKey('Botosani U21'),nameKey('Botosani'));
assert.equal(fresh({at:now+3,bet365:p.bet365},now),false);
assert.equal(matchesRoute(route(t,'asian')+'P31752/H1/',route(t,'asian')),true);
assert.equal(matchesRoute('https://evil.test/'+route(t,'asian'),route(t,'asian')),false);
console.log('OK Bet365 automat: jedna vlastná karta, hlavné → AH → ďalší zápas, generácia/zdroj/tímy, čerstvý plán, Stop, ručný zásah, blokácia a zatvorenie.');

tab=null;await r.start();const unavailableId=r.s.target.event_id;await r.page({...page(),unavailable:true},sender());
now+=4;p.at=now;await r.tick();assert.equal(r.s.active,true);assert.notEqual(r.s.target.event_id,unavailableId);assert.equal(r.s.skipped,1);
console.log('OK Bet365: explicitne ukončený zápas sa vynechá; blokácia sa neobchádza.');

await r.stop();tab={id:7,url:'https://www.365365104.com/#/HO/',status:'complete'};
const windowsBeforeAdoption=created;await r.useTab(7);assert.equal(created,windowsBeforeAdoption);assert.equal(r.s.tabId,7);assert.equal(r.s.active,true);
await r.stop();tab.url='https://evil.test/';await assert.rejects(()=>r.useTab(7));assert.equal(tab.url,'https://evil.test/');
console.log('OK Bet365: výslovne vybraná existujúca karta bez nového okna; iný web sa odmietne.');

await r.stop();tab={id:7,url:'https://www.365365104.com/#/HO/',status:'complete'};await r.useTab(7);await r.tick();
await r.page({...page(),data:null,hidden:true},sender());now+=45;p.at=now;await r.tick();
assert.equal(r.s.active,true,'skrytá karta nesmie vypršať ako nenačítaný detail');
assert.match(r.s.reason,/skrytá/);
await r.page(page(),sender());assert.equal(r.s.hidden,false);now+=4;p.at=now;await r.tick();
assert.equal(r.s.active,true);assert.equal(r.s.phase,'asian','zobrazenie karty obnoví automat');
console.log('OK Bet365 viditeľnosť: skrytá karta čaká bez vypršania, po zobrazení pokračuje.');

// Nový service worker obnoví tú istú reláciu bez nového okna a bez starého plánu.
let persisted={},journal=[];
const resumeApi={...api,storage:{session:{get:async()=>structuredClone(persisted),set:async v=>{persisted=structuredClone(v);}},
 local:{get:async k=>k==='bet365Trace'?{bet365Trace:journal}:{collect:true},set:async v=>{journal=structuredClone(v.bet365Trace);}}}};
now=5000;p={at:now,bet365:{enabled:true,version:2,targets:[{...t,start:6000}]}};
tab={id:7,url:'https://www.365365104.com/#/HO/',status:'complete'};
const original=new Runner(resumeApi,()=>p,()=>now);await original.restore();await original.useTab(7);
original.s.done=12;await original.save();const beforeWakeCreated=created,beforeWakeNav=navigated.length;
let wakePlan={at:0};const woke=new Runner(resumeApi,()=>wakePlan,()=>now);await woke.restore();
assert.equal(woke.s.active,true);assert.equal(woke.s.done,12);assert.equal(created,beforeWakeCreated);
await woke.tick();assert.equal(navigated.length,beforeWakeNav,'bez čerstvého plánu sa po prebudení nenaviguje');
wakePlan=p;await woke.tick();assert.equal(woke.s.active,true);
await woke.stop('Stránka žiada overenie alebo blokuje prístup; skontroluj kartu');
const blockedWake=new Runner(resumeApi,()=>p,()=>now);await blockedWake.restore();assert.equal(blockedWake.s.active,false,'blokácia sa prebudením neobnoví');
assert.match(blockedWake.s.reason,/overenie/);
persisted.bet365Runner.active=true;tab.url='https://example.test/';
const changedWake=new Runner(resumeApi,()=>p,()=>now);await changedWake.restore();assert.equal(changedWake.s.active,false);
assert.equal(created,beforeWakeCreated);assert(!JSON.stringify(journal).includes('https://'),'denník nemá URL ani token');
assert(journal.some(r=>r.reason.includes('uspaní')));assert(journal.some(r=>r.reason.includes('overenie')));
console.log('OK Bet365 životnosť: obnova relácie, čerstvý plán, počty zachované, Stop/blokácia/ručná zmena bez automatického obnovenia, bezpečný denník.');

// Výpadok plánu (server meškal ~2 min) nesmie po návrate plánu spôsobiť okamžitý STOP „Detail sa nenačítal“.
{
  let pn=8000,pp={at:pn,bet365:{enabled:true,version:2,targets:[{...t,start:9000}]}};let rl=0;
  tab={id:7,url:'https://www.365365104.com/#/HO/',status:'complete'};
  const pa={...api,tabs:{...api.tabs,reload:async()=>{rl++;}}};
  const pr=new Runner(pa,()=>pp,()=>pn);await pr.restore();await pr.useTab(7);await pr.tick();assert.equal(rl,1,'po navigácii reload');
  const ps=()=>({tab:{id:7,url:tab.url}});
  pn+=2;pp.at=pn;await pr.tick();
  pn+=120;await pr.tick();assert.equal(pr.s.active,true);assert.match(pr.s.reason,/plán/);
  pp.at=pn;await pr.tick();assert.equal(pr.s.active,true,'návrat plánu po 2 min nesmie zastaviť automat');
  pn+=5;pp.at=pn;await pr.tick();assert.equal(pr.s.active,true,'nový 20 s limit začína až po návrate plánu');
  await pr.page({generation:pr.s.generation,data:{event_id:'123',home:t.home,away:t.away,date_label:t.date_label,markets:[{key:'h2h'}]}},ps());
  pn+=4;pp.at=pn;await pr.tick();assert.equal(pr.s.active,true);assert.equal(pr.s.phase,'asian','po výpadku plánu pokračuje hlavné → AH');
  console.log('OK Bet365 výpadok plánu: čakanie nezožiera 20 s limit stránky, po návrate plánu pokračuje.');

  // Nenačítaný detail: najprv jeden reload, až potom STOP (žiadne nekonečné retry).
  await pr.tick();const rlBefore=rl;pn+=1;pp.at=pn;
  pn+=20;pp.at=pn;await pr.tick();assert.equal(pr.s.active,true,'prvé nenačítanie = jeden reload');assert.match(pr.s.reason,/ešte raz/);
  await pr.tick();assert.equal(rl,rlBefore+1);
  pn+=20;pp.at=pn;await pr.tick();assert.equal(pr.s.active,false,'druhé nenačítanie zastaví');assert.match(pr.s.reason,/ani po opakovanom/);
  assert.equal(rl,rlBefore+1,'najviac jeden opakovaný reload');
  console.log('OK Bet365 nenačítaný detail: jeden reload, potom STOP.');
}

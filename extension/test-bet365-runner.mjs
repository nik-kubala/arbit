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
await r.page({...page(),data:{...page().data,home:'Other Team',away:'Third Club',date_label:'9 nov 21:00'}},sender());assert.equal(r.s.matched,false,'iné mená aj iný čas = iný zápas');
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
console.log('OK Bet365: explicitne ukončený zápas sa vynechá; blokácia zastaví automat.');

await r.stop();tab={id:7,url:'https://www.365365104.com/#/HO/',status:'complete'};
const windowsBeforeAdoption=created;await r.useTab(7);assert.equal(created,windowsBeforeAdoption);assert.equal(r.s.tabId,7);assert.equal(r.s.active,true);
await r.stop();tab.url='https://evil.test/';await assert.rejects(()=>r.useTab(7));assert.equal(tab.url,'https://evil.test/');
console.log('OK Bet365: výslovne vybraná existujúca karta bez nového okna; iný web sa odmietne.');

await r.stop();tab={id:7,url:'https://www.365365104.com/#/HO/',status:'complete'};await r.useTab(7);await r.tick();
await r.page({...page(),data:null,hidden:true},sender());now+=5;p.at=now;await r.tick();
assert.equal(r.s.active,true,'skryté okno: čaká sa najviac 10 s');
assert.match(r.s.reason,/skryté/);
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
  pn+=20;pp.at=pn;await pr.tick();assert.equal(pr.s.active,true,'druhé nenačítanie = vynechať cieľ, nie STOP');assert.ok(!pr.s.pauseUntil,'jedno zlyhanie nie je pauza');assert.equal(pr.s.fails,1);
  assert.equal(rl,rlBefore+1,'najviac jeden opakovaný reload');
  await pr.pause('Test');assert.ok(!pr.s.pauseUntil);await pr.pause('Test');assert.ok(pr.s.pauseUntil>pn,'tri zlyhania po sebe = pauza 5 min');assert.match(pr.s.reason,/5 min \(pokus 1\/6\)/);
  const skBefore=pr.s.skipped;pn+=100;pp.at=pn;await pr.tick();assert.ok(pr.s.pauseUntil>pn,'počas pauzy sa nič nedeje');
  pn+=205;pp.at=pn;await pr.tick();assert.equal(pr.s.pauseUntil,0,'po 5 min pokračuje ďalším cieľom');assert.equal(pr.s.skipped,skBefore+1);
  for(let i=2;i<=6;i++){pr.s.fails=2;await pr.pause('Test');assert.equal(pr.s.active,true);pr.s.pauseUntil=0;}
  pr.s.fails=2;await pr.pause('Test');assert.equal(pr.s.active,false,'po 6 pauzách po sebe STOP');assert.match(pr.s.reason,/6 pokusoch/);
  console.log('OK Bet365 nenačítaný detail: jeden reload, potom STOP.');
}

// Zoznamy zápasov (1/X/2): striedanie s detailmi, adresa iba z čísel, nedostupný zoznam automat nezastaví.
{
  box.URL=URL;const {listRoute,listKey,listOk}=box.module.exports;
  assert.equal(listRoute('J17',2002),'https://www.365365104.com/#/AC/B1/C1/D1002/G40/J17/Q1/F%5E2002/');
  assert.equal(listRoute('E114288831',2002),'https://www.365365104.com/#/AC/B1/C1/D1002/E114288831/G40/');
  assert.equal(listKey('https://www.365365104.com/#/AC/B1/C1/D1002/G40/J17/I1/Q1/F^2002/'),'J17','variant adresy po kliknutí na stránke');
  assert.equal(listKey('https://evil.test/#/AC/B1/C1/D1002/G40/J17/Q1/F%5E2002/'),null);
  assert.equal(listKey('https://www.365365104.com/#/AC/B1/C1/D8/E123/F3/I1/'),null,'detail nie je zoznam');
  for(const bad of ['J','X1','J1/../','E12a',null,17])assert.equal(listOk(bad),false);
  let ln=20000,nav=[],rl=0;tab={id:7,url:'https://www.365365104.com/#/HO/',status:'complete'};
  const lt={...t,start:ln+5000,markets:['h2h']};
  let lp={at:ln,bet365:{enabled:true,version:2,targets:[lt],lists:['J99','J1','zle','J1'],list_period:2002,list_sec:120}};
  const la={...api,tabs:{get:async()=>({...tab}),update:async(id,{url})=>{tab.url=url;nav.push(url);},reload:async()=>{rl++;}}};
  const lr=new Runner(la,()=>lp,()=>ln);await lr.restore();await lr.useTab(7);
  assert.equal(lr.s.phase,'list','prvý ide zoznam');assert.equal(tab.url,listRoute('J99',2002));assert.equal(lr.lists().join(),'J99,J1');
  const ls=()=>({tab:{id:7,url:tab.url}});const step=async(sec=1)=>{ln+=sec;lp.at=ln;await lr.tick();};
  await step();assert.equal(rl,1,'po navigácii skutočný reload');
  await lr.page({generation:lr.s.generation,list:{id:'J99',rows:9,pending:3}},ls());await step(5);
  assert.equal(lr.s.target.list,'J99','kým sa rozbaľujú ligy, čaká');
  await lr.page({generation:lr.s.generation,list:{id:'J1',rows:9,pending:0}},ls());assert.equal(lr.s.readyAt,0,'cudzí zoznam sa neráta');
  await lr.page({generation:lr.s.generation,list:{id:'J99',rows:30,pending:0}},ls());await step(1);
  assert.equal(lr.s.target.list,'J99','2 s na odoslanie');await step(2);
  assert.equal(lr.s.phase,'main','po zozname ide detail');assert.equal(lr.s.target.event_id,'123');assert.equal(lr.s.done,1);
  await step();await lr.page({generation:lr.s.generation,data:{event_id:'123',home:t.home,away:t.away,date_label:t.date_label,markets:[{key:'h2h'}]}},ls());
  await step(4);assert.equal(lr.s.target.list,'J1','po detaile ďalší zoznam');
  await step();await lr.page({generation:lr.s.generation,list:{id:'J1',rows:0,pending:0},unavailable:true},ls());
  await step(4);assert.equal(lr.s.active,true,'nedostupný zoznam automat nezastaví');assert.equal(lr.s.lists_failed,1);
  assert.equal(lr.s.target,null,'všetko navštívené, čaká na ďalšie kolo');assert.match(lr.s.reason,/kolo/);
  await step(121);assert.equal(lr.s.target.event_id,'123','po zozname je na rade detail');
  await step();await lr.page({generation:lr.s.generation,data:{event_id:'123',home:t.home,away:t.away,date_label:t.date_label,markets:[{key:'h2h'}]}},ls());
  await step(4);assert.equal(lr.s.target.list,'J99','po list_sec znova najstarší zoznam');
  await step();await lr.page({generation:lr.s.generation,list:{id:'J99',rows:0,pending:0},blocked:true},ls());
  assert.equal(lr.s.active,false,'blokácia zastaví aj pri zozname');
  // tab s adresou zoznamu, ktorú stránka sama doplnila o I1, nie je „ručná zmena“
  tab={id:7,url:'https://www.365365104.com/#/HO/',status:'complete'};lp.bet365.targets=[];await lr.useTab(7);await step();
  tab.url='https://www.365365104.com/#/AC/B1/C1/D1002/G40/J99/I1/Q1/F^2002/';await step(6);assert.equal(lr.s.active,true);
  tab.url='https://www.365365104.com/#/AC/B1/C1/D1002/G40/J5/Q1/F%5E2002/';await step(6);assert.equal(lr.s.active,false,'iný zoznam = ručná zmena');
  // bez zoznamov v pláne (starý server) sa správanie nemení
  lp={at:ln,bet365:{enabled:true,version:2,targets:[]}};tab={id:7,url:'https://www.365365104.com/#/HO/',status:'complete'};
  const old=new Runner(la,()=>lp,()=>ln);await old.restore();await old.useTab(7);assert.equal(old.s.target,null);assert.match(old.s.reason,/žiadne ciele/);
  console.log('OK Bet365 zoznamy: striedanie zoznam/detail, čakanie na rozbalenie, nedostupný sa vynechá, blokácia zastaví, adresa len z čísel.');
}

// Automatický štart: otvorená karta Bet365 + zapnutý zber + čerstvý plán = automat sa spustí sám; po ručnom Stop nie.
{
  let an=5000,atab={id:21,url:'https://www.365365104.com/#/HO/',status:'complete'},acreated=0;
  const ap={at:an,bet365:{enabled:true,version:2,targets:[{...t,start:an+3600}]}};
  const aapi={storage:{local:{get:async()=>({collect:true})},session:{get:async()=>({}),set:async()=>{}}},
    windows:{create:async()=>{acreated++;return {tabs:[atab]};}},
    tabs:{get:async id=>{if(!atab||id!==atab.id)throw Error('closed');return {...atab};},query:async()=>atab?[{...atab}]:[],update:async(id,{url})=>{atab.url=url;},reload:async()=>{}}};
  const ar=new Runner(aapi,()=>ap,()=>an);await ar.restore();
  await ar.tick();assert.equal(ar.s.active,true,'spustí sa sám na otvorenej karte Bet365');assert.equal(ar.s.tabId,21);assert.equal(acreated,0,'nové okno neotvára');
  await ar.stop();an+=60;ap.at=an;await ar.tick();assert.equal(ar.s.active,false,'po ručnom Stop sa sám nespustí');
  await ar.start();atab=null;an+=1;ap.at=an;await ar.tick();assert.equal(ar.s.active,false);
  atab={id:22,url:'https://www.365365104.com/#/HO/',status:'complete'};an+=20;ap.at=an;await ar.tick();assert.equal(ar.s.active,true,'po zatvorení karty prevezme novú kartu Bet365');assert.equal(ar.s.tabId,22);
  console.log('OK Bet365 automatický štart: sám sa spustí a prevezme novú kartu, po ručnom Stop nie.');
}

// Prebudená karta: automat pripojí chrome.debugger a zapne emuláciu zobrazenej stránky (detaily aj v minimalizovanom okne).
{
  let kn=9000;const ktab={id:31,url:'https://www.365365104.com/#/HO/',status:'complete'};const cmds=[];let attached=0;
  const kp={at:kn,bet365:{enabled:true,version:2,targets:[{...t,start:kn+3600}]}};
  const kapi={storage:{local:{get:async()=>({collect:true})},session:{get:async()=>({}),set:async()=>{}}},windows:{create:async()=>{throw Error('nie')}},
    tabs:{get:async()=>({...ktab}),query:async()=>[{...ktab}],update:async(id,{url})=>{ktab.url=url;},reload:async()=>{}},
    debugger:{attach:async()=>{attached++;},sendCommand:async(_,m,p)=>{cmds.push(m+(p&&p.enabled?':on':''));},onDetach:{addListener:()=>{}}}};
  const kr=new Runner(kapi,()=>kp,()=>kn);await kr.restore();await kr.tick();
  assert.equal(kr.s.active,true);assert.equal(attached,1);assert.ok(cmds.includes('Emulation.setFocusEmulationEnabled:on'));
  await kr.navigate();assert.equal(attached,1,'pripája sa raz na kartu');
  console.log('OK Bet365 prebudená karta: emulácia zobrazenej stránky cez debugger, jedno pripojenie.');
}

// Overenie tipu: zápas z plan.bet365.verify ide hneď, pred bežnými cieľmi, a len raz na žiadosť.
{
  let vn=20000;const vtab={id:41,url:'https://www.365365104.com/#/HO/',status:'complete'};
  const base={...t,start:vn+7200};
  const vp={at:vn,bet365:{enabled:true,version:2,targets:[{...base,event_id:'500'},{...base,event_id:'501'}]}};
  const vapi={storage:{local:{get:async()=>({collect:true})},session:{get:async()=>({}),set:async()=>{}}},windows:{create:async()=>{throw Error('nie')}},
    tabs:{get:async()=>({...vtab}),query:async()=>[{...vtab}],update:async(id,{url})=>{vtab.url=url;},reload:async()=>{}}};
  const vr=new Runner(vapi,()=>vp,()=>vn);await vr.restore();await vr.tick();
  assert.equal(vr.s.target.event_id,'500');
  vp.bet365.verify=[{...base,event_id:'777',markets:['h2h'],priority:-1,verify_at:vn}];vn+=1;vp.at=vn;
  await vr.tick();assert.equal(vr.s.target.event_id,'777','overenie tipu preruší bežný cieľ');assert.equal(vr.s.phase,'main');
  assert.ok(vtab.url.includes('/E777/'));
  vr.s.waitReload=false;await vr.page({generation:vr.s.generation,data:{event_id:'777',home:t.home,away:t.away,date_label:t.date_label,markets:[{key:'h2h'}]}},{tab:{id:41,url:vtab.url}});
  vn+=3;vp.at=vn;await vr.tick();assert.notEqual(vr.s.target.event_id,'777','po prečítaní pokračuje bežnými cieľmi');
  vn+=5;vp.at=vn;await vr.tick();assert.notEqual(vr.s.target?.event_id,'777','tá istá žiadosť sa neopakuje');
  vp.bet365.verify[0].verify_at=vn;vn+=1;vp.at=vn;await vr.tick();assert.equal(vr.s.target.event_id,'777','nová žiadosť = nová návšteva');
  console.log('OK Bet365 overenie tipu: prednostný cieľ, raz na žiadosť.');
}
{
  const {route}=box.module.exports;
  assert.equal(route({event_id:'204377106',sport:'tennis',comp:'21182270'},'main'),'https://www.365365104.com/#/AC/B13/C21182270/D8/E204377106/F8/I0/');
  assert.equal(route({event_id:'27206517',sport:'volleyball',comp:'21181839'},'main'),'https://www.365365104.com/#/AC/B91/C21181839/D19/E27206517/F19/');
  assert.ok(route({event_id:'5',sport:'tennis',comp:'x/../y'},'main').includes('/B1/C1/'),'neplatné číslo súťaže sa do adresy nedostane');
  assert.equal(matchesRoute('https://www.365365104.com/#/AC/B13/C21182270/D8/E204377106/F8/I0/P32950/','https://www.365365104.com/#/AC/B13/C21182270/D8/E204377106/F8/I0/'),true);
  console.log('OK Bet365 tenis: adresa detailu len z čísel.');
}
{
  const {listRoute,listKey,listOk}=box.module.exports;
  if(listRoute){
    assert.equal(listRoute('T21183510',2002),'https://www.365365104.com/#/AC/B13/C1/D1002/E21183510/F1/G83/');
    assert.equal(listKey('https://www.365365104.com/#/AC/B13/C1/D1002/E21183510/F1/G83/'),'T21183510');
    assert.equal(listKey('https://www.365365104.com/#/AC/B13/C1/D1002/G83/J101/Q1/F%5E24/'),null);
    assert.equal(listOk('T12'),true);assert.equal(listOk('T1/2'),false);
    console.log('OK Bet365 tenis: adresa zoznamu okruhu.');
  }
}

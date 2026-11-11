// Izolovaný test logiky nad štruktúrou overeného DOM. Žiadne skutočné stávkovky.
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
const sample=JSON.parse(fs.readFileSync(new URL('../surebet/fixtures/bet365-dom-football.json',import.meta.url)));
const sandbox={module:{exports:{}},URL};vm.runInNewContext(fs.readFileSync(new URL('./bet365-dom.js',import.meta.url),'utf8'),sandbox);
const {read,enabled}=sandbox.module.exports;
assert.equal(enabled({bet365:{enabled:true},at:990},1000,true),true);
for(const plan of [{bet365:{enabled:true}},{bet365:{enabled:true},at:900},
 {bet365:{enabled:true},at:1100},{bet365:{enabled:false},at:990}])assert.equal(enabled(plan,1000,true),false);
assert.equal(enabled({bet365:{enabled:true},at:990},1000,false),false);
function node(text='',one={},many={},disabled=false){return {textContent:text,querySelector:s=>one[s]||null,
 querySelectorAll:s=>many[s]||[],matches:()=>disabled};}
const t=s=>node(s),d=sample.data,vals=d.markets[0].outcomes,goals=d.markets[1].outcomes;
const cells=[d.home,'Remíza',d.away].map((n,i)=>node('',{'.rgl-c1e976':t(n),'.rgl-4a5de5':t(String([vals.home,vals.draw,vals.away][i]))}));
const h2h=node('',{'.rrb-e638':t('Konečný výsledok')},{'.rrb-b0':cells});
const cols=['Nad','Pod'].map((n,i)=>node('',{'.rgl-9de85c':t(n)},{'.rgl-43895c':[node('',{'.rgl-4a5de5':t(String([goals.over,goals.under][i]))})]}));
const total=node('',{'.rrb-e638':t('Góly - nad/pod')},{'.rrd-5d, .rrd-d09':[t('2.5')],'.rgl-0230d9':cols});
const main=node('',{'.mrb-713450':t(d.home+' v '+d.away),'.mrb-383c54':t(d.date_label)},{'.rrb-48':[h2h,total]});
const doc={querySelector:s=>s==='[role="main"]'?main:null,visibilityState:'visible',defaultView:{navigator:{onLine:true}}};
const previous=new Map();let result=read(doc,sample.url,1000,previous);
assert.deepEqual(JSON.parse(JSON.stringify(result.markets.map(m=>m.outcomes))),d.markets.map(m=>m.outcomes));
assert.equal(read(doc,sample.url,1050,previous).markets[0].observed_at,1000);
assert.equal(read(doc,sample.url,1121,previous).markets.length,0,'nezmenený DOM sa neomladí');
cells[0].querySelector('.rgl-4a5de5').textContent='1.40';result=read(doc,sample.url,1130,previous);
assert.equal(result.markets.length,1,'iný trh sa cenovou zmenou neomladí');
assert.equal(result.markets[0].observed_at,1130);assert.equal(result.markets[0].outcomes.home,1.4);
const good=cells[0].querySelector('.rgl-4a5de5').textContent;
for(const price of ['', 'NaN','Infinity','0','1']){cells[0].querySelector('.rgl-4a5de5').textContent=price;assert.equal(read(doc,sample.url,1135,previous).markets.length,0);}
cells[0].querySelector('.rgl-4a5de5').textContent=good;cells[0].matches=()=>true;
assert.equal(read(doc,sample.url,1136,previous).markets.length,0,'zamknutý výber sa nepoužije');cells[0].matches=()=>false;
assert.equal(read(doc,sample.url.replace('/AC/','/IP/'),1140,previous),null);
assert.equal(read(doc,sample.url.replace('365365104.com','365365104.com.evil.test'),1140,previous),null);
doc.visibilityState='hidden';assert.ok(read(doc,sample.url,1140,previous),'prekryté okno sa číta (stránku načítal automat)');doc.visibilityState='visible';
doc.defaultView.navigator.onLine=false;assert.equal(read(doc,sample.url,1140,previous),null);
doc.defaultView.navigator.onLine=true;
const titleNode=main.querySelector('.mrb-713450'),oldTitle=titleNode.textContent;
titleNode.textContent='Other Team v Different Team';
assert.equal(read(doc,sample.url,1140,new Map()).markets.length,0,'staré góly pri novom nadpise sa nepriradia');
titleNode.textContent=oldTitle;
console.log('OK Bet365 DOM: reálne ceny, celý trh, samostatný vek, bez omladzovania, odmietnutie live/hidden/offline/invalid/locked.');

// Reálna vzorka: Mushuc Runa – Delfin, hlavná delená a alternatívne polovičné čiary.
const ah=JSON.parse(fs.readFileSync(new URL('../surebet/fixtures/bet365-dom-handicap.json',import.meta.url)));
const ahNames=ah.title.split(' v ');
function ahDocument(raw){
 const cards=raw.markets.map(m=>node('',{'.rrb-e638':t(m.name)},{'.rgl-0230d9':m.columns.map(c=>node('',{'.rgl-9de85c':t(c.team)},
 {'.rgl-43895c':c.cells.map(p=>node('',{'.rgl-5e581e':t(p.line),'.rgl-4a5de5':t(p.price)}, {},p.disabled))}))}));
 const root=node('',{'.mrb-713450':t(raw.title),'.mrb-383c54':t(raw.date)},{'.rrb-48':cards});
 return {querySelector:()=>root,visibilityState:'visible',defaultView:{navigator:{onLine:true}}};
}
const canonical=r=>JSON.parse(JSON.stringify(r));
const ahPrevious=new Map();const ahFirst=read(ahDocument(ah),ah.url,1000,ahPrevious);
assert.deepEqual(canonical(ahFirst.markets.map(m=>[m.key,m.outcomes])),[
 ['ah_-2.5',{home:6.4,away:1.115}],['ah_-1.5',{home:3,away:1.375}],
 ['ah_-0.5',{home:1.675,away:2.15}],['ah_+0.5',{home:1.16,away:5.25}]]);
assert.equal(read(ahDocument(ah),ah.url,1121,ahPrevious).markets.length,0);
let altered=structuredClone(ah);altered.markets[1].columns.reverse();
altered.markets[1].columns[0].cells.reverse();
assert.deepEqual(canonical(read(ahDocument(altered),ah.url,1000).markets),canonical(ahFirst.markets),'poradie stĺpcov a riadkov nemení znamienko');
altered=structuredClone(ah);altered.markets[1].columns[1].cells.find(c=>c.line==='+0.5').line='+7.5';
assert(!read(ahDocument(altered),ah.url,1000).markets.some(m=>m.key==='ah_-0.5'),'musí existovať presný opačný handicap');
altered=structuredClone(ah);altered.markets[1].columns[1].cells.find(c=>c.line==='+0.5').disabled=true;
assert(!read(ahDocument(altered),ah.url,1000).markets.some(m=>m.key==='ah_-0.5'),'pozastavená strana vyradí celý pár');
altered=structuredClone(ah);altered.markets[1].name='Alternatívne stávky - 1. polčas - Ázijský hendikep';
assert.equal(read(ahDocument(altered),ah.url,1000).markets.length,0);
altered=structuredClone(ah);altered.markets[1].columns[0].cells.push({...altered.markets[1].columns[0].cells[0]});
assert.equal(read(ahDocument(altered),ah.url,1000).markets.length,0,'duplicitná čiara je nejednoznačná');
altered=structuredClone(ah);altered.markets[0].columns.forEach((c,i)=>c.cells=[{...altered.markets[1].columns[i].cells.find(c=>c.line===(i?'+0.5':'-0.5'))}]);
assert.equal(read(ahDocument(altered),ah.url,1000).markets.length,4,'zhodný hlavný a alternatívny pár iba raz');
altered.markets[0].columns[0].cells[0].price='9.99';assert.equal(read(ahDocument(altered),ah.url,1000),null,'rozdielna cena tej istej čiary sa nemieša');
console.log('OK Bet365 handicap: 4 reálne páry, opačné čiary, prehodené stĺpce/riadky, delené/celé/polčas/locked/duplicity odmietnuté.');

const {refreshDue}=sandbox.module.exports;
const verified=[d.event_id,d.home,d.away,d.date_label].join('|');
const freshData={...d,event_id:d.event_id||'202804392'};
const verifiedFresh=[freshData.event_id,freshData.home,freshData.away,freshData.date_label].join('|');
assert.equal(refreshDue(freshData,verifiedFresh,1000,1089),false);
assert.equal(refreshDue(freshData,verifiedFresh,1000,1090),true);
assert.equal(refreshDue({...freshData,markets:[]},verifiedFresh,1000,1300),true,'návrat k viditeľnému detailu obnoví aj expirovaný trh');
assert.equal(refreshDue(null,verifiedFresh,1000,1300),false,'blokovaná/offline/skrytá stránka sa neobnovuje');
assert.equal(refreshDue(freshData,'',1000,1300),false,'neoverený detail sa neobnovuje');
assert.equal(refreshDue({...freshData,event_id:'999'},verifiedFresh,1000,1300),false,'nový detail potrebuje vlastné overenie');
console.log('OK Bet365 refresh: 90 s, skrytá/blokovaná/neoverená stránka bez obnovy, zmena zápasu bez preneseného overenia.');

// Celý content-script: skutočný reload sa vyvolá až po všetkých prevádzkových bránach.
let runtimeNow=1000, runtimeCollect=true, runtimePlan=true, reloads=0, runtimeTick;
const uploads=[];
const runtimeSandbox={URL,Map,Set,Date:{now:()=>runtimeNow*1000},
 document:{...doc,querySelectorAll:()=>[]},location:{href:sample.url,reload:()=>reloads++},
 chrome:{storage:{local:{get:async()=>({collect:runtimeCollect})}},runtime:{sendMessage:async m=>{
   if(m.type==='wanted')return {at:runtimeNow,bet365:{enabled:runtimePlan}};
   uploads.push(m);return undefined;
 }}},setInterval:fn=>{runtimeTick=fn;}};
vm.runInNewContext(fs.readFileSync(new URL('./bet365-dom.js',import.meta.url),'utf8'),runtimeSandbox);
await new Promise(r=>setTimeout(r,0));
assert.equal(uploads.length,1);
runtimeNow=1089;await runtimeTick();assert.equal(reloads,0);
runtimeNow=1090;runtimeCollect=false;await runtimeTick();assert.equal(reloads,0);
runtimeCollect=true;runtimePlan=false;await runtimeTick();assert.equal(reloads,0);
runtimePlan=true;runtimeSandbox.document.visibilityState='hidden';await runtimeTick();assert.equal(reloads,0);
runtimeSandbox.document.visibilityState='visible';await runtimeTick();assert.equal(reloads,1);
await runtimeTick();assert.equal(reloads,1,'jeden pokus o reload, nie slučka pri pomalom načítaní');
assert.equal(uploads[0].data.markets[0].observed_at,1000,'čas sa nemení bez nového dokumentu');
console.log('OK Bet365 runtime: collect/plán/viditeľnosť, jediný reload po 90 s, starý DOM bez omladenia.');

const {blockedPage}=sandbox.module.exports;
assert.equal(blockedPage('Táto stránka je chránená reCAPTCHA a vzťahujú sa na ňu Podmienky spoločnosti Google.'),false);
assert.equal(blockedPage(''),false);
for(const text of ['Access denied','Too many requests','Verify you are human','Complete the CAPTCHA','Prístup bol odmietnutý']) assert.equal(blockedPage(text),true);
console.log('OK Bet365 challenge: právna pätička nie je blokácia; explicitná výzva/odmietnutie zastaví zber.');

assert.equal(sandbox.module.exports.unavailablePage('Ľutujeme, ale táto stránka už nie je k dispozícii. Stávkovanie bolo ukončené alebo pozastavené.'),true);
assert.equal(sandbox.module.exports.unavailablePage('Access denied'),false);

h2h.querySelector('.rrb-e638').textContent='Full Time Result';
cells[1].querySelector('.rgl-c1e976').textContent='Draw';
total.querySelector('.rrb-e638').textContent='Goals Over/Under';
cols[0].querySelector('.rgl-9de85c').textContent='Over';cols[1].querySelector('.rgl-9de85c').textContent='Under';
assert.equal(read(doc,sample.url,1500,new Map()).markets.length,2);
console.log('OK Bet365 EN: Full Time Result/Draw a Goals Over/Under s overenou čiarou.');

// 9.11.2026: skutočný nový detail Partick – Inverness používa delenú hlavičku.
const splitMain=node('',{'.mrb-625d96 .mrb-0f39a5':t(d.date_label)},
 {'.mrb-7b3bbb .mrb-c101f4':[t(d.home),t(d.away)],'.rrb-48':[h2h,total]});
const splitDoc={...doc,querySelector:s=>s==='[role="main"]'?splitMain:null};
assert.equal(read(splitDoc,sample.url,1600,new Map()).markets.length,2);
assert.equal(read(splitDoc,sample.url,1600,new Map()).home,d.home);
const badSplit=node('',{'.mrb-625d96 .mrb-0f39a5':t(d.date_label)},
 {'.mrb-7b3bbb .mrb-c101f4':[t('Other Team'),t(d.away)],'.rrb-48':[h2h,total]});
assert.equal(read({...splitDoc,querySelector:()=>badSplit},sample.url,1600,new Map()).markets.length,0,'iná hlavička neprijme staré trhy');
const ambiguous=node('',{'.mrb-713450':t(d.home+' v '+d.away),'.mrb-383c54':t(d.date_label)},
 {'.mrb-7b3bbb .mrb-c101f4':[t('Other'),t(d.away)],'.rrb-48':[h2h,total]});
assert.equal(read({...splitDoc,querySelector:()=>ambiguous},sample.url,1600,new Map()),null,'dve rozdielne hlavičky sa odmietnu');
console.log('OK Bet365 delená hlavička: mená/dátum, iné a nejednoznačné tímy odmietnuté.');

const closed=node('',{'.rrb-e638':t('Full Time Result'),'.pgu-0ab524':{style:{height:'0px'}}},{'.rrb-b0':cells});
const closedMain=node('',{'.mrb-713450':t(d.home+' v '+d.away),'.mrb-383c54':t(d.date_label)},{'.rrb-48':[closed]});
assert.equal(read({...doc,querySelector:()=>closedMain},sample.url,1700,new Map()).markets.length,0,'zavretý trh neobnoví skryté ceny');
let expanded=0;
const skeleton=node('',{'.rrb-e638':{textContent:'Alternatívne stávky - Ázijský hendikep',click:()=>expanded++},
 '.pgu-0ab524':{style:{height:'0px'}},'.rgl-0230d9':node()});
const expansionSandbox={...runtimeSandbox,document:{...doc,querySelectorAll:()=>[skeleton]},location:{href:sample.url,reload:()=>{}},
 chrome:{storage:{local:{get:async()=>({collect:true})}},runtime:{sendMessage:async m=>m.type==='wanted'?{at:runtimeNow,bet365:{enabled:true}}:undefined}},setInterval:()=>{}};
vm.runInNewContext(fs.readFileSync(new URL('./bet365-dom.js',import.meta.url),'utf8'),expansionSandbox);
await new Promise(r=>setTimeout(r,0));assert.equal(expanded,1,'zavretá kostra stĺpcov nesmie brániť otvoreniu AH');
console.log('OK Bet365 AH: zavreté staré ceny odmietnuté, prázdna kostra sa otvorí.');

let backgroundTick;const tickUploads=[];
const tickSandbox={...runtimeSandbox,document:{...doc,querySelectorAll:()=>[]},location:{href:sample.url,reload:()=>{}},
 chrome:{storage:{local:{get:async()=>({collect:true})}},runtime:{onMessage:{addListener:fn=>backgroundTick=fn},
 sendMessage:async m=>m.type==='wanted'?{at:runtimeNow,bet365:{enabled:true}}:tickUploads.push(m)}},setInterval:()=>{}};
vm.runInNewContext(fs.readFileSync(new URL('./bet365-dom.js',import.meta.url),'utf8'),tickSandbox);
await new Promise(r=>setTimeout(r,0));assert.equal(typeof backgroundTick,'function');
const oldPrice=cells[0].querySelector('.rgl-4a5de5').textContent;cells[0].querySelector('.rgl-4a5de5').textContent='1.51';
backgroundTick({type:'tick'});await new Promise(r=>setTimeout(r,0));assert.equal(tickUploads.length,2,'tik pozadia číta ceny aj bez intervalu stránky');
cells[0].querySelector('.rgl-4a5de5').textContent=oldPrice;
console.log('OK Bet365 tik pozadia: zachytenie funguje aj pri pozastavenom intervale stránky.');

// Zoznam zápasov (prehľad regiónu / stránka ligy): iba 1/X/2, bez klikania.
{
  const {listId,readList}=sandbox.module.exports;
  const J='https://www.365365104.com/#/AC/B1/C1/D1002/G40/J17/Q1/F%5E2002/';
  assert.equal(listId(J),'J17');assert.equal(listId(J.replace('%5E','^').replace('J17/','J17/I1/')),'J17');
  assert.equal(listId('https://www.365365104.com/#/AC/B1/C1/D1002/E114288831/G40/'),'E114288831');
  assert.equal(listId(sample.url),null,'detail zápasu nie je zoznam');
  assert.equal(listId('https://evil.test/#/AC/B1/C1/D1002/G40/J17/Q1/F%5E2002/'),null);
  // 11. 11. 2026: ten istý zoznam pre iný trh (kód G): góly 981, obidva skórujú 10150, dvojitá šanca 10114; neznámy kód sa nečíta
  const {listMarket}=sandbox.module.exports;
  assert.equal(listId('https://www.365365104.com/#/AC/B1/C1/D1002/G981/J17/Q1/F%5E2002/'),'J17');
  assert.equal(listMarket('https://www.365365104.com/#/AC/B1/C1/D1002/G981/J17/Q1/F%5E2002/'),'totals');
  assert.equal(listMarket(J),'h2h');assert.equal(listMarket('https://www.365365104.com/#/AC/B1/C1/D1002/E114288831/G10114/'),'dc');
  assert.equal(listId('https://www.365365104.com/#/AC/B1/C1/D1002/G999/J17/Q1/F%5E2002/'),null,'neznámy trh sa nečíta');
  const el=(one={},many={},txt='')=>({textContent:txt,querySelector:s=>one[s]||null,querySelectorAll:s=>many[s]||[]});
  const tx=s=>el({}, {}, s);
  const cell=(p,off=false)=>el(off?{'[aria-disabled="true"], [disabled]':tx(''),'.rgl-4a5de5':tx(p)}:{'.rgl-4a5de5':tx(p)});
  const row=(time,h,a,prices,off=false)=>el({},{'.ycl-e1bd80':[tx(h),tx(a)],'.ycl-324e57':[tx(time)],'.rrc-c':prices.map((p,i)=>cell(p,off&&i===0))});
  const group=(name,labels,rows)=>el({'.rrc-650':tx(name),...(rows.length?{'.rrc-5':rows[0]}:{})},{'.rrc-f87':labels.map(tx)});
  const r1=row('Ut 18:45','ASV 13 Vienna','Hellas Kagran',['2.55','4.50','2.00']),r2=row('Str 15:00','SC Weiz','SV Lafnitz',['1.83','4.10','3.10']);
  const live=row("67'",'Live A','Live B',['1.5','3.5','6.0']),susp=row('Ut 20:00','Susp A','Susp B',['1.5','3.5','6.0'],true);
  const bad=row('Ut 20:00','Bad A','Bad B',['1.5','','6.0']),other=row('Ut 21:00','Goal A','Goal B',['1.9','1.9','5.0']);
  const g1=group('Austria Amateur Cup',['1','X','2'],[r1]),g2=group('Zbalená liga',['1','X','2'],[]),g3=group('Iný trh',['Over','Under','x'],[other]);
  const order=[g1,r1,r2,live,susp,bad,g2,g3,other];
  const root=el({},{'.rrc-b3, .rrc-232, .rrc-5':order});
  const ldoc={querySelector:s=>s==='[role="main"]'?root:null,visibilityState:'visible',defaultView:{navigator:{onLine:true}}};
  const prev=new Map();let L=readList(ldoc,J,1000,prev);
  assert.equal(L.schema,'bet365-list-v1');assert.equal(L.list,'J17');assert.equal(L.groups,3);assert.equal(L.closed,1);
  assert.equal(L.rows.length,2,'LIVE, pozastavený, neúplný a riadok iného trhu sa vynechajú');
  assert.equal(JSON.stringify(L.rows[0]),JSON.stringify({g:0,league:'Austria Amateur Cup',home:'ASV 13 Vienna',away:'Hellas Kagran',date_label:'',time_label:'Ut 18:45',outcomes:{home:2.55,draw:4.5,away:2},observed_at:1000}));
  assert.equal(readList(ldoc,J,1100,prev).rows[0].observed_at,1000,'nezmenená cena sa neomladí');
  r1.querySelectorAll('.rrc-c')[0].querySelector('.rgl-4a5de5').textContent='2.60';L=readList(ldoc,J,1200,prev);
  assert.equal(L.rows[0].observed_at,1200);assert.equal(L.rows[0].outcomes.home,2.6);assert.equal(L.rows[1].observed_at,1000);
  // stránka jednej ligy: riadok s dátumom namiesto nadpisu ligy
  const E='https://www.365365104.com/#/AC/B1/C1/D1002/E114288831/G40/';
  const dh=el({'.ycl-0b89c4':tx('Ut 10 nov')},{'.ycl-98b2fc':['1','X','2'].map(tx)}),e1=row('19:00','CD Anaitasuna','CD Alaves',['29.00','13.00','1.04']);
  const eroot=el({'header':tx('Španielsko - Copa del Rey')},{'.rrc-b3, .rrc-232, .rrc-5':[dh,e1]});
  const edoc={...ldoc,querySelector:s=>s==='[role="main"]'?eroot:null};
  const EL=readList(edoc,E,1000,new Map());
  assert.equal(EL.rows.length,1);assert.equal(EL.rows[0].date_label,'Ut 10 nov');assert.equal(EL.rows[0].league,'Španielsko - Copa del Rey');assert.equal(EL.rows[0].outcomes.away,1.04);
  assert.equal(readList({...ldoc,visibilityState:'hidden'},J,1000,new Map()).rows.length,2,'prekryté okno sa číta');
  assert.equal(readList(ldoc,sample.url,1000,new Map()),null);
  console.log('OK Bet365 zoznam: 1/X/2 z prehľadu regiónu aj stránky ligy; LIVE, pozastavené, iný trh a cudzia doména odmietnuté; čas pozorovania sa neomladzuje.');
}

// Tenis: detail zápasu – iba víťaz zápasu (prvá karta s dvoma bunkami pomenovanými ako hráči).
{
  const {readTennis,read:readSoccer}=sandbox.module.exports;
  const U='https://www.365365104.com/#/AC/B13/C21182270/D8/E204377106/F8/I0/P32950/';
  const tx=s=>({textContent:s});
  const cell=(label,price,off=false)=>({querySelector:s=>s==='.rgl-c1e976'?tx(label):s==='.rgl-4a5de5'?tx(price):null,matches:()=>off});
  const card=(cells)=>({querySelector:()=>null,querySelectorAll:s=>s==='.rgl-43895c'?cells:[]});
  const mk=(cards,title='Elina Svitolina vs Karolina Muchova')=>({querySelector:s=>s==='.mrb-713450'?tx(title):s==='.mrb-383c54'?tx('11 nov 21:00'):null,querySelectorAll:s=>s==='.rrb-48'?cards:[]});
  const doc=r=>({querySelector:s=>s==='[role="main"]'?r:null,visibilityState:'visible',defaultView:{navigator:{onLine:true}}});
  const win=card([cell('Elina Svitolina','2.30'),cell('Karolina Muchova','1.61')]);
  const hcp=card([cell('Elina Svitolina +1.5','1.83'),cell('Karolina Muchova -1.5','1.83')]);
  const T=readTennis(doc(mk([hcp,win])),U,1000,new Map());
  assert.equal(JSON.stringify(T),JSON.stringify({schema:'bet365-dom-v1',event_id:'204377106',sport:'tennis',home:'Elina Svitolina',away:'Karolina Muchova',date_label:'11 nov 21:00',markets:[{key:'h2h',outcomes:{home:2.3,away:1.61},observed_at:1000}]}));
  assert.equal(readTennis(doc(mk([hcp])),U,1000,new Map()).markets.length,0,'handicap nie je víťaz zápasu');
  assert.equal(readTennis(doc(mk([card([cell('Elina Svitolina','2.30',true),cell('Karolina Muchova','1.61')])])),U,1000,new Map()).markets.length,0,'pozastavený kurz sa nečíta');
  assert.equal(readTennis(doc(mk([win])),'https://www.365365104.com/#/AC/B1/C1/D8/E204377106/F3/I1/',1000,new Map()),null,'futbalová adresa nie je tenis');
  assert.equal(readSoccer(doc(mk([win])),U,1000,new Map()),null,'futbalový čítač tenis nečíta');
  console.log('OK Bet365 tenis: víťaz zápasu z detailu, handicap/pozastavené/iná adresa odmietnuté.');
}

// Volejbal: karta „Game Lines“ – stĺpec popisov + stĺpec každého tímu; víťaz = prvá bunka bez čiary.
{
  const {readTennis}=sandbox.module.exports;
  const U='https://www.365365104.com/#/AC/B91/C21181839/D19/E27206517/F19/';
  const tx=s=>({textContent:s});
  const cell=(price,line=null,off=false)=>({querySelector:s=>s==='.rgl-4a5de5'?tx(price):s==='.rgl-5e581e'?(line?tx(line):null):null,matches:()=>off});
  const col=(head,cells)=>({querySelector:s=>s==='.rgl-9de85c'?(head?tx(head):null):s==='.rgl-43895c'?(cells[0]||null):null});
  const card=cols=>({querySelector:()=>null,querySelectorAll:s=>s==='.rgl-0230d9'?cols:[]});
  const mk=cards=>({querySelector:s=>s==='.mrb-713450'?tx('Hyundai Hillstate (W) vs GS Caltex (W)'):s==='.mrb-383c54'?tx('11 nov 11:00'):null,querySelectorAll:s=>s==='.rrb-48'?cards:[]});
  const doc=r=>({querySelector:s=>s==='[role="main"]'?r:null,visibilityState:'hidden',defaultView:{navigator:{onLine:true}}});
  const lines=card([col('',[]),col('Hyundai Hillstate (W)',[cell('1.66'),cell('1.83','-1.5')]),col('GS Caltex (W)',[cell('2.10'),cell('1.83','+1.5')])]);
  const other=card([col('',[]),col('Over',[cell('1.83','180.5')]),col('Under',[cell('1.83','180.5')])]);
  const V=readTennis(doc(mk([other,lines])),U,1000,new Map());
  assert.equal(JSON.stringify(V),JSON.stringify({schema:'bet365-dom-v1',event_id:'27206517',sport:'volleyball',home:'Hyundai Hillstate (W)',away:'GS Caltex (W)',date_label:'11 nov 11:00',markets:[{key:'h2h',outcomes:{home:1.66,away:2.1},observed_at:1000}]}));
  const noWin=card([col('',[]),col('Hyundai Hillstate (W)',[cell('1.83','-1.5')]),col('GS Caltex (W)',[cell('1.83','+1.5')])]);
  assert.equal(readTennis(doc(mk([noWin])),U,1000,new Map()).markets.length,0,'prvý riadok s čiarou nie je víťaz');
  const off=card([col('',[]),col('Hyundai Hillstate (W)',[cell('1.66',null,true)]),col('GS Caltex (W)',[cell('2.10')])]);
  assert.equal(readTennis(doc(mk([off])),U,1000,new Map()).markets.length,0,'pozastavený kurz sa nečíta');
  const swap=card([col('',[]),col('GS Caltex (W)',[cell('2.10')]),col('Hyundai Hillstate (W)',[cell('1.66')])]);
  assert.equal(readTennis(doc(mk([swap])),U,1000,new Map()).markets.length,0,'stĺpce v inom poradí než nadpis sa nečítajú');
  console.log('OK Bet365 volejbal: víťaz zápasu z karty Game Lines; čiara, pozastavené a iné stĺpce odmietnuté.');
}
{
  // Tenisový zoznam okruhu: adresa -> T<číslo>; čítanie podľa štruktúry overené naživo 10. 11. 2026 (ITF muži: 175 riadkov).
  const {listId,readList}=sandbox.module.exports;
  const T='https://www.365365104.com/#/AC/B13/C1/D1002/E21183510/F1/G83/';
  assert.equal(listId(T),'T21183510');assert.equal(listId(T.replace('G83','G84')),null);assert.equal(listId(T.replace('B13','B1')),null);
  assert.equal(listId('https://www.365365104.com/#/AC/B13/C1/D1002/G83/J101/Q1/F%5E24/'),null,'prehľad okruhu ukazoval stále prvý turnaj – nepoužíva sa');
  // malý strom: skupina s hlavičkou (turnaj, 1, 2) a dvoma riadkami; jeden LIVE bez času
  const mkEl=(cls,txt,kids=[])=>{const e={cls,textContent:txt||kids.map(k=>k.textContent).join(''),children:kids,parentElement:null,
    querySelectorAll(sel){const out=[];const want=sel==='*'?null:sel.split(',').map(x=>x.trim().replace(/^\./,''));(function walk(n){for(const k of n.children){if(!want||want.includes(k.cls))out.push(k);walk(k);}})(e);return out;},
    querySelector(sel){if(/aria-disabled/.test(sel))return null;return e.querySelectorAll(sel)[0]||null;}};for(const k of kids)k.parentElement=e;return e;};
  const rw=(time,a,b,p1,p2)=>mkEl('row','',[mkEl('fx','',[...(time?[mkEl('ycl-324e57',time)]:[]),mkEl('ycl-e1bd80',a),mkEl('ycl-e1bd80',b)]),mkEl('c','',[mkEl('rgl-4a5de5',p1)]),mkEl('c','',[mkEl('rgl-4a5de5',p2)])]);
  const grp=mkEl('rrc-b9d','',[mkEl('hd','',[mkEl('nm','Str 11 nov - 1. kolo'),mkEl('l','1'),mkEl('l','2')]),mkEl('bd','',[rw('02:00','Yua Taka','Grigoriy Lomakin','1.61','2.20'),rw('','Live A','Live B','1.50','2.40'),rw('03:30','A One','B Two','1.01','15.00')])]);
  const root=mkEl('main','',[mkEl('header','M15 Kuala Lumpur'),mkEl('wrap','',[grp])]);
  const tdoc={querySelector:s=>s==='[role="main"]'?root:null,visibilityState:'hidden',defaultView:{navigator:{onLine:true}}};
  const L=readList(tdoc,T,5000,new Map());
  assert.equal(L.sport,'tennis');assert.equal(L.list,'T21183510');assert.equal(L.rows.length,2,'LIVE riadok bez času sa vynechá');
  assert.equal(JSON.stringify(L.rows[0]),JSON.stringify({g:0,league:'M15 Kuala Lumpur',home:'Yua Taka',away:'Grigoriy Lomakin',date_label:'Str 11 nov',time_label:'02:00',outcomes:{home:1.61,away:2.2},observed_at:5000}));
  // dva dni v jednom bloku (M15 Antalya naživo): druhý deň musí dostať svoj dátum
  const hd=(t)=>mkEl('hd','',[mkEl('nm',t),mkEl('l','1'),mkEl('l','2')]);
  const blk=mkEl('blk','',[hd('Str 11 nov - 1. kolo'),rw('07:30','Alessio Basile','Jannik Maute','2.00','1.72'),hd('Štv 12 nov - 2. kolo'),rw('08:00','Ali Yazdani','Jonas Gundacker','1.57','2.25')]);
  const root2=mkEl('main','',[mkEl('header','M15 Antalya'),mkEl('wrap','',[blk])]);
  let n=0;(function num(e){e._n=n++;e.compareDocumentPosition=o=>o._n>e._n?4:2;for(const k of e.children)num(k);})(root2);
  const L2=readList({...tdoc,querySelector:s=>s==='[role="main"]'?root2:null},T,5000,new Map());
  assert.equal(JSON.stringify(L2.rows.map(r=>[r.league,r.date_label,r.time_label,r.home])),JSON.stringify([['M15 Antalya','Str 11 nov','07:30','Alessio Basile'],['M15 Antalya','Štv 12 nov','08:00','Ali Yazdani']]));
  console.log('OK Bet365 tenis: stránka turnaja – víťaz zápasu, turnaj z hlavičky, dátum zo skupiny, dva dni v jednom bloku, LIVE vynechaný.');
}

// Starý zoznam po prepnutí adresy: rovnaké riadky pod iným ID zoznamu sa nečítajú.
{
  const {staleList,listKeyOf}=sandbox.module.exports;
  const A={rows:[{home:'A',away:'B',time_label:'10:00'},{home:'C',away:'D',time_label:'11:00'}]},B={rows:[{home:'E',away:'F',time_label:'10:00'}]};
  const seen={id:'T101',key:listKeyOf(A)};
  assert.equal(staleList(seen,'T102',A),true,'tie isté riadky pod iným zoznamom = stará stránka');
  assert.equal(staleList(seen,'T101',A),false,'ten istý zoznam sa číta ďalej');
  assert.equal(staleList(seen,'T102',B),false,'nové riadky sa čítajú');
  assert.equal(staleList({id:'',key:''},'T102',A),false,'prvý zoznam po načítaní stránky sa číta');
  assert.equal(staleList(seen,'T102',{rows:[]}),false);
  console.log('OK Bet365 zoznam: riadky predošlého zoznamu sa po prepnutí adresy nečítajú.');
}

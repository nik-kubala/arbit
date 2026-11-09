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
doc.visibilityState='hidden';assert.equal(read(doc,sample.url,1140,previous),null);doc.visibilityState='visible';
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

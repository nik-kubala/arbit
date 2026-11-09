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
const total=node('',{'.rrb-e638':t('Góly - nad/pod')},{'.rrd-5d':[t('2.5')],'.rgl-0230d9':cols});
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

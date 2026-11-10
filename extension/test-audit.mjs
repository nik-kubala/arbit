// node extension/test-audit.mjs – regresie času snímky, 403 a súbežných uploadov.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import vm from 'node:vm';
const read = name => fs.readFile(new URL(name,import.meta.url),'utf8');
const settle=async()=>{for(let i=0;i<80;i++)await Promise.resolve();};
let now=1_000_000;const captures=[],requests=[];
const window={fetch:async url=>{requests.push(url);return {ok:false,status:403,clone:()=>({text:async()=>''})};},
  addEventListener:()=>{},postMessage:m=>captures.push(m),WebSocket:class {}};
vm.runInNewContext((await read('./inject.js')).replace(/\}\)\(\);\s*$/,`window.test={send,getJ,wake,CFG,details};})();`),{
 window,URL,Date:class extends Date{static now(){return now;}},
 location:{hostname:'tipsport.sk',origin:'https://tipsport.sk',href:'https://tipsport.sk/'},
 XMLHttpRequest:class{open(){}send(){}},localStorage:{getItem:()=>null,setItem:()=>{}},setTimeout:()=>{},setInterval:()=>{},
});
window.test.send('https://www.tipsport.sk/rest/offer/v3/matches/123',null,'{"match":{}}');
assert.equal(captures[0].captured_at,1000);
window.test.CFG.rps=10;
const first=window.test.getJ('/first'),second=window.test.getJ('/second');
await settle();now+=2000;window.test.wake();await settle();await Promise.all([first,second]);
assert.equal(requests.length,1,'403 musí zastaviť aj request už čakajúci na tempo');
const seen=[];const ids=Array.from({length:61},(_,i)=>'id'+i);
await window.test.details(async id=>seen.push(id),ids);
assert.equal(seen.length,60);assert.ok(!seen.includes('id60'));
now+=31000;window.test.wake();await settle();
await window.test.details(async id=>seen.push(id),ids);
assert.ok(seen.includes('id60'),'zápas za prvými 60 nesmie navždy hladovať');

// Most content.js zachová pôvodný čas (nevymení ho za čas preposlania).
let contentListener;const forwarded=[];
const contentListeners=[];const contentWindow={addEventListener:(type,fn)=>{if(type==='message')contentListeners.push(fn);},postMessage:()=>{}};
vm.runInNewContext(await read('./content.js'),{window:contentWindow,
 chrome:{runtime:{sendMessage:m=>forwarded.push(m),onMessage:{addListener:()=>{}}},
  storage:{onChanged:{addListener:()=>{}},local:{get:async()=>({})}}},
 document:{readyState:'complete',addEventListener:()=>{}},location:{hostname:'tipsport.sk'},setTimeout:()=>{},setInterval:()=>{},
});
contentListeners.forEach(fn=>fn({source:contentWindow,data:captures[0]}));
assert.equal(forwarded.find(m=>m.type==='capture').captured_at,1000);

class Blob {constructor(parts){this.parts=parts;}stream(){return{pipeThrough:()=>this.parts};}}
class Response {constructor(parts){this.parts=parts;}async arrayBuffer(){return this.parts;}}
class CompressionStream {}
const uploads=[];let receive,getCalls=0,release;
const chrome={storage:{local:{get:async()=>({}),set:()=>{}}},tabs:{sendMessage:async()=>{},query:async()=>[]},
 runtime:{onMessage:{addListener:fn=>receive=fn},onInstalled:{addListener:()=>{}},getURL:x=>x}};
const bg=vm.createContext({chrome,Blob,Response,CompressionStream,setTimeout:()=>{},setInterval:()=>{},
 fetch:async(url,init)=>{if(url.endsWith('/api/ingest')){uploads.push(JSON.parse(init.body[0]));return{ok:true};}throw Error('no local assets');}});
chrome.storage.session={get:async()=>({}),set:async()=>{}};
bg.self=bg;
const runnerSource=await fs.readFile(new URL('./bet365-runner.js',import.meta.url),'utf8');
bg.importScripts=()=>vm.runInContext(runnerSource,bg);
vm.runInContext((await read('./background.js'))+'\nglobalThis.test={flush,queued:()=>queue.length};',bg);
await settle();
chrome.storage.local.get=()=>{getCalls++;return new Promise(r=>release=r);};
receive(forwarded.find(m=>m.type==='capture'),{},()=>{});
const flushing=bg.test.flush();await bg.test.flush();
assert.equal(getCalls,1,'zámok musí platiť pred await storage.get');
release({server:'https://scanner.test',token:'test'});await flushing;await settle(); // Tipsport capture spúšťa flush hneď (1.17)
assert.equal(uploads.length,1);
assert.equal(uploads[0].items[0].captured_at,1000);
assert.equal(bg.test.queued(),0);
chrome.storage.local.get=async()=>({}); // okamžitý flush Tipsportu bez servera nič neodošle
receive({type:'capture',url:'https://www.tipsport.sk/rest/offer/v3/matches/123',captured_at:1000,data:{}},{},()=>{});await settle();
chrome.storage.local.get=async()=>{throw Error('storage unavailable');};
await bg.test.flush();assert.equal(bg.test.queued(),1);
chrome.storage.local.get=async()=>({server:'https://scanner.test',token:'test'});
await bg.test.flush();assert.equal(bg.test.queued(),0,'chyba úložiska nesmie navždy zamknúť upload');
console.log('OK: čas snímky, zámok uploadu, zotavenie úložiska, stop po 403 a postup cez viac než 60 detailov.');

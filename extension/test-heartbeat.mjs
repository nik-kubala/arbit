import fs from 'node:fs';import vm from 'node:vm';import assert from 'node:assert/strict';
const posts=[];let cfg={},wakeAlarm,createdAlarm;
const chrome={alarms:{create:(n,o)=>{createdAlarm={n,o};},onAlarm:{addListener:fn=>wakeAlarm=fn}},storage:{local:{get:async()=>cfg,set:async()=>{}},session:{get:async()=>({}),set:async()=>{}}},
 tabs:{get:async()=>({id:7}),sendMessage:async()=>{},query:async()=>[]},
 runtime:{getManifest:()=>({version:'1.20.0'}),getURL:p=>p,onMessage:{addListener:()=>{}},onInstalled:{addListener:()=>{}}}};
const box=vm.createContext({chrome,setTimeout:()=>{},setInterval:()=>{},
 fetch:async(url,init)=>{if(url.endsWith('/api/extension-heartbeat')){posts.push(JSON.parse(init.body));return {ok:true};}throw Error('no network');}});
box.self=box;box.importScripts=()=>vm.runInContext(fs.readFileSync(new URL('./bet365-runner.js',import.meta.url),'utf8'),box);
vm.runInContext(fs.readFileSync(new URL('./background.js',import.meta.url),'utf8'),box);
for(let i=0;i<30;i++)await Promise.resolve();
cfg={server:'https://own-server.test',token:'test-only',collect:true};
vm.runInContext("stats.lastError='HTTP 403 never-send';wanted.probe={id:'test-probe'};bet365Runner.s={active:true,tabId:7,url:'never-send',reason:'Načítavam main',target:{home:'A',away:'B',event_id:'123'},done:2};",box);
await vm.runInContext('sendHeartbeat(true)',box);
assert.equal(posts.length,1);assert.equal(posts[0].version,'1.20.0');assert.equal(posts[0].runner.tab_open,true);
assert.equal(posts[0].upload_error,'HTTP 403');assert.equal(posts[0].probe_id,'test-probe');
assert(!JSON.stringify(posts[0]).includes('never-send'));assert(!JSON.stringify(posts[0]).includes('test-only'));
await vm.runInContext('sendHeartbeat()',box);assert.equal(posts.length,1,'pravidelné hlásenia sa obmedzujú');
await vm.runInContext('sendHeartbeat(true)',box);assert.equal(posts.length,2,'nový test môže dostať okamžitú odpoveď');
console.log('OK diagnostika: heartbeat a odpoveď na test; iba povolené metriky, žiadny token/URL/obsah fronty.');

assert.equal(createdAlarm.n,'surebet-health');assert.equal(createdAlarm.o.periodInMinutes,0.5);
vm.runInContext('bet365Runner.s.active=false',box);await wakeAlarm({name:'surebet-health'});assert.equal(posts.length,3);
assert(JSON.parse(fs.readFileSync(new URL('./manifest.json',import.meta.url))).permissions.includes('alarms'));
console.log('OK Chrome budík: registrácia a heartbeat po prebudení bez ladenia.');

import fs from 'node:fs';import vm from 'node:vm';import assert from 'node:assert/strict';
const elements=new Map();const el=id=>{if(!elements.has(id))elements.set(id,{value:'',children:[],append(x){this.children.push(x);}});return elements.get(id);};
const sent=[];const box={document:{getElementById:el,createElement:()=>({})},URL,setInterval:()=>{},
 chrome:{storage:{local:{get:async()=>({}),set:async()=>{}}},tabs:{query:async()=>[{id:133,url:'https://www.365365104.com/#/HO/'},{id:152,url:'https://www.365365104.com/#/AC/B1/C1/D8/E123/F3/I1/'}]},runtime:{sendMessage:async m=>{sent.push(m);return {state:{active:true}};}}}};
vm.runInNewContext(fs.readFileSync(new URL('./popup.js',import.meta.url),'utf8'),box);
for(let i=0;i<20;i++)await Promise.resolve();
const home=el('b365tabs').children.find(x=>x.textContent==='Použiť Bet365 #/HO/');assert(home);
sent.length=0;await home.onclick();assert.equal(sent[0].type,'bet365-use-tab');assert.equal(sent[0].tabId,133);
console.log('OK Bet365 popup: jednoznačné tlačidlo vyberie presnú existujúcu kartu #/HO/.');

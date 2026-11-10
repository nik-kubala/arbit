importScripts("bet365-runner.js");
// Zbiera zachytené odpovede a posiela ich dávkovo na server (/api/ingest). Voliteľne obnovuje
// otvorené karty stávkoviek (ako keby si stlačil F5), aby kurzy ostali čerstvé.
let queue = [];
const stats = { sent: 0, errors: 0, last: 0, lastError: "" };

// Zoznam zápasov, ku ktorým server chce detail (góly, handicap) – spoločné s Tipsportom/Bet365.
let wanted = { at: 0, wanted: {} };
const bet365Runner = new Bet365Runner(chrome, () => wanted);
const runnerRestored = bet365Runner.restore();
setInterval(() => bet365Runner.tick(), 1000);
async function loadWanted() {
  const { server, token } = await chrome.storage.local.get(["server", "token"]);
  if (!server || !token) return;
  try {
    const r = await fetch(server.replace(/\/$/, "") + "/api/ingest-wanted", { headers: { "X-Ingest-Token": token } });
    if (r.ok) { wanted = await r.json(); await sendHeartbeat(!!wanted.probe?.id && wanted.probe.id !== lastProbe); }
  } catch (e) {}
}
setInterval(loadWanted, 5000);   // 9. 11.: 20 -> 5 s (horúce zápasy blízko surebetu)
loadWanted();

// Karty stávkoviek dostávajú každých 100 ms "tik" – v karte na pozadí Chrome brzdí časovače, tiky z pozadia
// rozšírenia nie (a volania API zároveň držia pozadie rozšírenia nažive). Každých 15 s aj zoznam zápasov.
const tabs = new Set();
let tickN = 0;
setInterval(() => {
  tickN++;
  for (const id of tabs) {
    chrome.tabs.sendMessage(id, { type: "tick" }).catch(() => tabs.delete(id));
    if (tickN % 50 === 0) chrome.tabs.sendMessage(id, { type: "wanted", wanted: wanted.wanted, hot: wanted.hot || {},
      hybrid: Date.now() - wanted.at * 1000 < 30000 ? wanted.hybrid : { enabled: false } }).catch(() => {});
  }
}, 100);

// Overenie tipov: každú sekundu sa opýtať servera, či treba overiť zápas na Tipsporte -> karte tipsport.sk
const tipsportTabs = new Set();
async function pollVerify() {
  if (!tipsportTabs.size) return;
  const { server, token } = await chrome.storage.local.get(["server", "token"]);
  if (!server || !token) return;
  try {
    const r = await fetch(server.replace(/\/$/, "") + "/api/ingest-verify", { headers: { "X-Ingest-Token": token } });
    if (!r.ok) return;
    const j = await r.json();
    const ids = j.tipsport || [];
    if (!ids.length) return;
    const id = [...tipsportTabs][0];
    chrome.tabs.sendMessage(id, { type: "verify", ids }).catch(() => tipsportTabs.delete(id));
  } catch (e) {}
}
setInterval(pollVerify, 1000);

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (sender && sender.tab && sender.tab.id != null) {
    tabs.add(sender.tab.id);
    if (/tipsport\.sk/.test(sender.tab.url || "")) tipsportTabs.add(sender.tab.id);
  }
  if (msg?.type?.startsWith('bet365-')) {
    if (msg.type === 'bet365-page') { bet365Runner.page(msg, sender).then(() => reply({ok:true})); return true; }
    // Iba náš popup smie vytvoriť/zastaviť vlastnú kartu, nie obsah webu.
    if (sender.tab || sender.url !== chrome.runtime.getURL('popup.html')) return false;
    const action = msg.type === 'bet365-use-tab' ? (Number.isInteger(msg.tabId)?bet365Runner.useTab(msg.tabId):chrome.tabs.query({active:true,currentWindow:true}).then(ts=>{if(!ts.length)throw Error('Vyber kartu Bet365');return bet365Runner.useTab(ts[0].id);})) :
      msg.type === 'bet365-start' ? bet365Runner.start() :
      msg.type === 'bet365-stop' ? bet365Runner.stop() : Promise.resolve(bet365Runner.status());
    action.then(state => reply({state})).catch(e => reply({error:String(e.message||e)})); return true;
  }
  if (msg && msg.type === "hello") return false;
  if (msg && msg.type === "wanted") {
    reply({ ...wanted, bet365:{enabled:wanted.bet365?.enabled}, bet365_run:bet365Runner.visit(sender), hybrid: Date.now() - wanted.at * 1000 < 30000 ? wanted.hybrid : { enabled: false } }); return false;
  }
  if (msg && msg.type === "capture") {
    if(sender.tab?.id!=null && /\/__surebet_blocked$/.test(msg.url||"")){
      const id=sender.tab.id, until=Number(msg.data?.until)||Date.now()+30*60000;
      chrome.storage.session.get("refreshBlocks").then(({refreshBlocks={}})=>chrome.storage.session.set({refreshBlocks:{...refreshBlocks,[id]:until}}));
    }
    queue.push(msg.ws ? { ws: 1, url: msg.url, data: msg.data } :
      { url: msg.url, body: msg.body, data: msg.data, captured_at: msg.captured_at });
    if (queue.length > 600) queue = queue.slice(-600);
    // Tipsport overuje tip pred odoslaním: nečakať na ďalšiu dávku.
    if (/tipsport\.sk\/rest\/offer\/v3\/matches\//.test(msg.url || "")) flush();
  }
});

let flushing = false;
async function flush() {
  if (!queue.length || flushing) return;
  flushing = true;
  let server, token;
  try {
    ({ server, token } = await chrome.storage.local.get(["server", "token"]));
  } catch (e) { flushing = false; return; }
  if (!server || !token) { flushing = false; return; }
  // dávka do ~8 MB (DOXX zoznamy majú ~3,7 MB, limit servera 25 MB)
  const parts = [], items = [];
  let size = 0;
  while (queue.length && items.length < 30) {
    const txt = JSON.stringify(queue[0]);
    if (items.length && size + txt.length > 20e6) break;
    items.push(queue.shift()); parts.push(txt); size += txt.length;
  }
  try {
    // gzip: JSON sa zmenší ~10× (upload z domáceho internetu je úzke miesto)
    const raw = '{"items":[' + parts.join(",") + "]}";
    const gz = await new Response(new Blob([raw]).stream().pipeThrough(new CompressionStream("gzip"))).arrayBuffer();
    const r = await fetch(server.replace(/\/$/, "") + "/api/ingest", {
      method: "POST", headers: { "Content-Type": "application/json", "X-Ingest-Token": token, "X-Gzip": "1" },
      body: gz,
    });
    if (r.status === 413) throw Object.assign(new Error("HTTP 413 – príliš veľké, zahodené"), { drop: true });
    if (!r.ok) throw new Error("HTTP " + r.status);
    stats.sent += items.length; stats.last = Date.now(); stats.lastError = "";
  } catch (e) {
    stats.errors += 1; stats.lastError = String(e.message || e);
    if (!e.drop) queue = items.concat(queue).slice(-600);   // výpadok servera (napr. aktualizácia) – skúsiť znova
  }
  flushing = false;
  chrome.storage.local.set({ stats });
}
setInterval(flush, 250);  // krátke dávky: najviac 250 ms čakania pred uploadom

// Budík funguje aj po uspatí service workera; obnovujeme len neaktívne zberačové karty.
let refreshBusy=false;
async function refreshCollectorTabs(){
  if(refreshBusy)return;
  refreshBusy=true;
  try{
    const {collect=true,reloadSec=5}=await chrome.storage.local.get(["collect","reloadSec"]);
    if(!collect)return;
    const wait=Math.max(Number(reloadSec)||5,900)*1000, now=Date.now();
    const {refreshAttempts={}}=await chrome.storage.session.get("refreshAttempts");
    const candidates=await chrome.tabs.query({url:["https://*.ifortuna.sk/*","https://*.nike.sk/*","https://*.doxxbet.sk/*","https://*.tipsport.sk/*"]});
    await chrome.storage.local.set({collectorHealth:{at:now,tabs:candidates.map(t=>({host:new URL(t.url).hostname,active:!!t.active,frozen:!!t.frozen,discarded:!!t.discarded}))}});
    for(const tab of candidates){
      tabs.add(tab.id);
      if(/tipsport\.sk$/.test(new URL(tab.url).hostname))tipsportTabs.add(tab.id);
      chrome.tabs.sendMessage(tab.id,{type:"tick"}).catch(()=>{});
      const cooldown=(tab.frozen||tab.discarded)?120000:wait;
      if(Number(reloadSec)===0||tab.active||tab.status==="loading"||now-(refreshAttempts[tab.id]||0)<cooldown)continue;
      let status;
      try{status=await Promise.race([chrome.tabs.sendMessage(tab.id,{type:"refresh-status"}),
        new Promise(resolve=>setTimeout(()=>resolve(null),2000))]);}catch(_){}
      // Neznáma živá karta môže zobrazovať odmietnutie alebo ručné overenie.
      let failedLoad=false;
      try{failedLoad=!status&&tab.title===new URL(tab.url).hostname;}catch(_){}
      // Chrome pri ERR_TIMED_OUT zobrazuje titulok presne v tvare hostname.
      // Iné neznáme živé stránky bez skriptu automaticky neobnovuj.
      if(!status&&!tab.discarded&&!tab.frozen&&!failedLoad)continue;
      if(status&&(status.focused||status.blocked||status.blockedUntil>now||!status.born||now-status.born<wait))continue;
      const {refreshBlocks={}}=await chrome.storage.session.get("refreshBlocks");
      if((refreshBlocks[tab.id]||0)>now)continue;
      refreshAttempts[tab.id]=now;
      await chrome.storage.session.set({refreshAttempts});
      try{await chrome.tabs.reload(tab.id);}catch(_){}
    }
  }finally{refreshBusy=false;}
}

// Samoaktualizácia: keď Claude nahrá do priečinka rozšírenia novú verziu, rozšírenie sa samo znovu načíta
// (nemusíš klikať ↻) a obnoví otvorené karty stávkoviek, aby bežala nová verzia.
const OWN_FILES = ["manifest.json", "inject.js", "content.js", "background.js", "popup.html", "popup.js", "bet365-dom.js", "bet365-runner.js"];
let ownSig = null;
async function checkSelfUpdate() {
  try {
    let sig = "";
    for (const f of OWN_FILES) sig += (await (await fetch(chrome.runtime.getURL(f), { cache: "no-store" })).text()).length + ":" ;
    const txt = await (await fetch(chrome.runtime.getURL("background.js"), { cache: "no-store" })).text();
    sig += txt.length + txt.slice(-200);
    if (ownSig === null) ownSig = sig;
    else if (sig !== ownSig) { await flush(); chrome.runtime.reload(); }
  } catch (e) {}
}
setInterval(checkSelfUpdate, 10000);
checkSelfUpdate();
chrome.runtime.onInstalled.addListener(async (d) => {
  if (d.reason !== "update") return;
  const tabs = await chrome.tabs.query({ url: ["https://*.ifortuna.sk/*", "https://*.nike.sk/*", "https://*.doxxbet.sk/*", "https://*.tipsport.sk/*"] });
  for (const t of tabs) chrome.tabs.reload(t.id);
});


// Stav pre vlastný server: iba počty, verzia a verejný zápas; žiadne tokeny, URL ani údaje účtu.
let heartbeatAt = 0, heartbeatBusy = false, lastProbe = '';
async function sendHeartbeat(force=false) {
  if (heartbeatBusy || (!force && Date.now()-heartbeatAt<9000)) return;
  heartbeatBusy=true;
  try {
    const {server,token,collect=true}=await chrome.storage.local.get(['server','token','collect']);
    if(!server||!token)return;
    const runner=bet365Runner.status();let tabOpen=false;
    if(runner.tabId!=null){try{await chrome.tabs.get(runner.tabId);tabOpen=true;}catch(_){}}
    const statusCode=/HTTP [1-5][0-9]{2}/.exec(stats.lastError||'');
    const payload={version:chrome.runtime.getManifest?.().version||'unknown',collect,queue:queue.length,
      upload_last:(stats.last||0)/1000,upload_errors:stats.errors,
      upload_error:statusCode?statusCode[0]:stats.lastError?'network':'',probe_id:wanted.probe?.id||'',
      runner:{active:runner.active,reason:runner.reason,phase:runner.phase,done:runner.done,skipped:runner.skipped,
        total:runner.total,tab_open:tabOpen,last_page_at:runner.last_page_at||0,target:runner.target}};
    const r=await fetch(server.replace(/\/$/,'')+'/api/extension-heartbeat',{method:'POST',
      headers:{'Content-Type':'application/json','X-Ingest-Token':token},body:JSON.stringify(payload)});
    if(r.ok){heartbeatAt=Date.now();lastProbe=wanted.probe?.id||'';}
  }catch(_){}finally{heartbeatBusy=false;}
}
setInterval(sendHeartbeat,10000);


// 10. 11. 2026: OSIRELÉ KARTY. Po obnovení rozšírenia (samoaktualizácia, tlačidlo ↻) starý skript v otvorenej karte
// stávkovky stratí spojenie s rozšírením – stránka ďalej sťahuje, ale dáta sa už neodošlú („Staršie dáta“ v paneli,
// kým kartu ručne neobnovíš). Kontrola vyššie takú kartu zámerne neobnovovala (karta bez odpovede = neznámy stav).
// Tu: karta zberača, ktorej skript neodpovedá, sa obnoví – najviac raz za 10 minút na kartu, aby sa stránka
// s blokáciou/overením neobnovovala dokola.
async function reviveOrphans(){
  try{
    const {collect=true}=await chrome.storage.local.get("collect");
    if(!collect)return;
    const {reviveAt={}}=await chrome.storage.session.get("reviveAt");
    const list=await chrome.tabs.query({url:["https://*.ifortuna.sk/*","https://*.nike.sk/*","https://*.doxxbet.sk/*","https://*.tipsport.sk/*"]});
    const now=Date.now();let changed=false;
    for(const tab of list){
      if(tab.status==="loading"||now-(reviveAt[tab.id]||0)<600000)continue;
      let alive=false;
      try{alive=!!(await Promise.race([chrome.tabs.sendMessage(tab.id,{type:"refresh-status"}),
        new Promise(resolve=>setTimeout(()=>resolve(null),2500))]));}catch(_){}
      if(alive)continue;
      reviveAt[tab.id]=now;changed=true;
      try{await chrome.tabs.reload(tab.id);}catch(_){}
    }
    if(changed)await chrome.storage.session.set({reviveAt});
  }catch(_){}
}
setTimeout(reviveOrphans,4000);
setInterval(reviveOrphans,60000);


// 10. 11. 2026: USPÁVANIE KARIET. Diagnostika ukázala, že karty Fortuna/Niké/DOXXbet na pozadí Chrome ~30–40 s po načítaní
// úplne zastaví (zmrazí) – skript v nich nebeží, kým na kartu neklikneš. Preto sa karta zberača cez chrome.debugger
// správa ako zobrazená a aktívna (to isté ako pri karte Bet365; „Emulate a focused page“ v DevTools).
// Len správanie vlastného prehliadača – žiadne požiadavky navyše a žiadne obchádzanie overení stávkovky.
const awakeTabs=new Set();
async function keepCollectorsAwake(){
  if(!chrome.debugger)return;
  try{
    const {collect=true}=await chrome.storage.local.get("collect");
    if(!collect)return;
    const list=await chrome.tabs.query({url:["https://*.ifortuna.sk/*","https://*.nike.sk/*","https://*.doxxbet.sk/*","https://*.tipsport.sk/*"]});
    for(const tab of list){
      const target={tabId:tab.id};
      try{
        if(!awakeTabs.has(tab.id)){
          await chrome.debugger.attach(target,"1.3").catch(e=>{if(!/already attached/i.test(String(e&&e.message)))throw e;});
          await chrome.debugger.sendCommand(target,"Emulation.setFocusEmulationEnabled",{enabled:true});
          await chrome.debugger.sendCommand(target,"Page.enable",{}).catch(()=>{});
          awakeTabs.add(tab.id);
        }
        await chrome.debugger.sendCommand(target,"Page.setWebLifecycleState",{state:"active"});   // prebudí aj už zmrazenú kartu
      }catch(_){awakeTabs.delete(tab.id);}
    }
  }catch(_){}
}
if(chrome.debugger&&chrome.debugger.onDetach)chrome.debugger.onDetach.addListener(src=>{if(src&&src.tabId!=null)awakeTabs.delete(src.tabId);});
setTimeout(keepCollectorsAwake,5000);
setInterval(keepCollectorsAwake,20000);

// Chrome riadi životnosť service workera; budík obnoví prácu aj bez ladenia.
chrome.alarms?.onAlarm.addListener(async alarm => {
  if(alarm.name!=='surebet-health')return;
  await refreshCollectorTabs();await reviveOrphans();await keepCollectorsAwake();await runnerRestored;await loadWanted();await bet365Runner.tick();await sendHeartbeat(true);
});
chrome.alarms?.create('surebet-health',{periodInMinutes:0.5});

// verzia 1.23.5 (10. 11. 2026 20:54)
// 1.25.0
// 1.25.1
// 1.26.0

const $ = (id) => document.getElementById(id);
chrome.storage.local.get(["server", "token", "reloadSec", "collect", "rps", "roundSec", "stats"]).then((v) => {
  $("server").value = v.server || ""; $("token").value = v.token || "";
  $("reloadSec").value = v.reloadSec ?? 5;
  $("collect").checked = v.collect ?? true;
  $("rps").value = v.rps ?? 1;
  $("roundSec").value = v.roundSec ?? 120;
  const s = v.stats || {};
  $("st").textContent = `Odoslané: ${s.sent || 0} odpovedí · chyby: ${s.errors || 0}` +
    (s.last ? ` · naposledy ${new Date(s.last).toLocaleTimeString()}` : "") + (s.lastError ? ` · ${s.lastError}` : "");
});
$("save").onclick = async () => {
  await chrome.storage.local.set({ server: $("server").value.trim(), token: $("token").value.trim(),
    reloadSec: Number($("reloadSec").value) || 0, collect: $("collect").checked,
    rps: Math.min(10, Math.max(0.2, Number($("rps").value) || 1)), roundSec: Math.max(5, Number($("roundSec").value) || 120) });
  $("st").textContent = "Uložené ✅ (tempo platí hneď)";
};

async function bet365Status(type='bet365-status',tabId=null) {
  try {
    const r=await chrome.runtime.sendMessage({type,...(type==='bet365-use-tab'&&Number.isInteger(tabId)?{tabId}:{})});
    if(r?.error){$('b365status').textContent=r.error;return;}
    const s=r?.state||{};
    $('b365status').textContent=(s.active?'Beží · ':'Stojí · ')+(s.reason||'')+
      ` · navštívené ${s.done||0} · vynechané ${s.skipped||0} · ciele ${s.total||0}`+
      (s.target?' · '+s.target.home+' – '+s.target.away:'');
  } catch (_) {$('b365status').textContent='Rozšírenie sa obnovuje; otvor popup znova';}
}
$('b365start').onclick=()=>bet365Status('bet365-start');
$('b365stop').onclick=()=>bet365Status('bet365-stop');
bet365Status();setInterval(()=>bet365Status(),1000);

$('b365use').onclick=()=>bet365Status('bet365-use-tab');
chrome.tabs.query({url:['https://www.365365104.com/*','https://365365104.com/*','https://www.bet365.com/*','https://bet365.com/*']}).then(ts=>{for(const t of ts){const o=document.createElement('button');o.textContent='Použiť Bet365 '+new URL(t.url).hash;o.onclick=()=>bet365Status('bet365-use-tab',t.id);$('b365tabs').append(o);}});

$('b365trace').onclick=async()=>{
  const {bet365Trace=[]}=await chrome.storage.local.get('bet365Trace');
  $('b365log').hidden=false;
  $('b365log').textContent=bet365Trace.slice(-20).map(r=>new Date(r.at*1000).toLocaleTimeString()+
    ' '+(r.active?'BEŽÍ':'STOP')+' '+r.reason+' ['+r.event_id+' '+r.phase+'] '+r.done+'/'+r.skipped).join('\n')||'Zatiaľ bez záznamov';
};

chrome.storage.local.get('collectorHealth').then(({collectorHealth:h})=>{
  if(!h)return;
  $('collectorHealth').textContent='Stav kariet '+new Date(h.at).toLocaleTimeString()+': '+
    h.tabs.map(t=>t.host+' '+(t.frozen?'ZMRAZENÁ':t.discarded?'ODLOŽENÁ':t.active?'aktívna':'na pozadí')).join(' · ');
});

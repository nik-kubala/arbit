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

async function bet365Status(type='bet365-status') {
  try {
    const r=await chrome.runtime.sendMessage({type});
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

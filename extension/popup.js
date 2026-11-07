const $ = (id) => document.getElementById(id);
chrome.storage.local.get(["server", "token", "reloadSec", "collect", "stats"]).then((v) => {
  $("server").value = v.server || ""; $("token").value = v.token || "";
  $("reloadSec").value = v.reloadSec ?? 5;
  $("collect").checked = v.collect ?? true;
  const s = v.stats || {};
  $("st").textContent = `Odoslané: ${s.sent || 0} odpovedí · chyby: ${s.errors || 0}` +
    (s.last ? ` · naposledy ${new Date(s.last).toLocaleTimeString()}` : "") + (s.lastError ? ` · ${s.lastError}` : "");
});
$("save").onclick = async () => {
  await chrome.storage.local.set({ server: $("server").value.trim(), token: $("token").value.trim(),
    reloadSec: Number($("reloadSec").value) || 0, collect: $("collect").checked });
  $("st").textContent = "Uložené ✅ (nový interval platí od ďalšieho obnovenia karty)";
};

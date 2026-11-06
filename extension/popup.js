const $ = (id) => document.getElementById(id);
chrome.storage.local.get(["server", "token", "reloadMin", "stats"]).then((v) => {
  $("server").value = v.server || ""; $("token").value = v.token || "";
  $("reloadMin").value = v.reloadMin ?? 2;
  const s = v.stats || {};
  $("st").textContent = `Odoslané: ${s.sent || 0} odpovedí · chyby: ${s.errors || 0}` +
    (s.last ? ` · naposledy ${new Date(s.last).toLocaleTimeString()}` : "") + (s.lastError ? ` · ${s.lastError}` : "");
});
$("save").onclick = async () => {
  await chrome.storage.local.set({ server: $("server").value.trim(), token: $("token").value.trim(),
    reloadMin: Number($("reloadMin").value) || 0 });
  $("st").textContent = "Uložené ✅";
};

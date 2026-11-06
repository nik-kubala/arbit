// Most medzi stránkou a rozšírením: prijme zachytené odpovede a pošle ich background skriptu.
window.addEventListener("message", (e) => {
  if (e.source !== window || !e.data || e.data.__surebet !== 1) return;
  try { chrome.runtime.sendMessage({ type: "capture", url: e.data.url, body: e.data.body, data: e.data.data, ws: e.data.ws ? 1 : 0 }); } catch (err) {}
});

// Obnovenie karty X sekúnd po tom, čo sa úplne načítala (0 = vypnuté). Kartu, na ktorú sa práve pozeráš,
// neobnovuje. Ak sa stránka zasekne a nenačíta, obnoví ju najneskôr po 30 s.
chrome.storage.local.get(["reloadSec"]).then(({ reloadSec = 5 }) => {
  const sec = Number(reloadSec) || 0;
  if (!sec) return;
  const wait = Math.max(sec, 5) * 1000;
  const tryReload = () => {
    if (document.visibilityState === "visible" && document.hasFocus()) { setTimeout(tryReload, wait); return; }
    location.reload();
  };
  let started = false;
  const start = () => { if (!started) { started = true; setTimeout(tryReload, wait); } };
  if (document.readyState === "complete") start(); else window.addEventListener("load", start);
  setTimeout(start, 30000);
});

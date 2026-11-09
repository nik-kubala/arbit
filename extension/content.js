// Most medzi stránkou a rozšírením: prijme zachytené odpovede a pošle ich background skriptu.
window.addEventListener("message", (e) => {
  if (e.source !== window || !e.data || e.data.__surebet !== 1) return;
  try { chrome.runtime.sendMessage({ type: "capture", url: e.data.url, body: e.data.body, data: e.data.data,
    captured_at: e.data.captured_at, ws: e.data.ws ? 1 : 0 }); } catch (err) {}
});

// Zmena nastavení v okienku S platí hneď (bez obnovenia karty)
chrome.storage.onChanged.addListener((ch, area) => {
  if (area !== "local" || !(ch.rps || ch.roundSec || ch.collect)) return;
  chrome.storage.local.get(["collect", "rps", "roundSec"]).then(({ collect = true, rps = 1, roundSec = 120 }) => {
    window.postMessage({ __surebetCfg: { collect: !!collect, rps: Number(rps) || 1, roundSec: Number(roundSec) || 120 } }, "*");
  });
});

// Obnovenie karty X sekúnd po tom, čo sa úplne načítala (0 = vypnuté). Kartu, na ktorú sa práve pozeráš,
// neobnovuje. Ak sa stránka zasekne a nenačíta, obnoví ju najneskôr po 30 s.
chrome.storage.local.get(["reloadSec", "collect", "rps", "roundSec"]).then(({ reloadSec = 5, collect = true, rps = 1, roundSec = 120 }) => {
  const cfg = { collect: !!collect, rps: Number(rps) || 1, roundSec: Number(roundSec) || 120 };
  window.postMessage({ __surebetCfg: cfg }, "*");
  setTimeout(() => window.postMessage({ __surebetCfg: cfg }, "*"), 3000);
  // s automatickým zberom stačí stránku obnoviť raz za 15 min (len poistka, ak by sa zasekla)
  const sec = collect ? Math.max(Number(reloadSec) || 0, 900) : (Number(reloadSec) || 0);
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

// Zoznam zápasov na detail (od servera cez background) -> stránke (inject.js)
const SITE = /tipsport\.sk$/.test(location.hostname) ? "tipsport" : /ifortuna\.sk$/.test(location.hostname) ? "fortuna" : /nike\.sk$/.test(location.hostname) ? "nike" : "doxxbet";
function pushWanted() {
  try {
    chrome.runtime.sendMessage({ type: "wanted" }, (w) => {
      if (w && w.wanted) window.postMessage({ __surebetWanted: w.wanted[SITE] || [], __surebetHot: (w.hot || {})[SITE] || [],
        __surebetHybrid: w.hybrid || { enabled: false } }, "*");
    });
  } catch (e) {}
}
setTimeout(pushWanted, 4000);
setInterval(pushWanted, 15000);

// Tiky z pozadia rozšírenia (nebrzdené) -> stránke; prihlásenie karty na tiky
chrome.runtime.onMessage.addListener((m) => {
  if (m && m.type === "tick") window.postMessage({ __surebetTick: 1 }, "*");
  if (m && m.type === "wanted" && m.wanted) window.postMessage({ __surebetWanted: m.wanted[SITE] || [], __surebetHot: (m.hot || {})[SITE] || [],
    __surebetHybrid: m.hybrid || { enabled: false } }, "*");
  if (m && m.type === "verify" && Array.isArray(m.ids)) window.postMessage({ __surebetVerify: m.ids }, "*");
});
try { chrome.runtime.sendMessage({ type: "hello" }); } catch (e) {}


// Most medzi stránkou a rozšírením: prijme zachytené odpovede a pošle ich background skriptu.
window.addEventListener("message", (e) => {
  if (e.source !== window || !e.data || e.data.__surebet !== 1) return;
  try { chrome.runtime.sendMessage({ type: "capture", url: e.data.url, body: e.data.body, data: e.data.data }); } catch (err) {}
});

// Zbiera zachytené odpovede a posiela ich dávkovo na server (/api/ingest). Voliteľne obnovuje
// otvorené karty stávkoviek (ako keby si stlačil F5), aby kurzy ostali čerstvé.
let queue = [];
const stats = { sent: 0, errors: 0, last: 0, lastError: "" };

chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "capture") {
    queue.push({ url: msg.url, body: msg.body, data: msg.data });
    if (queue.length > 300) queue = queue.slice(-300);
  }
});

async function flush() {
  if (!queue.length) return;
  const { server, token } = await chrome.storage.local.get(["server", "token"]);
  if (!server || !token) return;
  const items = queue.splice(0, 50);
  try {
    const r = await fetch(server.replace(/\/$/, "") + "/api/ingest", {
      method: "POST", headers: { "Content-Type": "application/json", "X-Ingest-Token": token },
      body: JSON.stringify({ items }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    stats.sent += items.length; stats.last = Date.now(); stats.lastError = "";
  } catch (e) {
    stats.errors += 1; stats.lastError = String(e);
    queue = items.concat(queue).slice(-300);
  }
  chrome.storage.local.set({ stats });
}
setInterval(flush, 2000);

// Automatické obnovenie kariet stávkoviek v sekundách (0 = vypnuté). Chrome dovolí najčastejšie raz za 30 s,
// čo je zároveň šetrné tempo voči stránke stávkovky.
const MIN_SEC = 30;
chrome.alarms.create("reload", { periodInMinutes: MIN_SEC / 60 });
chrome.alarms.onAlarm.addListener(async (a) => {
  if (a.name !== "reload") return;
  const { reloadSec = 30, lastReload = 0 } = await chrome.storage.local.get(["reloadSec", "lastReload"]);
  if (!reloadSec || Date.now() - lastReload < Math.max(reloadSec, MIN_SEC) * 1000 - 3000) return;
  const tabs = await chrome.tabs.query({ url: ["https://*.ifortuna.sk/*", "https://*.nike.sk/*", "https://*.doxxbet.sk/*"] });
  for (const t of tabs) { if (!t.active || !t.highlighted) chrome.tabs.reload(t.id); }
  chrome.storage.local.set({ lastReload: Date.now() });
});

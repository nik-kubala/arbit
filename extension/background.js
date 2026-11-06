// Zbiera zachytené odpovede a posiela ich dávkovo na server (/api/ingest). Voliteľne obnovuje
// otvorené karty stávkoviek (ako keby si stlačil F5), aby kurzy ostali čerstvé.
let queue = [];
const stats = { sent: 0, errors: 0, last: 0, lastError: "" };

chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "capture") {
    queue.push(msg.ws ? { ws: 1, url: msg.url, data: msg.data } : { url: msg.url, body: msg.body, data: msg.data });
    if (queue.length > 600) queue = queue.slice(-600);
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
    queue = items.concat(queue).slice(-600);
  }
  chrome.storage.local.set({ stats });
}
setInterval(flush, 2000);

// Obnovovanie kariet rieši content.js (každá karta sama, X sekúnd po úplnom načítaní).

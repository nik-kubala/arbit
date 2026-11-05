// Popup: stav rozšírenia (zo service workera) a receivera (GET /status), prepínače a tlačidlá.
const $ = (id) => document.getElementById(id);
const fmtTime = (t) => (t ? new Date(t * 1000).toLocaleTimeString("sk-SK") : "–");
const fmtAge = (a) => (a === null || a === undefined ? "–" : `${Math.round(a)} s`);

function row(label, value, cls = "") {
  const tr = document.createElement("tr");
  const th = document.createElement("th");
  const td = document.createElement("td");
  th.textContent = label;
  td.textContent = value;
  if (cls) td.className = cls;
  tr.append(th, td);
  return tr;
}

async function refresh() {
  const ext = await chrome.runtime.sendMessage({ type: "state" });
  $("enabled").checked = ext.settings.enabled;
  $("autoResync").checked = ext.settings.autoResync;
  const rows = [
    row("Karta", ext.tabId === null ? "nesledovaná" : `${ext.path || ""} (WebSocket: ${ext.sockets})`),
    row("Fronta", `${ext.queue} správ${ext.dropped ? `, zahodených ${ext.dropped}` : ""}`),
  ];
  if (ext.lastError) rows.push(row("Chyba", ext.lastError, "error"));
  if (ext.receiverError) rows.push(row("Receiver", `nedostupný: ${ext.receiverError}`, "error"));
  try {
    const st = await (await fetch(ext.settings.receiverUrl + "/status")).json();
    rows.push(
      row("Stav", st.status, st.status),
      row("Zápasy / príležitosti", `${st.matches} / ${st.selections} (dostupné ${st.available_selections})`),
      row("Aktualizácie", String(st.updates_received)),
      row("LE / LMEG", `${st.streams.LE.version ?? "–"} / ${st.streams.LMEG.version ?? "–"}`),
      row("Snapshot", fmtTime(st.last_valid_snapshot_at)),
      row("Zmena kurzu", fmtTime(st.last_odds_change_at)),
      row("Vek dát", fmtAge(st.socket.data_age)),
    );
    if (st.reasons.length) rows.push(row("Dôvody", st.reasons.join("; ")));
    if (st.lost_versions.length) {
      rows.push(row("Stratené verzie", st.lost_versions.map((x) => `${x.stream} ${x.from}–${x.to}`).join(", ")));
    }
  } catch (e) {
    rows.push(row("Receiver", `nebeží (${ext.settings.receiverUrl})`, "error"));
  }
  $("info").replaceChildren(...rows);
}

$("enabled").addEventListener("change", (e) => chrome.storage.local.set({ enabled: e.target.checked }));
$("autoResync").addEventListener("change", (e) => chrome.storage.local.set({ autoResync: e.target.checked }));
$("reload").addEventListener("click", () => chrome.runtime.sendMessage({ type: "reload" }));
$("watch").addEventListener("click", async () => {
  const r = await chrome.runtime.sendMessage({ type: "watch_active" });
  if (!r.ok) alert(r.error || "Nepodarilo sa pripojiť ku karte.");
  refresh();
});
$("open").addEventListener("click", async () => {
  const ext = await chrome.runtime.sendMessage({ type: "state" });
  chrome.tabs.create({ url: ext.settings.receiverUrl + "/" });
});

refresh();
setInterval(refresh, 2000);

// Popup: párovanie (extension ID, token, receiver) a stav vlastného browser zberu.
// Štart je iba z dashboardu; tu je núdzové lokálne zastavenie a otvorenie dashboardu.
const $ = (id) => document.getElementById(id);
const elements = {
  extensionId: $("extensionId"),
  token: $("token"),
  receiverUrl: $("receiverUrl"),
  save: $("save"),
  forget: $("forget"),
  copyId: $("copyId"),
  stop: $("stop"),
  dashboard: $("dashboard"),
  clearOverride: $("clearOverride"),
  override: $("override"),
  overrideText: $("overrideText"),
  state: $("state"),
  receiver: $("receiver"),
  command: $("command"),
  run: $("run"),
  tabs: $("tabs"),
  captures: $("captures"),
  pace: $("pace"),
  adaptive: $("adaptive"),
  errors: $("errors"),
  reason: $("reason"),
  tabsList: $("tabsList"),
};

const STATE_LABELS = {
  UNPAIRED: "nepárnuté",
  READY: "pripravené (čaká na Start z dashboardu)",
  STARTING: "spúšťa sa",
  RUNNING: "beží",
  PAUSED: "pozastavené (receiver neodpovedá)",
  STOPPED: "zastavené",
  ERROR: "chyba (nutný nový explicitný Start)",
};
const REASON_LABELS = {
  denied_403: "HTTP 403 – odmietnuté, beh je zablokovaný",
  denied: "odmietnuté (blokované/odmietnutý odber)",
  challenge: "bezpečnostná výzva, beh je zablokovaný",
  ws_refused: "WebSocket odmietnutý pred spojením",
  stomp_error: "STOMP chyba servera",
  queue_overflow: "pretečenie lokálnej fronty – strata kontinuity",
  capture_gap: "medzera v seq potvrdená receiverom",
  capture_invalidated: "receiver zneplatnil zdroj",
  http_threshold: "dosiahnutý pozorovaný HTTP stop-prah",
  user_stop: "zastavené v popupe",
  controller_stop: "zastavené z dashboardu",
  debugger_canceled: "používateľ zrušil ladenie karty",
  debugger_unavailable: "nepodarilo sa pripojiť CDP",
  receiver_auth_failed: "receiver odmietol token",
  receiver_epoch_changed: "receiver má novú epochu",
  receiver_unreachable: "receiver nebol dostupný",
  worker_restart: "reštart service workera – beh sa neobnovuje",
};

function text(value) {
  return value === null || value === undefined || value === "" ? "–" : String(value);
}

function render(state) {
  elements.extensionId.value = state.extension_id || "";
  if (document.activeElement !== elements.receiverUrl) elements.receiverUrl.value = state.receiver_url || "";
  if (document.activeElement !== elements.token && state.paired && !elements.token.value) {
    elements.token.placeholder = "uložený token (nechaj prázdne = nezmeniť)";
  }
  elements.state.textContent = STATE_LABELS[state.state] || state.state || "?";
  elements.state.className = "state " + (state.state === "RUNNING" ? "ok" : state.state === "ERROR" ? "bad" : "warn");
  const connection = state.connection || {};
  elements.receiver.textContent = state.paired
    ? `${connection.ok ? "spojené" : connection.auth_failed ? "token neplatný" : "bez odpovede"}`
      + (connection.error ? ` (${connection.error})` : "")
      + (connection.last_control_at ? ` · ${new Date(connection.last_control_at * 1000).toLocaleTimeString()}` : "")
    : "nepárnuté – vlož token z dashboardu";
  elements.command.textContent = state.control
    ? `${state.control.action} · ${text(state.control.command_id)}` + (state.control.targets_revision !== null ? ` · rev ${state.control.targets_revision}` : "")
    : "–";
  elements.run.textContent = state.run
    ? `${text(state.run.run_id)} · ${state.run.phase}` + (state.run.paused ? ` · pauza: ${text(state.run.paused_reason)}` : "")
    : "–";
  const stats = state.stats;
  elements.tabs.textContent = stats
    ? `${stats.effective_tabs} vlastnené · ${stats.active_tabs} aktívne · cieľ ${stats.target_tabs} · fronta ${stats.queue_size} · inventár ${stats.inventory_size}`
    : "–";
  elements.captures.textContent = stats
    ? `${stats.completed} dokončené · ${stats.failed} zlyhané · ${stats.detail_captures} detailov · ${stats.structure_captures} katalógov · ${stats.cycles} cyklov`
    : "–";
  elements.pace.textContent = stats
    ? `${stats.http_requests} HTTP · ${stats.requests_per_sec}/s · ${text(stats.latency_ms)} ms`
      + (stats.latency_percentiles_ms ? ` (p50 ${stats.latency_percentiles_ms.p50} / p95 ${stats.latency_percentiles_ms.p95} / p99 ${stats.latency_percentiles_ms.p99})` : "")
      + ` · ${stats.sockets_connected} WS`
    : "–";
  elements.adaptive.textContent = stats
    ? `cieľ ${stats.target_tabs} · +${stats.ramp_count}/-${stats.reduce_count}`
      + (stats.last_adaptive_reason ? ` · ${stats.last_adaptive_reason}` : "")
      + ` · timeouty ${stats.timeouts} · pomalé ${stats.slow_loads}`
    : "–";
  elements.errors.textContent = stats
    ? `${stats.http_errors} REST chýb` + (state.last_error ? ` · ${state.last_error}` : "")
    : text(state.last_error);
  elements.reason.textContent = state.denied
    ? `${REASON_LABELS[state.denied.reason] || state.denied.reason}`
    : state.stop_reason ? (REASON_LABELS[state.stop_reason] || state.stop_reason) : "–";
  elements.tabsList.replaceChildren(...(state.tabs && state.tabs.length
    ? state.tabs.map((tab) => {
        const item = document.createElement("li");
        item.textContent = `#${tab.tab_id} ${tab.state} · ${tab.kind || "?"} · ${tab.path}`;
        return item;
      })
    : [Object.assign(document.createElement("li"), { textContent: "žiadne vlastné karty" })]));
  const override = state.override;
  elements.override.classList.toggle("hidden", !override);
  if (override) {
    elements.overrideText.textContent = `stránky ${(override.pageOrigins || []).join(", ")} · API ${(override.apiOrigins || []).join(", ")} · WS ${(override.wsPrefixes || []).join(", ")} · receiver ${text(override.receiverUrl)}`;
  }
  elements.stop.disabled = !state.run;
}

async function refresh() {
  try {
    const state = await chrome.runtime.sendMessage({ type: "popup_state" });
    if (state && state.extension_id) render(state);
  } catch (error) {
    elements.state.textContent = "service worker neodpovedá";
    elements.state.className = "state bad";
  }
}

elements.save.addEventListener("click", async () => {
  const result = await chrome.runtime.sendMessage({ type: "popup_save", token: elements.token.value, receiverUrl: elements.receiverUrl.value });
  if (result && result.ok) {
    elements.token.value = "";
  } else {
    elements.receiver.textContent = "neplatná receiver URL (iba http://127.0.0.1:port alebo http://localhost:port)";
  }
  await refresh();
});

elements.forget.addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "popup_save", clear_token: true, receiverUrl: elements.receiverUrl.value });
  elements.token.value = "";
  await refresh();
});

elements.copyId.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(elements.extensionId.value);
  } catch (error) {
    elements.extensionId.select();
  }
});

elements.stop.addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "popup_stop" });
  await refresh();
});

elements.dashboard.addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "popup_open_dashboard" });
});

elements.clearOverride.addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "popup_clear_test_config" });
  await refresh();
});

void refresh();
setInterval(refresh, 1500);

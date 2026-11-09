// Popup: stav rozšírenia (zo service workera) a receivera (GET /status), prepínače a tlačidlá.
const $ = (id) => document.getElementById(id);
const fmtTime = (t) => (t ? new Date(t * 1000).toLocaleTimeString("sk-SK") : "–");
const fmtAge = (a) => (a === null || a === undefined ? "–" : `${Math.round(a)} s`);
let autoError = "";
let autoStarting = false;
let autoCancelling = false;
const AUTO_ACTIVE = new Set(["discovering", "overview", "sport", "baseline", "measuring", "control", "saving"]);

function renderAuto(ext) {
  const run = ext.autoTest || { phase: "idle", mode: null };
  const active = AUTO_ACTIVE.has(run.phase);
  $("auto-start").disabled = active || autoStarting || autoCancelling || run.settling || !ext.settings.enabled;
  $("auto-cancel").disabled = autoCancelling || !(active || autoStarting);
  $("auto-match-url").disabled = active || autoStarting || autoCancelling || run.settling;
  $("auto-mode").hidden = run.phase === "idle" || !run.mode;
  $("auto-mode").textContent = run.mode === "live" ? "LIVE" : run.mode === "prematch" ? "PRE-MATCH" : "";
  $("auto-status").textContent = autoError || (autoCancelling ? "Zastavujem test…"
    : autoStarting ? "Overujem receiver a pripravujem test…" : run.message || "Vlož odkaz a spusti test.");
  $("auto-status").className = autoError || run.error ? "error" : "";
  $("auto-clock").hidden = run.phase !== "measuring";
  if (run.phase === "measuring") {
    const remaining = Math.max(0, Math.ceil(run.deadline_at - Date.now() / 1000));
    $("auto-clock").textContent = `${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, "0")}`;
  }
  $("auto-result").hidden = !run.report_url;
  if (run.report_url) $("auto-report").href = run.report_url;
  $("auto-files").hidden = !run.files?.markdown;
  if (run.files?.markdown) {
    $("auto-files").textContent = `Súbory: ${run.files.markdown.slice(0, run.files.markdown.lastIndexOf("/"))}`;
  }
  return run;
}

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

const LMJPID_PHASES = { await_baseline: "čaká na úvodnú snímku detailu",
  detail_open: "detail otvorený (úvodná snímka zachytená)",
  overview_only: "detail zatvorený, meria sa viazaný prehľad",
  await_final: "interval ukončený, čaká na kontrolný detail",
  complete: "dokončené", paused: "prerušené", invalid: "neplatné" };

function pickManualExperiment(ext) {
  const candidates = Object.values(ext.testMatches || {}).filter((test) =>
    test.experiment_id && test.experiment_id !== ext.autoTest?.experiment_id
    && (test.kind === "prematch" || (test.kind === "live" && test.mechanism === "lmjpid")));
  const active = ext.active?.testMatch && ext.testMatches?.[ext.active.testMatch];
  return candidates.find((test) => test.experiment_id === active?.experiment_id)
    || candidates.slice().sort((a, b) => (b.added_at || 0) - (a.added_at || 0))[0] || null;
}

function kindLabel(info) {
  if (!info) return "nesledovaná (nie je Tipsport)";
  if (!info.mode) return `${info.path} (nesleduje sa)`;
  const base = info.kind === "detail" ? "detail" : info.kind === "list" ? "ponuka"
    : info.kind === "live-detail" ? "LIVE detail" : "LIVE";
  const watch = info.watched ? "sledovaná" : "nesledovaná";
  const sel = info.kind === "detail" ? ((info.selected || info.testMatch) ? " · vybraný" : " · nevybraný") : "";
  const test = info.testMatch ? " · testovací zápas (meranie)" : "";
  return `${base} ${info.path} – ${watch}${sel}${test}`;
}

async function refresh() {
  const ext = await chrome.runtime.sendMessage({ type: "state" });
  const autoRun = renderAuto(ext);
  const autoActive = AUTO_ACTIVE.has(autoRun.phase);
  const savedReport = (await chrome.storage.session.get("manualReport")).manualReport || null;
  const manual = pickManualExperiment(ext);
  $("enabled").checked = ext.settings.enabled;
  $("autoResync").checked = ext.settings.autoResync;
  $("measure").checked = ext.settings.measure === true;
  $("add-test").disabled = autoActive || !ext.settings.measure || !(ext.active && ["live-detail", "detail"].includes(ext.active.kind));
  $("bind-sport").disabled = autoActive || !ext.settings.measure
    || !(ext.active && ext.active.watched && (ext.active.kind === "list" || ext.active.kind === "live"));
  $("end-interval").disabled = autoActive || !ext.settings.measure || !ext.active || !Object.values(ext.testMatches || {}).some(
    (test) => (test.kind === "prematch" && test.sport_tab_id === ext.active.id && test.phase === "sport_only")
      || (test.kind === "live" && test.mechanism === "lmjpid" && test.overview_tab_id === ext.active.id
          && test.phase === "overview_only"));
  $("clear-tests").disabled = autoActive || Object.keys(ext.testMatches || {}).length === 0;
  $("save-report").disabled = autoActive || !manual || !["complete", "paused", "invalid"].includes(manual.phase);
  $("manual-state").hidden = !manual;
  if (manual) {
    $("manual-state").href = ext.settings.receiverUrl + `/${manual.kind}/experiments/${encodeURIComponent(manual.experiment_id)}`;
    $("manual-state").textContent = `${manual.kind === "prematch" ? "PRE-MATCH" : "LMJPID"} experiment ${manual.experiment_id} (stav JSON)`;
  }
  const frozen = savedReport && manual && savedReport.experiment_id === manual.experiment_id ? savedReport : null;
  $("manual-report").hidden = !frozen;
  if (frozen) {
    $("manual-report").href = frozen.url;
    $("manual-files").hidden = !frozen.files?.markdown;
    if (frozen.files?.markdown) {
      $("manual-files").textContent = `Report testu: ${frozen.files.markdown.slice(0, frozen.files.markdown.lastIndexOf("/"))}`;
    }
  } else {
    $("manual-files").hidden = true;
  }
  const rows = [];
  rows.push(row("Aktívna karta", kindLabel(ext.active)));
  if (ext.sportSource) rows.push(row("Športová karta testu", `#${ext.sportSource.tab_id} ${ext.sportSource.path}`));
  if (ext.liveOverviewSource) {
    rows.push(row("LIVE prehľad ručného testu",
      `#${ext.liveOverviewSource.tab_id} ${ext.liveOverviewSource.path} (gen ${ext.liveOverviewSource.generation})`));
  }
  for (const [id, test] of Object.entries(ext.testMatches || {})) {
    if (test.kind === "prematch") rows.push(row(`PRE-MATCH test ${id}`,
      `šport #${test.sport_tab_id} · ${test.phase}${test.reason ? ` · ${test.reason}` : ""}`));
    else if (test.mechanism === "lmjpid") rows.push(row(`LIVE LMJPID test ${id}`,
      `experiment ${test.experiment_id} · ${LMJPID_PHASES[test.phase] || test.phase}${test.reason ? ` · ${test.reason}` : ""}`));
    else if (test.kind === "live") rows.push(row(`LIVE test ${id}`,
      "MID/UO meranie bez viazaného LMJPID prehľadu (rest_measure)"));
  }
  if (ext.sources.length) {
    const cards = ext.sources.map((s) =>
      `${s.mode === "live" ? "LIVE" : "PRE-MATCH"} ${s.path} (gen ${s.generation}, fronta ${s.queue}`
      + `${s.dropped ? `, zahodených ${s.dropped}` : ""}${s.mode === "live" ? `, WS ${s.sockets}` : ""}`
      + `${s.selected ? ", vybraný detail" : ""}`
      + `${s.resyncAttempts ? `, resync ${s.resyncAttempts}×` : ""}`
      + `${s.lastResponse ? `, receiver: ${s.lastResponse.status} ${s.lastResponse.need_snapshot ? "(chce snapshot)" : ""}` : ""}`);
    rows.push(row("Sledované karty", cards.join(" · ")));
  } else {
    rows.push(row("Sledované karty", "žiadne"));
  }
  if (ext.retiring) rows.push(row("Doodosielam", `${ext.retiring} odpojených zdrojov`));
  if (ext.settings.measure) {
    const testIds = Object.keys(ext.testMatches || {});
    rows.push(row("Meranie (kapacita)", "zapnuté" + (testIds.length ? ` · testovacie zápasy: ${testIds.join(", ")}` : " · testovacie zápasy: žiadne")
      + ` · fronta merania ${ext.measureQueue || 0}` + (ext.measureDropped ? ` (zahodené ${ext.measureDropped})` : "")));
  } else {
    rows.push(row("Meranie (kapacita)", "vypnuté"));
  }
  if (ext.lastError) rows.push(row("Chyba", ext.lastError, "error"));
  if (ext.receiverError) rows.push(row("Receiver", `nedostupný: ${ext.receiverError}`, "error"));
  const c = ext.counters || {};
  rows.push(row("Počítadlá", `REST ${c.rest || 0}, rámce ${c.frames || 0}, preposlané ${c.forwarded || 0}, filtrované ${c.filtered || 0}`));
  try {
    const st = await (await fetch(ext.settings.receiverUrl + "/status")).json();
    const watchingLive = ext.sources.some((s) => s.mode === "live")
      || st.sources.some((s) => s.mode === "live");
    const contact = st.extension.last_contact_at === null
      ? "receiver zatiaľ neprijal žiadne správy"
      : `${fmtTime(st.extension.last_contact_at)} (pred ${fmtAge(st.extension.contact_age)})`;
    rows.push(
      row("Kontakt rozšírenia", contact),
      row("LIVE", watchingLive ? st.status : "nesleduje sa", watchingLive ? st.status : ""),
      row("Zdroje", st.sources.map((s) => `${s.mode} ${s.path} gen${s.generation}: ${s.status}`).join(" · ") || "–"),
      row("Zápasy LIVE / príležitosti", `${st.matches} / ${st.selections} (dostupné ${st.available_selections})`),
      row("PRE-MATCH", `${st.prematch.status}, ${st.prematch.matches} zápasov / ${st.prematch.markets} trhov / ${st.prematch.selections} príležitostí (nepoužívať na arbitráž)`),
      row("Aktualizácie LIVE", String(st.updates_received)),
      row("LE / LMEG", `${st.streams.LE.version ?? "–"} / ${st.streams.LMEG.version ?? "–"}`),
      row("Snapshot LIVE", fmtTime(st.last_valid_snapshot_at)),
      row("Zmena kurzu LIVE", fmtTime(st.last_odds_change_at)),
      row("Vek dát LIVE", fmtAge(st.socket.data_age)),
    );
    if (autoRun.mode === "live" && autoRun.overview_tab_id) {
      const source = (st.sources || []).find((s) => s.tab_id === autoRun.overview_tab_id);
      rows.push(row("LIVE prehľad testu", source
        ? `#${source.tab_id} ${source.path} – ${source.status}`
        : `#${autoRun.overview_tab_id} – receiver ho zatiaľ nevidí`));
    }
    if (manual) {
      try {
        const resp = await fetch(ext.settings.receiverUrl
          + `/live/experiments/${encodeURIComponent(manual.experiment_id)}`, { cache: "no-store" });
        const live = resp.ok ? await resp.json() : null;
        const opened = (live && live.stages && live.stages.detail_open) || {};
        const closed = (live && live.stages && live.stages.overview_only) || {};
        rows.push(row("LMJPID otvorený detail", opened.outcome || "nevyhodnotené (zbieram dôkazy)"));
        rows.push(row("LMJPID po zatvorení detailu", closed.outcome || "nevyhodnotené (čaká na fázu)"));
      } catch {
        rows.push(row("LMJPID stav", "receiver experiment zatiaľ nevydal"));
      }
    }
    if (watchingLive && st.reasons.length) rows.push(row("Dôvody LIVE", st.reasons.join("; ")));
    if (watchingLive && st.lost_versions.length) {
      rows.push(row("Stratené verzie LIVE", st.lost_versions.map((x) => `${x.stream} ${x.from}–${x.to}`).join(", ")));
    }
    if (st.capacity && st.capacity.measured) {
      const s = st.capacity.session;
      rows.push(row("Meranie (receiver)", `odbery ${s.join_requested} · miestnosti s aktualizáciami ${s.rooms_with_observed_updates}`
        + ` · úplné snímky ${s.test_full}/${s.test_matches} · preukázateľne aktuálne ${s.test_current}`
        + ` · UO ${s.uo} · HTTP 403/429 ${s.http["403"]}/${s.http["429"]} · stratené merania ${s.measure_lost}`));
      for (const test of st.capacity.prematch_experiments || []) {
        const summary = test.summary;
        rows.push(row(`Výsledok testu ${test.match_id}`, `${test.outcome}`
          + (test.baseline ? ` · úvodná snímka ${test.baseline.priced_count} cien` : " · úvodná snímka chýba")
          + (test.baseline && test.final ? ` · šport pokryl ${summary.covered_changes}, nepokryté ${summary.uncovered_changes}`
            : " · porovnanie nevyhodnotené (chýba snímka)")
          + " · úplná kontinuita nepreukázaná"));
        const subscription = test.subscription;
        if (subscription) {
          rows.push(row(`Odber ${test.match_id}`, `${subscription.namespace} · ${subscription.status}`
            + ` · prijatý connect ${subscription.namespace_connected ?? "nezistené"}`
            + ` · JOIN_ROOM ODDS ${subscription.join_room_odds_requested ?? "nezistené"}`
            + ` · športové UO ${subscription.observed_uo_messages}`));
        }
        if (test.continuity?.missing_evidence?.length) {
          rows.push(row(`Chýbajúce dôkazy ${test.match_id}`, test.continuity.missing_evidence.join(", ")));
        }
      }
    }
  } catch (e) {
    rows.push(row("Receiver", `nebeží (${ext.settings.receiverUrl})`, "error"));
  }
  $("info").replaceChildren(...rows);
}

$("auto-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  autoError = "";
  autoStarting = true;
  $("auto-start").disabled = true;
  $("auto-cancel").disabled = false;
  $("auto-status").className = "";
  $("auto-status").textContent = "Overujem receiver a pripravujem test…";
  try {
    const result = await chrome.runtime.sendMessage({ type: "auto_test_start", url: $("auto-match-url").value.trim() });
    if (!result?.ok) autoError = result?.error || "Test sa nepodarilo spustiť.";
  } catch (error) {
    autoError = String(error.message || error);
  } finally {
    autoStarting = false;
    refresh();
  }
});
$("auto-cancel").addEventListener("click", async () => {
  autoError = "";
  autoCancelling = true;
  $("auto-cancel").disabled = true;
  try {
    const result = await chrome.runtime.sendMessage({ type: "auto_test_cancel" });
    if (!result?.ok) autoError = result?.error || "Test sa nepodarilo zastaviť.";
  } catch (error) {
    autoError = String(error.message || error);
  } finally {
    autoCancelling = false;
  }
  refresh();
});
chrome.storage.local.get("autoMatchUrl").then(({ autoMatchUrl }) => {
  if (typeof autoMatchUrl === "string" && !$("auto-match-url").value) $("auto-match-url").value = autoMatchUrl;
});

$("enabled").addEventListener("change", (e) => chrome.storage.local.set({ enabled: e.target.checked }));
$("autoResync").addEventListener("change", (e) => chrome.storage.local.set({ autoResync: e.target.checked }));
$("measure").addEventListener("change", (e) => chrome.storage.local.set({ measure: e.target.checked }));
$("add-test").addEventListener("click", async () => {
  const r = await chrome.runtime.sendMessage({ type: "measure_add_test" });
  if (!r || !r.ok) alert((r && r.error) || "Testovací zápas sa nepodarilo pridať.");
  refresh();
});
$("bind-sport").addEventListener("click", async () => {
  const result = await chrome.runtime.sendMessage({ type: "measure_bind_sport" });
  if (!result || !result.ok) alert((result && result.error) || "Kartu pre test sa nepodarilo zvoliť.");
  refresh();
});
$("save-report").addEventListener("click", async () => {
  const ext = await chrome.runtime.sendMessage({ type: "state" });
  const manual = pickManualExperiment(ext);
  if (!manual) { alert("Žiadny ručný experiment na uloženie."); return; }
  const result = await chrome.runtime.sendMessage({ type: "measure_experiment_report", experiment_id: manual.experiment_id });
  if (!result || !result.ok) { alert((result && result.error) || "Report sa nepodarilo uložiť."); return; }
  await chrome.storage.session.set({ manualReport: { experiment_id: manual.experiment_id,
    url: result.report_url, files: result.files } });
  chrome.tabs.create({ url: result.report_url });
  refresh();
});
$("end-interval").addEventListener("click", async () => {
  const result = await chrome.runtime.sendMessage({ type: "measure_end_interval" });
  if (!result || !result.ok) alert((result && result.error) || "Interval sa nepodarilo ukončiť.");
  refresh();
});
$("clear-tests").addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "measure_clear_tests" });
  refresh();
});
$("reload").addEventListener("click", () => chrome.runtime.sendMessage({ type: "reload" }));
$("watch").addEventListener("click", async () => {
  const r = await chrome.runtime.sendMessage({ type: "watch_active" });
  if (!r.ok) alert(r.error || "Nepodarilo sa pripojiť ku karte.");
  refresh();
});
$("unwatch").addEventListener("click", async () => {
  const r = await chrome.runtime.sendMessage({ type: "unwatch_active" });
  if (!r.ok) alert(r.error || "Aktívna karta sa nesleduje.");
  refresh();
});
$("open").addEventListener("click", async () => {
  const ext = await chrome.runtime.sendMessage({ type: "state" });
  chrome.tabs.create({ url: ext.settings.receiverUrl + "/" });
});

refresh();
setInterval(refresh, 1000);

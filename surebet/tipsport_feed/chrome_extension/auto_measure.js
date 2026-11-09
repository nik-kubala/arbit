// Jednorazový, používateľom spustený test jedného zápasu: PRE-MATCH (/kurzy/zapas/…) alebo
// LIVE (/live/zapas/…). Žiadny crawler ani vlastné REST/WS odbery – test si otvorí vlastné natívne
// karty, použije ich prirodzenú komunikáciu a po teste ich zatvorí.
const ACTIVE = new Set(["discovering", "overview", "sport", "baseline", "measuring", "control", "saving"]);
const ALARM = "tipsport-auto-test";
const DETAIL = /^(\/kurzy\/zapas\/[^/]+\/(\d+))(?:\/[^?]*)?$/;
const LIVE_DETAIL = /^(\/live\/zapas\/[^/]+\/(\d+))(?:\/[^?]*)?$/;
const LIVE_OVERVIEW = /^\/live(?:\/[^/]+-\d+)?$/;

export class AutoMatchTest {
  constructor(host) {
    this.host = host;
    this.run = { phase: "idle", mode: null };
    this.busy = false;
    this.starting = false;
    this.cancelRequested = false;
    this.stopping = null;
    this.ready = this.restore();
    chrome.alarms.onAlarm.addListener((alarm) => {
      if (alarm.name === ALARM) this.tick();
    });
    setInterval(() => this.tick(), 1000);
  }

  active(run = this.run) { return this.run === run && ACTIVE.has(run.phase); }
  snapshot() {
    const { phase, mode, experiment_id, match_id, url, message, started_at, interval_started_at, deadline_at,
      detail_tab_id, sport_tab_id, overview_tab_id, control_tab_id, report_url, files, error,
      baseline_reload_at } = this.run;
    return { phase, mode: mode || null, experiment_id, match_id, url, message, started_at, interval_started_at,
      deadline_at, detail_tab_id, sport_tab_id, overview_tab_id, control_tab_id, report_url, files, error,
      baseline_reload_at, settling: this.stopping !== null };
  }
  async persist() {
    await chrome.storage.session.set({ autoTest: this.run });
    await chrome.storage.local.set({ autoTest: this.run });
  }
  async restore() {
    await this.host.ready;
    const session = await chrome.storage.session.get("autoTest");
    const local = await chrome.storage.local.get("autoTest");
    const saved = session.autoTest || local.autoTest;
    // Starý formát 0.3.x sa už neobnovuje; jeho prípadné otvorené karty ostávajú používateľovi.
    await chrome.storage.session.remove("autoPrematch");
    await chrome.storage.local.remove("autoPrematch");
    if (!saved || typeof saved !== "object") return;
    this.run = saved;
    if (!this.active()) return;
    this.run.phase = "aborted";
    this.run.error = "Rozšírenie sa reštartovalo. Kontinuita merania sa nedá potvrdiť; test sa neobnovuje.";
    this.run.message = this.run.error;
    await chrome.alarms.clear(ALARM);
    // Lokálne ID karty po reštarte celého Chrome nemusí patriť pôvodnej karte.
    if (session.autoTest) await this.cleanup(this.run);
    await this.persist();
  }

  parseUrl(value) {
    let url;
    try { url = new URL(value); } catch { throw new Error("Vlož celý odkaz na zápas Tipsportu."); }
    if (url.origin === "https://tipsport.sk" && this.host.config.origin === "https://www.tipsport.sk") {
      url.hostname = "www.tipsport.sk";
    }
    const live = LIVE_DETAIL.exec(url.pathname);
    const match = live || DETAIL.exec(url.pathname);
    const id = match && Number(match[2]);
    if (url.origin !== this.host.config.origin || !match || !Number.isSafeInteger(id) || id <= 0
        || String(id) !== match[2]) {
      throw new Error("Potrebuješ odkaz https://www.tipsport.sk/kurzy/zapas/\u2026/<id> (PRE-MATCH) "
        + "alebo https://www.tipsport.sk/live/zapas/\u2026/<id> (LIVE), nie športovú stránku.");
    }
    return { url: url.origin + url.pathname, match_id: id, mode: live ? "live" : "prematch" };
  }
  foreignDetailId(tab) {
    try {
      const path = new URL(tab.url).pathname;
      const id = Number((DETAIL.exec(path) || LIVE_DETAIL.exec(path))?.[2]);
      return Number.isSafeInteger(id) && id > 0 ? id : null;
    } catch { return null; }
  }
  check(run) {
    if (!this.active(run)) throw new Error("Test bol zastavený.");
    if (run.failure) throw new Error(run.failure);
  }
  async api(path, options = {}) {
    const response = await fetch(this.host.settings.receiverUrl.replace(/\/$/, "") + path,
      { ...options, signal: AbortSignal.timeout(8000) });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || `Receiver: HTTP ${response.status}`);
    return body;
  }
  async start(value) {
    await this.ready;
    if (this.active() || this.starting || this.busy || this.stopping) {
      throw new Error("Predchádzajúci test ešte beží alebo končí. Počkaj na jeho ukončenie.");
    }
    this.starting = true;
    this.cancelRequested = false;
    try {
      const target = this.parseUrl(value);
      await chrome.storage.local.set({ autoMatchUrl: target.url });
      if (!this.host.settings.enabled) throw new Error("Najprv zapni sledovanie kariet Tipsportu.");
      const old = this.host.tests[target.match_id];
      if (old && !["complete", "paused"].includes(old.phase)) {
        throw new Error("Tento zápas už má ručný test. Najprv ho ukonči alebo zruš.");
      }
      if (!old && Object.keys(this.host.tests).length >= this.host.maxTests) {
        throw new Error("Zoznam ručných testov je plný. Najprv uvoľni miesto.");
      }
      const tabs = await chrome.tabs.query({ url: this.host.config.origin + "/*" });
      if (tabs.some((tab) => this.foreignDetailId(tab) === target.match_id)) {
        throw new Error("Tento zápas už máš otvorený. Pred spustením zatvor jeho karty; test si vytvorí vlastné.");
      }
      const status = await this.api("/status");
      const features = status.features || {};
      if (target.mode === "live") {
        if (!features.live_auto_export || !status.receiver_id) {
          throw new Error("Receiver nepodporuje automatický LIVE test. Aktualizuj ho a reštartuj.");
        }
        if (features.live_evidence_version !== 1) {
          throw new Error("Receiver nepodporuje opravené LIVE meranie 0.4.0. Aktualizuj ho a reštartuj.");
        }
      } else {
        if (!features.prematch_auto_export || !status.receiver_id) {
          throw new Error("Receiver nepodporuje automatický test. Aktualizuj ho a reštartuj.");
        }
        if (features.prematch_evidence_version !== 1) {
          throw new Error("Receiver nepodporuje opravené meranie odberov 0.3.3. Aktualizuj ho a reštartuj.");
        }
      }
      this.run = { ...target, experiment_id: crypto.randomUUID(), instance: this.host.instance,
        receiver_id: status.receiver_id, phase: "discovering",
        message: target.mode === "live"
          ? "Pripravujem vlastný hlavný prehľad LIVE." : "Pripravujem úvodný detail a zisťujem šport.",
        started_at: this.host.now(), interval_started_at: null, deadline_at: null,
        detail_tab_id: null, sport_tab_id: null, overview_tab_id: null, control_tab_id: null,
        overview_path: null, overview_relocated: false, baseline_reload_at: null,
        report_url: null, files: null, error: null,
        owned: [], previous_test: old || null, restore_measure: !this.host.settings.measure,
        phase_deadline: this.host.now() + this.setupSeconds() };
      await this.persist();
      if (!this.host.settings.measure) await chrome.storage.local.set({ measure: true });
      await chrome.alarms.create(ALARM, { when: this.run.phase_deadline * 1000 });
      return this.snapshot();
    } finally { this.starting = false; }
  }
  setupSeconds() { return (this.host.config.autoMeasureSetupTimeoutMs ?? 60000) / 1000; }
  async phase(run, phase, message) {
    this.check(run);
    run.phase = phase;
    run.message = message;
    run.phase_deadline = this.host.now() + this.setupSeconds();
    await this.persist();
    this.check(run);
    await chrome.alarms.create(ALARM, { when: run.phase_deadline * 1000 });
  }
  owns(tabId) { return this.active() && this.run.owned?.some((tab) => tab.id === tabId); }
  ownsTab(tabId) {
    return (this.active() || this.stopping !== null) && !!this.run.owned?.some((tab) => tab.id === tabId);
  }
  preparing(tabId, url) { return url === "about:blank" && this.owns(tabId); }
  failure(tabId, reason) {
    if (!this.owns(tabId) || this.run.cleaning || this.run.closing_tab === tabId) return;
    this.run.failure ||= reason;
    this.tick();
  }
  http(tabId, response, critical) {
    if (response && ([401, 403, 429].includes(response.status) || (critical && response.status >= 400))) {
      this.failure(tabId, `Natívna stránka odmietla prístup alebo dáta (HTTP ${response.status}). Test sa zastavil bez opakovania.`);
    }
  }
  measurementDisabled() {
    if (this.active() || this.stopping) this.run.restore_measure = false; // neprepíš neskoršiu voľbu používateľa
  }
  rest(source, entry, body) {
    if (!this.owns(source.tabId) || this.run.mode !== "prematch") return;
    const run = this.run;
    if (source.tabId === run.detail_tab_id && run.phase === "discovering" && entry.endpoint === "detail") {
      if (Number(body?.match?.id) !== run.match_id || !Number.isSafeInteger(body?.match?.superSportId)) {
        this.failure(source.tabId, "Úvodná snímka nepotvrdila zápas alebo jeho šport; športovú URL neodhadujem.");
      } else run.sport_id = body.match.superSportId;
    }
    if (source.tabId === run.sport_tab_id) {
      run.sport_rest_at = this.host.now();
      if (entry.endpoint === "offer") run.sport_offer_generation = source.generation;
    }
  }

  async open(run, role, url) {
    this.check(run);
    const tab = await chrome.tabs.create({ url: "about:blank", active: true });
    const owned = { id: tab.id, role, url };
    run.owned.push(owned);
    run[role + "_tab_id"] = tab.id;
    if (!this.active(run)) {
      await this.closeOwned(run, owned); // zrušenie mohlo dobehnúť ešte počas tabs.create
      throw new Error("Test bol zastavený.");
    }
    await this.persist();
    this.check(run);
    if (run.mode === "prematch" && role !== "sport") {
      this.host.selected[tab.id] = new URL(url).pathname;
      this.host.persistSelected();
    }
    if (!(await this.host.attach(tab.id, url))) throw new Error("Testovaciu kartu sa nepodarilo pripojiť k meraniu.");
    this.check(run);
    const source = this.host.sources.get(tab.id);
    owned.generation = source.generation;
    owned.dropped = source.dropped;
    owned.mdropped = source.mdropped;
    owned.capture_generation = source.generation;
    owned.capture_from_navigation = true; // vlastný about:blank, Network.enable hotové pred natívnou navigáciou
    await chrome.tabs.update(tab.id, { url });
  }
  async closeOwned(run, owned) {
    const tab = await chrome.tabs.get(owned.id).catch(() => null);
    if (!tab) return;
    const address = tab.pendingUrl || tab.url;
    let same = address === "about:blank";
    try {
      const actual = new URL(address), expected = new URL(owned.url);
      if (actual.origin === expected.origin) {
        if (owned.role === "sport" || owned.role === "overview") {
          same ||= actual.pathname === expected.pathname;   // presne tá istá stránka vlastnej karty
        } else {
          // detail/kontrola: musí sedieť režim aj číslo zápasu; používateľ mohol kartu presunúť inam
          const pattern = LIVE_DETAIL.test(expected.pathname) ? LIVE_DETAIL : DETAIL;
          same ||= Number(pattern.exec(actual.pathname)?.[2]) === run.match_id;
        }
      }
    } catch { /* používateľ mohol kartu medzitým presunúť inam */ }
    if (same) await chrome.tabs.remove(owned.id).catch(() => {});
  }
  test(run) {
    const test = this.host.tests[run.match_id];
    return test?.experiment_id === run.experiment_id ? test : null;
  }
  drained(run) {
    return [...this.host.sources.values(), ...this.host.retiring].every((source) =>
      !run.owned.some((tab) => tab.id === source.tabId) || (!source.queue.length && !source.mqueue.length));
  }
  sportReady(run) {
    const source = this.host.sources.get(run.sport_tab_id);
    // Zohľadni aj rozčítané telá a viac natívnych odpovedí, nie iba už odoslanú frontu.
    return !!source && source.generation === run.sport_offer_generation
      && !source.requests.size && !source.readingBodies && this.drained(run)
      && this.host.now() - run.sport_rest_at >= 1;
  }
  async relocateOverview(run, owned, source) {
    const path = source.path, generation = source.generation;
    const tab = await this.waitOwnDocument(run, owned.id, "overview");
    this.check(run);
    if (this.host.sources.get(owned.id) !== source || source.path !== path
        || source.generation !== generation || new URL(tab.url).pathname !== path) {
      throw new Error("Úvodný LIVE prehľad znova zmenil stránku. Test sa zastavil.");
    }
    // Pôvodná generácia mohla stratiť rozčítané snímky aj meracie metadáta. Nepreznačuj ich:
    // jeden nový dokument na skutočne pozorovanej URL dá čistú kartu aj úplný začiatok zberu.
    run.overview_relocated = true;
    run.closing_tab = owned.id;
    owned.url = this.host.config.origin + path;
    await this.persist();
    await this.closeOwned(run, owned);
    this.check(run);
    if (await chrome.tabs.get(owned.id).catch(() => null)) {
      throw new Error("Prípravná karta medzitým zmenila stránku; nepokračujem v inej karte.");
    }
    run.owned = run.owned.filter((tab) => tab.id !== owned.id);
    run.closing_tab = null;
    run.overview_path = path;
    run.message = "Pripravujem čerstvý LIVE prehľad po úvodnom presmerovaní.";
    await this.open(run, "overview", this.host.config.origin + path);
  }
  async overviewState(run) {
    const owned = run.owned.find((tab) => tab.id === run.overview_tab_id);
    const source = this.host.sources.get(run.overview_tab_id);
    if (!owned || !source) return null;
    if (source.generation !== owned.generation || source.path !== run.overview_path) {
      if (run.phase === "overview" && !run.overview_relocated
          && new URL(owned.url).pathname === "/live" && source.mode === "live"
          && source.path !== "/live" && LIVE_OVERVIEW.test(source.path)) {
        await this.relocateOverview(run, owned, source);
        return null;
      }
      if (run.phase === "overview") throw new Error("LIVE prehľad zmenil stránku počas prípravy. Test sa zastavil.");
      return null;
    }
    // Výhradne vlastná karta: žiadny globálny výber ani náhradný zdroj.
    const snap = await this.api(`/live/snapshot?tab_id=${run.overview_tab_id}`);
    this.check(run);
    if (!snap || !snap.usable || !snap.source) {
      if (run.phase === "overview") {
        const reason = (snap?.reasons || []).join("; ");
        run.message = `Čakám na čerstvé LE aj LMEG vlastného LIVE prehľadu${reason ? ": " + reason : "."}`;
      }
      return null;
    }
    if (snap.source.tab_id !== run.overview_tab_id || snap.source.mode !== "live"
        || snap.source.path !== run.overview_path
        || snap.source.generation !== owned.generation) return null;
    const match = (snap.matches || []).find((row) => row.match_id === run.match_id) || null;
    return { snap, match };
  }
  async waitOwnDocument(run, tabId, role = "detail") {
    // Vlastná karta musí byť najprv naozaj commitnutá a načítaná; inak by okamžitý reload zrušil
    // rozbehnutú navigáciu a stránka by nikdy nevykonala svoje natívne požiadavky.
    const pattern = run.mode === "live" ? LIVE_DETAIL : DETAIL;
    // Rovnaký limit prípravy ako fázová kontrola; žiadny ďalší arbitrárny timeout.
    const deadline = run.phase_deadline ? run.phase_deadline * 1000 : Date.now() + 30000;
    for (;;) {
      const tab = await chrome.tabs.get(tabId).catch(() => null);
      if (!tab) throw new Error("Vlastná karta sa počas prípravy zatvorila. Test sa zastavil.");
      const loaded = (() => {
        try {
          const url = new URL(tab.url);
          return tab.status === "complete" && url.origin === this.host.config.origin
            && (role === "overview" ? LIVE_OVERVIEW.test(url.pathname)
              : pattern.exec(url.pathname)?.[2] === String(run.match_id));
        } catch { return false; }
      })();
      if (loaded) return tab;
      if (Date.now() >= deadline) throw new Error("Vlastná karta sa nenaložila v časovom limite. Test sa zastavil.");
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
  }
  async openLiveDetail(run) {
    await this.open(run, "detail", run.url);
    this.check(run);
    await this.waitOwnDocument(run, run.detail_tab_id);
    this.check(run);
    this.host.registerLive(run);
    run.registered = true;
    await this.phase(run, "baseline", "Zachytávam plnú úvodnú LM snímku vlastného detailu.");
    run.baseline_reload_at = this.host.now();
    await chrome.tabs.reload(run.detail_tab_id);
  }
  async drain(run) {
    const deadline = Date.now() + 8000;
    while (!this.drained(run)) {
      if (Date.now() >= deadline) throw new Error("Receiver nepotvrdil všetky zachytené dáta; výsledok nie je dokončený.");
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
  }
  async cleanup(run) {
    run.cleaning = true;
    for (const owned of run.owned || []) await this.closeOwned(run, owned);
    let deliveryError = null;
    try { await this.drain(run); } catch (error) { deliveryError = error; }
    const test = this.test(run);
    if (test) {
      if (run.previous_test) this.host.tests[run.match_id] = run.previous_test;
      else delete this.host.tests[run.match_id];
      this.host.persistTests();
    }
    if (run.restore_measure && this.host.settings.measure) await chrome.storage.local.set({ measure: false });
    return deliveryError;
  }
  async save(run) {
    const base = run.mode === "live" ? "/live" : "/prematch";
    const result = await this.api(`${base}/experiments/${run.experiment_id}/save`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ client: { instance: run.instance } }),
    });
    if (!result.ok || !result.files?.markdown || !result.files?.json || !result.files?.record) {
      throw new Error("Receiver nepotvrdil uloženie všetkých troch súborov reportu.");
    }
    const url = new URL(result.report_url, this.host.settings.receiverUrl);
    if (url.origin !== new URL(this.host.settings.receiverUrl).origin) throw new Error("Neplatná adresa lokálneho reportu.");
    run.report_url = url.href;
    run.files = result.files;
  }
  async stop(reason, phase = "aborted") {
    if (this.stopping) return this.stopping;
    if (!this.active()) return this.snapshot();
    this.stopping = this.stopRun(this.run, reason, phase);
    try { return await this.stopping; }
    finally { this.stopping = null; }
  }
  async stopRun(run, reason, phase) {
    run.phase = phase; // zneplatni rozpracované await kroky ešte pred prvým ďalším API volaním
    run.error = reason;
    run.message = reason;
    await chrome.alarms.clear(ALARM);
    const test = this.test(run);
    if (test) this.host.pause(reason, test.sport_tab_id ?? test.overview_tab_id);
    const deliveryError = await this.cleanup(run);
    if (deliveryError) run.message += ` Report sa neuložil: ${deliveryError.message || deliveryError}`;
    if (test && !deliveryError) {
      try { await this.save(run); }
      catch (error) { run.message += ` Report sa nepodarilo uložiť: ${error.message || error}`; }
    }
    await this.persist();
    if (run.report_url) await chrome.tabs.create({ url: run.report_url }).catch(() => {});
    return this.snapshot();
  }
  async cancel() {
    await this.ready;
    this.cancelRequested = true;
    while (this.starting) await new Promise((resolve) => setTimeout(resolve, 20));
    return this.stop("Test bol zastavený používateľom. Report vyhodnotí iba skutočne zachytené dáta.");
  }

  async tick() {
    await this.ready;
    if (this.busy || this.starting || !this.active()) return;
    this.busy = true;
    const run = this.run, host = this.host;
    try {
      this.check(run);
      if (this.cancelRequested) return await this.cancel();
      if (!host.settings.enabled || !host.settings.measure) throw new Error("Sledovanie alebo meranie bolo vypnuté.");
      if (host.now() > run.phase_deadline && run.phase !== "measuring") {
        const detail = run.mode === "live" && run.phase === "overview" ? ` ${run.message}` : "";
        throw new Error(`Stránka neposkytla potrebné dáta v časovom limite.${detail} Test sa zastavil bez ďalších pokusov.`);
      }
      const status = await this.api("/status");
      this.check(run);
      if (status.receiver_id !== run.receiver_id) throw new Error("Receiver sa reštartoval. Kontinuita merania sa stratila.");
      const test = this.test(run);
      if (run.registered && (!test || ["paused", "invalid"].includes(test.phase))) {
        throw new Error(test?.reason || "Zanikol výber meraného zápasu.");
      }
      for (const owned of run.owned) {
        if (owned.id === run.closing_tab) continue;
        const source = host.sources.get(owned.id);
        if (!source) throw new Error("Zaniklo sledovanie testovacej karty.");
        if (run.registered && (source.generation !== owned.generation
            || source.dropped !== owned.dropped || source.mdropped !== owned.mdropped)) {
          throw new Error("Generácia testovacej karty sa zmenila alebo sa stratili správy.");
        }
      }
      const experiments = run.mode === "live" ? status.capacity?.live_experiments : status.capacity?.prematch_experiments;
      const experiment = experiments?.find((row) => row.experiment_id === run.experiment_id);
      if (run.phase === "measuring" && experiment?.continuity?.status === "OBSERVED_BREAK") {
        throw new Error(`Meranie stratilo kontinuitu: ${experiment.continuity.reasons.join("; ")}`);
      }
      if (run.mode === "live" && run.phase === "discovering") {
        if (run.overview_tab_id === null) return await this.open(run, "overview", host.config.origin + "/live");
        run.overview_path ||= host.sources.get(run.overview_tab_id)?.path || null;
        await this.phase(run, "overview", "Čakám na potvrdenie zápasu v údajoch vlastného hlavného prehľadu.");
        return;
      }
      if (run.mode === "live" && run.phase === "overview") {
        const state = await this.overviewState(run);
        this.check(run);
        if (state?.match?.ended === true) throw new Error("Zápas sa už skončil podľa hlavného prehľadu. Test sa zastavil bez náhrady.");
        if (!state || !state.match || state.match.not_started !== false) return;
        run.overview_path = state.snap.source.path;
        return await this.openLiveDetail(run);
      }
      if (run.phase === "discovering") {
        if (run.detail_tab_id === null) return await this.open(run, "detail", run.url);
        if (!run.sport_id) return;
        const catalog = await this.api("/catalog");
        this.check(run);
        const node = catalog.nodes?.find((row) => row.type === "SUPERSPORT" && row.id === run.sport_id && row.url);
        if (!node) return;
        const url = new URL(node.url, host.config.origin);
        if (url.origin !== host.config.origin || !url.pathname.startsWith("/kurzy/") || DETAIL.test(url.pathname)
            || url.username || url.password) throw new Error("Katalóg neposkytol bezpečnú športovú URL.");
        await this.phase(run, "sport", "Pripravujem športovú kartu a jej prirodzenú ponuku.");
        return await this.open(run, "sport", url.href);
      }
      if (run.phase === "sport") {
        if (!this.sportReady(run)) return;
        const restAt = run.sport_rest_at;
        const offer = await this.api(`/prematch/snapshot?tab_id=${run.sport_tab_id}`);
        this.check(run);
        if (offer.status !== "SNAPSHOT_ONLY" || !this.sportReady(run) || run.sport_rest_at !== restAt) return;
        if (!offer.matches?.some((match) => match.match_id === run.match_id)) {
          throw new Error("Športová ponuka neobsahuje zvolený zápas. Vyber zápas z aktuálnej ponuky športovej stránky.");
        }
        for (const owned of run.owned) {
          const source = host.sources.get(owned.id);
          if (!source) throw new Error("Testovacia karta zanikla počas prípravy.");
          owned.generation = source.generation;
          owned.dropped = source.dropped;
          owned.mdropped = source.mdropped;
        }
        run.url = host.config.origin + host.sources.get(run.detail_tab_id).path;
        host.register(run);
        run.registered = true;
        await this.phase(run, "baseline", "Zachytávam kompletnú úvodnú snímku po pripravení športovej karty.");
        await chrome.tabs.update(run.detail_tab_id, { active: true });
        this.check(run);
        run.baseline_reload_at = host.now();
        await chrome.tabs.reload(run.detail_tab_id);
        return;
      }
      if (run.phase === "baseline") {
        if (run.closing_tab === run.detail_tab_id) {
          const closedPhase = run.mode === "live" ? "overview_only" : "sport_only";
          if (test.phase !== closedPhase || !test.closed_at) return;
          run.interval_started_at = test.closed_at;
          run.deadline_at = test.closed_at + (host.config.autoMeasureDurationMs ?? 900000) / 1000;
          await this.phase(run, "measuring", run.mode === "live"
            ? "LIVE: meriam aktualizácie iba z vlastného hlavného prehľadu. Detail je zatvorený."
            : "Meriam aktualizácie iba zo športovej karty. Detail je zatvorený.");
          await chrome.alarms.create(ALARM, { when: run.deadline_at * 1000 });
          return;
        }
        const baseline = experiment?.baseline;
        const initial = run.owned.find((tab) => tab.id === run.detail_tab_id);
        if (!baseline || !this.drained(run) || experiment.instance !== run.instance
            || baseline.tab_id !== run.detail_tab_id || baseline.generation !== initial.generation
            || !Number.isFinite(baseline.started_at) || baseline.started_at < run.baseline_reload_at
            || baseline.at < run.baseline_reload_at) return;
        const comparable = experiment.baseline.priced_count ?? experiment.baseline.cell_count;
        if (!comparable) throw new Error("Úvodná snímka neobsahuje porovnateľné ceny.");
        // Daj viazanej karte čas na prirodzený návrat do popredia ešte pred začiatkom intervalu.
        const bound = run.mode === "live" ? "overview" : "sport";
        if (!run[bound + "_focused"]) {
          await chrome.tabs.update(run[bound + "_tab_id"], { active: true });
          run[bound + "_focused"] = true;
          return;
        }
        run.closing_tab = run.detail_tab_id;
        await this.persist();
        this.check(run);
        await this.closeOwned(run, run.owned.find((tab) => tab.id === run.detail_tab_id));
        return;
      }
      if (run.phase === "measuring" && run.mode === "live") {
        const overview = host.sources.get(run.overview_tab_id);
        if (!overview?.lastResponse || host.now() - overview.lastResponse.at > 15) {
          throw new Error("Hlavný prehľad stratil potvrdený kontakt s receiverom. Test sa zastavil.");
        }
        const state = await this.overviewState(run);
        this.check(run);
        if (state) {
          if (!state.match) throw new Error("Zápas zmizol z hlavného prehľadu LIVE. Test sa zastavil.");
          if (state.match.ended === true) {
            throw new Error("Zápas sa skončil podľa hlavného prehľadu. Test sa zastavil bez náhrady.");
          }
        }
        if (host.now() < run.deadline_at) return;
        if (!host.end(test)) throw new Error("Interval sa nepodarilo ukončiť na pôvodnom hlavnom prehľade.");
        await this.phase(run, "control", "Interval skončil. Otváram ten istý LIVE detail pre kontrolnú snímku.");
        return await this.open(run, "control", run.url);
      }
      if (run.phase === "measuring") {
        const sport = host.sources.get(run.sport_tab_id);
        if (!sport.lastResponse || host.now() - sport.lastResponse.at > 15) {
          throw new Error("Športová karta stratila potvrdený kontakt s receiverom. Test sa zastavil.");
        }
        if (host.now() < run.deadline_at) return;
        if (!host.end(test)) throw new Error("Interval sa nepodarilo ukončiť na pôvodnej športovej karte.");
        await this.phase(run, "control", "Interval skončil. Otváram ten istý detail pre kontrolnú snímku.");
        return await this.open(run, "control", run.url);
      }
      if (run.phase === "control") {
        if (!experiment?.final || !this.drained(run)) return;
        const control = run.owned.find((tab) => tab.id === run.control_tab_id);
        if (experiment.instance !== run.instance || experiment.final.tab_id !== run.control_tab_id
            || experiment.final.generation !== control?.generation) {
          throw new Error("Kontrolnú snímku poskytla iná karta alebo generácia. Automatický test sa zastavil.");
        }
        await this.phase(run, "saving", "Porovnávam snímky a ukladám report aj filtrovaný záznam dôkazov.");
        await this.save(run);
        this.check(run);
        await this.cleanup(run);
        this.check(run);
        run.phase = "complete";
        run.message = "Test je dokončený. Report a surové dáta sú uložené.";
        await chrome.alarms.clear(ALARM);
        await this.persist();
        await chrome.tabs.create({ url: run.report_url });
      }
    } catch (error) {
      if (this.active(run)) await this.stop(String(error.message || error), "error");
    } finally { this.busy = false; }
  }
}

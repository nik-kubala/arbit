// Per-bookmaker Proxy konfigurácia a centralizovaný banner výpadkov (Wave 2B)
// Neobsahuje žiadnu citlivú hodnotu v DOM ani v GET odpovediach; heslá sú write-only.

(function () {
  function escHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtDur(sec) {
    if (!Number.isFinite(sec) || sec < 0) return "–";
    const s = Math.floor(sec);
    if (s < 60) return `${s} s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m} min ${s % 60} s`;
    const h = Math.floor(m / 60);
    return `${h} h ${m % 60} min`;
  }

  function fmtTs(ts) {
    if (!Number.isFinite(ts) || ts <= 0) return "–";
    return new Date(ts * 1000).toLocaleString("sk-SK");
  }

  // ------------------------------------------------------------------ Outage notifications (Inspector-only)

  const bannerStates = new WeakMap();

  async function loadOutageBanner(bar = document.getElementById("outage-bar")) {
    if (!bar) return;
    let state = bannerStates.get(bar);
    if (!state) bannerStates.set(bar, state = { revision: 0 });
    const revision = ++state.revision;
    try {
      const r = await fetch("/api/outages", { cache: "no-store" });
      if (!r.ok) return;
      const data = await r.json();
      if (bannerStates.get(bar) === state && state.revision === revision) {
        renderOutageBanner(bar, data, state);
      }
    } catch (_) {
      // Tiché preskočenie pri reštarte Inspectora
    }
  }

  function outageTitle(inc) {
    const recovered = inc.kind === "recovery";
    return recovered
      ? `Obnovené: ${inc.bookmaker} (výpadok trval ${fmtDur(inc.duration_sec)})`
      : inc.state === "ACCESS_STOP"
        ? `ACCESS-STOP: ${inc.bookmaker} (trvalé zastavenie, bez opakovania)`
        : `Výpadok (${inc.state}): ${inc.bookmaker} · trvá ${fmtDur(inc.duration_sec)}`;
  }

  function outageDetail(inc) {
    return `začiatok ${fmtTs(inc.started_at)}${inc.recovered_at ? ` · obnova ${fmtTs(inc.recovered_at)}` : ""}${inc.reason ? ` · dôvod: ${inc.reason}` : ""}`;
  }

  function renderOutageBanner(bar, data, state) {
      const visible = [
        ...(data.active_alerts || []),
        ...(data.notifications || []).filter(
          (inc) => inc.kind === "recovery" && !inc.acknowledged
        ),
      ];
      if (!visible.length) {
        if (state.structSig !== "" || bar.innerHTML !== "") {
          bar.innerHTML = "";
          state.structSig = "";
        }
        return;
      }
      const structSig = JSON.stringify(
        visible.map((inc) => [
          inc.incident_id,
          inc.kind || "",
          inc.state || "",
          Boolean(inc.acknowledged),
          inc.bookmaker || "",
          inc.started_at || 0,
          inc.recovered_at || 0,
          inc.reason || "",
        ])
      );
      const existing = bar.querySelectorAll("[data-outage-item]");
      if (state.structSig === structSig && existing.length === visible.length) {
        visible.forEach((inc, idx) => {
          const titleEl = existing[idx].querySelector("[data-outage-title]");
          const nextTitle = outageTitle(inc);
          if (titleEl && titleEl.textContent !== nextTitle) titleEl.textContent = nextTitle;
        });
        return;
      }
      state.structSig = structSig;
      bar.innerHTML = visible.map((inc) => {
        const recovered = inc.kind === "recovery";
        const cls = recovered ? "ok" : (inc.state === "ACCESS_STOP" || inc.state === "BLOCKED" ? "bad" : "warn");
        const title = outageTitle(inc);
        const detail = outageDetail(inc);
        return `<div class="banner ${cls} outage-banner" data-outage-item="${escHtml(inc.incident_id)}">
          <div class="outage-main"><b data-outage-title>${escHtml(title)}</b> <span class="dim">${escHtml(detail)}</span></div>
          <div class="outage-actions">${inc.acknowledged ? '<span class="dim">Potvrdené</span>' : `<button type="button" class="btn" data-outage-ack="${escHtml(inc.incident_id)}">Potvrdiť</button>`}</div>
        </div>`;
      }).join("");
      bar.querySelectorAll("[data-outage-ack]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          if (bannerStates.get(bar) !== state) return;
          const id = btn.getAttribute("data-outage-ack");
          btn.disabled = true;
          try {
            const response = await fetch("/api/outages/ack", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ incident_id: id }),
            });
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const result = await response.json();
            if (result.ok !== true) throw new Error("ACK nepotvrdené");
            if (bannerStates.get(bar) !== state) return;
            ++state.revision; // GET started before this ACK must not restore the button.
            renderOutageBanner(bar, result.outages, state);
          } catch (error) {
            if (bannerStates.get(bar) !== state || !bar.contains(btn)) return;
            let message = btn.parentElement.querySelector('[role="alert"]');
            if (!message) {
              message = document.createElement("span");
              message.className = "outage-alert";
              message.setAttribute("role", "alert");
              btn.after(message);
            }
            message.textContent = `Incident sa nepodarilo potvrdiť: ${error.message}`;
            btn.disabled = false;
            return;
          }
        });
      });
  }

  // ------------------------------------------------------------------ Per-bookmaker Proxy UI

  async function renderProxyView(host) {
    const app = host || document.getElementById("proxy-host") || document.getElementById("app");
    if (!app) return;
    app.innerHTML = '<div class="arb"><div class="arb-in"><div class="card"><h3>Proxy konfigurácia</h3><p class="note">Načítavam…</p></div></div></div>';
    let data;
    try {
      const r = await fetch("/api/proxies", { cache: "no-store" });
      if (!r.ok) throw new Error(String(r.status));
      data = await r.json();
    } catch (e) {
      app.innerHTML = `<div class="arb"><div class="arb-in"><div class="card"><div class="banner bad">Nepodarilo sa načítať /api/proxies: ${escHtml(e.message)}</div></div></div></div>`;
      return;
    }
    const items = data.bookmakers || [];
    const cards = items.map((b) => {
      const monaco = b.bookmaker === "monacobet";
      const required = monaco || !!b.proxy_authorization_kind;
      const lt = b.last_test || null;
      const testLine = lt
        ? `<span class="tag ${lt.ok ? "ok" : "bad"}">${lt.ok ? "OK" : "Zlyhalo"}${lt.latency_ms != null ? ` (${lt.latency_ms} ms)` : ""}</span> <span class="dim">${escHtml(lt.detail || lt.error || "")} · ${escHtml(fmtTs(lt.tested_at))}</span>`
        : '<span class="dim">zatiaľ netestované</span>';
      const authNote = b.proxy_authorization_note || b.authorization_note || "";
      const restr = b.active_restriction && !(b.bookmaker === "tipos" && b.active_restriction === "ACCESS-STOP")
        ? `<span class="tag bad">Obmedzenie: ${escHtml(b.active_restriction)} (zachované)</span>`
        : "";
      const effCls = b.effective_route?.startsWith("blocked:") ? "bad" : b.effective_route === "direct" ? "stale" : "ok";
      return `<div class="card" data-proxy-book="${escHtml(b.bookmaker)}">
        <div class="px-head">
          <h3>${escHtml(b.bookmaker_name || b.bookmaker)}${required ? " · iba proxy" : ""}</h3>
          <span class="tag ${effCls}">Efektívna trasa: <span class="mono">${escHtml(b.effective_route || "neznáma")}</span></span>
          ${b.has_address ? '<span class="tag">Adresa uložená (skrytá)</span>' : ""}
          ${b.has_credentials ? '<span class="tag ok">Prihlasovacie údaje uložené (skryté)</span>' : ""}
          ${restr}
        </div>
        ${authNote ? `<p class="note" style="margin:0 0 10px">${escHtml(authNote)}</p>` : ""}
        ${monaco ? '<p>Uloženie samo neobnoví zber. Nová trasa sa použije po obnove alebo reštarte.</p>' : ""}
        <div class="px-grid">
          <label class="px-chk"><input type="checkbox" data-f="enabled" ${required ? "disabled checked" : b.enabled ? "checked" : ""}> Proxy zapnutá</label>
          <label class="px-field">Protokol
            <select data-f="protocol">
              ${["http", "https", "socks5", "socks5h"].map((p) => `<option value="${p}"${b.protocol === p ? " selected" : ""}>${p}</option>`).join("")}
            </select>
          </label>
          <label class="px-field">Host
            <input type="password" autocomplete="off" data-f="host" placeholder="${b.has_address ? "ponechať" : "verejná adresa"}">
          </label>
          <label class="px-field">Port
            <input type="number" data-f="port" min="1" max="65535" placeholder="${b.has_address ? "ponechať" : "8080"}">
          </label>
          <label class="px-field">Používateľ (voliteľné)
            <input type="password" data-f="username" autocomplete="off">
          </label>
          <label class="px-field">Heslo (prázdne = ponechať)
            <input type="password" data-f="password" value="" placeholder="${b.has_credentials ? "••••••••" : ""}" autocomplete="new-password">
          </label>
        </div>
        <div class="px-actions">
          <button type="button" class="btn primary" data-proxy-save="${escHtml(b.bookmaker)}">Uložiť</button>
          <button type="button" class="btn" data-proxy-test="${escHtml(b.bookmaker)}">Otestovať spojenie</button>
          ${b.has_credentials ? `<label class="chk"><input type="checkbox" data-f="clear_credentials"> Vymazať uložené prihlasovacie údaje</label>` : ""}
          ${monaco && b.active_restriction ? `<button type="button" class="btn" data-proxy-resume ${b.resume_allowed && b.revision ? "" : "disabled"}>Overiť uloženú proxy a obnoviť zber</button>` : ""}
          <span class="spacer"></span>
          <span class="px-status" role="status" data-proxy-status>${testLine}</span>
        </div>
      </div>`;
    }).join("");

    app.innerHTML = `<div class="arb"><div class="arb-in"><div class="card">
      <h3>Proxy konfigurácia stávkoviek</h3>
      <p class="note">Test vždy použije proxy, aj keď je vypnutá. Overí tunel na neutrálny cieľ bez kontaktovania stávkovky. Nič neuloží ani nezapne. Pri chybe sa trasa automaticky neprepne na DIRECT.</p>
      <p class="note">Prázdne polia ponechajú uložené hodnoty. Pri zmene hostiteľa, portu alebo protokolu zadajte uložené meno a heslo znova alebo ich vymažte.</p>
      <p class="note">Pozor: HTTP aj SOCKS5 prenášajú prihlasovacie údaje k proxy nešifrovane. HTTPS overuje certifikát proxy. SOCKS5 aj SOCKS5h používajú vzdialené DNS.</p>
      <p class="note" style="margin-bottom:0">Súbor: <span class="mono" style="overflow-wrap:anywhere">${escHtml(data.config_path || "")}</span> · SOCKS5 podpora: <span class="tag ${data.socks5_supported ? "ok" : "warn"}">${data.socks5_supported ? "dostupná (PySocks)" : "PySocks nenainštalovaný (SOCKS5 zlyhá fail-closed)"}</span></p>
    </div>${cards}</div></div>`;

    app.querySelectorAll("[data-proxy-book]").forEach((card) => {
      const bk = card.getAttribute("data-proxy-book");
      const statusEl = card.querySelector("[data-proxy-status]");
      const readForm = () => {
        const enabled = card.querySelector('[data-f="enabled"]').checked;
        const protocol = card.querySelector('[data-f="protocol"]').value;
        const host = card.querySelector('[data-f="host"]').value.trim();
        const portRaw = card.querySelector('[data-f="port"]').value.trim();
        const username = card.querySelector('[data-f="username"]').value.trim();
        const password = card.querySelector('[data-f="password"]').value;
        const clearEl = card.querySelector('[data-f="clear_credentials"]');
        const payload = {
          bookmaker: bk,
          config_revision: row.config_revision ?? null,
          enabled,
          protocol,
          host,
          port: portRaw ? Number(portRaw) : null,
          username,
        };
        if (password) payload.password = password;
        if (clearEl && clearEl.checked) payload.clear_credentials = true;
        return payload;
      };

      const row = items.find(b => b.bookmaker === bk);
      const resume = card.querySelector("[data-proxy-resume]");
      const save = card.querySelector("[data-proxy-save]");
      const test = card.querySelector("[data-proxy-test]");
      let requested = false;
      async function act(kind) {
        let body;
        if (kind === "resume") {
          if (!row.resume_allowed || !row.revision || requested ||
              !confirm("Potvrdzujete, že ďalší prístup k MonacoBetSK je povolený? Overíme uloženú proxy a požiadame o obnovu zberu. Neuložené zmeny sa nepoužijú.")) return;
          body = { bookmaker: bk, confirmed: true, revision: row.revision };
        } else {
          body = readForm();
          if (kind === "test") body.enabled = true;
        }
        save.disabled = test.disabled = true;
        if (resume) resume.disabled = true;
        statusEl.textContent = kind === "save" ? "Ukladám…" : "Overujem proxy…";
        try {
          const r = await fetch(`/api/proxies/${kind}`, { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body) });
          const res = await r.json();
          if (!r.ok || res.ok !== true) {
            const failure = res.test || res;
            statusEl.textContent = `Zlyhalo: ${failure.detail || failure.error || `HTTP ${r.status}`}`;
          } else if (kind === "save") {
            await renderProxyView(app);
          } else if (kind === "resume") {
            requested = true;
            statusEl.textContent = "Žiadosť prijatá. O pár sekúnd znova otvorte Proxy a skontrolujte stav.";
          } else {
            statusEl.textContent = `Proxy overená${res.test?.latency_ms != null ? ` (${res.test.latency_ms} ms)` : ""}. Zmeny neboli uložené.`;
          }
        } catch {
          statusEl.textContent = "Inspector neodpovedal. Načítajte stav znova.";
        } finally {
          save.disabled = test.disabled = false;
          if (resume) resume.disabled = requested || !row.resume_allowed || !row.revision;
        }
      }
      resume?.addEventListener("click", () => act("resume"));
      save.addEventListener("click", () => act("save"));
      test.addEventListener("click", () => act("test"));
    });
  }

  window.renderProxyView = renderProxyView;
  window.loadOutageBanner = loadOutageBanner;
  // Hostiteľ pri odchode zo stránky zavolá vrátený unmount.
  window.mountOutageBanner = function (bar) {
    const state = { revision: 0, structSig: null };
    bannerStates.set(bar, state);
    loadOutageBanner(bar);
    const timer = setInterval(() => {
      if (bannerStates.get(bar) === state) loadOutageBanner(bar);
    }, 10000);
    return () => {
      clearInterval(timer);
      if (bannerStates.get(bar) === state) bannerStates.delete(bar);
    };
  };
  window.addEventListener("DOMContentLoaded", () => {
    const bar = document.getElementById("outage-bar");
    if (bar) window.mountOutageBanner(bar);
  });
})();

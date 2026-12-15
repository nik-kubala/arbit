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

  function renderOutageBanner(bar, data, state) {
      const visible = [
        ...(data.active_alerts || []),
        ...(data.notifications || []).filter(
          (inc) => inc.kind === "recovery" && !inc.acknowledged
        ),
      ];
      if (!visible.length) {
        bar.innerHTML = "";
        return;
      }
      bar.innerHTML = visible.map((inc) => {
        const recovered = inc.kind === "recovery";
        const cls = recovered ? "ok" : (inc.state === "ACCESS_STOP" || inc.state === "BLOCKED" ? "bad" : "warn");
        const title = recovered
          ? `Obnovené: ${inc.bookmaker} (výpadok trval ${fmtDur(inc.duration_sec)})`
          : inc.state === "ACCESS_STOP"
            ? `ACCESS-STOP: ${inc.bookmaker} (trvalé zastavenie, bez opakovania)`
            : `Výpadok (${inc.state}): ${inc.bookmaker} · trvá ${fmtDur(inc.duration_sec)}`;
        const detail = `začiatok ${fmtTs(inc.started_at)}${inc.recovered_at ? ` · obnova ${fmtTs(inc.recovered_at)}` : ""}${inc.reason ? ` · dôvod: ${inc.reason}` : ""}`;
        return `<div class="banner ${cls}" style="margin:6px 14px;display:flex;align-items:center;gap:10px;justify-content:space-between">
          <div><b>${escHtml(title)}</b> <span class="dim">${escHtml(detail)}</span></div>
          ${inc.acknowledged ? '<span class="dim">Potvrdené</span>' : `<button class="btn" data-outage-ack="${escHtml(inc.incident_id)}">Potvrdiť</button>`}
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

  async function renderProxyView() {
    const app = document.getElementById("app");
    if (!app) return;
    app.innerHTML = '<div class="arb"><div class="arb-in"><div class="card"><h3>Proxy konfigurácia</h3><p class="note">Načítavam…</p></div></div></div>';
    let data;
    try {
      const r = await fetch("/api/proxies", { cache: "no-store" });
      data = await r.json();
    } catch (e) {
      app.innerHTML = `<div class="arb"><div class="arb-in"><div class="card"><div class="banner bad">Nepodarilo sa načítať /api/proxies: ${escHtml(e.message)}</div></div></div></div>`;
      return;
    }
    const items = data.bookmakers || [];
    const cards = items.map((b) => {
      const lt = b.last_test || null;
      const testLine = lt
        ? `<span class="tag ${lt.ok ? "ok" : "bad"}">${lt.ok ? "OK" : "Zlyhalo"}${lt.latency_ms != null ? ` (${lt.latency_ms} ms)` : ""}</span> <span class="dim">${escHtml(lt.detail || lt.error || "")} · ${escHtml(fmtTs(lt.tested_at))}</span>`
        : '<span class="dim">zatiaľ netestované</span>';
      const authNote = b.proxy_authorization_note || b.authorization_note || "";
      const restr = b.active_restriction && !(b.bookmaker === "tipos" && b.active_restriction === "ACCESS-STOP")
        ? `<span class="tag bad">Obmedzenie: ${escHtml(b.active_restriction)} (zachované)</span>`
        : "";
      const effCls = b.effective_route === "direct" ? "stale" : "ok";
      return `<div class="card" data-proxy-book="${escHtml(b.bookmaker)}" style="margin-bottom:14px">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px">
          <h3 style="margin:0;text-transform:capitalize">${escHtml(b.bookmaker)}</h3>
          <span class="tag ${effCls}">Efektívna trasa: <span class="mono">${escHtml(b.effective_route || "direct")}</span></span>
          ${b.has_credentials ? '<span class="tag ok">Prihlasovacie údaje uložené (skryté)</span>' : ""}
          ${restr}
        </div>
        ${authNote ? `<p class="note" style="margin:0 0 8px">${escHtml(authNote)}</p>` : ""}
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;align-items:end">
          <label><input type="checkbox" data-f="enabled" ${b.enabled ? "checked" : ""}> Proxy zapnutá</label>
          <label>Protokol<br>
            <select data-f="protocol" style="width:100%">
              ${["http", "https", "socks5", "socks5h"].map((p) => `<option value="${p}"${b.protocol === p ? " selected" : ""}>${p}</option>`).join("")}
            </select>
          </label>
          <label>Host<br><input type="text" data-f="host" value="${escHtml(b.host || "")}" placeholder="127.0.0.1" style="width:100%"></label>
          <label>Port<br><input type="number" data-f="port" min="1" max="65535" value="${b.port != null ? escHtml(b.port) : ""}" placeholder="8080" style="width:100%"></label>
          <label>Používateľ (voliteľné)<br><input type="text" data-f="username" value="${escHtml(b.username || "")}" autocomplete="off" style="width:100%"></label>
          <label>Heslo (voliteľné, prázdne = ponechať)<br><input type="password" data-f="password" value="" placeholder="${b.has_credentials ? "••••••••" : ""}" autocomplete="new-password" style="width:100%"></label>
        </div>
        <div style="margin-top:10px;display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <button class="btn primary" data-proxy-save="${escHtml(b.bookmaker)}">Uložiť</button>
          <button class="btn" data-proxy-test="${escHtml(b.bookmaker)}">Otestovať spojenie</button>
          ${b.has_credentials ? `<label class="note"><input type="checkbox" data-f="clear_credentials"> Vymazať uložené prihlasovacie údaje</label>` : ""}
          <span class="spacer"></span>
          <span data-proxy-status>${testLine}</span>
        </div>
      </div>`;
    }).join("");

    app.innerHTML = `<div class="arb"><div class="arb-in"><div class="card" style="margin-bottom:14px">
      <h3>Nezávislá proxy konfigurácia stávkoviek</h3>
      <p class="note">Každá stávkovka má nezávislú konfiguráciu (fail-closed: pri zlyhaní proxy sa NIKDY neprepne na priame spojenie). Test overuje iba dosiahnuteľnosť proxy servera a neposiela požiadavky na stávkovky. Heslá sa ukladajú oddelene (0600) a nevracajú sa v GET odpovediach.</p>
      <p class="note">Súbor: <span class="mono" style="overflow-wrap:anywhere">${escHtml(data.config_path || "")}</span> · SOCKS5 podpora: <span class="tag ${data.socks5_supported ? "ok" : "warn"}">${data.socks5_supported ? "dostupná (PySocks)" : "PySocks nenainštalovaný (SOCKS5 zlyhá fail-closed)"}</span></p>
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

      card.querySelector("[data-proxy-save]").addEventListener("click", async () => {
        statusEl.innerHTML = '<span class="dim">Ukladám…</span>';
        const r = await fetch("/api/proxies/save", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(readForm()),
        });
        const res = await r.json();
        if (!r.ok) {
          statusEl.innerHTML = `<span class="tag bad">Chyba: ${escHtml(res.error || r.status)}</span>`;
          return;
        }
        renderProxyView();
      });

      card.querySelector("[data-proxy-test]").addEventListener("click", async () => {
        statusEl.innerHTML = '<span class="dim">Testujem spojenie na proxy…</span>';
        const r = await fetch("/api/proxies/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(readForm()),
        });
        const res = await r.json();
        const lt = res.test || res;
        statusEl.innerHTML = `<span class="tag ${lt.ok ? "ok" : "bad"}">${lt.ok ? "OK" : "Zlyhalo"}${lt.latency_ms != null ? ` (${lt.latency_ms} ms)` : ""}</span> <span class="dim">${escHtml(lt.detail || lt.error || "")}</span>`;
      });
    });
  }

  window.renderProxyView = renderProxyView;
  window.loadOutageBanner = loadOutageBanner;
  // Hostiteľ pri odchode zo stránky zavolá vrátený unmount.
  window.mountOutageBanner = function (bar) {
    const state = { revision: 0 };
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

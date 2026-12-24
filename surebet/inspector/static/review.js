/* Dedikovaná karta Identita, Učenie & Review Queue (Wave 1 C10).
   Zobrazuje stavy mapovaní (VERIFIED, CANDIDATE, QUARANTINED, REJECTED/REVOKED),
   aktivitu učenia, 3-kategóriovú Review Queue (identity / market_classification / odds_anomaly)
   a bezpečný XLSX export + dvojstupňový preview → potvrdený import. */
"use strict";

window.mountReviewView = function mountReviewView(host) {
  const view = document.createElement("section");
  view.className = "arb";
  view.innerHTML = '<div class="arb-in stack"><div class="boot">Načítavam Review Queue…</div></div>';
  host.replaceChildren(view);
  const root = view.firstElementChild;
  const byId = (id) => root.querySelector(`#${id}`);
  const attached = () => view.isConnected && view.parentNode === host;
  const xlsxHeaders = { "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" };

  const R = {
    cat: "",
    book: "",
    status: "pending",
    queue: null,
    learning: null,
    err: null,
    preview: null,
    busy: false,
    applyResult: null,
  };
  let loadId = 0;

  function escHtml(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function fetchJson(url, opts) {
    const res = await fetch(url, { ...opts, mode: "same-origin", credentials: "same-origin", redirect: "error" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function loadReviewData() {
    const id = ++loadId;
    R.err = null;
    try {
      const qs = new URLSearchParams();
      if (R.cat) qs.set("category", R.cat);
      if (R.book) qs.set("bookmaker", R.book);
      if (R.status) qs.set("status", R.status);
      const [q, l] = await Promise.all([
        fetchJson(`/api/review/queue?${qs.toString()}`),
        fetchJson("/api/identity/learning"),
      ]);
      if (id !== loadId || !attached()) return;
      R.queue = q;
      R.learning = l;
    } catch (e) {
      if (id !== loadId || !attached()) return;
      R.err = e.message || String(e);
    }
    renderReviewContent();
  }

  function exportUrl() {
    const qs = new URLSearchParams();
    if (R.cat) qs.set("category", R.cat);
    if (R.book) qs.set("bookmaker", R.book);
    if (R.status) qs.set("status", R.status);
    return `/api/review/export.xlsx?${qs.toString()}`;
  }

  function renderLearningSection() {
    const l = R.learning;
    if (!l || !l.available) {
      return '<div class="card"><h3>Identita &amp; adaptívne učenie</h3><p class="note">Register identity nie je momentálne dostupný alebo neobsahuje záznamy učenia.</p></div>';
    }
    const cnt = l.counts || {};
    const badges = [
      ["VERIFIED", "Overené", "ok"],
      ["CANDIDATE", "Kandidáti", "warn"],
      ["QUARANTINED", "V karanténe", "bad"],
      ["REJECTED", "Zamietnuté", "stale"],
      ["REVOKED", "Revokované", "stale"],
    ].map(([k, lbl, cls]) => `<span class="tag ${cls}">${lbl}: <b>${escHtml(cnt[k] || 0)}</b></span>`).join(" ");

    const quar = (l.states && l.states.QUARANTINED) || [];
    const verified = (l.states && l.states.VERIFIED) || [];
    const autoLearned = verified.filter((x) => String(x.provenance || "").startsWith("auto:"));
    const activity = (l.activity || []).slice(0, 15);

    return `<div class="card">
      <h3>Identita &amp; adaptívne učenie</h3>
      <div class="rq-badges">${badges}
        <span class="tag ok">Automaticky naučené: <b>${autoLearned.length}</b></span>
      </div>
      ${quar.length ? `<div class="banner warn" style="margin-bottom:10px"><div><b>Konflikty / Karanténa (${quar.length}):</b> tieto mapovania sú okamžite vyradené z overenej publikácie, kým ich nepotvrdíte alebo neodmietnete.</div></div>
        <div class="an-scroll"><table class="tbl"><tr><th>Typ</th><th>Stávkovka</th><th>Šport</th><th>Natívny názov</th><th>Navrhovaný kanonický</th><th>Dôvod</th></tr>
        ${quar.slice(0, 20).map((x) => `<tr><td class="mono">${escHtml(x.kind)}</td><td>${escHtml(x.bookmaker)}</td><td>${escHtml(x.sport)}</td><td class="mono">${escHtml(x.native)}</td><td class="mono">${escHtml(x.canonical)}</td><td>${escHtml(x.reason || "")}</td></tr>`).join("")}
        </table></div>` : '<p class="note">Žiadne mapovania v karanténe.</p>'}
      <details style="margin-top:8px"><summary>Posledná aktivita učenia a auditu (${activity.length})</summary>
        ${activity.length ? `<div class="an-scroll" style="margin-top:6px"><table class="tbl"><tr><th>Čas</th><th>Predmet</th><th>Akcia</th><th>Detail</th></tr>
        ${activity.map((a) => `<tr><td class="mono">${escHtml(new Date((a.at || 0) * 1000).toISOString().slice(0, 19).replace("T", " "))}</td><td class="mono">${escHtml(a.subject)}</td><td><b>${escHtml(a.action)}</b></td><td class="dim">${escHtml(a.detail)}</td></tr>`).join("")}
        </table></div>` : '<p class="note">Zatiaľ bez zaznamenanej aktivity učenia.</p>'}
      </details>
    </div>`;
  }

  function renderPreviewBox() {
    if (!R.preview) return "";
    const { data: p, name } = R.preview;
    const s = p.summary || {};
    const canApply = !R.busy && (s.valid || 0) > 0 && !p.already_applied && /^[a-f0-9]{64}$/.test(p.import_hash);
    return `<div class="card rq-preview">
      <h3>Náhľad XLSX importu (${escHtml(name)}) — bez zápisu do databázy</h3>
      <div class="rq-badges">
        <span class="tag ok">Platné zmeny: <b>${escHtml(s.valid || 0)}</b></span>
        <span class="tag bad">Konflikty: <b>${escHtml(s.conflicts || 0)}</b></span>
        <span class="tag bad">Neplatné riadky: <b>${escHtml(s.invalid || 0)}</b></span>
        <span class="tag stale">Už vyriešené: <b>${escHtml(s.already_resolved || 0)}</b></span>
        <span class="tag stale">Ponechané prázdne: <b>${escHtml(s.skipped_unresolved || 0)}</b></span>
      </div>
      ${p.already_applied ? '<div class="banner warn">Tento súbor už bol v minulosti aplikovaný (idempotentný import).</div>' : ""}
      ${(p.valid_changes || []).length ? `<div class="an-scroll"><table class="tbl"><tr><th>Riadok</th><th>Proposal ID</th><th>Kategória</th><th>Rozhodnutie</th><th>Cieľ</th><th>Očakávaný dopad</th></tr>
        ${p.valid_changes.slice(0, 50).map((c, idx) => `<tr><td class="mono">${escHtml(c.row)}</td><td class="mono">${escHtml(c.proposal_id)}</td><td>${escHtml(c.category)}</td><td><b>${escHtml(c.decision)}</b></td><td class="mono">${escHtml(c.target_canonical || "–")}</td><td class="dim">${escHtml((p.expected_effects[idx] && p.expected_effects[idx].effect) || "")}</td></tr>`).join("")}
      </table></div>` : ""}
      ${(p.conflicts || []).length ? `<div class="banner bad" style="margin-top:8px"><div><b>Konflikty (${p.conflicts.length}):</b> ${p.conflicts.slice(0, 10).map((x) => `${escHtml(x.proposal_id || "riadok " + x.row)}: ${escHtml(x.error)}`).join(" · ")}</div></div>` : ""}
      ${(p.invalid_rows || []).length ? `<div class="banner bad" style="margin-top:8px"><div><b>Neplatné riadky (${p.invalid_rows.length}):</b> ${p.invalid_rows.slice(0, 10).map((x) => `riadok ${escHtml(x.row)}: ${escHtml(x.error)}`).join(" · ")}</div></div>` : ""}
      <div class="rq-apply-row">
        <input id="rq-author" type="text" value="operator" placeholder="Autor rozhodnutia">
        <button id="rq-apply" class="btn primary" type="button" ${canApply ? "" : "disabled"}>Potvrdiť a transakčne aplikovať (${escHtml(s.valid || 0)})</button>
        <button id="rq-cancel-prev" class="btn" type="button" ${R.busy ? "disabled" : ""}>Zrušiť náhľad</button>
      </div>
    </div>`;
  }

  function renderReviewContent() {
    if (!attached()) return;
    const q = R.queue;
    const stats = (q && q.stats) || { total: 0, pending: 0, by_category: {} };
    const proposals = (q && q.proposals) || [];
    root.innerHTML = `
      ${R.err ? `<div class="banner bad">${escHtml(R.err)}</div>` : ""}
      ${R.applyResult ? `<div class="banner ok">Import aplikovaný: ${escHtml(R.applyResult.applied)} zmien${R.applyResult.idempotent_replay ? " (opakované nahratie — bez duplikácie)" : ""}.</div>` : ""}
      ${renderLearningSection()}
      <div class="card">
        <h3 class="rq-head">
          Na kontrolu: ${escHtml(stats.pending || 0)} · budúce zápasy: ${escHtml(stats.by_category?.identity?.pending || 0)} · po začiatku: ${escHtml(stats.archived || 0)} · bez času: ${escHtml(stats.undated || 0)}
          <span class="spacer"></span>
          <a class="btn" href="${escHtml(exportUrl())}" download>Stiahnuť XLSX</a>
        </h3>
        <div class="rq-toolbar">
          <label class="rq-field">Kategória
            <select id="rq-cat">
              <option value="" ${R.cat === "" ? "selected" : ""}>Všetky</option>
              <option value="identity" ${R.cat === "identity" ? "selected" : ""}>identity</option>
              <option value="market_classification" ${R.cat === "market_classification" ? "selected" : ""}>market_classification</option>
              <option value="odds_anomaly" ${R.cat === "odds_anomaly" ? "selected" : ""}>odds_anomaly</option>
            </select>
          </label>
          <label class="rq-field">Stav
            <select id="rq-status">
              <option value="pending" ${R.status === "pending" ? "selected" : ""}>Na kontrolu</option>
              <option value="archived" ${R.status === "archived" ? "selected" : ""}>Archív po začiatku (bez zmeny rozhodnutia)</option>
              <option value="undated" ${R.status === "undated" ? "selected" : ""}>Neúplný čas zápasu</option>
              <option value="deferred" ${R.status === "deferred" ? "selected" : ""}>Odložené</option>
              <option value="all" ${R.status === "all" ? "selected" : ""}>Všetky</option>
              <option value="approved" ${R.status === "approved" ? "selected" : ""}>approved</option>
              <option value="corrected" ${R.status === "corrected" ? "selected" : ""}>corrected</option>
              <option value="rejected" ${R.status === "rejected" ? "selected" : ""}>rejected</option>
              <option value="quarantined" ${R.status === "quarantined" ? "selected" : ""}>quarantined</option>
            </select>
          </label>
          <label class="rq-field">Stávkovka
            <input id="rq-book" type="text" value="${escHtml(R.book)}" placeholder="napr. FortunaSK">
          </label>
          <button id="rq-reload" class="btn" type="button">Obnoviť</button>
          <div class="rq-import">
            <input id="rq-file" type="file" accept=".xlsx" aria-label="Súbor na import XLSX" ${R.busy ? "disabled" : ""}>
            <button id="rq-preview-btn" class="btn" type="button" ${R.busy ? "disabled" : ""}>${R.busy ? "Spracúvam XLSX…" : "Náhľad importu XLSX"}</button>
          </div>
        </div>
        ${renderPreviewBox()}
        ${proposals.length ? `<div class="an-scroll"><table class="tbl">
          <tr><th>ID / Rev</th><th>Kategória</th><th>Stávkovka · Šport</th><th>Natívny vstup</th><th>Navrhovaný cieľ</th><th>Dôvod</th><th class="num">Výskyty</th><th>Stav</th></tr>
          ${proposals.slice(0, 150).map((p) => `<tr>
            <td class="mono">${escHtml(p.proposal_id)}<div class="dim">rev ${escHtml(p.decision_revision)}</div></td>
            <td><span class="tag">${escHtml(p.category)}</span><div class="dim">${escHtml(p.entity_type)}</div></td>
            <td><b>${escHtml(p.bookmaker || "–")}</b><div class="dim">${escHtml(p.sport || "–")}${p.competition ? " · " + escHtml(p.competition) : ""}</div></td>
            <td class="mono">${escHtml(JSON.stringify(p.raw_labels || p.native_identifiers || {}))}</td>
            <td class="mono">${escHtml(p.suggested_canonical || "–")}</td>
            <td>${escHtml(p.reason || "–")}</td>
            <td class="num mono">${escHtml(p.observation_count)}</td>
            <td><span class="tag ${p.status === "approved" || p.status === "corrected" ? "ok" : p.status === "pending" ? "warn" : "stale"}">${escHtml(p.status)}</span></td>
          </tr>`).join("")}
        </table></div>` : '<p class="note">Žiadne položky pre zvolený filter.</p>'}
      </div>`;

    const bind = (id, ev, fn) => byId(id)?.addEventListener(ev, fn);
    bind("rq-cat", "change", (e) => { R.cat = e.target.value; loadReviewData(); });
    bind("rq-status", "change", (e) => { R.status = e.target.value; loadReviewData(); });
    bind("rq-reload", "click", () => {
      const bk = byId("rq-book");
      R.book = bk ? bk.value.trim() : "";
      loadReviewData();
    });
    bind("rq-preview-btn", "click", async () => {
      if (R.busy || !attached()) return;
      const file = byId("rq-file")?.files[0];
      R.preview = null;
      if (!file) {
        R.err = "Najprv vyberte vyplnený .xlsx súbor.";
        renderReviewContent();
        return;
      }
      R.err = null;
      R.applyResult = null;
      R.busy = true;
      renderReviewContent();
      try {
        const bytes = await file.arrayBuffer();
        if (!attached()) return;
        const data = await fetchJson("/api/review/import/preview", {
          method: "POST", headers: xlsxHeaders, body: bytes,
        });
        if (attached()) R.preview = { data, name: file.name, bytes };
      } catch (e) {
        R.err = `Chyba náhľadu XLSX: ${e.message || e}`;
      } finally {
        R.busy = false;
        renderReviewContent();
      }
    });
    bind("rq-cancel-prev", "click", () => {
      if (R.busy) return;
      R.preview = null;
      renderReviewContent();
    });
    bind("rq-apply", "click", async () => {
      const preview = R.preview;
      if (!attached() || R.busy || !preview || !(preview.data.summary?.valid > 0) ||
          preview.data.already_applied || !/^[a-f0-9]{64}$/.test(preview.data.import_hash)) return;
      const author = byId("rq-author")?.value.trim() || "operator";
      R.busy = true;
      renderReviewContent();
      try {
        R.err = null;
        R.applyResult = await fetchJson(
          `/api/review/import/apply?confirm=1&author=${encodeURIComponent(author)}&expected_hash=${encodeURIComponent(preview.data.import_hash)}`,
          { method: "POST", headers: xlsxHeaders, body: preview.bytes }
        );
        R.preview = null;
        await loadReviewData();
      } catch (e) {
        R.err = `Chyba aplikovania XLSX: ${e.message || e}`;
      } finally {
        R.busy = false;
        renderReviewContent();
      }
    });
  }

  loadReviewData();
  return () => { view.remove(); };
};

window.renderReviewView = function renderReviewView() {
  const app = document.getElementById("app");
  if (app) window.mountReviewView(app);
};

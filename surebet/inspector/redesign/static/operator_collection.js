// Operátorské ovládanie PREMATCH zberu (/api/collection) pre redesign shell.
// Nekopíruje klasické collHtml z app.js (to renderuje do #opsbody celého
// panelu): mountuje sa výhradne do koreňa, ktorý dodá rodič, a používa ten
// istý endpoint a kontrakt. Rodič smie modul namontovať LEN po overení
// operátorskej capability (meta `surebet-operator=enabled` v app.js) a predá
// ju ako { operator: true }; bez nej sa nič nenačítava ani neposiela.
// Panel beží len na loopbacku; POST nesie presné kľúče {action,confirm:true}
// (+source len start/stop/review/recover, +incident len review/recover,
// +evidence len review) a hlavičku X-Surebet-Operator: 1. Úspech = HTTP 200
// {ok,message}; stav sa po akcii vždy znovu načíta, nikdy optimisticky a
// príkaz sa nikdy automaticky neopakuje.
import { bookBadge, btn, fmt, h, isNum } from "./core.js";

// Poradie zdrojov a ich názvy z klasického panela (OPS_SOURCES / OPS_BOOK).
export const COLLECTION_SOURCES = ["fortuna", "tipos", "nike", "synottip", "stake", "tipsport"];
export const COLLECTION_BOOKS = {
  fortuna: "FortunaSK", tipos: "Tipos", nike: "NikeSK",
  synottip: "Synottip", stake: "Stake", tipsport: "TipsportSK",
};
export const RESTRICTION_KIND_LABELS = {
  upstream: "upstream odmietnutie hlásené zberačom",
  upstream_pause: "dočasná pauza zberača",
  local_marker: "zastaraný miestny záznam automatu",
  config: "zákaz v centrálnej konfigurácii",
  unknown: "neznámy stav ochrany",
};
export const VERIFICATION_LABELS = {
  verified: "obnova overená",
  pending: "obnova: čaká na inicializáciu a novú dávku",
  failed: "obnova zlyhala – nové odmietnutie",
};

const obj = (v) => (v && typeof v === "object" ? v : null);
const FRESH_MS = 20000;
const GUARD_STATES = { active: "Beží", inactive: "Vypnutá", failed: "Chyba", activating: "Štartuje" };

export function collectionSourceKeys(sources) {
  const srcs = obj(sources);
  if (!srcs) return [];
  return [...COLLECTION_SOURCES.filter((k) => srcs[k]),
    ...Object.keys(srcs).filter((k) => !COLLECTION_SOURCES.includes(k))];
}

export function guardReady(data) {
  const g = obj(data?.guard);
  return !!g && g.state === "active" && g.approved === true;
}

// Server zatiaľ allowed_actions neposiela – akcie odvodíme z kontraktu/stavu.
export function actionAllowed(data, act) {
  if (!data) return false;
  if (Array.isArray(data.allowed_actions)) return data.allowed_actions.includes(act);
  return true;
}

export function sourceActionFlags(data, src) {
  const s = obj(data?.sources?.[src]);
  if (!s) return { start: false, stop: false, reviewOpen: false };
  const r = obj(s.restriction);
  return {
    start: guardReady(data) && s.enabled === true && !r && s.running === false && actionAllowed(data, "start"),
    stop: actionAllowed(data, "stop") && s.running !== false,
    reviewOpen: !!r,
  };
}

export function globalActionFlags(data) {
  const srcs = obj(data?.sources);
  const keys = collectionSourceKeys(srcs);
  return {
    start_all: guardReady(data) && keys.some((k) => obj(srcs[k])?.enabled && !obj(srcs[k])?.restriction) && actionAllowed(data, "start_all"),
    stop_all: actionAllowed(data, "stop_all"),
  };
}

export function otherBrowserBlocked(data) {
  const srcs = obj(data?.sources);
  if (!srcs || !data?.other_browser_sites?.length) return false;
  const keys = collectionSourceKeys(srcs);
  return keys.every((k) => obj(srcs[k])?.unit_state !== "active" || k === "fortuna" || k === "tipos");
}

export function actionLabel(act, src) {
  return {
    start_all: "Spustenie všetkých zdrojov", stop_all: "Zastavenie všetkých zdrojov",
    start: `Spustenie zdroja ${src || ""}`, recover: `Obnova zdroja ${src || ""}`,
    stop: `Zastavenie zdroja ${src || ""}`, review: `Review zdroja ${src || ""}`,
  }[act] || act;
}

export function confirmText(confirm) {
  const { action, source } = confirm || {};
  return {
    start_all: "Naozaj spustiť všetky zdroje zberu?",
    stop_all: "Naozaj zastaviť všetky zdroje zberu?",
    start: `Naozaj spustiť zdroj ${source}?`,
    stop: `Naozaj zastaviť zdroj ${source}?`,
    review: `Odoslať review pre ${source}? Zaznamená sa len dokumentovaný dôkaz + incident do auditu — marker sa neodstráni a site sa nereštartuje.`,
    recover: `Spustiť obnovu ${source}? Server použije surebetctl resume (nová generácia brány / archivácia ACCESS-STOP) a zdroj spustí. Ak upstream znovu odmietne, vznikne nový incident.`,
  }[action] || "Potvrdiť akciu?";
}

// Presné telo POST-u podľa brokera; validácia review/recover ako v klasike.
export function buildCollectionBody(confirm, ctx = {}) {
  const body = { action: confirm.action, confirm: true };
  if (confirm.source) body.source = confirm.source;
  if (confirm.action === "review") {
    const ev = String(ctx.evidence ?? "").trim();
    if (ev.length < 12 || ev.length > 500)
      return { error: `Dôkaz pre review musí mať 12–500 znakov (teraz ${ev.length}).` };
    const entered = String(ctx.incident ?? "").trim();
    if (entered && entered !== confirm.incident)
      return { error: "Zadaný incident nezodpovedá vybranému obmedzeniu." };
    body.evidence = ev;
  }
  if (confirm.action === "review" || confirm.action === "recover") {
    if (!confirm.incident || confirm.incident !== ctx.restriction?.incident)
      return { error: "Pôvodný incident už nie je aktuálny. Skontrolujte obmedzenie znova." };
    body.incident = confirm.incident;
  }
  return { body };
}

export function verificationLabel(v) {
  return VERIFICATION_LABELS[v] || (v ? String(v) : "");
}

let closeCurrent;

export function mountOperatorCollection(root, { operator = false, inspectorOrigin, fetchImpl } = {}) {
  if (!root || typeof root.replaceChildren !== "function") throw new TypeError("root required");
  closeCurrent?.();

  const panel = h("section", { "aria-label": "Ovládanie PREMATCH zberu" });
  root.replaceChildren(panel);
  const abort = new AbortController();
  let unmounted = false;
  let timer = null, expiry = null;

  const doFetch = fetchImpl ?? ((path, init) => fetch(path, init));

  function unmount() {
    unmounted = true;
    clearInterval(timer);
    clearTimeout(expiry);
    timer = null;
    abort.abort();
    panel.remove();
    if (closeCurrent === unmount) closeCurrent = null;
  }
  closeCurrent = unmount;

  // Absolútne same-origin URL: <base> dokumentu nesmie presmerovať mutácie.
  // Capability dodáva rodič ({ operator: true } po overení meta tagu);
  // bez nej sa nič nenačítava ani neposiela.
  const origin = inspectorOrigin ?? (typeof location !== "undefined" ? location.origin : undefined);
  const authorized = operator === true && typeof location !== "undefined" &&
    ["http:", "https:"].includes(location.protocol) && origin === location.origin;
  if (!authorized) {
    panel.append(h("div", { class: "card card-pad" },
      h("h3", "Ovládanie PREMATCH zberu"),
      h("p", { class: "muted", role: "alert" }, "Ovládanie zberu je dostupné iba v operátorskom rozhraní."),
      h("p", { class: "muted" }, "Načítanie ani akcie neboli vykonané.")));
    return unmount;
  }

  const collectionUrl = `${origin}/api/collection`;
  let data = null, err = null, errStatus = null, fetchedAt = null, revision = 0;
  let inflight = false, pending = null, confirmKey = null, reviewFor = null;
  let evidence = {}, incident = {}, msg = "", ok = true;

  const wrap = h("div");
  panel.append(wrap);

  function current() {
    const age = Date.now() - fetchedAt;
    return data && !err && fetchedAt !== null && age >= 0 && age <= FRESH_MS;
  }
  function canRecover(src) {
    const row = data?.sources?.[src];
    return current() && guardReady(data) && actionAllowed(data, "recover") &&
      !!row?.restriction?.incident && row.recovery?.allowed === true;
  }
  function confirmValid(c) {
    if (c?.action === "start") return current() && sourceActionFlags(data, c.source).start;
    if (c?.action === "start_all") return current() && globalActionFlags(data).start_all;
    if (c?.action === "recover") return canRecover(c.source) && c.incident === data.sources[c.source].restriction.incident;
    return true;
  }

  const timeText = (v) => {
    if (isNum(v) && v > 0) return fmt.dateTime(v);
    if (typeof v === "string" && v) {
      const t = Date.parse(v);
      return Number.isNaN(t) ? v : fmt.dateTime(t / 1000);
    }
    return "–";
  };
  const agoText = (v) => (isNum(v) && v > 0
    ? `${fmt.dateTime(v)} · ${fmt.ago(Math.max(0, Date.now() / 1000 - v))}`
    : timeText(v));
  const staleSpan = () => {
    if (!data || fetchedAt === null) return null;
    const age = Math.ceil((Date.now() - fetchedAt) / 1000);
    return age > FRESH_MS / 1000
      ? h("span", { class: "warn" }, ` Údaje môžu byť zastarané (posledný úspešný dotaz pred ${age} s).`)
      : null;
  };
  const retryNote = () => h("p", { class: "muted" },
    "Obnovenie po STOP guardu: cez SSH ", h("code", null, "surebetctl collection on"),
    " (po diagnostike príčiny). ",
    btn("Obnoviť stav", { icon: "refresh", onClick: () => load() }));

  function pill(level, text) {
    return h("span", { class: `pill ${level || ""}`.trim() }, text);
  }

  function confirmBanner() {
    const c = confirmKey;
    if (!c) return null;
    const dis = !!pending;
    return h("div", { class: "banner warn", role: "alertdialog", style: { marginTop: "10px" } },
      h("div", null,
        h("b", `${actionLabel(c.action, c.source)}: `),
        confirmText(c)),
      h("div", { style: { display: "flex", gap: "8px", flexWrap: "wrap" } },
        btn("Potvrdiť", { cls: "danger", disabled: dis, onClick: submitConfirm }),
        btn("Zrušiť", { disabled: dis, onClick: () => { confirmKey = null; render(); } })));
  }

  function reviewPanel(src, s, r, rec) {
    const canReview = r.recovery === "review";
    const reviewed = !!(rec && rec.reviewed);
    const blockers = rec && Array.isArray(rec.blockers) ? rec.blockers : [];
    const form = h("div", { style: { marginTop: "8px", display: "flex", flexDirection: "column", gap: "8px" } });

    form.append(h("p", { class: "muted", style: { margin: "0" } },
      h("b", `Incident ${r.incident || ""}`),
      `: ${r.reason || r.state || ""} (${RESTRICTION_KIND_LABELS[r.kind] || r.kind || ""})${r.since != null ? `, od ${timeText(r.since)}` : ""}.`));
    form.append(h("p", { class: "muted", style: { margin: "0" } },
      "Review: ", reviewed ? pill("ok", "zaznamenané") : pill("warn", "chýba")));
    if (blockers.length) {
      form.append(h("div", { class: "banner warn" },
        h("div", null, h("b", "Obnovu blokuje:"), h("ul", null, blockers.map((b) => h("li", String(b)))))));
    }

    if (canReview && !reviewed) {
      const incInput = h("input", {
        class: "input", type: "text", maxlength: "200", placeholder: "incident z obmedzenia",
        "data-focus-kind": "incident", "data-focus-key": src,
        oninput: (e) => { incident[src] = e.target.value; },
      });
      incInput.value = incident[src] || "";

      const evCount = h("span", null, `${(evidence[src] || "").trim().length} / 500 znakov (min. 12)`);
      const evArea = h("textarea", {
        class: "input", rows: "4", maxlength: "500",
        placeholder: "Čo si skontroloval, kedy a s akým výsledkom…",
        "data-focus-kind": "evidence", "data-focus-key": src,
        oninput: (e) => {
          evidence[src] = e.target.value;
          evCount.textContent = `${e.target.value.trim().length} / 500 znakov (min. 12)`;
        },
      });
      evArea.value = evidence[src] || "";

      form.append(
        h("label", { class: "field" }, h("span", { class: "lbl" }, "Incident (viazané na obmedzenie)"), incInput),
        h("label", { class: "field" }, h("span", { class: "lbl" }, "Zistená príčina a dôkaz (povinné, 12–500 znakov)"), evArea),
        h("p", { class: "muted", style: { margin: "0" } }, evCount, " · Review len zapíše dôkaz do auditu; marker ostáva."));
    }

    const dis = !!pending;
    const actions = h("div", { style: { display: "flex", gap: "8px", flexWrap: "wrap" } });
    if (canReview && !reviewed) {
      actions.append(btn("Odoslať review…", {
        icon: "check", disabled: dis,
        onClick: () => { confirmKey = { action: "review", source: src, incident: r.incident }; msg = ""; ok = true; render(); },
      }));
    }
    if (canRecover(src)) {
      actions.append(btn("Pokus o obnovu…", {
        cls: "danger", icon: "refresh", disabled: dis,
        onClick: () => { confirmKey = { action: "recover", source: src, incident: r.incident }; msg = ""; ok = true; render(); },
      }));
    }
    actions.append(btn("Zavrieť", { disabled: dis, onClick: () => { reviewFor = null; render(); } }));
    form.append(actions);
    return form;
  }

  function sourceRow(src) {
    const s = obj(data.sources[src]) || {};
    const health = obj(s.health) || {};
    const r = obj(s.restriction);
    const rec = obj(s.recovery);
    const flags = sourceActionFlags(data, src);
    const dis = !!pending;

    const restrictionCell = !r ? h("span", { class: "muted" }, "—") : h("div", null,
      h("div", null,
        h("b", String(r.state || "obmedzenie")),
        r.reason ? ` · ${r.reason}` : ""),
      h("div", { class: "muted" },
        RESTRICTION_KIND_LABELS[r.kind] || r.kind || "",
        rec && rec.repeated ? " · opakované po obnove" : ""),
      h("div", { class: "muted" },
        [
          r.since != null ? `od ${timeText(r.since)}` : "",
          r.until != null ? `do ${timeText(r.until)}` : "",
          r.by ? `${r.by}` : "",
          r.incident ? `incident ${r.incident}` : "",
        ].filter(Boolean).join(" · ")));

    const verify = rec && rec.verification
      ? h("div", { style: { marginTop: "4px" } },
        pill(rec.verification === "verified" ? "ok" : rec.verification === "failed" ? "bad" : "warn",
          verificationLabel(rec.verification)))
      : null;
    const healthCell = h("div", null,
      health.ingesting && !(rec && rec.verification === "pending")
        ? pill("ok", "ingesting") : pill("bad", "neingestuje"),
      verify,
      health.reason ? h("div", { class: "muted" }, String(health.reason)) : null,
      health.state ? h("div", { class: "muted" }, String(health.state)) : null,
      h("div", null, `kurz potvrdený ${agoText(health.market_confirmed_at)}`),
      h("div", { class: "muted" }, `dávka prijatá ${agoText(health.last_batch ?? health.last_at)}`));

    const runPill = s.running == null
      ? h("span", { class: "muted" }, "–")
      : pill(s.running ? "ok" : "bad", s.running ? "beží" : "nebeží");
    const enPill = s.enabled == null
      ? h("span", { class: "muted" }, "–")
      : pill(s.enabled ? "ok" : "", s.enabled ? "zapnutý" : "vypnutý");

    const acts = h("span", { style: { display: "inline-flex", gap: "8px", flexWrap: "wrap" } });
    const ask = (action) => () => {
      confirmKey = { action, source: action.startsWith("start_all") || action === "stop_all" ? null : src };
      msg = ""; ok = true; render();
    };
    if (current() && flags.start) acts.append(btn("Spustiť", { icon: "plus", disabled: dis, onClick: ask("start") }));
    if (flags.stop) acts.append(btn("Zastaviť", { cls: "danger", icon: "x", disabled: dis, onClick: ask("stop") }));
    if (flags.reviewOpen) {
      acts.append(btn("Obnova…", {
        icon: "refresh", disabled: dis,
        onClick: () => {
          reviewFor = reviewFor === src ? null : src;
          if (reviewFor && incident[src] == null) incident[src] = r?.incident || "";
          render();
        },
      }));
    }
    if (!acts.childNodes.length) acts.append(h("span", { class: "muted" }, "–"));

    return h("tr", null,
      h("td", null,
        h("div", { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" } },
          bookBadge(src, { size: "sm" }),
          h("b", String(s.bookmaker || COLLECTION_BOOKS[src] || src))),
        h("div", { class: "muted" },
          h("code", src),
          s.generation != null ? ` · generation ${s.generation}` : "",
          s.grant === true ? " · grant ok" : "",
          s.grant === false ? h("span", { class: "warn" }, " · bez grantu") : "")),
      h("td", null,
        h("code", { class: "muted" }, String(s.unit_state || "")),
        h("div", { style: { display: "flex", gap: "6px", flexWrap: "wrap", marginTop: "4px" } },
          runPill, enPill,
          s.paused ? pill("warn", "pauza operátorom") : null)),
      h("td", healthCell),
      h("td", restrictionCell),
      h("td", acts,
        reviewFor === src && r ? reviewPanel(src, s, r, rec) : null));
  }

  function dataBody() {
    const g = (current() && obj(data.guard)) || {};
    const state = typeof g.state === "string" && Object.hasOwn(GUARD_STATES, g.state) ? GUARD_STATES[g.state] : "Neznámy";
    const stop = g.last_stop_at;
    const keys = collectionSourceKeys(data.sources);
    const glob = globalActionFlags(data);
    const dis = !!pending;

    const guardLine = h("p", { style: { margin: "0 0 10px" } },
      h("b", "Guard:"), ` ${state} · schválený: ${g.approved === true ? "áno" : g.approved === false ? "nie" : "neznáme"}`,
      ` · STOP ${isNum(stop) && stop > 0 && stop <= fetchedAt / 1000 ? fmt.dateTime(stop) : "neznámy"}`,
      staleSpan());

    const nodes = [];
    if (err) nodes.push(h("div", { class: "banner warn", style: { marginBottom: "10px" } }, String(err)));
    nodes.push(guardLine);
    if (otherBrowserBlocked(data)) {
      nodes.push(h("div", { class: "banner warn", style: { marginBottom: "10px" } },
        `Studený štart prehliadačových zdrojov je blokovaný: spoločný automat má aj stránky mimo panela (${(data.other_browser_sites || []).join(", ")}).`));
    }
    if (msg && !pending) {
      nodes.push(h("div", { class: `banner ${ok ? "info" : "bad"}`, role: "status", style: { marginTop: "8px" } },
        h("div", msg)));
    }
    if (pending) {
      nodes.push(h("div", { class: "banner info", role: "status", style: { marginTop: "8px" } },
        h("div", null,
          "Prebieha: ", h("b", pending),
          " — čakám na potvrdený stav zo servera (bez optimistickej zmeny zobrazenia).")));
    }
    const startAll = current() && glob.start_all;
    if (startAll || glob.stop_all) {
      const askGlobal = (action) => () => { confirmKey = { action, source: null }; msg = ""; ok = true; render(); };
      nodes.push(h("div", { style: { display: "flex", gap: "8px", flexWrap: "wrap", margin: "10px 0" } },
        startAll ? btn("Spustiť dostupné zdroje", { cls: "primary", icon: "plus", disabled: dis, onClick: askGlobal("start_all") }) : null,
        glob.stop_all ? btn("Zastaviť všetko", { cls: "danger", icon: "x", disabled: dis, onClick: askGlobal("stop_all") }) : null));
    }
    const cb = confirmBanner();
    if (cb) nodes.push(cb);

    const rows = keys.map(sourceRow);
    nodes.push(
      h("div", { style: { overflowX: "auto" } },
        h("table", { class: "tbl" },
          h("tr", null,
            h("th", "Zdroj"), h("th", "Jednotka"), h("th", "Zdravie"),
            h("th", "Obmedzenie"), h("th", "Akcie")),
          rows.length ? rows : h("tr", null, h("td", { colspan: "5", class: "muted" }, "žiadny zdroj")))));
    nodes.push(h("p", { class: "muted" },
      "Obnovenie po STOP guardu: cez SSH ", h("code", null, "surebetctl collection on"),
      " (po diagnostike príčiny)."));

    const auditRows = (Array.isArray(data.audit) ? data.audit : [])
      .filter((a) => obj(a)).slice(0, 8);
    if (auditRows.length) {
      nodes.push(
        h("h4", { style: { marginTop: "14px" } }, "Posledné záznamy auditu"),
        h("div", { style: { overflowX: "auto" } },
          h("table", { class: "tbl" },
            h("tr", null,
              h("th", "Kedy"), h("th", "Operátor"), h("th", "Akcia"),
              h("th", "Zdroj"), h("th", "Výsledok")),
            auditRows.map((a) => h("tr", null,
              h("td", null, h("code", timeText(a.at))),
              h("td", String(a.actor || "")),
              h("td", null, h("code", String(a.action || ""))),
              h("td", String(a.source || "")),
              h("td", a.result == null ? "" : String(a.result)))))));
    }
    return nodes;
  }

  function bodyNodes() {
    if (errStatus === 404) {
      return [
        h("div", { class: "banner warn" },
          h("div", null,
            "Endpoint ", h("code", "/api/collection"),
            " nie je na tomto serveri dostupný (HTTP 404) – ovládanie zberu nie je zapnuté, žiadne akcie sa neponúkajú.")),
        staleSpan(),
      ];
    }
    if (errStatus === 403) {
      return [
        h("div", { class: "banner bad" },
          "Prístup zamietnutý (HTTP 403) – broker očakáva proces Inspectora (uid surebet-server)."),
        staleSpan(),
        retryNote(),
      ];
    }
    if (data) return dataBody();
    if (err) {
      return [
        h("div", { class: "banner bad", role: "alert" },
          `Stav zberu sa nepodarilo načítať${errStatus ? ` (HTTP ${errStatus})` : ""}: ${err}`),
        staleSpan(),
        retryNote(),
      ];
    }
    return [h("p", { class: "muted" }, "Stav zberu sa načítava…"), retryNote()];
  }

  function render() {
    if (unmounted) return;
    if (!confirmValid(confirmKey)) confirmKey = null;
    // Polling každých 5 s premiestni fokus; obnov ho vo formulári review.
    const ae = document.activeElement;
    const fk = ae && wrap.contains(ae) ? ae.dataset?.focusKind : undefined, fkey = ae && wrap.contains(ae) ? ae.dataset?.focusKey : undefined;
    wrap.replaceChildren(h("div", { class: "card card-pad" },
      h("h3", { style: { marginTop: "0" } }, "Ovládanie PREMATCH zberu"),
      h("p", { class: "muted" }, "Zastavenie zberu nemení konfiguráciu zdrojov ani stav ACCESS-STOP."),
      ...bodyNodes()));
    if (fk && fkey != null) {
      const t = [...wrap.querySelectorAll("[data-focus-kind]")]
        .find((n) => n.dataset.focusKind === fk && n.dataset.focusKey === fkey);
      if (t) {
        t.focus();
        try { t.setSelectionRange?.(t.value.length, t.value.length); } catch { /* typ poľa */ }
      }
    }
  }

  async function load() {
    if (unmounted || inflight || pending) return;
    inflight = true;
    const started = Date.now(), before = revision;
    let status = 0, body = null;
    try {
      const r = await doFetch(collectionUrl, { method: "GET", cache: "no-store", signal: abort.signal });
      status = r.status;
      body = await r.json().catch(() => null);
    } catch (e) {
      inflight = false;
      if (unmounted || abort.signal.aborted || before !== revision) return;
      err = e?.message || String(e);
      errStatus = null;
      render();
      return;
    }
    inflight = false;
    if (unmounted || (before !== revision && status !== 401 && status !== 403)) return;
    clearTimeout(expiry);
    if (status === 200 && body && typeof body === "object" && obj(body.sources)) {
      if (!confirmValid(confirmKey)) confirmKey = null;
      for (const src of Object.keys(incident)) {
        if (data?.sources?.[src]?.restriction?.incident !== body.sources[src]?.restriction?.incident) {
          delete incident[src];
          delete evidence[src];
          if (reviewFor === src) reviewFor = null;
          if (confirmKey?.source === src && confirmKey.incident) {
            confirmKey = null;
            ok = false;
            msg = `Incident zdroja ${src} sa zmenil. Skontrolujte nové obmedzenie.`;
          }
        }
      }
      data = body; err = null; errStatus = null; fetchedAt = started;
      // The GET has no server timestamp. Its lifetime includes the wait for
      // the broker and must expire even when the next poll stalls or is hidden.
      if (current()) expiry = setTimeout(render, started + FRESH_MS + 1 - Date.now());
    } else if (status === 401 || status === 403) {
      data = null; confirmKey = null; reviewFor = null;
      err = "Prístup zamietnutý — broker očakáva proces Inspectora (uid surebet-server).";
      errStatus = 403;
    } else if (status === 404) {
      data = null; errStatus = 404; err = "not_configured";
    } else {
      // Chyba po úspešnom dotaze zachová posledné dáta (klasika), nový stav len pri prvom zlyhaní sa zobrazí cez err vetvu.
      err = (body && (body.message || body.error)) || `HTTP ${status}`;
      errStatus = status;
    }
    render();
  }

  async function post(body, label) {
    if (pending || unmounted) return;
    revision++;
    fetchedAt = null;
    clearTimeout(expiry);
    pending = label; msg = ""; ok = true; confirmKey = null;
    render();
    let status = 0, resp = null;
    try {
      const r = await doFetch(collectionUrl, {
        method: "POST", cache: "no-store", signal: abort.signal,
        headers: { "Content-Type": "application/json", "X-Surebet-Operator": "1" },
        body: JSON.stringify(body),
      });
      status = r.status;
      resp = await r.json().catch(() => null);
    } catch (e) {
      pending = null;
      if (unmounted || abort.signal.aborted) return;
      // Bez odpovede sa príkaz neopakuje (mohol byť vykonaný); stav potvrdí čerstvý dotaz ako v klasike.
      ok = false;
      msg = `Akcia ${label} zlyhala: ${e?.message || String(e)}`;
      render();
      load();
      return;
    }
    pending = null;
    const okRes = status === 200 && !!resp && resp.ok === true;
    ok = okRes;
    msg = okRes ? (resp.message || `Akcia ${label} bola potvrdená serverom.`)
      : status === 403 ? "Prístup zamietnutý (403) — broker očakáva proces Inspectora (uid surebet-server)."
      : (resp && (resp.message || resp.error)) || `Akcia ${label} bola odmietnutá (${status}).`;
    if (status === 403) { data = null; errStatus = 403; err = "forbidden"; msg = ""; }
    if (okRes && body.action === "review") {
      evidence[body.source] = "";
      if (reviewFor === body.source) reviewFor = null;
      incident[body.source] = "";
    }
    render();
    load(); // čerstvý pozorovaný stav, nikdy optimistická zmena
  }

  function submitConfirm() {
    const c = confirmKey;
    if (!c || pending) return;
    if (!confirmValid(c)) { confirmKey = null; render(); return; }
    const built = buildCollectionBody(c, {
      evidence: c.source ? (evidence[c.source] || "") : "",
      incident: c.source ? (incident[c.source] || "") : "",
      restriction: c.source ? data?.sources?.[c.source]?.restriction : null,
    });
    if (built.error) {
      msg = built.error; ok = false; render();
      return;
    }
    post(built.body, actionLabel(c.action, c.source));
  }

  render();
  load();
  // Rovnaký interval ako klasický ops panel (5 s); počas akcie a v skrytej
  // karte sa stav nedotazuje.
  timer = setInterval(() => { if (!document.hidden) load(); }, 5000);
  return unmount;
}

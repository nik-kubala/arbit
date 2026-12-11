// Operátorské ovládanie hľadania arbitráží (len autorizovaný operátorský shell).
// Host kontrakt: parent (admin.js) volá mountOperatorArb(root, { operator: true })
// a použije vrátený unmount(). Bez operator===true modul nič nežiada a len ukáže odmietnutie.
// Žiadny fetch pri mount-e, žiadny polling, žiadny /api/arb/pending (ten je read-only
// kandidátny pohľad pre bežné UI – operátor tu potrebuje skutočný stav dráh A/B).
//
// Trasy (klasický Inspector server.py, overené):
//   GET  /api/arb                arb.state() – NIE je read-only: revaliduje aktívne
//                                riadky a zapisuje históriu, preto len na explicitný klik
//   POST /api/arb/start          {min_profit?, stake?} → {ok,message,state} (200/409; 400 parametre/vklad)
//   POST /api/arb/stop           {} → {ok,state,message} (200/409)
//   POST /api/arb/revalidate     {key,force:true} → {ok,key,revalidation,state} (404 opportunity_not_found)
//   GET  /api/arb/explain        ?kind=opp&sig= | ?kind=match&a=&b= → vysvetlenie z posledného
//                                spoločného vstupu porovnania (404 bez_porovnania)
//   GET  /api/arb/promote        promote_check() – len kontrola, bez zápisu
//   POST /api/arb/promote        {} → {ok,check,state} (200/409); povýšenie vymení produkciu A a tieň B
// Odpovede mutácií už nesú serverom spočítaný `state` – po úspechu/páde sa nikdy nerobí
// doplnkový GET /api/arb. URL sú absolútne same-origin (location.origin), redirect:'error'.
import { btn, fmt, h, isNum, openModal, render } from "./core.js";

export const CAUSE_LABELS_FALLBACK = {
  spelling_tolerance: "iný zápis mien pri spoločnej kotve (overená vrstva)",
  diagnostic: "neoverení kandidáti zapnutí/vypnutí",
  min_confidence: "prah istoty neovereného páru",
  containment_tiers: "skrátený/predĺžený názov tímu",
  anchor_substitution: "kotva nahradí meno jednej strany",
  orientation_dominance: "silnejšie poradie strán",
  witness_veto: "svedok bez cien blokuje skupinu",
  window_sec: "okno odchýlky výkopu",
  group: "iné zloženie skupiny (nepriamy dôsledok pravidiel pri inom zápase)",
  check: "kontrola po výpočte (natívna cena/hlavička)",
  unexplained: "nevysvetlené",
  limit: "nad limit vysvetlení na vstup",
};

export const isOperator = (opts) => !!opts && opts.operator === true;

// Presná identita len pre natívne A pozorovania (rovnaké pravidlá ako arb_controls.js):
// token viaže key+sig+active_since+a presné natívne nohy, nikdy sa netvorí z riadku scannera.
export function oppToken(row) {
  if (row?.lane !== "A" || row.live !== false || row.state !== "active" ||
      typeof row.key !== "string" || !row.key.trim() || row.key !== row.key.trim() ||
      typeof row.sig !== "string" || !row.sig.trim() ||
      !Number.isFinite(row.active_since) || row.active_since <= 0 ||
      !Array.isArray(row.legs) || row.legs.length < 2) return null;
  const legs = row.legs.map((l) => ["bookmaker", "source", "fixture", "market_id", "selection_id", "outcome"].map((k) => l?.[k]));
  if (!legs.every((l) => l.every((v) => typeof v === "string" && v.trim()))) return null;
  const ids = legs.map((l) => JSON.stringify(l)).sort();
  return new Set(ids).size === ids.length ? JSON.stringify([row.key, row.sig, row.active_since, ids]) : null;
}

export function revalidateChoices(state) {
  const opps = Array.isArray(state?.opportunities) ? state.opportunities : [];
  const seen = new Set(), duplicate = new Set();
  for (const r of opps) { if (seen.has(r?.key)) duplicate.add(r?.key); seen.add(r?.key); }
  const out = [];
  for (const r of opps) {
    const token = oppToken(r);
    if (token && !duplicate.has(r.key)) out.push({
      token, key: r.key, since: r.active_since,
      label: `${r.event?.home || "?"} – ${r.event?.away || "?"} · ${r.label || r.market || "?"} · ` +
        r.legs.map((l) => `${l.bookmaker}: ${l.outcome}`).join(", "),
    });
  }
  return out;
}

export function explainPath(kind, key) {
  const q = new URLSearchParams({ kind });
  if (kind === "match") { q.set("a", String(key?.[0] ?? "")); q.set("b", String(key?.[1] ?? "")); }
  else q.set("sig", String(key ?? ""));
  return `/api/arb/explain?${q}`;
}

// Normalizovaná kontrola povýšenia (GET aj POST odpoveď majú rovnaký `check` tvar).
export function promoteModel(check) {
  if (!check || typeof check.ok !== "boolean" || !Array.isArray(check.reasons)) return null;
  const ev = check.evidence && typeof check.evidence === "object" ? check.evidence : null;
  return {
    ok: check.ok,
    reasons: check.reasons.filter((r) => typeof r === "string"),
    revision: check.revision ?? null,
    productionDigest: check.production_digest ?? null,
    shadowDigest: check.shadow_digest ?? null,
    evidence: ev ? {
      run: ev.run ?? null,
      commonInputs: ev.common_inputs ?? null,
      coverageB: ev.coverage_b ?? null,
      labelsA: ev.labels?.A ?? null,
      labelsB: ev.labels?.B ?? null,
      opportunities: ev.opportunities ?? null,
      matches: ev.matches ?? null,
    } : null,
  };
}

// Normalizované porovnanie A/B zo state() (state.comparison je záznam behu porovnania).
export function comparisonModel(state) {
  const rec = state?.comparison;
  const inner = rec?.comparison;
  if (!rec || !inner || typeof inner !== "object") return null;
  return {
    runId: rec.id ?? null,
    started: rec.started ?? null,
    ended: rec.ended ?? null,
    lanes: rec.lanes && typeof rec.lanes === "object" ? rec.lanes : {},
    commonInputs: inner.common_inputs ?? null,
    opportunities: inner.opportunities ?? null,
    matches: inner.matches ?? null,
    perInput: inner.per_input ?? null,
    causes: inner.causes && typeof inner.causes === "object" ? inner.causes : {},
    causeLabels: inner.cause_labels && typeof inner.cause_labels === "object" ? inner.cause_labels : null,
    items: {
      opps: Array.isArray(inner.items?.opps) ? inner.items.opps : [],
      matches: Array.isArray(inner.items?.matches) ? inner.items.matches : [],
    },
    profiles: state.profiles ?? null,
    guard: state.guard ?? null,
  };
}

export const causeLabel = (code, labels) =>
  (labels && typeof labels[code] === "string" && labels[code]) || CAUSE_LABELS_FALLBACK[code] || String(code);

// ---------------------------------------------------------------------------------------------- mount

export function mountOperatorArb(root, opts = {}) {
  if (!root || typeof root.replaceChildren !== "function") return () => {};
  const panel = h("section", { "aria-label": "Operátorské ovládanie hľadania arbitráží" });
  root.replaceChildren(panel);
  const abort = new AbortController();
  let dead = false;
  const unmount = () => { if (dead) return; dead = true; abort.abort(); panel.remove(); };

  const refused = h("div", { class: "banner warn", role: "status" },
    "Operátorské ovládanie arbitráže je dostupné len v autorizovanom operátorskom režime.");
  if (!isOperator(opts) || !["http:", "https:"].includes(location.protocol) ||
      !location.origin || location.origin === "null") {
    panel.append(refused);
    return unmount;
  }
  const ORIGIN = location.origin;

  // --- lokálny stav (žiadny automatický fetch/polling; stav príde len z explicitných akcií)
  let state = null;          // posledný prijatý arb.state() (GET alebo pole `state` z mutácie)
  let choices = [];          // revalidateChoices(state)
  let busy = false;
  let promoteCheck = null;   // promoteModel(...) alebo null
  let causeLabels = null;    // serverom dodané popisy príčin z porovnania

  const msgEl = h("div", { class: "banner info", role: "status", "aria-live": "polite", hidden: true });
  const setMsg = (text, kind = "info") => {
    msgEl.hidden = !text;
    msgEl.className = `banner ${kind}`;
    msgEl.textContent = text || "";
  };
  const pill = (cls, text) => h("span", { class: `pill ${cls}`.trim() }, text);
  const numOf = (v, d = 0) => fmt.dec(v, d);
  const pctOf = (v) => isNum(v) ? fmt.pct(v * 100) : "–";
  const shortDigest = (v) => typeof v === "string" && v ? v.slice(0, 10) : "–";

  // --- transport: absolútne same-origin URL, abortovateľné, bez base-element zraniteľnosti
  async function req(method, path, body) {
    let r;
    try {
      r = await fetch(`${ORIGIN}${path}`, {
        method, mode: "same-origin", credentials: "same-origin", redirect: "error",
        cache: "no-store", signal: abort.signal,
        ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
      });
    } catch (e) {
      if (abort.signal.aborted || dead) return null;
      throw new Error("Inspector neodpovedal. Výsledok úkonu nie je známy.");
    }
    let d = null;
    try { d = await r.json(); } catch { /* prázdna alebo nie JSON */ }
    if (dead) return null;
    return { status: r.status, ok: r.ok, data: d };
  }
  const errText = (res, fallback) => {
    const d = res?.data;
    const t = (typeof d?.message === "string" && d.message) || (typeof d?.error === "string" && d.error);
    return t || (res ? `HTTP ${res.status}` : fallback);
  };

  // --- prijatie stavu (GET /api/arb alebo pole `state` v odpovedi mutácie; nikdy doplnkový GET)
  function adopt(s) {
    if (!s || typeof s !== "object" || typeof s.running !== "boolean" || !Array.isArray(s.opportunities)) return false;
    state = s;
    const comp = comparisonModel(s);
    causeLabels = comp?.causeLabels || causeLabels;
    choices = revalidateChoices(s);
    // Kontrola povýšenia patrí revízii profilov, z ktorej vzišla; zmena profilov ju zneplatní.
    if (promoteCheck) {
      const snap = s.profiles?.state;
      if (!snap || promoteCheck.revision !== snap.revision ||
          promoteCheck.productionDigest !== snap.production?.digest ||
          promoteCheck.shadowDigest !== snap.shadow?.digest) {
        promoteCheck = null;
        renderPromote();
      }
    }
    renderStatus(); renderChoices(); renderComparison(); renderBOps();
    return true;
  }
  const adoptFrom = (res) => { if (res?.data?.state) adopt(res.data.state); };

  // ------------------------------------------------------------------------------------------ karty
  const statusPill = h("span", { class: "pill" }, "Neznámy");
  const statusKv = h("dl", { class: "kv" });
  const minProfitInput = h("input", { class: "input", type: "number", step: "0.1", min: "0",
    "aria-label": "Minimálny zisk (%) pre spustenie hľadania", placeholder: "min. zisk %" });
  const stakeInput = h("input", { class: "input", type: "number", step: "1", min: "0",
    "aria-label": "Celkový vklad (€) pre spustenie hľadania", placeholder: "vklad €" });

  const loadBtn = btn("Načítať stav", { icon: "refresh", onClick: () => act("load") });
  const startBtn = btn("Spustiť hľadanie", { icon: "trend", cls: "primary", onClick: () => act("start") });
  const stopBtn = btn("Zastaviť hľadanie", { icon: "x", cls: "danger", onClick: () => act("stop") });

  const statusCard = h("section", { class: "card card-pad", "aria-label": "Stav hľadania" },
    h("div", { style: { display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap" } },
      h("h3", null, "Hľadanie arbitráží"), statusPill),
    statusKv,
    h("div", { class: "field", style: { marginTop: "12px" } },
      h("span", { class: "lbl" }, "Spustenie (server nastaví parametre behu)"),
      h("div", { style: { display: "flex", gap: "8px", flexWrap: "wrap", alignItems: "end" } },
        h("label", { class: "field" }, h("span", null, "Min. zisk %"), minProfitInput),
        h("label", { class: "field" }, h("span", null, "Vklad €"), stakeInput),
        startBtn, stopBtn, loadBtn)),
    h("p", { class: "muted", style: { margin: "10px 0 0" } },
      "„Načítať stav“ volá GET /api/arb, ktorý nie je len čítanie: server pri ňom revaliduje aktívne riadky " +
      "a zapisuje históriu. Požiadavka ide len na vaše kliknutie, nikdy sa neopakuje automaticky a nikdy sa " +
      "nevolá read-only /api/arb/pending. Spustenie/zastavenie aj overenie kurzov sú rovnako explicitné akcie."));

  const picker = h("select", { class: "select", "aria-label": "Aktívna príležitosť (dráha A) na overenie" });
  const pickerNote = h("p", { class: "muted" }, "Najprv načítajte stav.");
  const verifyBtn = btn("Overiť kurzy vybratej", { icon: "check", onClick: () => act("verify") });
  picker.addEventListener("change", sync);
  const oppCard = h("section", { class: "card card-pad", "aria-label": "Aktívne príležitosti" },
    h("h3", null, "Aktívne príležitosti (dráha A)"),
    h("p", { class: "muted" },
      "Overenie pošle POST /api/arb/revalidate s presným kľúčom vybratej aktívnej príležitosti dráhy A."),
    picker,
    h("div", { style: { display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap", marginTop: "8px" } },
      verifyBtn, pickerNote));

  const compBody = h("div", null, h("p", { class: "muted" }, "Najprv načítajte stav."));
  const compCard = h("section", { class: "card card-pad", "aria-label": "Porovnanie A/B" },
    h("h3", null, "Porovnanie A/B"), compBody);
  const bOpsBody = h("div");

  const promoteBody = h("div");
  const checkBtn = btn("Skontrolovať povýšenie", { icon: "shield", onClick: () => act("checkPromote") });
  const promoteBtn = btn("Povýšiť profil B na produkciu", { icon: "up", cls: "primary", onClick: confirmPromote });
  const promoteCard = h("section", { class: "card card-pad", "aria-label": "Povýšenie profilu B" },
    h("h3", null, "Povýšenie profilu B"),
    h("p", { class: "muted" },
      "Kontrola (GET /api/arb/promote) nič nezapisuje. Samotné povýšenie vymení produkciu A a tieň B " +
      "a vyžaduje čerstvú vyhovujúcu kontrolu."),
    h("div", { style: { display: "flex", gap: "8px", flexWrap: "wrap", marginTop: "8px" } }, checkBtn, promoteBtn),
    promoteBody);

  const wrap = h("div", { style: { display: "flex", flexDirection: "column", gap: "12px" } },
    statusCard, msgEl, oppCard, compCard, bOpsBody, promoteCard);
  panel.append(wrap);

  // ------------------------------------------------------------------------------------------ render
  function renderStatus() {
    if (!state) {
      statusPill.className = "pill"; statusPill.textContent = "Neznámy (nenačítané)";
      render(statusKv,
        h("dt", null, "Stav"), h("dd", null,
          "Ešte nenačítané – kliknite „Načítať stav“."),
        h("dt", null, "Aktívne príležitosti (A)"), h("dd", null, "–"));
      return;
    }
    const running = state.running === true;
    statusPill.className = `pill ${running ? "ok" : "warn"}`;
    statusPill.textContent = running ? "Beží" : "Zastavené";
    const p = state.params && typeof state.params === "object" ? state.params : {};
    const el = state.eligibility && typeof state.eligibility === "object" ? state.eligibility : null;
    const rows = [
      h("dt", null, "Beh"), h("dd", null,
        running ? `spustený ${state.started_at ? fmt.dateTime(state.started_at) : "–"}`
          : `zastavený ${state.stopped_at ? fmt.dateTime(state.stopped_at) : "–"}`),
      h("dt", null, "Parametre behu"), h("dd", null,
        `min. zisk ${p.min_profit == null ? "–" : `${numOf(p.min_profit, 1)} %`} · vklad ${p.stake == null ? "–" : fmt.eur(p.stake)}`),
      h("dt", null, "Aktívne príležitosti (A)"), h("dd", null, String(choices.length)),
      h("dt", null, "Posledný beh"), h("dd", null,
        state.last_run ? fmt.dateTime(state.last_run) : "–"),
    ];
    if (state.error) rows.push(h("dt", null, "Chyba"), h("dd", { class: "neg" }, String(state.error)));
    if (el && el.ok === false && el.reason) rows.push(h("dt", null, "Spôsobilosť"), h("dd", { class: "warn" }, String(el.reason)));
    render(statusKv, ...rows);
    // Predvyplniť vstupy hodnotami aktuálneho behu (len ak sú prázdne – neprepísať rozpísané).
    if (minProfitInput.value === "" && isNum(p.min_profit)) minProfitInput.value = String(p.min_profit);
    if (stakeInput.value === "" && isNum(p.stake)) stakeInput.value = String(p.stake);
  }

  const selected = () => choices.find((x) => x.token === picker.value) || null;

  function renderChoices() {
    const previous = picker.value;
    picker.replaceChildren(
      h("option", { value: "" }, "Vyberte príležitosť"),
      ...choices.map((x) => h("option", { value: x.token }, x.label)));
    picker.value = choices.some((x) => x.token === previous) ? previous : "";
    pickerNote.textContent = !state ? "Najprv načítajte stav."
      : state.running !== true ? "Hľadanie je zastavené; na overenie nie sú aktívne príležitosti."
      : choices.length ? `Na overenie: ${choices.length}.`
      : "Žiadna aktívna príležitosť dráhy A s presnou natívnou identitou.";
    sync();
  }

  function renderBOps() {
    const b = state?.lanes?.B;
    const opps = Array.isArray(b?.opportunities) ? b.opportunities : null;
    render(bOpsBody);
    if (!opps) return;
    const shown = opps.slice(0, 30);
    bOpsBody.append(h("section", { class: "card card-pad", "aria-label": "Aktívne príležitosti dráhy B" },
      h("h3", null, `Aktívne príležitosti (dráha B): ${opps.length}`),
      h("ul", { style: { margin: "8px 0 0", paddingLeft: "18px" } },
        ...shown.map((r) => h("li", null,
          `${r?.event?.home || "?"} – ${r?.event?.away || "?"} · ${r?.label || r?.market || "?"} · ` +
          (Array.isArray(r?.legs) ? r.legs.map((l) => `${l.bookmaker}: ${l.outcome}`).join(", ") : "")))),
      opps.length > shown.length ? h("p", { class: "muted" }, `+ ${opps.length - shown.length} ďalších`) : null));
  }

  function splitText(split) {
    if (!split || typeof split !== "object") return "–";
    return `obe ${fmt.num(split.both)} · len A ${fmt.num(split.only_a)} · len B ${fmt.num(split.only_b)}` +
      (split.truncated ? " · (orezané)" : "");
  }
  function labelLine(lane) {
    const a = lane?.labels?.all;
    if (!a) return "–";
    const block = (b) => b ? `tp ${fmt.num(b.tp)} · fp ${fmt.num(b.fp)} · presnosť ${pctOf(b.precision)}` : "–";
    return `všetko: ${block(a)} · recall ${pctOf(a.recall)} (${fmt.num(a.matched)}/${fmt.num(a.positives)})`;
  }
  function causePills(causes) {
    const list = Array.isArray(causes) ? causes : [];
    return list.length
      ? list.map((c) => pill("info", causeLabel(c, causeLabels)))
      : [h("span", { class: "muted" }, "bez určenej príčiny")];
  }

  function explainDetail(d, kind) {
    const parts = [h("div", { style: { display: "flex", gap: "6px", flexWrap: "wrap", marginTop: "4px" } },
      h("span", { class: "muted" }, "Príčiny rozdielu:"), ...causePills(d.causes))];
    const statusLine = (side, s) => {
      if (!s || typeof s !== "object") return `${side}: –`;
      if (kind === "match") {
        const cls = s.class ? String(s.class) : "bez páru";
        const score = isNum(s.score) ? ` · ${numOf(s.score, 0)} %` : "";
        const why = s.why ? ` · ${String(s.why)}` : "";
        return `${side}: ${cls}${score}${why}`;
      }
      const stage = s.stage ? String(s.stage) : "–";
      const ver = s.verified === true ? "overené" : s.verified === false ? "neoverené" : "";
      const score = isNum(s.score) ? ` · ${numOf(s.score, 0)} %` : "";
      return `${side}: ${stage}${ver ? ` · ${ver}` : ""}${score}`;
    };
    parts.push(h("p", { class: "muted", style: { margin: "4px 0 0" } },
      statusLine("A", d.A), h("br"), statusLine("B", d.B)));
    if (kind === "match" && d.params && typeof d.params === "object" && Object.keys(d.params).length) {
      parts.push(h("dl", { class: "kv", style: { marginTop: "6px" } },
        ...Object.entries(d.params).flatMap(([k, v]) =>
          [h("dt", null, k), h("dd", null, Array.isArray(v) ? `A: ${String(v[0])} → B: ${String(v[1])}` : String(v))])));
    }
    if (kind === "opp" && Array.isArray(d.pairs) && d.pairs.length) {
      parts.push(h("ul", { style: { margin: "6px 0 0", paddingLeft: "18px" } },
        ...d.pairs.map((pr) => h("li", null,
          `${Array.isArray(pr.pair) ? pr.pair.join(" ↔ ") : "?"} — ` +
          (Array.isArray(pr.causes) && pr.causes.length
            ? pr.causes.map((c) => causeLabel(c, causeLabels)).join(", ")
            : "bez príčiny")))));
    }
    return h("div", { style: { marginTop: "4px" } }, ...parts);
  }

  async function runExplain(kind, key, slot) {
    if (busy || dead) return;
    busy = true; sync();
    slot.replaceChildren(h("span", { class: "muted" }, "Vysvetľujem…"));
    try {
      const res = await req("GET", explainPath(kind, key));
      if (!res || dead) return;
      if (res.status === 404) {
        slot.replaceChildren(h("span", { class: "warn" },
          "Vysvetlenie už nie je k dispozícii (server nemá aktuálne porovnanie)."));
        return;
      }
      if (!res.ok || !res.data || typeof res.data !== "object") {
        slot.replaceChildren(h("span", { class: "neg" }, `Vysvetlenie zlyhalo: ${errText(res, "neznáma chyba")}`));
        return;
      }
      slot.replaceChildren(explainDetail(res.data, kind));
    } catch (e) {
      if (!dead) slot.replaceChildren(h("span", { class: "neg" }, String(e?.message || e)));
    } finally { busy = false; sync(); }
  }

  function explainRow(kind, item) {
    const slot = h("div");
    const key = kind === "opp" ? item.sig : item.pair;
    const title = kind === "opp" ? String(item.sig || "?") : (Array.isArray(item.pair) ? item.pair.join(" ↔ ") : "?");
    const btnEl = btn("Vysvetliť", { icon: "search", cls: "sm", onClick: () => runExplain(kind, key, slot) });
    return h("div", { style: { borderTop: "1px solid var(--border)", padding: "8px 0" } },
      h("div", { style: { display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap" } },
        pill(item.only === "B" ? "warn" : "info", item.only === "B" ? "Len B" : "Len A"),
        h("span", { class: "muted", style: { wordBreak: "break-all" } }, title),
        ...causePills(item.causes),
        btnEl),
      slot);
  }

  function renderComparison() {
    if (!state) { render(compBody, h("p", { class: "muted" }, "Najprv načítajte stav.")); return; }
    const comp = comparisonModel(state);
    const hasB = !!state.lanes?.B;
    if (!comp) {
      render(compBody, h("p", { class: "muted" },
        hasB ? "Beh porovnania momentálne nebeží (spustite hľadanie)."
          : "Dráha B nie je vytvorená – porovnanie A/B nie je zapnuté."));
      return;
    }
    const laneRow = (name, lane) => !lane ? null : h("tr", null,
      h("td", null, name),
      h("td", { class: "num" }, fmt.num(lane.inputs)),
      h("td", { class: "num" }, fmt.num(lane.errors)),
      h("td", { class: "num" }, pctOf(lane.coverage)),
      h("td", { class: "num" }, pctOf(lane.cpu?.share)),
      h("td", { class: "num" }, isNum(lane.seconds?.p50) ? `${numOf(lane.seconds.p50, 3)} s` : "–"),
      h("td", { class: "num" }, isNum(lane.lag?.p50) ? `${numOf(lane.lag.p50, 2)} s` : "–"),
      h("td", { class: "num" }, fmt.num(lane.distinct?.all)),
      h("td", null, labelLine(lane)));
    const prof = comp.profiles;
    const snap = prof?.state;
    const prod = snap?.production, shadow = snap?.shadow;
    const scanner = prof?.scanner;
    const causeRows = Object.entries(comp.causes).flatMap(([kindName, dict]) =>
      Object.entries(dict || {}).map(([code, n]) => h("tr", null,
        h("td", null, kindName === "opps" ? "príležitosti" : "páry"),
        h("td", null, causeLabel(code, comp.causeLabels)),
        h("td", { class: "num" }, fmt.num(n)))));
    const itemsOpps = comp.items.opps.map((it) => explainRow("opp", it));
    const itemsMatches = comp.items.matches.map((it) => explainRow("match", it));
    render(compBody,
      h("p", { class: "muted", style: { marginTop: "4px" } },
        `Beh ${comp.runId || "–"}` +
        (comp.started ? ` · od ${fmt.dateTime(comp.started)}` : "") +
        (comp.ended ? ` · skončil ${fmt.dateTime(comp.ended)}` : (state.running ? " · beží" : "")) +
        ` · spoločných vstupov: ${fmt.num(comp.commonInputs)}`),
      h("div", { style: { overflowX: "auto" } },
        h("table", { class: "tbl", "aria-label": "Štatistiky dráh A/B" },
          h("thead", null, h("tr", null,
            ...["Dráha", "Vstupy", "Chyby", "Pokrytie", "CPU podiel", "Čas p50", "Lag p50", "Rozlíšené príležitosti", "Štítky (všetko)"]
              .map((t) => h("th", null, t)))),
          h("tbody", null, laneRow("A (produkcia)", comp.lanes.A), laneRow("B (tieň)", comp.lanes.B)))),
      h("dl", { class: "kv", style: { marginTop: "10px" } },
        h("dt", null, "Príležitosti"), h("dd", null, splitText(comp.opportunities)),
        h("dt", null, "Páry zápasov"), h("dd", null, splitText(comp.matches)),
        h("dt", null, "Produkcia A"), h("dd", null,
          prod ? `${prod.name || "?"} v${prod.version ?? "?"} · ${shortDigest(prod.digest)}` : "–"),
        h("dt", null, "Tieň B"), h("dd", null,
          shadow ? `${shadow.name || "?"} v${shadow.version ?? "?"} · ${shortDigest(shadow.digest)}` : "–"),
        h("dt", null, "Porovnanie"), h("dd", null,
          snap?.compare ? (snap.compare.enabled ? `zapnuté · max CPU tieňa ${pctOf(snap.compare.max_cpu_share)}`
            : "vypnuté") : "–"),
        h("dt", null, "Scanner"), h("dd", null,
          scanner == null ? "bez súboru profilov (lokálny režim)"
            : scanner.ok ? "používa rovnakú overenú vrstvu produkcie"
            : `nezhoduje sa: ${scanner.reason || "–"}`),
        ...(comp.guard?.paused
          ? [h("dt", null, "Tieň pozastavený"), h("dd", { class: "warn" }, String(comp.guard.paused))]
          : []),
        ...(prof?.error ? [h("dt", null, "Chyba profilov"), h("dd", { class: "neg" }, String(prof.error))] : [])),
      causeRows.length
        ? h("div", { style: { overflowX: "auto", marginTop: "10px" } },
            h("table", { class: "tbl", "aria-label": "Príčiny rozdielov A/B" },
              h("thead", null, h("tr", null, h("th", null, "Oblasť"), h("th", null, "Príčina"), h("th", null, "Počet"))),
              h("tbody", null, ...causeRows)))
        : null,
      (itemsOpps.length || itemsMatches.length)
        ? h("div", { style: { marginTop: "12px" } },
            h("h4", null, `Rozdiely na poslednom spoločnom vstupe (${itemsOpps.length} príležitostí, ${itemsMatches.length} párov)`),
            h("p", { class: "muted" }, "„Vysvetliť“ načíta aktuálne vysvetlenie zo servera (GET /api/arb/explain)."),
            h("div", { style: { maxHeight: "420px", overflowY: "auto" } }, ...itemsOpps, ...itemsMatches))
        : h("p", { class: "muted", style: { marginTop: "10px" } },
            "Na poslednom spoločnom vstupe neboli rozdiely medzi A a B."));
  }

  function labelBlockLine(block) {
    if (!block || typeof block !== "object") return "–";
    return `overené: tp ${fmt.num(block.verified?.tp)} · fp ${fmt.num(block.verified?.fp)} · presnosť ${pctOf(block.verified?.precision)}` +
      ` · diagnostika: tp ${fmt.num(block.diagnostic?.tp)} · fp ${fmt.num(block.diagnostic?.fp)}` +
      ` · všetko: tp ${fmt.num(block.all?.tp)} · fp ${fmt.num(block.all?.fp)} · recall ${pctOf(block.all?.recall)}`;
  }

  function renderPromote() {
    if (!promoteCheck) {
      render(promoteBody, h("p", { class: "muted" }, "Kontrola ešte neprebehla."));
    } else if (promoteCheck.ok) {
      const ev = promoteCheck.evidence;
      render(promoteBody,
        h("div", { class: "banner ok", role: "status", style: { marginTop: "10px" } },
          "Kontrola je vyhovujúca – povýšenie je možné."),
        ev ? h("dl", { class: "kv", style: { marginTop: "10px" } },
          h("dt", null, "Dôkazný beh"), h("dd", null, String(ev.run || "–")),
          h("dt", null, "Spoločné vstupy"), h("dd", null, fmt.num(ev.commonInputs)),
          h("dt", null, "Pokrytie tieňa B"), h("dd", null, pctOf(ev.coverageB)),
          h("dt", null, "Príležitosti (A/B)"), h("dd", null, splitText(ev.opportunities)),
          h("dt", null, "Páry (A/B)"), h("dd", null, splitText(ev.matches)),
          h("dt", null, "Štítky A"), h("dd", null, labelBlockLine(ev.labelsA)),
          h("dt", null, "Štítky B"), h("dd", null, labelBlockLine(ev.labelsB))) : null);
    } else {
      render(promoteBody,
        h("div", { class: "banner warn", role: "status", style: { marginTop: "10px" } },
          h("div", null, "Povýšenie momentálne nie je pripravené:"),
          h("ul", { style: { margin: "6px 0 0", paddingLeft: "18px" } },
            ...promoteCheck.reasons.map((r) => h("li", null, r)))));
    }
    sync();
  }

  function sync() {
    panel.querySelectorAll("button, input, select").forEach((el) => { el.disabled = busy || dead; });
    if (busy || dead) return;
    if (state?.running === true) startBtn.disabled = true;
    if (state?.running === false) stopBtn.disabled = true;
    verifyBtn.disabled = !selected();
    promoteBtn.disabled = !(promoteCheck && promoteCheck.ok);
  }

  // ------------------------------------------------------------------------------------------ akcie
  async function act(action) {
    if (busy || dead) return;
    busy = true; sync();
    try {
      if (action === "load") {
        setMsg("Načítavam stav z Inspectora…");
        const res = await req("GET", "/api/arb");
        if (!res || dead) return;
        if (!res.ok || !adopt(res.data)) {
          setMsg(`Stav sa nepodarilo načítať: ${errText(res, "Inspector neposkytol aktuálny stav.")}`, "bad");
          return;
        }
        setMsg(state.running
          ? `Stav načítaný. Hľadanie beží; na overenie aktívnych príležitostí dráhy A: ${choices.length}.`
          : "Stav načítaný. Hľadanie je zastavené.", "ok");
      } else if (action === "start") {
        const body = {};
        const readNum = (input) => {
          const raw = input.value.trim();
          return raw === "" ? { empty: true } : { value: Number(raw) };
        };
        const mp = readNum(minProfitInput), st = readNum(stakeInput);
        if ((!mp.empty && !Number.isFinite(mp.value)) || (!st.empty && !Number.isFinite(st.value))) {
          setMsg("Skontrolujte min. zisk a vklad – musia byť čísla.", "bad");
          return;
        }
        if (!st.empty && !(st.value > 0 && st.value <= 1e6)) {
          setMsg("Vklad musí byť väčší než 0 a najviac 1 000 000 €.", "bad");
          return;
        }
        if (!mp.empty) body.min_profit = mp.value;
        if (!st.empty) body.stake = st.value;
        setMsg("Spúšťam hľadanie…");
        const res = await req("POST", "/api/arb/start", body);
        if (!res || dead) return;
        adoptFrom(res);
        if (res.ok && res.data?.ok === true) {
          setMsg(typeof res.data.message === "string" && res.data.message ? `Hľadanie: ${res.data.message}` : "Hľadanie spustené.", "ok");
        } else {
          setMsg(`Spustenie zlyhalo: ${errText(res, "neznáma chyba")}`, "bad");
        }
      } else if (action === "stop") {
        setMsg("Zastavujem hľadanie…");
        const res = await req("POST", "/api/arb/stop", {});
        if (!res || dead) return;
        adoptFrom(res);
        if (res.ok && res.data?.ok === true) {
          setMsg("Hľadanie zastavené. Zobrazené príležitosti už nie sú čerstvé.", "ok");
        } else {
          setMsg(`Zastavenie nie je potvrdené: ${errText(res, "neznáma chyba")}`, "bad");
        }
      } else if (action === "verify") {
        const pick = selected();
        if (!pick) { setMsg("Najprv vyberte aktívnu príležitosť dráhy A.", "bad"); return; }
        setMsg("Overujem kurzy vybratej príležitosti…");
        const res = await req("POST", "/api/arb/revalidate", { key: pick.key, force: true });
        if (!res || dead) return;
        adoptFrom(res);
        if (res.status === 404) {
          setMsg("Inspector vybratú príležitosť nenašiel.", "bad");
          return;
        }
        if (!res.ok || res.data?.ok !== true) {
          setMsg(`Overenie zlyhalo: ${errText(res, "neznáma chyba")}`, "bad");
          return;
        }
        const rv = res.data.revalidation;
        if (res.data.key !== pick.key || rv?.key !== pick.key) {
          setMsg("Výsledok nepatrí vybratej príležitosti.", "bad");
          return;
        }
        if (rv?.episode_since !== pick.since) {
          if (!choices.some((x) => x.token === pick.token)) {
            setMsg("Kurzy nepotvrdené: príležitosť už nie je aktuálna.", "warn");
          } else {
            setMsg("Inspector nepotvrdil epizódu vybratej príležitosti.", "bad");
          }
          return;
        }
        if (!choices.some((x) => x.token === pick.token)) {
          setMsg("Kurzy nepotvrdené: príležitosť už nie je aktuálna.", "warn");
          return;
        }
        if (rv.status === "confirmed" && rv.quotes_fresh === true) setMsg("Kurzy potvrdené.", "ok");
        else if (rv.status === "estimated" && rv.quotes_fresh === true) setMsg("Čerstvé kurzy, výsledok je len odhad.", "warn");
        else setMsg(`Kurzy nepotvrdené: ${rv.reason || "overenie neprešlo"}.`, "warn");
      } else if (action === "checkPromote") {
        setMsg("Kontrolujem pripravenosť na povýšenie…");
        const res = await req("GET", "/api/arb/promote");
        if (!res || dead) return;
        const model = res.ok ? promoteModel(res.data) : null;
        if (!model) {
          setMsg(`Kontrola zlyhala: ${errText(res, "Inspector neposkytol kontrolu povýšenia.")}`, "bad");
          return;
        }
        promoteCheck = model;
        renderPromote();
        setMsg(model.ok ? "Kontrola povýšenia: pripravené na povýšenie."
          : "Kontrola povýšenia: momentálne nie je pripravené (dôvody sú v karte nižšie).",
          model.ok ? "ok" : "warn");
      }
    } catch (e) {
      if (!dead && !abort.signal.aborted) setMsg(String(e?.message || e), "bad");
    } finally {
      busy = false;
      if (!dead) sync();
    }
  }

  function confirmPromote() {
    if (busy || dead || !promoteCheck?.ok) return;
    const ev = promoteCheck.evidence;
    const body = h("div", null,
      h("p", null,
        "Profil B sa stane produkciou (nová verzia A) a doterajšia produkcia sa stane tieňom B – porovnanie pokračuje opačne. " +
        "Scanner prevezme novú overenú vrstvu produkcie po potvrdení profilov."),
      h("dl", { class: "kv", style: { marginTop: "8px" } },
        h("dt", null, "Produkcia A"), h("dd", null, shortDigest(promoteCheck.productionDigest)),
        h("dt", null, "Tieň B"), h("dd", null, shortDigest(promoteCheck.shadowDigest)),
        h("dt", null, "Dôkazný beh"), h("dd", null, String(ev?.run || "–"))));
    const modal = openModal({
      title: "Povýšiť profil B na produkciu?",
      body,
      actions: [
        btn("Zrušiť", { onClick: () => modal.close() }),
        btn("Povýšiť profil B", { icon: "up", cls: "primary", onClick: () => { modal.close(); doPromote(); } }),
      ],
    });
  }

  async function doPromote() {
    if (busy || dead) return;
    busy = true; sync();
    setMsg("Povyšujem profil B…");
    try {
      const res = await req("POST", "/api/arb/promote", {});
      if (!res || dead) return;
      adoptFrom(res);
      if (res.ok && res.data?.ok === true) {
        promoteCheck = null; // profily sa práve vymenili – ďalší krok vyžaduje čerstvú kontrolu
        renderPromote();
        setMsg("Profil B bol povýšený na produkciu. Skontrolujte scanner – novú overenú vrstvu prevezme po potvrdení profilov.", "ok");
      } else {
        const model = promoteModel(res.data?.check);
        if (model) { promoteCheck = model; renderPromote(); }
        setMsg(`Povýšenie odmietnuté: ${errText(res, model?.reasons?.[0] || "neznáma chyba")}`, "bad");
      }
    } catch (e) {
      if (!dead && !abort.signal.aborted) setMsg(String(e?.message || e), "bad");
    } finally {
      busy = false;
      if (!dead) sync();
    }
  }

  renderStatus(); renderChoices(); renderComparison(); renderPromote(); sync();
  return unmount;
}

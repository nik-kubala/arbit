// Operátorská proxy konfigurácia (per-bookmaker) pre redesign shell.
// Nekopíruje klasické `static/proxy.js` (to prepisuje #app celého dokumentu):
// mountuje sa výhradne do koreňa, ktorý dodá rodič, a používa tie isté endpointy
// GET /api/proxies, POST /api/proxies/{save,test,resume}.
// Rodič smie modul namontovať LEN po overení operátorskej capability (meta
// `surebet-operator=enabled` v app.js) a predá ju ako { operator: true };
// bez nej sa nič nenačítava ani neposiela. Heslá sú write-only: pole hesla sa
// nikdy neplní (prázdne = ponechať uložené), GET odpoveď ich neobsahuje.
import { btn, fmt, h, isNum } from "./core.js";

export const PROXY_PROTOCOLS = ["http", "https", "socks5", "socks5h"];

let closeCurrent;

// Čistý zostavovateľ payloadu – zrkadlí readForm() z klasickej proxy stránky:
// heslo ide len keď je vyplnené, clear_credentials len keď je začiarknuté.
export function buildProxyPayload(bookmaker, form = {}) {
  const bk = String(bookmaker ?? "").trim().toLowerCase();
  if (!/^[a-z0-9_-]{2,32}$/.test(bk)) throw new TypeError("invalid_bookmaker_key");
  const payload = {
    bookmaker: bk,
    enabled: !!form.enabled,
    protocol: form.protocol || "http",
    host: String(form.host ?? "").trim(),
    port: form.port === "" || form.port == null ? null : Number(form.port),
    username: String(form.username ?? "").trim() || null,
  };
  if (form.password) payload.password = form.password;
  if ("config_revision" in form) payload.config_revision = form.config_revision;
  if (form.clearCredentials) payload.clear_credentials = true;
  return payload;
}

// Validácia GET /api/proxies: len identita riadka je povinná, ostatné polia
// majú v UI bezpečné predvolené hodnoty (rovnako ako klasická stránka).
export function proxyRows(data) {
  if (!Array.isArray(data?.bookmakers)) throw new TypeError("Missing bookmakers");
  for (const row of data.bookmakers) {
    if (typeof row?.bookmaker !== "string" || !row.bookmaker.trim())
      throw new TypeError("Missing proxy bookmaker identity");
  }
  return data.bookmakers;
}

export function formatTestResult(lt) {
  if (!lt || typeof lt !== "object") return "zatiaľ netestované";
  const head = lt.ok ? "OK" : "Zlyhalo";
  const latency = isNum(lt.latency_ms) ? ` (${lt.latency_ms} ms)` : "";
  const detail = lt.detail || lt.error || "";
  const when = isNum(lt.tested_at) && lt.tested_at > 0 ? ` · ${fmt.dateTime(lt.tested_at)}` : "";
  return `${head}${latency}${detail ? ` ${detail}` : ""}${when}`;
}

export function proxyErrorText(data, status) {
  return data?.detail || data?.error || `HTTP ${status}`;
}

export function mountOperatorProxy(root, { operator, inspectorOrigin, fetchGet, fetchPost } = {}) {
  if (!root || typeof root.replaceChildren !== "function") throw new TypeError("root required");
  closeCurrent?.();

  const panel = h("section", { "aria-label": "Proxy konfigurácia stávkoviek" });
  root.replaceChildren(panel);
  const abort = new AbortController();
  let seq = 0, unmounted = false;

  function unmount() {
    unmounted = true;
    seq++;
    abort.abort();
    panel.remove();
    if (closeCurrent === unmount) closeCurrent = null;
  }
  closeCurrent = unmount;

  // Rodič capability dodáva explicitne ({ operator: ctx.operator } z meta
  // surebet-operator v app.js); pri volaní len s koreňom ju čítame z tej istej meta.
  const metaOperator = typeof document !== "undefined" &&
    document.querySelector('meta[name="surebet-operator"]')?.content === "enabled";
  const allowed = operator !== undefined ? operator === true : metaOperator;
  const origin = inspectorOrigin ?? (typeof location !== "undefined" ? location.origin : undefined);
  const authorized = allowed && typeof location !== "undefined" &&
    ["http:", "https:"].includes(location.protocol) && origin === location.origin;
  if (!authorized) {
    panel.append(h("div", { class: "card card-pad" },
      h("h3", "Proxy konfigurácia"),
      h("p", { class: "muted", role: "alert" }, "Proxy konfigurácia je dostupná iba v operátorskom rozhraní."),
      h("p", { class: "muted" }, "Načítanie ani ukladanie nebolo vykonané.")));
    return unmount;
  }

  const listUrl = `${origin}/api/proxies`;
  async function defaultRequest(path, body) {
    let r;
    try {
      r = await fetch(path, {
        method: body === undefined ? "GET" : "POST",
        cache: "no-store",
        signal: abort.signal,
        headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
    } catch (e) {
      if (abort.signal.aborted) throw e;
      throw new Error("Inspector neodpovedal. Výsledok úkonu nie je známy.");
    }
    const data = await r.json().catch(() => null);
    if (!r.ok) throw new Error(proxyErrorText(data, r.status));
    return data;
  }
  const doGet = fetchGet ?? ((path) => defaultRequest(path));
  const doPost = fetchPost ?? ((path, body) => defaultRequest(path, body));

  const wrap = h("div", { class: "ad-diag-list" });
  panel.append(wrap);

  function testLine(lt) {
    if (!lt) return h("span", { class: "muted" }, "zatiaľ netestované");
    return h("span", null,
      h("span", { class: `pill ${lt.ok ? "ok" : "bad"}` }, formatTestResult(lt)));
  }

  function bookCard(b) {
    const status = h("span", { role: "status" }, testLine(b.last_test));
    const setStatus = (node) => status.replaceChildren(node);

    const bk = b.bookmaker;
    const monaco = bk === "monacobet";
    const required = monaco || !!b.proxy_authorization_kind;
    const enabled = h("input", { type: "checkbox", checked: required || b.enabled, disabled: required });
    const protocol = h("select", { class: "select" },
      PROXY_PROTOCOLS.map((p) => h("option", { value: p }, p)));
    protocol.value = PROXY_PROTOCOLS.includes(b.protocol) ? b.protocol : "http";

    const host = h("input", { class: "input", type: "password", autocomplete: "off",
      placeholder: b.has_address ? "ponechať" : "verejná adresa" });
    const port = h("input", { class: "input", type: "number", min: "1", max: "65535",
      placeholder: b.has_address ? "ponechať" : "8080" });
    const username = h("input", { class: "input", type: "password", autocomplete: "off" });
    // Heslo je vždy prázdne a type=password: prázdne pole = ponechať uložené heslo.
    const password = h("input", { class: "input", type: "password", autocomplete: "new-password",
      ...(b.has_credentials ? { placeholder: "••••••••" } : {}) });

    const field = (label, control) => h("label", { class: "field" }, h("span", { class: "lbl" }, label), control);
    const grid = h("div", { style: { display: "grid", gridTemplateColumns: "repeat(auto-fit,minmax(160px,1fr))", gap: "10px", alignItems: "end" } },
      h("label", null, enabled, " Proxy zapnutá"),
      field("Protokol", protocol),
      field("Host", host),
      field("Port", port),
      field("Používateľ (voliteľné)", username),
      field("Heslo (voliteľné, prázdne = ponechať)", password));

    const box = h("fieldset", { style: { border: "none", margin: "0", padding: "0", minWidth: "0" } }, grid);
    const readForm = () => buildProxyPayload(bk, {
      config_revision: b.config_revision ?? null,
      enabled: enabled.checked, protocol: protocol.value, host: host.value,
      port: port.value, username: username.value, password: password.value,
      clearCredentials: clearBox?.checked || false,
    });

    const saveBtn = btn("Uložiť", { cls: "primary", icon: "check", onClick: () => act("save") });
    const testBtn = btn("Otestovať spojenie", { icon: "activity", onClick: () => act("test") });
    const canResume = b.resume_allowed === true && !!b.revision;
    const resumeBtn = monaco && b.active_restriction
      ? btn("Overiť uloženú proxy a obnoviť zber", { disabled: !canResume, onClick: () => act("resume") }) : null;
    const clearBox = b.has_credentials
      ? h("input", { type: "checkbox" }) : null;
    let cardSeq = 0, requested = false;

    async function act(kind) {
      if (kind === "resume" && (!canResume || requested ||
          !confirm("Potvrdzujete, že ďalší prístup k MonacoBetSK je povolený? Overíme uloženú proxy a požiadame o obnovu zberu. Neuložené zmeny sa nepoužijú."))) return;
      const request = ++cardSeq;
      box.disabled = true; saveBtn.disabled = true; testBtn.disabled = true;
      if (resumeBtn) resumeBtn.disabled = true;
      if (clearBox) clearBox.disabled = true;
      setStatus(h("span", { class: "muted" }, kind === "save" ? "Ukladám…" : "Testujem spojenie na proxy…"));
      try {
        const payload = kind === "resume" ? { bookmaker: bk, confirmed: true, revision: b.revision } : readForm();
        if (kind === "test") payload.enabled = true;
        const res = await doPost(`${origin}/api/proxies/${kind}`, payload);
        if (unmounted || request !== cardSeq) return;
        if (kind !== "test" && res?.ok !== true) throw new Error(res?.detail || res?.error || "Úkon nebol potvrdený.");
        if (kind === "save") { load(); return; } // reload zmaže pole hesla z DOM
        if (kind === "resume") {
          requested = true;
          setStatus(h("span", { class: "pill ok" }, "Žiadosť prijatá. O pár sekúnd znova otvorte Proxy a skontrolujte stav."));
          return;
        }
        setStatus(testLine(res?.test || res || null));
      } catch (e) {
        if (unmounted || request !== cardSeq || abort.signal.aborted) return;
        setStatus(h("span", { class: "pill bad" }, `Chyba: ${e?.message || e}`));
      } finally {
        if (!unmounted && request === cardSeq) {
          box.disabled = false; saveBtn.disabled = false; testBtn.disabled = false;
          if (clearBox) clearBox.disabled = false;
          if (resumeBtn) resumeBtn.disabled = !canResume || requested;
        }
      }
    }

    const route = b.effective_route || "neznáma";
    const routePill = h("span", { class: `pill ${route === "direct" ? "" : route.startsWith("blocked:") ? "bad" : "ok"}` },
      h("span", null, "Efektívna trasa: "), h("code", null, route));
    const authNote = b.proxy_authorization_note || b.authorization_note || "";
    const restr = b.active_restriction && !(bk === "tipos" && b.active_restriction === "ACCESS-STOP")
      ? h("span", { class: "pill bad" }, `Obmedzenie: ${b.active_restriction} (zachované)`) : null;

    return h("div", { class: "card card-pad" },
      h("div", { style: { display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap", marginBottom: "8px" } },
        h("h3", { style: { margin: "0" } }, b.bookmaker_name || bk, required ? " · iba proxy" : ""),
        routePill,
        b.has_address ? h("span", { class: "pill" }, "Adresa uložená (skrytá)") : null,
        b.has_credentials ? h("span", { class: "pill ok" }, "Prihlasovacie údaje uložené (skryté)") : null,
        restr),
      authNote ? h("p", { class: "muted" }, authNote) : null,
      monaco ? h("p", { class: "muted" }, "Uloženie samo neobnoví zber. Nová trasa sa použije po obnove alebo reštarte.") : null,
      box,
      h("div", { style: { marginTop: "10px", display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap" } },
        saveBtn, testBtn, resumeBtn,
        clearBox ? h("label", { class: "muted" }, clearBox, " Vymazať uložené prihlasovacie údaje") : null,
        h("span", { style: { flex: "1" } }),
        status));
  }

  function intro(data) {
    return h("div", { class: "card card-pad" },
      h("h3", "Nezávislá proxy konfigurácia stávkoviek"),
      h("p", { class: "muted" },
        "Test vždy použije proxy, aj keď je vypnutá. Overí tunel na neutrálny cieľ bez kontaktovania stávkovky. Nič neuloží ani nezapne. Pri chybe sa trasa automaticky neprepne na DIRECT."),
      h("p", { class: "muted" },
        "Prázdne polia ponechajú uložené hodnoty. Pri zmene hostiteľa, portu alebo protokolu zadajte uložené meno a heslo znova alebo ich vymažte."),
      h("p", { class: "muted" },
        "Pozor: HTTP aj SOCKS5 prenášajú prihlasovacie údaje k proxy nešifrovane. HTTPS overuje certifikát proxy. SOCKS5 aj SOCKS5h používajú vzdialené DNS."),
      h("p", { class: "muted" },
        "Súbor: ", h("code", null, data.config_path || ""), " · SOCKS5 podpora: ",
        h("span", { class: `pill ${data.socks5_supported ? "ok" : "warn"}` },
          data.socks5_supported ? "dostupná (PySocks)" : "PySocks nenainštalovaný (SOCKS5 zlyhá fail-closed)")));
  }

  async function load() {
    const request = ++seq;
    wrap.replaceChildren(h("div", { class: "card card-pad" },
      h("p", { class: "muted", role: "status" }, "Načítavam proxy konfiguráciu…")));
    let data;
    try {
      data = await doGet(listUrl);
      proxyRows(data); // validácia pred vykreslením; neplatná odpoveď = chyba načítania
    } catch (e) {
      if (unmounted || request !== seq || abort.signal.aborted) return;
      wrap.replaceChildren(h("div", { class: "card card-pad" },
        h("p", { role: "alert" }, `Nepodarilo sa načítať /api/proxies: ${e?.message || e}`),
        btn("Skúsiť znova", { icon: "refresh", onClick: () => load() })));
      return;
    }
    if (unmounted || request !== seq) return;
    wrap.replaceChildren(intro(data),
      ...(data.bookmakers.length
        ? data.bookmakers.map(bookCard)
        : [h("div", { class: "card card-pad" }, h("p", { class: "muted" }, "Žiadne proxy konfigurácie."))]));
  }

  load();
  return unmount;
}

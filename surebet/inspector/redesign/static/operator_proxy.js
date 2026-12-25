// Operátorská proxy konfigurácia (per-bookmaker) pre redesign shell.
// Nekopíruje klasické `static/proxy.js` (to prepisuje #app celého dokumentu):
// mountuje sa výhradne do koreňa, ktorý dodá rodič, a používa tie isté endpointy
// GET /api/proxies, POST /api/proxies/{save,test,resume}.
// Rodič smie modul namontovať LEN po overení operátorskej capability (meta
// `surebet-operator=enabled` v app.js) a predá ju ako { operator: true };
// bez nej sa nič nenačítava ani neposiela. Heslá sú write-only: pole hesla sa
// nikdy neplní (prázdne = ponechať uložené), GET odpoveď ich neobsahuje.
import { btn, fmt, h, isNum } from "./core.js";

export const PROXY_PROTOCOLS = ["https", "http", "socks5", "socks5h"];

let closeCurrent;

// Čistý zostavovateľ payloadu – zrkadlí readForm() z klasickej proxy stránky:
// heslo ide len keď je vyplnené, clear_credentials len keď je začiarknuté.
export function buildProxyPayload(bookmaker, form = {}) {
  const bk = String(bookmaker ?? "").trim().toLowerCase();
  if (!/^[a-z0-9_-]{2,32}$/.test(bk)) throw new TypeError("invalid_bookmaker_key");
  const port = String(form.port ?? "").trim();
  const payload = {
    bookmaker: bk,
    enabled: !!form.enabled,
    protocol: form.protocol || "https",
    host: String(form.host ?? "").trim(),
    // Null keeps the saved port. Send a mistyped one as is, so that the server rejects it.
    port: port === "" ? null : /^\d+$/.test(port) ? Number(port) : port,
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

const errors = new Map(Object.entries({
  proxy_auth_required_407: "Proxy odmietla prihlásenie (407).",
  proxy_denied_403: "Proxy zamietla spojenie (403).",
  proxy_timeout: "Čas spojenia vypršal.",
  proxy_host_required: "Zadajte adresu proxy.",
  proxy_host_invalid: "Skontrolujte adresu proxy.",
  proxy_port_range: "Skontrolujte port.",
  proxy_port_invalid: "Skontrolujte port.",
  proxy_tls_error: "Skontrolujte protokol a certifikát.",
  proxy_config_changed: "Nastavenia sa zmenili. Obnovte prehľad.",
  proxy_or_stop_changed: "Stav obmedzenia sa zmenil. Obnovte prehľad.",
  enter_both_credentials_or_clear: "Zadajte meno aj heslo alebo ich vymažte.",
  proxy_service_unavailable: "Služba overenia nie je dostupná.",
  proxy_required: "Najprv nastavte a zapnite proxy.",
  proxy_dns_error: "Názov proxy sa nepodarilo overiť.",
  proxy_tcp_unreachable: "Proxy nie je dostupná.",
  socks5_auth_failed: "SOCKS5 odmietol prihlásenie.",
}));

export function proxyErrorText(data, status) {
  return errors.get(data?.error) || (status ? `Požiadavka zlyhala (HTTP ${status}).` : "Skontrolujte nastavenia proxy.");
}

export function formatTestResult(lt) {
  if (!lt || typeof lt !== "object") return "zatiaľ netestované";
  const head = lt.ok === true ? "OK" : "Zlyhalo · " + proxyErrorText(lt);
  const latency = isNum(lt.latency_ms) ? ` (${lt.latency_ms} ms)` : "";
  const when = isNum(lt.tested_at) && lt.tested_at > 0 ? ` · ${fmt.dateTime(lt.tested_at)}` : "";
  return head + latency + when;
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
        cache: "no-store", redirect: "error", credentials: "omit",
        signal: abort.signal,
        headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
    } catch (e) {
      if (abort.signal.aborted) throw e;
      throw new Error("Inspector neodpovedal. Výsledok úkonu nie je známy.");
    }
    const data = await r.json().catch(() => null);
    if (!r.ok) return { ok:false, error:data?.error, status:r.status };
    return data;
  }
  const doGet = fetchGet ?? ((path) => defaultRequest(path));
  const doPost = fetchPost ?? ((path, body) => defaultRequest(path, body));

  const wrap = h("div", { class: "arb-in" });
  panel.append(wrap);

  function testLine(lt) {
    if (!lt) return h("span", { class: "muted" }, "zatiaľ netestované");
    return h("span", null,
      h("span", { class: `pill ${lt.ok ? "ok" : "bad"}` }, formatTestResult(lt)));
  }

  function bookCard(b) {
    const status = h("span", { role: "status", class: "px-status" }, testLine(b.last_test));
    const setStatus = (node) => status.replaceChildren(node);

    const bk = b.bookmaker;
    const monaco = bk === "monacobet";
    const required = monaco || !!b.proxy_authorization_kind;
    const enabled = h("input", { type: "checkbox", checked: required || b.enabled, disabled: required });
    const protocol = h("select", { class: "select" },
      PROXY_PROTOCOLS.map((p) => h("option", { value: p }, p)));
    protocol.value = PROXY_PROTOCOLS.includes(b.protocol) ? b.protocol : "https";

    const host = h("input", { class: "input", type: "password", autocomplete: "off",
      placeholder: b.has_address ? "••••••" : "Verejná adresa" });
    const port = h("input", { class: "input", type: "password", inputmode: "numeric", autocomplete: "off",
      placeholder: b.has_address ? "••••" : "Port" });
    const username = h("input", { class: "input", type: "password", autocomplete: "off" });
    // Heslo je vždy prázdne a type=password: prázdne pole = ponechať uložené heslo.
    const password = h("input", { class: "input", type: "password", autocomplete: "new-password",
      ...(b.has_credentials ? { placeholder: "••••••••" } : {}) });

    const field = (label, control) => h("label", { class: "px-field" }, label, control);
    const grid = h("div", { class: "px-grid" },
      h("label", {class:"px-chk"}, enabled, required ? "Povinná proxy" : "Použiť proxy"),
      field("Protokol", protocol), field("Hostiteľ", host), field("Port", port),
      field("Používateľ", username), field("Heslo", password));
    const box = h("fieldset", { class: "px-fields" }, grid);
    const readForm = () => buildProxyPayload(bk, {
      config_revision: b.config_revision ?? null,
      enabled: enabled.checked, protocol: protocol.value, host: host.value,
      port: port.value, username: username.value, password: password.value,
      clearCredentials: clearBox?.checked || false,
    });

    const saveBtn = btn("Uložiť", { cls: "primary", icon: "check", onClick: () => act("save") });
    const testBtn = btn("Otestovať spojenie", { icon: "activity", onClick: () => act("test") });
    const canResume = b.active_restriction === "ACCESS-STOP" && b.resume_allowed === true && !!b.revision;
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
        const res = await doPost(`${origin}/api/proxies/${kind}`, payload);
        if (unmounted || request !== cardSeq) return;
        if (res?.ok !== true && !res?.test) {
          setStatus(h("span", { class: "pill bad" }, proxyErrorText(res, res?.status)));
          return;
        }
        if (kind === "save") { load(); return; } // reload zmaže pole hesla z DOM
        if (kind === "resume") {
          requested = true;
          setStatus(h("span", { class: "pill ok" }, "Žiadosť prijatá. O pár sekúnd znova otvorte Proxy a skontrolujte stav."));
          return;
        }
        const stored = res.config?.last_test;
        const persisted = stored?.tested_at != null && stored.tested_at === res.test?.tested_at;
        setStatus(h("span", persisted ? "Uložený test · " : "Dočasný test · ", testLine(res.test)));
      } catch (e) {
        if (unmounted || request !== cardSeq || abort.signal.aborted) return;
        setStatus(h("span", { class: "pill bad" }, "Spojenie zlyhalo. Výsledok nie je potvrdený."));
      } finally {
        if (!unmounted && request === cardSeq) {
          box.disabled = false; saveBtn.disabled = false; testBtn.disabled = false;
          if (clearBox) clearBox.disabled = false;
          if (resumeBtn) resumeBtn.disabled = !canResume || requested;
        }
      }
    }

    const viaProxy = b.effective_route === "proxy";
    const direct = !required && !b.enabled && ["direct", "explicit-direct"].includes(b.effective_route);
    const route = viaProxy ? "Proxy" : direct ? "DIRECT" : "Blokovaná";
    const stop = b.active_restriction === "ACCESS-STOP";
    const editor = h("div", { hidden:true, class:"px-editor" }, box,
      h("div", {class:"px-actions"}, saveBtn,
        clearBox ? h("label", {class:"px-chk"}, clearBox, "Odstrániť uložené prihlásenie") : null,
        h("span", {class:"muted"}, "Prázdne polia ponechajú pôvodné údaje. Pri zmene adresy alebo protokolu zadajte aj nové prihlásenie.")));
    const edit = btn("Upraviť", {onClick: () => {
      editor.hidden = !editor.hidden;
      edit.setAttribute("aria-expanded", String(!editor.hidden));
      edit.textContent = editor.hidden ? "Upraviť" : "Zavrieť";
    }});
    edit.setAttribute("aria-expanded","false");
    return h("article", { class:"card px-card", "data-proxy-book":bk },
      h("div", { class:"px-head" },
        h("h3", b.bookmaker_name || bk),
        h("span", {class:"pill " + (viaProxy ? "ok" : direct ? "" : "bad")}, route),
        stop ? h("span", {class:"pill bad"}, "ACCESS-STOP") :
          b.active_restriction ? h("span", {class:"pill warn"}, "Obmedzenie prístupu") : null,
        h("span", {class:"obs-route"}, b.has_address ? protocol.value.toUpperCase() + " · ••••••" : "Bez adresy"),
        b.has_credentials ? h("span", {class:"muted"}, "Prihlásenie uložené") : null,
        edit),
      h("div", {class:"px-actions"}, testBtn, status),
      resumeBtn ? h("div", {class:"px-actions"}, resumeBtn,
        h("span", {class:"muted"}, "Obnova overí iba uloženú trasu. Samotné uloženie zber neobnoví.")) : null,
      editor);
  }

  function intro(data) {
    return h("section", { class:"card px-intro" },
      h("div", {class:"obs-bar"}, h("h2", "Trasy zberu"),
        btn("Načítať znova", {icon:"refresh", onClick:load})),
      h("p", "Izolovaný test overí tunel bez kontaktovania stávkovky. Výsledok sa uloží iba pri nezmenenej zapnutej proxy."),
      h("p", {class:"muted"}, "Odporúčame HTTPS. HTTP a SOCKS5 môžu prenášať údaje nešifrovane. Pri chybe sa trasa neprepne na DIRECT.",
        data.socks5_supported === false ? " SOCKS5 nie je dostupný." : ""));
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
        h("p", { role: "alert" }, "Nastavenia proxy sa nepodarilo načítať."),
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

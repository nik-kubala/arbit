// Jednotný panel prípravy arbitráže, 3-úrovňová realizovateľnosť, okno platnosti,
// návraty príležitostí, matica podpory, pasívny stav lokálneho pomocníka a bezpečná telemetria.
// Čistý vanilla JS bez buildu; žiadne automatické podávanie stávok, žiadne súkromné zostatky BetTrackera.
"use strict";
(() => {
  const ESC_MAP = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ESC_MAP[c]);

  const EMPTY_SLIP_PREF_KEY = "surebet.inspector.allow_profile_empty_slip_click";
  const STAKE_INPUT_PREF_KEY = "surebet.inspector.prefill_stake_input";
  const TELEMETRY_ALLOWLIST = [
    "event_kind", "bookmaker", "sport", "market_family", "opportunity_key",
    "group_key", "episode_since", "duration_ms", "expected_odds", "observed_odds",
    "odds_changed", "outcome", "failure_reason", "helper_version", "matrix_version",
    "support_level",
  ];
  const SECRET_RE = /(?:https?:\/\/|cookie|bearer|authorization|password|passwd|secret|token|proxy[_-]?pass|set-cookie)/i;

  const BOOK_LABELS = {
    FortunaSK: "Fortuna",
    NikeSK: "Niké",
    Tipos: "Tipos",
    Synottip: "SYNOTtip",
    TipsportSK: "Tipsport",
    Stake: "Stake",
    MonacoBetSK: "MonacoBet",
  };
  const bookLabel = (b) => BOOK_LABELS[b] || String(b || "–");

  const SPORT_LABELS = {
    "*": "Všetky športy",
    soccer: "Futbal",
    icehockey: "Hokej",
    tennis: "Tenis",
    basketball: "Basketbal",
    handball: "Hádzaná",
    volleyball: "Volejbal",
    esports: "E-šport",
    tabletennis: "Stolný tenis",
    baseball: "Baseball",
    americanfootball: "Am. futbal",
    mma: "MMA",
    boxing: "Box",
    darts: "Šípky",
    snooker: "Snooker",
    rugby: "Rugby",
    cricket: "Kriket",
    futsal: "Futsal",
  };
  const sportLabel = (sp) => SPORT_LABELS[sp] || String(sp || "–");

  const CAUSE_SK = {
    quote_stale: "zastaralý kurz",
    revalidation_stale: "revalidácia zastarala",
    revalidation_timeout: "vypršal čas revalidácie",
    price_moved_unprofitable: "kurz klesol pod zisk",
    price_change: "zmena kurzu",
    scan_combination_absent: "zmizlo z ponuky",
    operator_incorrect_match: "nesprávne spárovanie",
    identity_expired: "vypršala identita",
    native_stale: "zastaralý natívny kurz",
    native_unavailable: "kurz nedostupný",
    expiry: "exspirácia platnosti",
    expired: "exspirácia platnosti",
    ended: "ukončenie ponuky",
    rejected: "zamietnuté overenie",
    interrupted: "prerušené",
    invalid: "zneplatnené",
    invalidated: "zneplatnené",
    settlement_incompatible: "nekompatibilné pravidlá",
  };
  const END_KIND_SK = {
    expired: "exspirácia",
    ended: "ukončené",
    rejected: "zamietnuté",
    interrupted: "prerušené",
    active: "aktívne",
  };
  const BLOCKER_SK = {
    odds_invalid: "neplatné kurzy",
    implied_sum_not_profitable: "súčet kurzov nie je ziskový",
    roi_non_positive: "neziskové ROI",
    coverage_unverified: "neoverené krytie výsledkov",
    allocation_invalid: "neplatná alokácia vkladov",
    identity_unverified: "neoverená identita zápasu",
    identity_provisional: "iba diagnostická zhoda zápasu",
    identity_expired: "platnosť identity vypršala",
    settlement_incompatible: "nekompatibilné pravidlá vyhodnotenia",
    settlement_unknown: "neoverené pravidlá vyhodnotenia",
    quotes_unconfirmed: "kurzy nie sú potvrdené revalidáciou",
    quotes_stale: "kurzy sú zastaralé",
    confirmation_expired: "platnosť potvrdenia vypršala",
    high_roi_reconfirm_required: "ROI ≥ 20 % vyžaduje čerstvé opätovné potvrdenie",
    revalidation_invalidated: "revalidácia zneplatnená",
    revalidation_pending: "prebieha revalidácia",
    pending_recheck: "čaká na kontrolu cenovej anomálie",
    same_bookmaker: "rovnaká stávkovka na viacerých nohách",
    same_family: "rovnaká skupina stávkoviek",
    not_prematch: "LIVE príležitosť (nie je PREMATCH)",
    leg_not_openable: "nohu nemožno otvoriť",
    jurisdiction_blocked: "jurisdikčné obmedzenie (Stake bez storna v SR)",
    stake_jurisdiction: "Stake nie je dostupný v SR a neumožňuje storno",
    outside_execution_hours: "mimo povolených hodín podávania",
    too_many_legs: "viac ako 2 nohy (obmedzenie pravidiel)",
    search_stopped: "hľadanie arbitráží je zastavené",
    missing_native_start: "chýba čas začiatku zápasu",
    event_started: "zápas už začal",
  };
  const EVENT_KIND_SK = {
    attempt: "Pokus (/attempt)",
    prefill: "Predvyplnenie (hosť)",
    hud: "HUD profil",
    hud_pair: "HUD obe nohy",
    prep_verified: "Overená príprava",
    prep_aborted: "Zrušená príprava",
  };
  const SUPPORT_LEVEL_SK = {
    full: "Plná podpora",
    partial: "Čiastočná podpora",
    open_only: "Iba otvorenie",
    unsupported: "Nepodporované",
  };
  const TRANSPORT_SK = {
    direct_url_dom: "Priamy odkaz + DOM",
    direct_url_only: "Iba priamy odkaz",
    guest_search_dom: "Vyhľadanie + DOM",
    iframe_cdp_dom: "Iframe CDP + DOM",
    manual: "Ručne",
  };
  const STAKE_SKIP_REASON_SK = {
    disabled: "vypnuté (opt-in)",
    not_added: "výber nebol pridaný na tiket",
    manual_review: "iba ručná kontrola",
    unverified: "neoverená príležitosť",
    aborted_multi_leg: "zrušené — na tikete je viac nôh",
    aborted_odds_drift: "zrušené — kurz sa zmenil",
    input_not_editable: "pole vkladu nie je upraviteľné",
    readback_mismatch: "zrušené — nezhoda prečítaného vkladu",
    readback_unparseable: "zrušené — prečítaný vklad nemožno rozpoznať",
    payout_mismatch: "zrušené — nezhoda výplaty",
    expired: "návrh Inspectora vypršal",
    pair_blocked: "zrušené — pár blokovaný pravidlom rizika",
    access_denied: "stávkovka odmietla načítanie",
    stake_unavailable: "nepodarilo sa vypočítať bezpečný celoeurový vklad",
    exceeds_leg_cap: "zrušené — vklad prekračuje R16 limit na nohu",
    exceeds_total_cap: "zrušené — vklad prekračuje R16 celkový limit",
    iframe_not_found: "iframe sa nenašiel",
    iframe_ambiguous: "nejednoznačný iframe",
    iframe_origin_mismatch: "zrušené — neoverený pôvod iframe",
    iframe_detached: "iframe bol odpojený",
    iframe_eval_failed: "zlyhalo vyhodnotenie v iframe",
    selectors_unverified: "neoverené selektory vkladu",
    cap_too_small: "R16 limit vkladu je príliš nízky",
    stake_below_min: "vklad je pod minimálnym limitom",
    missing_stake_budget: "chýba rozpočet vkladu v pravidlách",
    invalid_allocation: "neplatná alokácia vkladov",
    invalid_legs: "neplatné nohy pre výpočet vkladu",
    invalid_stake: "neplatná hodnota vkladu",
    invalid_price: "neplatný kurz pre výpočet vkladu",
    invalid_counterpart: "neplatný protikus pre výpočet vkladu",
    invalid_input: "neplatný vstup vkladu",
  };
  function stakeSkipReasonLabel(reason) {
    if (!reason) return "";
    const k = String(reason);
    return STAKE_SKIP_REASON_SK[k] || k;
  }
  function isHelperLegOk(httpOk, resp) {
    if (!httpOk || !resp || typeof resp !== "object") return false;
    if (resp.ok === false) return false;
    if (typeof resp.status === "string" && resp.status) {
      const st = resp.status.toLowerCase();
      return st === "launched" || st === "ok";
    }
    return true;
  }
  function transportLabel(t) {
    if (!t) return "–";
    return TRANSPORT_SK[String(t)] || String(t);
  }
  function sanitizeOriginOnly(raw) {
    if (typeof raw !== "string" || !raw.trim()) return null;
    try {
      const u = new URL(raw.trim());
      if (u.protocol !== "http:" && u.protocol !== "https:") return null;
      return u.origin;
    } catch {
      return null;
    }
  }
  function normalizeStakePrefillInfo(raw) {
    if (!raw || typeof raw !== "object") return null;
    const num = (v) => (v != null && Number.isFinite(Number(v)) ? Number(v) : null);
    return {
      attempted: Boolean(raw.attempted),
      typingStarted: typeof raw.typing_started === "boolean" ? raw.typing_started : null,
      filled: Boolean(raw.filled),
      plannedStakeEur: num(raw.planned_stake_eur),
      readbackStakeEur: num(raw.readback_stake_eur),
      observedOdds: num(raw.observed_odds),
      payoutReadback: num(raw.payout_readback),
      payoutVerified: raw.payout_verified === true ? true : (raw.payout_verified === false ? false : null),
      slipCount: num(raw.slip_count),
      worstNetCents: num(raw.worst_net_cents),
      skippedReason: typeof raw.skipped_reason === "string" && raw.skipped_reason ? raw.skipped_reason : null,
    };
  }
  function normalizeIframeTargetInfo(raw) {
    if (!raw || typeof raw !== "object") return null;
    const origin = sanitizeOriginOnly(raw.origin);
    if (!origin && raw.attached === undefined) return null;
    return { origin, attached: Boolean(raw.attached) };
  }

  function translateBlocker(code) {
    if (!code) return "";
    const s = String(code);
    return BLOCKER_SK[s] || CAUSE_SK[s] || s.replace(/_/g, " ");
  }

  function translateCause(cause, endKind) {
    if (cause) {
      const k = String(cause).toLowerCase();
      if (CAUSE_SK[k]) return CAUSE_SK[k];
      if (END_KIND_SK[k]) return END_KIND_SK[k];
      // Nikdy neprepúšťaj surové anglické "expired"/"invalid" do kariet histórie.
      if (k.includes("expired")) return "exspirácia platnosti";
      if (k.includes("invalid")) return "zneplatnené";
      return String(cause);
    }
    if (endKind) {
      const k = String(endKind).toLowerCase();
      return END_KIND_SK[k] || CAUSE_SK[k] || "ukončené";
    }
    return "bez záznamu";
  }

  function fmtDecimalSk(v, decimals = 1) {
    if (v == null || !Number.isFinite(Number(v))) return "–";
    return Number(v).toFixed(decimals).replace(".", ",");
  }

  function fmtPctSk(v, decimals = 2) {
    if (v == null || !Number.isFinite(Number(v))) return "–";
    return `${Number(v).toFixed(decimals).replace(".", ",")} %`;
  }

  function fmtAgoShort(sec) {
    if (sec == null || !Number.isFinite(Number(sec))) return "–";
    const s = Math.max(0, Math.round(Number(sec)));
    if (s < 60) return `${s} s`;
    if (s < 3600) return `${Math.floor(s / 60)} min`;
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (s < 86400) return m > 0 ? `${h} h ${m} min` : `${h} h`;
    const d = Math.floor(s / 86400);
    return `${d} d ${Math.floor((s % 86400) / 3600)} h`;
  }

  function fmtDurationSk(sec) {
    if (sec == null || !Number.isFinite(Number(sec))) return "–";
    const s = Math.max(0, Math.round(Number(sec)));
    if (s < 60) return `${s} s`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    if (m < 60) return rem > 0 ? `${m} min ${rem} s` : `${m} min`;
    const h = Math.floor(m / 60);
    const rm = m % 60;
    return rm > 0 ? `${h} h ${rm} min` : `${h} h`;
  }

  function fmtTimeShort(ts) {
    if (!ts || !Number.isFinite(Number(ts))) return "–";
    const d = new Date(Number(ts) * 1000);
    const pad = (x) => String(x).padStart(2, "0");
    return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  const EVENT_SITES = {
    FortunaSK: ["Fortuna", /^https:\/\/www\.ifortuna\.sk\/stavkovanie\/(?:[a-z0-9-]+\/){3}[a-z0-9-]+\?filter=all&tab=offer$/],
    NikeSK: ["Niké", /^https:\/\/www\.nike\.sk\/tipovanie\/zapas\/([1-9]\d*)$/],
    Tipos: ["Tipos", /^https:\/\/tipkurz\.etipos\.sk\/zapas\/([1-9]\d*)cxx\d+$/],
    Synottip: ["SYNOTtip", /^https:\/\/sport\.synottip\.sk\/zapas\/([1-9]\d*)cxx\d+$/],
    Stake: ["Stake", /^https:\/\/stake\.com\/sports\/(?:[a-z0-9_-]+\/){3}[a-z0-9_-]+$/],
    TipsportSK: ["Tipsport", /^https:\/\/www\.tipsport\.sk\/kurzy\/zapas\/[a-z0-9-]+\/([1-9]\d*)$/],
    MonacoBetSK: ["MonacoBet", /^https:\/\/kurzy\.monacobet\.sk\/kurzy$/],
  };

  function isValidMonacoBetLeg(l) {
    if (!l || l.bookmaker !== "MonacoBetSK") return false;
    const posInt = (v) => typeof v === "string" && /^[1-9]\d*$/.test(v);
    if (!posInt(l.fixture) || !posInt(l.type_id) || !posInt(l.selection_id)) return false;
    const mid = typeof l.market_id === "string" ? l.market_id : "";
    if (!/^[1-9]\d*:.+$/.test(mid) || !mid.startsWith(`${l.type_id}:`)) return false;
    const nonEmpty = (v) => typeof v === "string" && v.trim().length > 0;
    if (!nonEmpty(l.market_name) || !nonEmpty(l.selection_name) || !nonEmpty(l.native_competition)) return false;
    const teams = typeof l.event_name === "string"
      ? l.event_name.split(/\s+[–-]\s+/).map((x) => x.trim())
      : null;
    if (!teams || teams.length !== 2 || !teams.every(Boolean) || teams[0] === teams[1]) return false;
    return true;
  }

  function isValidMonacoBetDeepLink(l) {
    if (!isValidMonacoBetLeg(l)) return false;
    const dl = l.deep_link;
    if (!dl || dl.schema !== "surebet-deeplink/1" || dl.bookmaker !== "MonacoBetSK") return false;
    if (dl.native_event_id !== l.fixture || dl.native_market_id !== l.market_id || dl.native_selection_id !== l.selection_id) return false;
    if (dl.limitations?.includes("unverified_or_not_actionable")) return false;
    if (dl.event_url == null) return dl.capabilities?.event_link !== true;
    return validatedEventUrl(l) !== null;
  }

  function validatedEventUrl(l) {
    if (!l || !l.deep_link) return null;
    const dl = l.deep_link;
    const sites = bridge()?.eventSites || EVENT_SITES;
    const site = Object.prototype.hasOwnProperty.call(sites, l.bookmaker) ? sites[l.bookmaker] : null;
    const route = site && typeof dl.event_url === "string" ? site[1].exec(dl.event_url) : null;
    if (!route || (route[1] && route[1] !== String(l.fixture || ""))
        || dl.schema !== "surebet-deeplink/1"
        || dl.capabilities?.event_link !== true
        || dl.bookmaker !== l.bookmaker
        || !l.fixture || dl.native_event_id !== l.fixture
        || !l.market_id || dl.native_market_id !== l.market_id
        || !l.selection_id || dl.native_selection_id !== l.selection_id
        || dl.limitations?.includes("unverified_or_not_actionable")) {
      return null;
    }
    return dl.event_url;
  }

  const PERIOD_PREFIX_RE = /^(?:rt|ft|ot|et|reg|regtime|1h|2h|h1|h2|half1|half2|1st_half|2nd_half|p[1-4]|q[1-4]|s[1-5]|set[1-5]|per[1-4]|inning\d*)_+/i;

  function normalizeMarketFamily(marketKey, marketName) {
    let mk = String(marketKey || "").trim().toLowerCase();
    while (PERIOD_PREFIX_RE.test(mk)) mk = mk.replace(PERIOD_PREFIX_RE, "");
    const mn = String(marketName || "").trim().toLowerCase();

    if (mk.startsWith("btts") || mk.startsWith("both_teams") || mk === "gg"
        || mn.includes("oba tímy dajú") || mn.includes("oba tímy skórujú") || mn.includes("obaja dajú")
        || mn.includes("both teams") || mn.includes("btts")) {
      return "BTTS";
    }
    if (mk.startsWith("dnb") || mk.startsWith("draw_no_bet") || mk.startsWith("drawnobet")
        || mn.includes("bez remízy") || mn.includes("draw no bet")) {
      return "Draw No Bet";
    }
    if (mk.startsWith("dc") || mk.startsWith("double_chance") || mk.startsWith("doublechance")
        || mn.includes("dvojitá šanca") || mn.includes("dvojtip") || mn.includes("double chance")) {
      return "Double Chance";
    }
    if (mk.startsWith("ah") || mk.startsWith("eh") || mk.startsWith("hcap") || mk.startsWith("handicap")
        || mk.startsWith("spread") || mk.startsWith("asian_handicap") || mk.startsWith("european_handicap")
        || mn.includes("handicap") || mn.includes("hendikep") || mn.includes("spread")) {
      return "Handicap";
    }
    if (mk.startsWith("totals") || mk.startsWith("total") || mk.startsWith("ou") || mk.startsWith("over_under")
        || mn.includes("počet ") || mn.includes("počty") || mn.includes("total")
        || mn.includes("viac/menej") || mn.includes("viac / menej") || mn.includes("over/under") || mn.includes("over / under")) {
      return "Totals";
    }
    if (mk.startsWith("h2h") || mk.startsWith("winner") || mk.startsWith("moneyline") || mk.startsWith("1x2")
        || mk.startsWith("match_result") || mk === "ml"
        || mn === "zápas" || mn === "1x2" || mn.includes("výsledok zápasu")
        || mn.includes("víťaz zápasu") || mn.includes("víťaz") || mn.includes("winner") || mn.includes("moneyline")) {
      return "1X2/Moneyline";
    }
    return "Other";
  }

  function helperOrigin() {
    if (typeof globalThis.SUREBET_HELPER_ORIGIN === "string" && globalThis.SUREBET_HELPER_ORIGIN) {
      return globalThis.SUREBET_HELPER_ORIGIN.replace(/\/+$/, "");
    }
    return "http://127.0.0.1:18791";
  }

  function helperAutoPollAllowed() {
    if (typeof globalThis.SUREBET_HELPER_ORIGIN === "string" && globalThis.SUREBET_HELPER_ORIGIN) {
      return true;
    }
    try {
      const origin = (typeof location !== "undefined" && location)
        ? (location.origin || (location.href ? new URL(location.href).origin : ""))
        : "";
      return origin === "http://127.0.0.1:18790";
    } catch {
      return false;
    }
  }

  function bridge() {
    return globalThis.__InspectorUI || null;
  }

  function currentNow() {
    const b = bridge();
    if (b && typeof b.now === "function") return b.now();
    return Date.now() / 1000;
  }

  function currentArbState() {
    const b = bridge();
    return b && typeof b.getArb === "function" ? b.getArb() : null;
  }

  function parseSemver(v) {
    const m = /^(\d+)\.(\d+)\.(\d+)/.exec(String(v || "").trim());
    return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
  }

  function versionGte(actual, minReq) {
    const a = parseSemver(actual);
    const b = parseSemver(minReq);
    if (!a || !b) return true;
    for (let i = 0; i < 3; i++) {
      if (a[i] !== b[i]) return a[i] > b[i];
    }
    return true;
  }

  function safeFetchSignal(ms) {
    try {
      if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
        return AbortSignal.timeout(ms);
      }
    } catch { /* ignore */ }
    return undefined;
  }

  async function apiGetJson(path, timeoutMs = 6000) {
    const signal = safeFetchSignal(timeoutMs);
    const res = await fetch(path, signal ? { signal } : {});
    const data = await res.json().catch(() => ({}));
    return { ok: Boolean(res.ok), status: res.status, data };
  }

  async function apiPostJson(path, body, timeoutMs = 8000) {
    const signal = safeFetchSignal(timeoutMs);
    const opts = {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    };
    if (signal) opts.signal = signal;
    const res = await fetch(path, opts);
    const data = await res.json().catch(() => ({}));
    return { ok: Boolean(res.ok), status: res.status, data };
  }

  // ------------------------------------------------------------------ Bezpečná telemetria (nulové tajomstvá)
  function sanitizeTelemetryPayload(raw) {
    const out = {};
    if (!raw || typeof raw !== "object") return out;
    for (const k of TELEMETRY_ALLOWLIST) {
      if (!(k in raw)) continue;
      const v = raw[k];
      if (v === undefined || v === null) continue;
      if (typeof v === "string") {
        const clean = v.trim().slice(0, 160);
        if (!clean || SECRET_RE.test(clean)) continue;
        out[k] = clean;
      } else if (typeof v === "number") {
        if (Number.isFinite(v)) out[k] = v;
      } else if (typeof v === "boolean") {
        out[k] = v;
      }
    }
    return out;
  }

  async function logTelemetry(raw) {
    const payload = sanitizeTelemetryPayload(raw);
    if (!payload.event_kind) return null;
    try {
      const r = await apiPostJson("/api/prefill/telemetry", payload, 5000);
      return r.data;
    } catch {
      return null;
    }
  }

  // ------------------------------------------------------------------ Stav lokálneho pomocníka & matica podpory
  const state = {
    helper: {
      checked: false,
      reachable: false,
      status: null,
      lastCheckedAt: 0,
      pollInFlight: false,
      nextPollAt: 0,
    },
    matrix: {
      loaded: false,
      loading: false,
      data: null,
      error: null,
    },
    telemetry: {
      loaded: false,
      loading: false,
      data: null,
      error: null,
      bookmakerFilter: "",
      kindFilter: "",
    },
    modal: {
      open: false,
      tab: "matrix",
      bookFilter: "",
      familyFilter: "",
      openerEl: null,
      openerId: null,
    },
    allowEmptySlipPref: false,
    allowStakeInputPref: false,
    prep: {
      open: false,
      oppKey: null,
      groupKey: null,
      episodeSince: null,
      prepId: null,
      prepStartedAt: null,
      prepFinishedAt: null,
      prepDurationSec: null,
      stage: "idle", // idle | in_progress | prepared | accepted | aborted | expired | odds_changed
      acceptedConfirmChecked: false,
      legs: [],
      calcAnchor: 0,
      notice: "",
      error: "",
      busy: false,
      lastPrepStats: null,
      oppSnapshot: null,
      lastLifecycleSig: "",
      lastCalcSig: "",
      lastHeaderSig: "",
      openerEl: null,
      openerOppKey: null,
    },
  };

  function focusSafe(el) {
    if (!el || typeof el.focus !== "function") return;
    try { el.focus({ preventScroll: true }); }
    catch { try { el.focus(); } catch { /* Node VM safe */ } }
  }

  function getFocusableElements(container) {
    if (!container || typeof container.querySelectorAll !== "function") return [];
    const raw = Array.from(container.querySelectorAll("a[href], button, input, select, textarea, summary, [tabindex]"));
    return raw.filter((el) => {
      if (!el || el.disabled || el.hidden) return false;
      if (el.getAttribute?.("tabindex") === "-1") return false;
      if (el.getAttribute?.("aria-hidden") === "true") return false;
      if (el.closest?.("[hidden], .hidden")) return false;
      if (typeof el.getClientRects === "function" && el.getClientRects().length === 0) return false;
      return true;
    });
  }

  function trapFocusTab(e, container) {
    if (!e || e.key !== "Tab" || !container) return;
    const focusables = getFocusableElements(container);
    if (!focusables.length) {
      e.preventDefault?.();
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = typeof document !== "undefined" ? (document.activeElement || null) : null;
    const inContainer = Boolean(active && (typeof container.contains === "function" ? container.contains(active) : focusables.includes(active)));
    if (e.shiftKey) {
      if (!inContainer || active === first) {
        e.preventDefault?.();
        focusSafe(last);
      }
    } else if (!inContainer || active === last) {
      e.preventDefault?.();
      focusSafe(first);
    }
  }

  function loadEmptySlipPref() {
    try {
      state.allowEmptySlipPref = localStorage.getItem(EMPTY_SLIP_PREF_KEY) === "1";
    } catch {
      state.allowEmptySlipPref = false;
    }
  }
  function saveEmptySlipPref(val) {
    state.allowEmptySlipPref = Boolean(val);
    try {
      localStorage.setItem(EMPTY_SLIP_PREF_KEY, state.allowEmptySlipPref ? "1" : "0");
    } catch { /* ignore */ }
  }
  function loadStakeInputPref() {
    try {
      state.allowStakeInputPref = localStorage.getItem(STAKE_INPUT_PREF_KEY) === "1";
    } catch {
      state.allowStakeInputPref = false;
    }
  }
  function saveStakeInputPref(val) {
    state.allowStakeInputPref = Boolean(val);
    try {
      localStorage.setItem(STAKE_INPUT_PREF_KEY, state.allowStakeInputPref ? "1" : "0");
    } catch { /* ignore */ }
  }
  loadEmptySlipPref();
  loadStakeInputPref();

  function helperSupportsEmptySlipClick(bookmakers) {
    const st = state.helper.status;
    if (!state.helper.reachable || !st || st.empty_slip_guard !== true) return false;
    const sup = st.profile_empty_slip_click_supported;
    if (sup === true) return true;
    if (sup && typeof sup === "object") {
      const list = Array.isArray(bookmakers) ? bookmakers.filter(Boolean)
        : (typeof bookmakers === "string" && bookmakers ? [bookmakers] : null);
      if (list && list.length) return list.every((bk) => Boolean(sup[bk]));
      return Object.values(sup).some(Boolean);
    }
    return false;
  }

  function allowProfileEmptySlipClick(bookmakers) {
    // Predvolene VŽDY false; aktívne iba pri explicitnom súhlase operátora A podpore zo /status (empty_slip_guard === true).
    return Boolean(state.allowEmptySlipPref && helperSupportsEmptySlipClick(bookmakers));
  }

  function helperSupportsStakeInputPrefill(bookmakers) {
    const st = state.helper.status;
    if (!state.helper.reachable || !st || st.stake_input_guard !== true) return false;
    const sup = st.stake_input_prefill_supported;
    if (sup === true) return true;
    if (sup && typeof sup === "object") {
      const list = Array.isArray(bookmakers) ? bookmakers.filter(Boolean)
        : (typeof bookmakers === "string" && bookmakers ? [bookmakers] : null);
      if (list && list.length) return list.every((bk) => Boolean(sup[bk]));
      return Object.values(sup).some(Boolean);
    }
    return false;
  }

  function allowStakeInputPrefill(bookmakers) {
    // Predvolene VŽDY false; aktívne iba pri explicitnom súhlase operátora A podpore zo /status (stake_input_guard === true).
    return Boolean(state.allowStakeInputPref && helperSupportsStakeInputPrefill(bookmakers));
  }

  function supportsMatrixPick(l, o, url) {
    if (!l || !state.matrix.loaded || !state.matrix.data) return null; // null = fallback na lokálny baseline
    const sport = o?.event?.sport || "*";
    const fam = normalizeMarketFamily(o?.market, l.market_name);
    const entry = lookupMatrixEntry(l.bookmaker, sport, fam);
    if (!entry || (!entry.prefill && !entry.hud_verify)) return false;

    if (l.bookmaker === "Tipos" || l.bookmaker === "Synottip") {
      return Boolean(
        l.selection_name
        && l.native_competition
        && [l.market_id, l.selection_id].every((id) => typeof id === "string" && /^[1-9]\d*$/.test(id))
      );
    }
    if (l.bookmaker === "TipsportSK") {
      const teams = l.event_name?.split(" - ");
      if (!l.selection_name || teams?.length !== 2 || !teams.every(Boolean) || teams[0] === teams[1]) return false;
      if (![l.market_id, l.selection_id].every((id) => typeof id === "string" && /^[1-9]\d*$/.test(id))) return false;
      if (l.type_id === "WINNER_WHOLE_MATCH") {
        return ["1", "0", "2", "10", "02"].includes(l.selection_name);
      }
      return true;
    }
    if (l.bookmaker === "Stake") {
      const teams = l.event_name?.split(" - ");
      if (!l.selection_name || teams?.length !== 2 || !teams.every(Boolean) || teams[0] === teams[1]) return false;
      const slug = typeof url === "string" ? url.split("/").at(-1) : "";
      if (!slug || !Number.isFinite(Number(l.native_start)) || !slug.startsWith(`${Number(l.native_start) * 1000}-`)) return false;
      const mid = String(l.market_id || "");
      const fidPrefix = `${l.fixture}:mkt`;
      return Boolean(l.fixture && mid.startsWith(fidPrefix) && /^\d+$/.test(mid.slice(fidPrefix.length)));
    }
    if (l.bookmaker === "MonacoBetSK") {
      return isValidMonacoBetLeg(l);
    }
    return null;
  }

  function matrixMatchesHelper() {
    const st = state.helper.status;
    const mx = state.matrix.data;
    if (!st || !mx || !st.support_matrix_version || !mx.version) return null;
    return String(st.support_matrix_version) === String(mx.version);
  }

  function helperVersionCompatible() {
    const st = state.helper.status;
    const mx = state.matrix.data;
    if (!st || !mx || !st.version || !mx.helper_min_version) return null;
    return versionGte(st.version, mx.helper_min_version);
  }

  function helperSummaryModel() {
    const h = state.helper;
    const st = h.status || {};
    if (!h.checked) {
      return { cls: "offline", dot: "waiting", shortText: "Pomocník: kontrolujem…", detail: "Pasívna kontrola lokálneho pomocníka." };
    }
    if (!h.reachable) {
      return {
        cls: "offline",
        dot: "unreachable",
        shortText: "Pomocník: nedostupný",
        detail: "Lokálny pomocník (127.0.0.1:18791) nie je dostupný. Spusti: python3 tools/prefill.py",
      };
    }
    const ver = st.version ? `v${st.version}` : "OK";
    const guestCnt = Number(st.open_guest_windows || 0);
    const guestWarn = Boolean(st.open_guest_window_warning || guestCnt > 0);
    const chromeReady = st.chrome_ready !== false;
    const matMatch = matrixMatchesHelper();
    const verOk = helperVersionCompatible();
    const busy = Boolean(st.busy || st.state === "busy");

    if (!chromeReady) {
      return {
        cls: "bad",
        dot: "degraded",
        shortText: `Pomocník ${ver} · Chrome nepripravený`,
        detail: "Chrome for Testing nie je pripravený.",
      };
    }
    if (matMatch === false || verOk === false) {
      return {
        cls: "warn",
        dot: "partial",
        shortText: `Pomocník ${ver} · nesúlad verzie`,
        detail: matMatch === false
          ? `Matica pomocníka (${st.support_matrix_version}) sa líši od Inspectora (${state.matrix.data?.version}).`
          : `Verzia pomocníka ${st.version} je nižšia ako minimum ${state.matrix.data?.helper_min_version}.`,
      };
    }
    if (guestWarn) {
      return {
        cls: "warn",
        dot: "partial",
        shortText: `Pomocník ${ver} · hosť. okná: ${guestCnt}`,
        detail: `Pozor: otvorené hosťovské okná (${guestCnt}). Pred ďalším pokusom ich skontroluj a zatvor.`,
      };
    }
    if (busy) {
      return {
        cls: "warn",
        dot: "partial",
        shortText: `Pomocník ${ver} · zaneprázdnený`,
        detail: "Lokálny pomocník práve spracúva kontrolu tiketu.",
      };
    }
    return {
      cls: "ok",
      dot: "ok",
      shortText: `Pomocník ${ver} · voľný`,
      detail: `Chrome for Testing pripravený · matica ${st.support_matrix_version || "–"}`,
    };
  }

  function paintHelperBadge() {
    const m = helperSummaryModel();
    const badge = document.querySelector("#helper-health-badge");
    if (badge) {
      badge.className = `helper-badge ${m.cls}`;
      badge.setAttribute("title", m.detail);
      badge.innerHTML = `<i class="dot ${m.dot}"></i><span class="helper-badge-text">${esc(m.shortText)}</span>`;
    }
    const inline = document.querySelector("#arb-helper-inline");
    if (inline) {
      inline.className = `chip ${m.cls === "ok" ? "ok" : m.cls === "bad" ? "bad" : m.cls === "warn" ? "warn" : ""}`;
      inline.setAttribute("title", m.detail);
      inline.innerHTML = `<i class="dot ${m.dot}"></i><span>${esc(m.shortText)}</span>`;
    }
    paintOptInToggles();
  }

  function paintOptInToggles() {
    if (typeof document === "undefined") return;
    const supported = helperSupportsEmptySlipClick();
    const checked = allowProfileEmptySlipClick();
    for (const chk of document.querySelectorAll("[data-optin-empty-slip]")) {
      chk.disabled = !supported;
      chk.checked = checked;
    }
    for (const tag of document.querySelectorAll("[data-optin-empty-slip-status]")) {
      tag.className = `tag ${supported ? "ok" : "stale"}`;
      tag.textContent = supported ? "podporované pomocníkom" : "pomocník nepodporuje / stráž prázdneho tiketu vypnutá";
    }
    const stakeSupported = helperSupportsStakeInputPrefill();
    const stakeChecked = allowStakeInputPrefill();
    for (const chk of document.querySelectorAll("[data-optin-stake-input]")) {
      chk.disabled = !stakeSupported;
      chk.checked = stakeChecked;
    }
    for (const tag of document.querySelectorAll("[data-optin-stake-input-status]")) {
      tag.className = `tag ${stakeSupported ? "ok" : "stale"}`;
      tag.textContent = stakeSupported ? "podporované pomocníkom" : "pomocník nepodporuje / stráž vkladu vypnutá";
    }
  }

  async function loadSupportMatrix(force = false) {
    if (state.matrix.loading || (state.matrix.loaded && !force)) return state.matrix.data;
    state.matrix.loading = true;
    state.matrix.error = null;
    try {
      const r = await apiGetJson("/api/prefill/support-matrix", 6000);
      if (r.ok && r.data && Array.isArray(r.data.entries)) {
        state.matrix.data = r.data;
        state.matrix.loaded = true;
      } else {
        state.matrix.error = r.data?.error || `HTTP ${r.status}`;
      }
    } catch {
      state.matrix.error = "Matica podpory nie je dostupná.";
    } finally {
      state.matrix.loading = false;
      paintHelperBadge();
      if (state.modal.open) renderSupportModalBody();
    }
    return state.matrix.data;
  }

  async function loadTelemetry(force = false) {
    if (state.telemetry.loading || (state.telemetry.loaded && !force)) return state.telemetry.data;
    state.telemetry.loading = true;
    state.telemetry.error = null;
    try {
      const q = new URLSearchParams({ limit: "60" });
      if (state.telemetry.bookmakerFilter) q.set("bookmaker", state.telemetry.bookmakerFilter);
      if (state.telemetry.kindFilter) q.set("event_kind", state.telemetry.kindFilter);
      const r = await apiGetJson("/api/prefill/telemetry?" + q.toString(), 6000);
      if (r.ok && r.data) {
        state.telemetry.data = r.data;
        state.telemetry.loaded = true;
      } else {
        state.telemetry.error = r.data?.error || `HTTP ${r.status}`;
      }
    } catch {
      state.telemetry.error = "Telemetria nie je dostupná.";
    } finally {
      state.telemetry.loading = false;
      if (state.modal.open) renderSupportModalBody();
    }
    return state.telemetry.data;
  }

  async function pollHelperStatus(opts = {}) {
    const force = Boolean(opts.force);
    const nowMs = Date.now();
    if (state.helper.pollInFlight) return state.helper;
    if (!force && nowMs < state.helper.nextPollAt) return state.helper;
    state.helper.pollInFlight = true;
    try {
      // Pasívny dotaz iba na lokálny /status (žiadne pingy stávkoviek, žiadne cookies).
      const signal = safeFetchSignal(2500);
      const res = await fetch(`${helperOrigin()}/status`, signal ? { signal, cache: "no-store" } : { cache: "no-store" });
      if (res && res.ok) {
        const data = await res.json().catch(() => null);
        if (data && (data.status === "ok" || data.ok === true)) {
          state.helper.reachable = true;
          state.helper.status = data;
          state.helper.checked = true;
          state.helper.lastCheckedAt = currentNow();
          state.helper.nextPollAt = Date.now() + 12000;
        } else {
          state.helper.reachable = false;
          state.helper.status = null;
          state.helper.checked = true;
          state.helper.lastCheckedAt = currentNow();
          state.helper.nextPollAt = Date.now() + 25000;
        }
      } else {
        state.helper.reachable = false;
        state.helper.status = null;
        state.helper.checked = true;
        state.helper.lastCheckedAt = currentNow();
        state.helper.nextPollAt = Date.now() + 25000;
      }
    } catch {
      // Pokojný fallback bez chýb v konzole, keď lokálny pomocník nebeží.
      state.helper.reachable = false;
      state.helper.status = null;
      state.helper.checked = true;
      state.helper.lastCheckedAt = currentNow();
      state.helper.nextPollAt = Date.now() + 30000;
    } finally {
      state.helper.pollInFlight = false;
      paintHelperBadge();
      if (state.modal.open) renderSupportModalBody();
      if (state.prep.open) renderPrepPanelHeaderMeta();
    }
    return state.helper;
  }

  function lookupMatrixEntry(bookmaker, sport, marketFamily) {
    const entries = state.matrix.data?.entries;
    if (!Array.isArray(entries)) return null;
    const sp = String(sport || "*").toLowerCase();
    const fam = String(marketFamily || "Other");
    return entries.find((e) => e.bookmaker === bookmaker && String(e.sport).toLowerCase() === sp && e.market_family === fam)
      || entries.find((e) => e.bookmaker === bookmaker && e.sport === "*" && e.market_family === fam)
      || null;
  }

  // ------------------------------------------------------------------ Funkcia 1: 3-úrovňová realizovateľnosť
  function effectiveValidUntil(o) {
    if (!o) return null;
    const quoteCands = [
      o.actionable_window?.valid_until,
      o.feasibility?.verification?.valid_until,
      o.actionable ? o.actionable_until : null,
    ].map((v) => (v != null && Number.isFinite(Number(v)) ? Number(v) : null)).filter((v) => v !== null);
    if (!quoteCands.length) return null;
    let vu = Math.min(...quoteCands);
    if (o.identity_valid_until != null && Number.isFinite(Number(o.identity_valid_until))) {
      vu = Math.min(vu, Number(o.identity_valid_until));
    }
    return vu;
  }

  function isVerificationExpiredLive(o, a, n) {
    if (!o) return true;
    if (o.state !== "active" || (a && a.running === false)) return true;
    const vu = effectiveValidUntil(o);
    if (vu !== null && vu <= n) return true;
    if (o.actionable === true && o.actionable_until != null && Number(o.actionable_until) <= n) return true;
    if (o.identity_valid_until != null && Number(o.identity_valid_until) <= n) return true;
    return false;
  }

  function isRealizableLive(o, a, n) {
    if (!o || o.state !== "active") return false;
    if (a && a.running === false) return false;
    if (isVerificationExpiredLive(o, a, n)) return false;
    if (typeof o.realizable === "boolean") return o.realizable;
    if (o.feasibility && typeof o.feasibility.realizable === "boolean") return o.feasibility.realizable;
    const verified = Boolean(o.identity_verified && !o.identity_provisional && o.identity_valid_until > n);
    const confirmed = o.revalidation?.status === "confirmed";
    const settOk = o.settlement === "verified" || o.settlement_status === "compatible";
    const allocOk = Boolean(o.allocation?.valid && o.allocation?.guarantee_safe);
    const books = (o.legs || []).map((l) => l.bookmaker);
    const distinct = books.length >= 2 && new Set(books).size === books.length;
    return Boolean(!o.live && o.actionable === true && o.actionable_until > n && verified && confirmed && settOk && allocOk && distinct);
  }

  function deriveFeasibility(o, a, n) {
    const f = o.feasibility || null;
    const expiredLive = isVerificationExpiredLive(o, a, n);

    // Tier 1: Matematická platnosť
    const mathRaw = f?.math || null;
    const mathValid = mathRaw ? Boolean(mathRaw.valid) : Boolean(Number(o.profit) > 0 && (o.legs || []).every((l) => Number(l.price) > 1));
    const mathBlockers = Array.isArray(mathRaw?.blockers) ? mathRaw.blockers : [];
    const mathTier = {
      valid: mathValid,
      cls: mathValid ? "ok" : "bad",
      label: mathValid ? "Matematicky platná" : "Matematicky neplatná",
      sub: mathValid
        ? (mathRaw?.coverage_verified === true ? "krytie overené" : mathRaw?.roi_pct != null ? `ROI ${fmtPctSk(mathRaw.roi_pct)}` : "kurzy v poriadku")
        : (mathBlockers.length ? translateBlocker(mathBlockers[0]) : "neplatná matematika"),
      blockers: mathBlockers,
    };

    // Tier 2: Overenie (identita / pravidlá / čerstvosť, striktne 300/30/15s bez predlžovania TTL)
    const verRaw = f?.verification || null;
    let verStatus = verRaw?.status || (o.settlement === "incompatible" || o.settlement_status === "incompatible"
      ? "incompatible"
      : (o.identity_verified && o.revalidation?.status === "confirmed" && o.actionable ? "verified" : "unverified"));
    let verValid = verRaw ? Boolean(verRaw.valid) : (verStatus === "verified");
    const verBlockers = Array.isArray(verRaw?.blockers) ? verRaw.blockers.slice() : [];
    if (expiredLive && (verValid || verStatus === "verified")) {
      verValid = false;
      verStatus = "expired";
      if (!verBlockers.includes("confirmation_expired")) verBlockers.unshift("confirmation_expired");
    }
    const verCls = verValid ? "ok" : (verStatus === "incompatible" || verStatus === "expired" ? "bad" : "warn");
    const verLabel = verValid ? "Overené"
      : verStatus === "expired" ? "Expirované"
      : verStatus === "incompatible" ? "Nekompatibilné"
      : verStatus === "partial" ? "Čiastočne overené"
      : "Neoverené";
    const policySec = verRaw?.policy_max_age_sec || o.actionable_window?.policy_max_age_sec || (o.high_roi_review ? 15 : 30);
    const verSub = verValid
      ? `identita + pravidlá + kurz ≤ ${policySec} s`
      : (verBlockers.length ? translateBlocker(verBlockers[0]) : `čaká na potvrdenie (limit ${policySec} s)`);
    const verTier = {
      valid: verValid,
      status: verStatus,
      cls: verCls,
      label: verLabel,
      sub: verSub,
      blockers: verBlockers,
      policyMaxAgeSec: policySec,
    };

    // Tier 3: Technická / prevádzková realizovateľnosť
    const techRaw = f?.technical || null;
    const books = (o.legs || []).map((l) => l.bookmaker);
    const distinctBooks = techRaw ? Boolean(techRaw.distinct_bookmakers) : (books.length >= 2 && new Set(books).size === books.length);
    const techValid = techRaw ? Boolean(techRaw.valid) : Boolean(distinctBooks && !o.live && !books.includes("Stake"));
    const techBlockers = Array.isArray(techRaw?.blockers) ? techRaw.blockers : [];
    const techWarnings = Array.isArray(techRaw?.warnings) ? techRaw.warnings : [];
    const supLevel = techRaw?.support_summary?.level || null;
    const stornoList = Array.isArray(techRaw?.storno_order) && techRaw.storno_order.length
      ? techRaw.storno_order
      : (typeof globalThis.Assisted !== "undefined" && Array.isArray(o.legs)
          ? globalThis.Assisted.ordered(o.legs).map((l) => ({ order: l.order, bookmaker: l.bookmaker }))
          : []);
    const orderStr = stornoList.length >= 2
      ? stornoList.map((s) => `${s.order}. ${bookLabel(s.bookmaker)}`).join(" → ")
      : "";
    const supLabel = supLevel ? (SUPPORT_LEVEL_SK[supLevel] || supLevel) : "";
    const techSubParts = [];
    if (!techValid && techBlockers.length) techSubParts.push(translateBlocker(techBlockers[0]));
    else {
      if (supLabel) techSubParts.push(supLabel);
      if (orderStr) techSubParts.push(`storno: ${orderStr}`);
      if (!techSubParts.length) techSubParts.push(distinctBooks ? "rôzne stávkovky" : "rovnaká stávkovka");
    }
    const techTier = {
      valid: techValid,
      cls: !techValid ? "bad" : (supLevel === "full" || !supLevel ? "ok" : "warn"),
      label: techValid ? "Technicky realizovateľná" : "Technicky blokovaná",
      sub: techSubParts.join(" · "),
      supportLevel: supLevel,
      orderStr,
      blockers: techBlockers,
      warnings: techWarnings,
    };

    return {
      math: mathTier,
      verification: verTier,
      technical: techTier,
      realizable: Boolean(mathTier.valid && verTier.valid && techTier.valid && !expiredLive),
    };
  }

  function renderFeasibilityStrip(o, a, n) {
    if (!o) return "";
    const d = deriveFeasibility(o, a, n);
    const tierHtml = (key, heading, t) => {
      const tip = [
        `${heading}: ${t.label}`,
        t.blockers?.length ? `Blokátory: ${t.blockers.map(translateBlocker).join(", ")}` : "",
        t.warnings?.length ? `Upozornenia: ${t.warnings.map(translateBlocker).join(", ")}` : "",
      ].filter(Boolean).join("\n");
      return `<div class="feas-tier ${t.cls}" data-feas-tier="${key}" data-feas-valid="${t.valid ? "1" : "0"}" title="${esc(tip)}">
        <span class="feas-k">${esc(heading)}</span>
        <b class="feas-v">${esc(t.label)}</b>
        <span class="feas-sub">${esc(t.sub)}</span>
      </div>`;
    };
    return `<div class="feas-strip" data-realizable="${d.realizable ? "1" : "0"}">
      ${tierHtml("math", "1. Matematická platnosť", d.math)}
      ${tierHtml("verification", "2. Overenie", d.verification)}
      ${tierHtml("technical", "3. Technická realizovateľnosť", d.technical)}
    </div>`;
  }

  // ------------------------------------------------------------------ Funkcia 2: Reálne akčné okno + čas prípravy
  function prepStatsFor(o, a) {
    const w = o?.actionable_window || {};
    const g = a?.prep_stats || state.prep.lastPrepStats || {};
    const sampleCount = Number.isFinite(Number(w.sample_count)) ? Number(w.sample_count)
      : (Number.isFinite(Number(g.sample_count)) ? Number(g.sample_count) : 0);
    const minReq = Number.isFinite(Number(w.min_samples_required)) ? Number(w.min_samples_required)
      : (Number.isFinite(Number(g.min_samples_required)) ? Number(g.min_samples_required) : 5);
    const rawInsuff = w.insufficient_samples !== undefined ? Boolean(w.insufficient_samples)
      : (g.insufficient_samples !== undefined ? Boolean(g.insufficient_samples) : true);
    const insufficient = rawInsuff || sampleCount < minReq;
    const rawMed = w.median_prep_sec != null ? Number(w.median_prep_sec)
      : (g.median_prep_sec != null ? Number(g.median_prep_sec) : null);
    const medianSec = (!insufficient && rawMed !== null && Number.isFinite(rawMed)) ? rawMed : null;
    return { sampleCount, minReq, insufficient: insufficient || medianSec === null, medianSec };
  }

  function formatCountdownDisplay(validUntil, policySec, n) {
    if (validUntil == null || !Number.isFinite(Number(validUntil))) {
      return { cls: "stale", text: `Čaká na potvrdenie (limit ${policySec} s)`, remSec: null };
    }
    const rem = Math.ceil(Number(validUntil) - n);
    if (rem <= 0) {
      return { cls: "bad", text: `Expirované (limit ${policySec} s)`, remSec: 0 };
    }
    const cls = rem <= 8 ? "warn" : "ok";
    return { cls, text: `Zostáva ${rem} s (limit ${policySec} s)`, remSec: rem };
  }

  function formatMarginDisplay(remSec, medianSec) {
    if (remSec === null || medianSec === null) return null;
    const margin = Math.round((remSec - medianSec) * 10) / 10;
    if (remSec <= 0) return { cls: "bad", text: "okno vypršalo" };
    if (margin >= 0) return { cls: "ok", text: `rezerva +${fmtDecimalSk(margin, 1)} s` };
    return { cls: "warn", text: `tesné okno (${fmtDecimalSk(margin, 1)} s)` };
  }

  function renderActionableWindow(o, a, n) {
    if (!o) return "";
    const w = o.actionable_window || {};
    const validUntil = effectiveValidUntil(o);
    const policySec = Number(w.policy_max_age_sec || o.feasibility?.verification?.policy_max_age_sec || (o.high_roi_review || Number(o.profit) >= 10 ? 15 : 30));
    const cd = formatCountdownDisplay(validUntil, policySec, n);
    const ps = prepStatsFor(o, a);
    const margin = formatMarginDisplay(cd.remSec, ps.medianSec);

    const prepHtml = ps.insufficient
      ? `<span class="aw-prep muted" data-prep-insufficient="1">Medián prípravy: <b>Nedostatok meraní</b> <span class="mono">(vzorka n=${ps.sampleCount}/${ps.minReq})</span></span>`
      : `<span class="aw-prep" data-prep-insufficient="0">Medián prípravy: <b class="mono">${fmtDecimalSk(ps.medianSec, 1)} s</b> <span class="mono muted">(n=${ps.sampleCount})</span>${
          margin ? ` <span class="tag ${margin.cls}" data-aw-margin data-aw-until="${validUntil ?? ""}" data-aw-median="${ps.medianSec}">${esc(margin.text)}</span>` : ""
        }</span>`;

    return `<div class="aw-bar" data-actionable-window>
      <span class="aw-ttl">
        <span class="muted">Platnosť potvrdenia:</span>
        <span class="tag ${cd.cls} mono" data-aw-until="${validUntil ?? ""}" data-aw-policy="${policySec}">${esc(cd.text)}</span>
      </span>
      ${prepHtml}
    </div>`;
  }

  // ------------------------------------------------------------------ Funkcia 3: Smart Return / Návrat príležitosti
  function renderReturnBadge(o, n, opts = {}) {
    if (!o) return "";
    const r = o.return_info || null;
    const occRaw = r?.occurrence_count ?? o.episode_count;
    const retRaw = r?.return_count ?? o.return_count;
    const hasReturnMeta = Boolean(r || retRaw !== undefined || o.is_returning !== undefined);
    if (!hasReturnMeta && opts.onlyWhenPresent) return "";

    const occ = Number.isFinite(Number(occRaw)) ? Number(occRaw) : 1;
    const returnCount = Number.isFinite(Number(retRaw)) ? Math.max(0, Number(retRaw)) : Math.max(0, occ - 1);
    const isReturning = Boolean(r?.is_returning ?? o.is_returning ?? (returnCount > 0));

    if (!isReturning) {
      return `<span class="tag badge-fresh" data-return-state="fresh" title="Prvý zaznamenaný výskyt tejto príležitosti (história sa nemazá).">Nová</span>`;
    }

    const firstSeenAt = r?.first_seen_at ?? o.first_seen ?? null;
    const firstAgo = Number.isFinite(Number(r?.first_seen_ago_sec))
      ? Number(r.first_seen_ago_sec)
      : (firstSeenAt != null && Number.isFinite(Number(firstSeenAt)) ? Math.max(0, n - Number(firstSeenAt)) : null);
    const peakRoi = r?.peak_roi_pct ?? o.peak_roi_pct ?? o.best_profit ?? null;
    const verOcc = r?.verified_occurrence_count ?? o.verified_occurrence_count ?? null;
    const totalVerSec = r?.total_valid_verification_sec ?? o.total_valid_verification_sec ?? null;
    const domCause = r?.dominant_end_cause ?? o.dominant_end_cause ?? null;
    const domCount = r?.dominant_end_cause_count ?? o.dominant_end_cause_count ?? null;
    const domKind = r?.dominant_end_kind ?? o.dominant_end_kind ?? null;

    const mainParts = [`Návrat č. ${returnCount}`];
    if (firstAgo !== null) mainParts.push(`prvýkrát pred ${fmtAgoShort(firstAgo)}`);
    if (peakRoi !== null && Number.isFinite(Number(peakRoi))) mainParts.push(`najlepšie ROI ${fmtPctSk(peakRoi)}`);

    const detailParts = [];
    if (verOcc !== null && Number.isFinite(Number(verOcc))) detailParts.push(`overených výskytov: ${Number(verOcc)}`);
    if (totalVerSec !== null && Number.isFinite(Number(totalVerSec))) detailParts.push(`platné overenie spolu: ${fmtDurationSk(totalVerSec)}`);
    if (domCause || domKind) {
      detailParts.push(`najčastejší koniec: ${translateCause(domCause, domKind)}${domCount ? ` (${Number(domCount)}×)` : ""}`);
    }

    const tip = [mainParts.join(" · "), ...detailParts].join("\n");
    if (opts.compact) {
      return `<span class="tag badge-return" data-return-state="returning" data-return-count="${returnCount}" title="${esc(tip)}">${esc(mainParts.join(" · "))}</span>`;
    }
    return `<span class="return-wrap" data-return-state="returning" data-return-count="${returnCount}">
      <span class="tag badge-return" title="${esc(tip)}">${esc(mainParts.join(" · "))}</span>
      ${detailParts.length ? `<span class="return-meta muted">${esc(detailParts.join(" · "))}</span>` : ""}
    </span>`;
  }

  // ------------------------------------------------------------------ Funkcia 4: Jednotný panel prípravy (multi-leg)
  function orderedLegsForOpp(o, a) {
    const b = bridge();
    const alloc = b && typeof b.oppAllocation === "function" ? b.oppAllocation(o) : (o.allocation || o.preliminary_allocation || null);
    const allocLegFor = (leg) => (b && typeof b.allocLegFor === "function" ? b.allocLegFor(alloc, leg) : null);
    const rawLegs = Array.isArray(o.legs) ? o.legs : [];
    const tech = o.feasibility?.technical || null;
    const legsSupport = Array.isArray(tech?.legs_support) ? tech.legs_support : [];
    const sport = o.event?.sport || "*";
    const fam = normalizeMarketFamily(o.market, rawLegs[0]?.market_name);

    const resolveSupport = (leg, idx) => {
      const fromBackend = legsSupport[idx] && legsSupport[idx].bookmaker === leg.bookmaker
        ? legsSupport[idx]
        : legsSupport.find((x) => x && x.bookmaker === leg.bookmaker);
      if (fromBackend) return fromBackend;
      const fromMatrix = lookupMatrixEntry(leg.bookmaker, sport, fam);
      if (fromMatrix) {
        const lvl = fromMatrix.prefill ? "full" : fromMatrix.open ? "open_only" : "unsupported";
        return { ...fromMatrix, supported_level: lvl };
      }
      return {
        bookmaker: leg.bookmaker,
        sport,
        market_family: fam,
        open: true,
        prefill: false,
        verify: false,
        hud_verify: false,
        profile_empty_slip_click: false,
        supported_level: "open_only",
        last_verified: null,
        notes: "Matica podpory sa ešte nenačítala.",
      };
    };

    const stornoOrder = Array.isArray(tech?.storno_order) && tech.storno_order.length === rawLegs.length
      ? tech.storno_order
      : null;

    if (stornoOrder) {
      return stornoOrder.map((so, pos) => {
        const origIdx = Number.isInteger(so.leg_index) && rawLegs[so.leg_index] ? so.leg_index : pos;
        const leg = rawLegs[origIdx] || rawLegs[pos] || {};
        const al = allocLegFor(leg);
        const expPrice = Number(al?.price ?? leg.price);
        return {
          legIndex: origIdx,
          order: Number(so.order) || (pos + 1),
          bookmaker: leg.bookmaker || so.bookmaker || "",
          outcome: leg.outcome || so.outcome || "",
          marketName: leg.market_name || o.label || o.market || "",
          selectionName: leg.selection_name || leg.outcome || "",
          expectedPrice: Number.isFinite(expPrice) ? expPrice : null,
          livePrice: Number.isFinite(expPrice) ? expPrice : null,
          livePriceInput: Number.isFinite(expPrice) ? String(expPrice).replace(".", ",") : "",
          userEditedPrice: false,
          stakeCents: al && Number.isFinite(Number(al.stake)) ? Math.floor(Number(al.stake) * 100) : 0,
          accepted: false,
          matchOpened: false,
          marketConfirmed: false,
          selectionConfirmed: false,
          stornoInstruction: so.instruction || (pos === 0 ? "1. najprv" : `${pos + 1}. až po prijatí ${pos}. nohy`),
          stornoConditions: so.storno_conditions || "",
          stornoOnline: so.storno_online || null,
          stornoMinutes: so.storno_minutes ?? null,
          jurisdictionBlocked: Boolean(so.jurisdiction_blocked || leg.bookmaker === "Stake"),
          support: resolveSupport(leg, origIdx),
          rawLeg: leg,
          lastAttempt: null,
        };
      });
    }

    const assisted = typeof globalThis.Assisted !== "undefined" && typeof globalThis.Assisted.ordered === "function"
      ? globalThis.Assisted.ordered(rawLegs.map((l, idx) => ({ ...l, _origIdx: idx, ...allocLegFor(l) })))
      : rawLegs.map((l, idx) => ({
          ...l,
          _origIdx: idx,
          order: idx + 1,
          instruction: idx === 0 ? "1. najprv" : `${idx + 1}. až po prijatí ${idx}. nohy`,
          storno: "Overte podmienky storna u stávkovky.",
        }));

    return assisted.map((item, pos) => {
      const origIdx = Number.isInteger(item._origIdx) ? item._origIdx : pos;
      const leg = rawLegs[origIdx] || item;
      const al = allocLegFor(leg);
      const expPrice = Number(al?.price ?? leg.price);
      return {
        legIndex: origIdx,
        order: Number(item.order) || (pos + 1),
        bookmaker: leg.bookmaker || "",
        outcome: leg.outcome || "",
        marketName: leg.market_name || o.label || o.market || "",
        selectionName: leg.selection_name || leg.outcome || "",
        expectedPrice: Number.isFinite(expPrice) ? expPrice : null,
        livePrice: Number.isFinite(expPrice) ? expPrice : null,
        livePriceInput: Number.isFinite(expPrice) ? String(expPrice).replace(".", ",") : "",
        userEditedPrice: false,
        stakeCents: al && Number.isFinite(Number(al.stake)) ? Math.floor(Number(al.stake) * 100) : 0,
        accepted: false,
        matchOpened: false,
        marketConfirmed: false,
        selectionConfirmed: false,
        stornoInstruction: item.instruction || "",
        stornoConditions: item.storno || "",
        stornoOnline: item.rule?.online || null,
        stornoMinutes: item.rule?.minutes ?? null,
        jurisdictionBlocked: leg.bookmaker === "Stake",
        support: resolveSupport(leg, origIdx),
        rawLeg: leg,
        lastAttempt: null,
      };
    });
  }

  function calcPolicyFor(a) {
    if (a && a.execution) return a.execution;
    const s = Number(a?.params?.stake ?? a?.config?.stake ?? 100);
    return { stake: Number.isFinite(s) && s > 0 ? s : 100 };
  }

  function initPrepStakes(legs, a) {
    const calc = globalThis.SurebetExecution?.calc;
    if (!calc || legs.length !== 2) return;
    const cap = calc.capsWhole(calcPolicyFor(a));
    const prices = legs.map((l) => l.livePrice);
    if (!prices.every(calc.validPrice)) return;
    let init0 = legs[0].stakeCents > 0 ? calc.wholeEuros(legs[0].stakeCents) : 0;
    if (init0 < 1) {
      const fallbackTotal = Number.isFinite(cap.totalCapEuros) ? Math.min(cap.totalCapEuros, 100) : 100;
      init0 = Math.max(1, Math.floor(fallbackTotal / 2));
    }
    const fitted = calc.fitSuggested(0, init0, prices, cap);
    legs[0].stakeCents = fitted[0];
    legs[1].stakeCents = fitted[1];
  }

  function rebalancePrepStakes() {
    const p = state.prep;
    const calc = globalThis.SurebetExecution?.calc;
    if (!calc || p.legs.length !== 2) return;
    const cap = calc.capsWhole(calcPolicyFor(currentArbState()));
    const prices = p.legs.map((l) => l.livePrice);
    if (!prices.every(calc.validPrice)) return;
    const fixedIdx = p.legs.findIndex((l) => l.accepted);
    if (p.legs[0].accepted && p.legs[1].accepted) return;
    const i = fixedIdx >= 0 ? fixedIdx : p.calcAnchor;
    const j = 1 - i;
    if (!p.legs[j].accepted) {
      p.legs[j].stakeCents = calc.bestCounterpart(p.legs[i].stakeCents, prices[i], prices[j], cap).stakeEuros * 100;
    }
  }

  function currentPrepOpp() {
    const a = currentArbState();
    const p = state.prep;
    if (a && Array.isArray(a.opportunities) && p.oppKey) {
      const live = a.opportunities.find((x) => x.key === p.oppKey);
      if (live) return live;
    }
    return p.oppSnapshot;
  }

  function ensureOverlayContainer(id) {
    let el = document.querySelector(`#${id}`);
    if (!el) {
      el = document.createElement("div");
      el.id = id;
      document.body.appendChild(el);
    }
    return el;
  }

  async function openPrepPanel(oppKeyOrObj, opts = {}) {
    const a = currentArbState();
    const o = typeof oppKeyOrObj === "string"
      ? (a?.opportunities || []).find((x) => x.key === oppKeyOrObj)
      : oppKeyOrObj;
    if (!o) return;

    if (!state.matrix.loaded) loadSupportMatrix();
    if (!state.helper.checked && helperAutoPollAllowed()) pollHelperStatus();

    const b = bridge();
    const episodeSince = b && typeof b.imEpisodeOf === "function"
      ? b.imEpisodeOf(o)
      : (Number.isFinite(Number(o.active_since ?? o.first_seen)) ? Number(o.active_since ?? o.first_seen) : null);
    const legs = orderedLegsForOpp(o, a);
    initPrepStakes(legs, a);

    const p = state.prep;
    const opener = opts?.opener || (typeof document !== "undefined" ? document.activeElement : null) || null;
    p.open = true;
    p.oppKey = o.key;
    p.groupKey = o.group_key || o.key;
    p.episodeSince = episodeSince;
    p.prepId = null;
    p.prepStartedAt = currentNow();
    p.prepFinishedAt = null;
    p.prepDurationSec = null;
    p.stage = "in_progress";
    p.acceptedConfirmChecked = false;
    p.legs = legs;
    p.calcAnchor = 0;
    p.notice = "";
    p.error = "";
    p.busy = false;
    p.oppSnapshot = o;
    p.lastLifecycleSig = "";
    p.lastCalcSig = "";
    p.lastHeaderSig = "";
    p.openerEl = opener;
    p.openerOppKey = o.key || null;

    renderPrepPanelFull();
    const drawer = document.querySelector?.("#prep-panel-overlay .pp-drawer");
    const initialFocus = document.querySelector?.("#pp-close-btn") || getFocusableElements(drawer)[0] || null;
    focusSafe(initialFocus);

    // Zaznamenaj reálny štart prípravy na serveri (nikdy cez /attempt).
    const sport = o.event?.sport || "";
    const marketFamily = normalizeMarketFamily(o.market, o.legs?.[0]?.market_name);
    const books = legs.map((l) => l.bookmaker).filter(Boolean);
    try {
      const res = await apiPostJson("/api/arb/prep/start", {
        key: o.key,
        episode_since: episodeSince,
        group_key: p.groupKey,
        sport,
        market_family: marketFamily,
        books,
        source: "prep_panel",
      });
      if (res.ok && res.data?.ok) {
        if (p.open && p.oppKey === o.key) {
          p.prepId = res.data.prep_id || null;
          if (Number.isFinite(Number(res.data.prep_started_at))) {
            p.prepStartedAt = Number(res.data.prep_started_at);
          }
          if (res.data.prep_stats) p.lastPrepStats = res.data.prep_stats;
          renderPrepPanelHeaderMeta();
        }
      }
    } catch {
      // Server prep tracking nemusí bežať v offline móde — panel ostáva funkčný.
    }
  }

  async function closePrepPanel() {
    const p = state.prep;
    if (!p.open) return;
    const shouldAbort = p.stage === "in_progress" && p.prepId;
    const abortInfo = shouldAbort ? {
      key: p.oppKey,
      episode_since: p.episodeSince,
      group_key: p.groupKey,
      prep_id: p.prepId,
      status: "aborted",
      verified_prep: false,
      source: "prep_panel",
      failure_reason: "panel_closed",
    } : null;

    const openerEl = p.openerEl;
    const openerOppKey = p.openerOppKey;
    p.openerEl = null;
    p.openerOppKey = null;
    p.open = false;
    const root = document.querySelector("#prep-panel-overlay");
    if (root) {
      root.className = "pp-overlay hidden";
      root.innerHTML = "";
    }
    if (openerEl && openerEl.isConnected !== false && typeof openerEl.focus === "function") {
      focusSafe(openerEl);
    } else if (openerOppKey && typeof document !== "undefined") {
      const cards = Array.from(document.querySelectorAll?.("#arblist .opp") || []);
      const card = cards.find((c) => (c.dataset?.oppKey || c.getAttribute?.("data-opp-key")) === openerOppKey);
      const fallbackBtn = card?.querySelector?.("[data-open-prep]") || null;
      focusSafe(fallbackBtn);
    }
    if (abortInfo) {
      apiPostJson("/api/arb/prep/finish", abortInfo).catch(() => {});
    }
  }

  function allLegsChecklistComplete() {
    const legs = state.prep.legs;
    return legs.length > 0 && legs.every((l) => l.matchOpened && l.marketConfirmed && l.selectionConfirmed);
  }

  function oddsDriftInfo(leg) {
    const exp = leg.expectedPrice;
    const cur = leg.livePrice;
    if (!Number.isFinite(exp) || !Number.isFinite(cur)) {
      return { changed: false, cls: "stale", text: "Neplatný kurz" };
    }
    const diff = Math.round((cur - exp) * 1000) / 1000;
    if (Math.abs(diff) < 1e-4) {
      return { changed: false, cls: "ok", text: "Zhoda s Inspectorom" };
    }
    const pct = ((cur - exp) / exp) * 100;
    const sign = diff > 0 ? "+" : "";
    return {
      changed: true,
      cls: diff < 0 ? "bad" : "warn",
      text: `${diff < 0 ? "Kurz klesol" : "Kurz sa zmenil"} (${sign}${fmtDecimalSk(diff, 2)} / ${sign}${fmtDecimalSk(pct, 1)} %)`,
    };
  }

  function renderSupportPills(sup) {
    const s = sup || {};
    const lvl = s.supported_level || (s.prefill ? "full" : s.open ? "open_only" : "unsupported");
    const cls = lvl === "full" ? "ok" : lvl === "open_only" ? "warn" : "bad";
    const cap = (flag, label) => `<span class="pp-cap ${flag ? "on" : "off"}">${flag ? "✓" : "–"} ${esc(label)}</span>`;
    return `<div class="pp-sup-row">
      <span class="tag ${cls}">${esc(SUPPORT_LEVEL_SK[lvl] || lvl)}</span>
      ${cap(s.open, "Otvoriť")}
      ${cap(s.prefill, "Predvyplniť")}
      ${cap(s.hud_verify, "HUD")}
      ${cap(s.profile_empty_slip_click && allowProfileEmptySlipClick(s.bookmaker), "Prázdny tiket")}
      ${cap(s.stake_input_prefill && allowStakeInputPrefill(s.bookmaker), "Predvyplniť vklad")}
      ${s.transport ? `<span class="tag" title="Transport">${esc(transportLabel(s.transport))}</span>` : ""}
      ${s.last_verified ? `<span class="dim mono">overené ${esc(s.last_verified)}</span>` : '<span class="dim">neoverené</span>'}
    </div>`;
  }

  function renderAttemptExtrasHtml(att) {
    if (!att) return "";
    const badges = [];
    const sp = att.stakePrefill;
    if (sp) {
      // Older helpers did not distinguish a failed check before and after typing.
      const unfilled = sp.typingStarted === false ? "Vklad nevpísaný" : "Vklad neoverený";
      if (sp.filled) {
        const rb = sp.readbackStakeEur != null ? `${fmtDecimalSk(sp.readbackStakeEur, 0)} €` : (sp.plannedStakeEur != null ? `${fmtDecimalSk(sp.plannedStakeEur, 0)} €` : "");
        const plan = sp.plannedStakeEur != null && sp.readbackStakeEur != null && sp.plannedStakeEur !== sp.readbackStakeEur
          ? ` (plán ${fmtDecimalSk(sp.plannedStakeEur, 0)} €)` : "";
        const pay = sp.payoutVerified === true ? " · výplata overená" : (sp.payoutVerified === false ? " · výplata neoverená" : "");
        badges.push(`<span class="tag ok" data-pp-stake-prefill="filled">Vklad predvyplnený${rb ? `: ${esc(rb)}` : ""}${esc(plan)}${esc(pay)}</span>`);
      } else if (sp.typingStarted === true) {
        const reason = sp.skippedReason === "aborted_multi_leg" ? "tiket sa zmenil alebo sa nedá overiť"
          : stakeSkipReasonLabel(sp.skippedReason);
        badges.push(`<span class="tag warn" data-pp-stake-prefill="aborted">${reason ? `${esc(reason)} · ` : ""}Suma môže byť v poli — skontroluj vklad ručne a tiket nepodávaj.</span>`);
      } else if (sp.skippedReason) {
        const reasonSk = stakeSkipReasonLabel(sp.skippedReason);
        const plan = sp.plannedStakeEur != null ? ` (plán ${fmtDecimalSk(sp.plannedStakeEur, 0)} €)` : "";
        const cls = sp.skippedReason === "disabled" ? "stale" : "warn";
        badges.push(`<span class="tag ${cls}" data-pp-stake-prefill="skipped">${unfilled}: ${esc(reasonSk)}${esc(plan)}</span>`);
      } else if (sp.attempted) {
        const plan = sp.plannedStakeEur != null ? ` (plán ${fmtDecimalSk(sp.plannedStakeEur, 0)} €)` : "";
        badges.push(`<span class="tag stale" data-pp-stake-prefill="attempted">${unfilled}${esc(plan)}</span>`);
      }
    }
    const ifr = att.iframeTarget;
    if (ifr) {
      const origTxt = ifr.origin ? ` ${esc(ifr.origin)}` : "";
      badges.push(`<span class="tag ${ifr.attached ? "ok" : "warn"}" data-pp-iframe-target>Iframe${origTxt} · ${ifr.attached ? "pripojený" : "nepripojený"}</span>`);
    }
    return badges.length ? `<div class="pp-attempt-extras">${badges.join("")}</div>` : "";
  }

  function renderPrepCalculatorHtml(o, a, n) {
    const p = state.prep;
    const calc = globalThis.SurebetExecution?.calc;
    if (!calc || p.legs.length !== 2) {
      return `<div class="pp-section" data-pp-calc>
        <h4>Kalkulačka vkladov R16 (celé eurá)</h4>
        <p class="note">R16 kalkulačka podporuje práve 2 nohy. Pre túto príležitosť skontroluj alokáciu na karte. Súkromné zostatky sú výhradne v zamknutom BetTrackeri.</p>
      </div>`;
    }
    const cap = calc.capsWhole(calcPolicyFor(a));
    const [l0, l1] = p.legs;
    const nets = calc.scenarioNets(l0.stakeCents, l0.livePrice, l1.stakeCents, l1.livePrice);
    const worst = nets ? Math.min(nets[0], nets[1]) : null;
    const overCapFixed = (l0.stakeCents + l1.stakeCents > cap.totalCapCents)
      || p.legs.some((l) => l.stakeCents > cap.legCapEuros * 100);
    const expired = isVerificationExpiredLive(o, a, n);
    const realizable = isRealizableLive(o, a, n);
    const acceptedMode = l0.accepted && l1.accepted ? "both" : l0.accepted ? "0" : l1.accepted ? "1" : "none";

    let verdictCls = "muted";
    let verdictText = "Len prepočet — over oba tikety a platnosť";
    if (l0.accepted && l1.accepted) {
      verdictCls = "muted";
      verdictText = "Oba tikety označené ako prijaté — skontroluj oba doklady. Neruš iba jednu nohu.";
    } else if (worst === null || worst <= 0 || overCapFixed) {
      const accIdx = p.legs.findIndex((l) => l.accepted);
      verdictCls = "bad";
      verdictText = accIdx < 0 ? "Zrušiť — nepodávať (záporný výsledok alebo prekročený limit)" : `Nepokračovať / overiť storno ${accIdx + 1}. nohy`;
    } else if (expired) {
      verdictCls = "bad";
      verdictText = "Platnosť potvrdenia vypršala — najprv znova over kurzy";
    } else if (realizable) {
      verdictCls = "ok";
      verdictText = "Pokračovať (celé eurá sú ziskové)";
    }

    const limParts = [];
    if (Number.isFinite(cap.legCapEuros)) limParts.push(`noha ≤ ${cap.legCapEuros} €`);
    if (Number.isFinite(cap.totalCapEuros)) limParts.push(`spolu ≤ ${cap.totalCapEuros} €`);

    return `<div class="pp-section" data-pp-calc>
      <div class="pp-sec-h">
        <h4>Kalkulačka vkladov R16 (celé eurá)</h4>
        <label class="pp-mode-sel">Už prijatá noha:
          <select id="pp-calc-mode" class="sel">
            <option value="none"${acceptedMode === "none" ? " selected" : ""}>Žiadna noha</option>
            <option value="0"${acceptedMode === "0" ? " selected" : ""}>1. noha (${esc(bookLabel(l0.bookmaker))})</option>
            <option value="1"${acceptedMode === "1" ? " selected" : ""}>2. noha (${esc(bookLabel(l1.bookmaker))})</option>
            <option value="both"${acceptedMode === "both" ? " selected" : ""}>Obidve nohy</option>
          </select>
        </label>
      </div>
      <div class="pp-calc-grid">
        ${p.legs.map((l, idx) => {
          const valStr = l.accepted
            ? `${Math.floor(l.stakeCents / 100)},${String(Math.round(l.stakeCents) % 100).padStart(2, "0")}`
            : (l.stakeCents > 0 ? String(Math.floor(l.stakeCents / 100)) : "");
          return `<div class="pp-calc-leg">
            <div class="pp-calc-leg-h"><b>${l.order}. noha · ${esc(bookLabel(l.bookmaker))}</b> <span class="mono muted">@ ${fmtDecimalSk(l.livePrice, 2)}</span></div>
            <label class="field">${l.accepted ? "Skutočne prijatý vklad (€)" : "Vklad v celých eurách (€)"}
              <input type="text" inputmode="decimal" autocomplete="off" data-pp-stake="${idx}" value="${esc(valStr)}" aria-label="Vklad — ${l.order}. noha ${esc(bookLabel(l.bookmaker))}">
            </label>
            <div class="note" data-pp-leg-note="${idx}">${l.accepted ? "Prijatá suma ponechaná presne na centy." : (l.stakeCents > 0 ? `Celé eurá: ${calc.fmtEUR(l.stakeCents)}` : "Zadajte kladný vklad.")}</div>
          </div>`;
        }).join("")}
      </div>
      <div class="pp-calc-result">
        <div>Najhorší čistý výsledok: <b class="mono ${worst != null && worst > 0 ? "up" : "down"}" data-pp-worst>${worst == null ? "–" : calc.fmtEUR(worst)}</b></div>
        <div class="note mono" data-pp-nets>${nets ? `Ak vyhrá 1. noha: ${calc.fmtEUR(nets[0])} · Ak vyhrá 2. noha: ${calc.fmtEUR(nets[1])}` : "Zadajte platné kurzy a vklady."}</div>
        <div class="pp-verdict ${verdictCls}" data-pp-verdict>${esc(verdictText)}</div>
        ${limParts.length ? `<div class="note">Limity pravidiel: ${esc(limParts.join(" · "))}</div>` : ""}
        <div class="note">Súkromné zostatky účtov sa tu nezobrazujú ani nenačítavajú — ostávajú výhradne v zamknutom BetTrackeri.</div>
      </div>
    </div>`;
  }

  function renderPrepLifecycleHtml() {
    const p = state.prep;
    const totalChecks = p.legs.length * 3;
    const doneChecks = p.legs.reduce((acc, l) => acc + (l.matchOpened ? 1 : 0) + (l.marketConfirmed ? 1 : 0) + (l.selectionConfirmed ? 1 : 0), 0);
    const readyToPrepare = allLegsChecklistComplete() && p.stage === "in_progress";
    const isPrepared = p.stage === "prepared" || p.stage === "accepted";
    const isAccepted = p.stage === "accepted";
    const isEndedNoPrep = p.stage === "aborted" || p.stage === "odds_changed" || p.stage === "expired";

    return `<div class="pp-lifecycle-grid" data-pp-lifecycle>
      <section class="pp-stage-card ${isPrepared ? "done" : ""}" data-stage-card="prepared">
        <div class="pp-stage-h">
          <span class="tag ${isPrepared ? "ok" : "new"}">Krok A · Príprava</span>
          <h4>Pripravený tiket</h4>
        </div>
        <p class="note">Označuje iba to, že všetky nohy sú otvorené a skontrolované na tikete. <b>Stávka tým ešte NEBOLA podaná ani prijatá.</b></p>
        <div class="pp-stage-meta mono">Kontrolný zoznam: <b>${doneChecks} / ${totalChecks}</b> krokov${p.prepDurationSec != null ? ` · trvanie ${fmtDecimalSk(p.prepDurationSec, 1)} s` : ""}</div>
        <div class="pp-stage-acts">
          <button type="button" class="btn primary" id="pp-mark-prepared" ${!readyToPrepare || p.busy ? "disabled" : ""}>
            ${isPrepared ? "✓ Pripravený tiket zaznamenaný" : "Označiť ako Pripravený tiket"}
          </button>
          ${p.stage === "in_progress" ? `
            <button type="button" class="btn" id="pp-mark-odds-changed" ${p.busy ? "disabled" : ""}>Kurz sa zmenil</button>
            <button type="button" class="btn danger" id="pp-mark-aborted" ${p.busy ? "disabled" : ""}>Zrušiť prípravu</button>
          ` : ""}
        </div>
        ${isPrepared ? '<div class="banner info" style="margin-top:8px">Stav: <b>Pripravený tiket</b> (stávka ešte nie je prijatá — podávate ručne u stávkovky).</div>' : ""}
        ${isEndedNoPrep ? `<div class="banner warn" style="margin-top:8px">Príprava ukončená bez dokončenia (${esc(p.stage === "odds_changed" ? "zmena kurzu" : p.stage === "expired" ? "vypršanie platnosti" : "zrušená")}).</div>` : ""}
      </section>

      <section class="pp-stage-card pp-stage-accepted ${isAccepted ? "done" : ""}" data-stage-card="accepted">
        <div class="pp-stage-h">
          <span class="tag ${isAccepted ? "ok" : "warn"}">Krok B · Oddelený stav</span>
          <h4>Prijatá stávka</h4>
        </div>
        <p class="note">Oddelené od „Pripravený tiket“. <b>Žiadne automatické podávanie.</b> Potvrďte až po ručnom podaní a prijatí stávky priamo na stránke stávkovky.</p>
        <label class="chk pp-accept-chk">
          <input type="checkbox" id="pp-accepted-confirm" ${p.acceptedConfirmChecked ? "checked" : ""} ${isAccepted ? "disabled" : ""}>
          <span>Potvrdzujem, že som stávku ručne podal u stávkovky a bola prijatá</span>
        </label>
        <div class="pp-stage-acts">
          <button type="button" class="btn ${isAccepted ? "" : "primary"}" id="pp-mark-accepted" ${!p.acceptedConfirmChecked || isAccepted || p.busy ? "disabled" : ""}>
            ${isAccepted ? "✓ Prijatá stávka potvrdená" : "Označiť ako Prijatú stávku"}
          </button>
        </div>
        ${isAccepted ? '<div class="banner info" style="margin-top:8px">Stav: <b>Prijatá stávka</b> — ručne potvrdená operátorom.</div>' : ""}
      </section>
    </div>`;
  }

  function renderPrepLegCard(leg, pos, o, a, n) {
    const drift = oddsDriftInfo(leg);
    const doneCnt = (leg.matchOpened ? 1 : 0) + (leg.marketConfirmed ? 1 : 0) + (leg.selectionConfirmed ? 1 : 0);
    const eventUrl = validatedEventUrl(leg.rawLeg);
    const isActionable = isRealizableLive(o, a, n) && !isVerificationExpiredLive(o, a, n);
    const monacoValid = leg.bookmaker !== "MonacoBetSK" || isValidMonacoBetDeepLink(leg.rawLeg);
    const hasPrefillCap = Boolean(leg.support?.prefill && monacoValid);
    const hasHudCap = Boolean(leg.support?.hud_verify && monacoValid);
    const legFresh = globalThis.SurebetFreshness?.classifyLegFreshness
      ? globalThis.SurebetFreshness.classifyLegFreshness(leg.rawLeg, o, undefined, undefined, a?.execution, n)
      : null;

    return `<article class="pp-leg-card ${doneCnt === 3 ? "ready" : ""} ${leg.jurisdictionBlocked ? "blocked" : ""}" data-pp-leg="${pos}">
      <div class="pp-leg-top">
        <span class="pp-order-pill ${pos === 0 ? "first" : "second"}">${leg.order}. noha${pos === 0 ? " · najprv" : ` · po prijatí ${pos}. nohy`}</span>
        <b class="pp-book">${esc(bookLabel(leg.bookmaker))}</b>
        <span class="mono muted">${esc(leg.outcome)}</span>
        ${legFresh ? `<span class="tag ${esc(legFresh.tag_class)} pp-leg-fresh" data-pp-leg-freshness="${pos}" title="${esc(legFresh.tooltip_sk)}">${esc(legFresh.cell_label_sk)}</span>` : ""}
        <span class="spacer"></span>
        <span class="tag ${doneCnt === 3 ? "ok" : doneCnt > 0 ? "warn" : "stale"}" data-pp-leg-status="${pos}">
          ${doneCnt === 3 ? "Pripravená noha" : `${doneCnt}/3 overené`}
        </span>
      </div>
      <div class="pp-leg-desc">${esc(leg.marketName)} › <b>${esc(leg.selectionName)}</b></div>
      <div class="pp-storno-box ${leg.jurisdictionBlocked ? "bad" : ""}">
        <b>Storno poradie:</b> ${esc(leg.stornoInstruction)}${leg.stornoConditions ? ` · <span class="muted">${esc(leg.stornoConditions)}</span>` : ""}
      </div>
      ${renderSupportPills(leg.support)}

      <div class="pp-odds-row">
        <div class="pp-odds-exp">
          <span class="muted">Očakávaný kurz</span>
          <b class="mono">${fmtDecimalSk(leg.expectedPrice, 2)}</b>
        </div>
        <label class="pp-odds-live">
          <span class="muted">Aktuálny (live) kurz</span>
          <input type="text" inputmode="decimal" autocomplete="off" data-pp-price="${pos}" value="${esc(leg.livePriceInput)}" aria-label="Aktuálny kurz — ${leg.order}. noha ${esc(bookLabel(leg.bookmaker))}">
        </label>
        <span class="tag ${drift.cls}" data-pp-drift="${pos}">${esc(drift.text)}</span>
      </div>

      <div class="pp-checks">
        <label class="chk"><input type="checkbox" data-pp-chk="matchOpened" data-pp-leg-idx="${pos}" ${leg.matchOpened ? "checked" : ""}> Zápas otvorený</label>
        <label class="chk"><input type="checkbox" data-pp-chk="marketConfirmed" data-pp-leg-idx="${pos}" ${leg.marketConfirmed ? "checked" : ""}> Trh potvrdený</label>
        <label class="chk"><input type="checkbox" data-pp-chk="selectionConfirmed" data-pp-leg-idx="${pos}" ${leg.selectionConfirmed ? "checked" : ""}> Výber potvrdený</label>
      </div>

      <div class="pp-leg-acts">
        ${eventUrl && isActionable ? `<a class="btn" href="${esc(eventUrl)}" target="_blank" rel="noopener noreferrer">Otvoriť zápas</a>` : ""}
        <button type="button" class="btn" data-pp-action="attempt" data-pp-leg-idx="${pos}" ${state.prep.busy ? "disabled" : ""} title="Bezpečný pokus (/attempt) — nepočíta sa ako overená príprava">Pokus predvyplniť (/attempt)</button>
        ${hasHudCap ? `<button type="button" class="btn" data-pp-action="hud" data-pp-leg-idx="${pos}" ${!isActionable || state.prep.busy ? "disabled" : ""} title="Kontrola v trvalom profile bez podania stávky">Kontrola v profile (HUD)</button>` : ""}
        ${hasPrefillCap ? `<button type="button" class="btn" data-pp-action="prefill" data-pp-leg-idx="${pos}" ${!isActionable || state.prep.busy ? "disabled" : ""} title="Otvoriť samostatné hosťovské okno s prázdnym tiketom">Predvyplniť ako hosť</button>` : ""}
      </div>
      ${leg.lastAttempt ? `<div class="pp-attempt-note ${leg.lastAttempt.ok ? "info" : "warn"}"><div>${esc(leg.lastAttempt.text)}</div>${renderAttemptExtrasHtml(leg.lastAttempt)}</div>` : ""}
    </article>`;
  }

  function renderPrepPanelHeaderMeta() {
    const p = state.prep;
    if (!p.open) return;
    const o = currentPrepOpp();
    const a = currentArbState();
    const n = currentNow();
    const hdrMeta = document.querySelector("#pp-header-meta");
    if (!hdrMeta || !o) return;
    const validUntil = effectiveValidUntil(o);
    const policySec = Number(o.actionable_window?.policy_max_age_sec || o.feasibility?.verification?.policy_max_age_sec || 30);
    const cd = formatCountdownDisplay(validUntil, policySec, n);
    const ps = prepStatsFor(o, a);
    const elapsed = p.prepStartedAt ? Math.max(0, Math.round(n - p.prepStartedAt)) : 0;
    const hm = helperSummaryModel();
    const fresh = globalThis.SurebetFreshness?.classifyOpportunityFreshness
      ? globalThis.SurebetFreshness.classifyOpportunityFreshness(o, a?.execution, n)
      : null;

    const sig = [
      validUntil ?? "",
      policySec,
      cd.remSec === 0 ? "1" : "0",
      ps.insufficient ? "1" : "0",
      ps.sampleCount,
      ps.minReq,
      ps.medianSec ?? "",
      hm.cls,
      hm.shortText,
      fresh ? `${fresh.phase}:${fresh.reaction_zone}:${fresh.tag_class}` : "",
    ].join("|");
    const cdEl = hdrMeta.querySelector?.("[data-pp-countdown]");
    const elpEl = hdrMeta.querySelector?.("[data-pp-elapsed]");
    const frEl = hdrMeta.querySelector?.("[data-pp-freshness]");
    if (p.lastHeaderSig === sig && cdEl && elpEl) {
      cdEl.textContent = `Platnosť potvrdenia: ${cd.text}`;
      cdEl.className = `tag ${cd.cls} mono`;
      elpEl.textContent = `Čas v paneli: ${elapsed} s`;
      if (frEl && fresh) {
        frEl.textContent = fresh.badge_sk;
        frEl.className = `tag ${fresh.tag_class}`;
      }
      return;
    }
    p.lastHeaderSig = sig;
    hdrMeta.innerHTML = `<div class="pp-meta-strip">
      <span class="tag ${cd.cls} mono" data-pp-countdown data-aw-until="${validUntil ?? ""}" data-aw-policy="${policySec}">Platnosť potvrdenia: ${esc(cd.text)}</span>
      ${fresh ? `<span class="tag ${esc(fresh.tag_class)}" data-pp-freshness title="${esc(fresh.tooltip_sk)}">${esc(fresh.badge_sk)}</span>` : ""}
      <span class="tag ${ps.insufficient ? "stale" : "ok"}">${ps.insufficient ? `Medián prípravy: Nedostatok meraní (n=${ps.sampleCount}/${ps.minReq})` : `Medián prípravy: ${fmtDecimalSk(ps.medianSec, 1)} s (n=${ps.sampleCount})`}</span>
      <span class="tag mono" data-pp-elapsed>Čas v paneli: ${elapsed} s</span>
      <span class="tag ${hm.cls === "ok" ? "ok" : hm.cls === "bad" ? "bad" : "warn"}">${esc(hm.shortText)}</span>
    </div>
    ${cd.remSec === 0 ? '<div class="banner bad" style="margin-top:8px">Platnosť potvrdenia vypršala — kurzy už nie sú overené. Pred podaním vykonajte novú revalidáciu.</div>' : ""}`;
  }

  function renderPrepPanelFull() {
    const p = state.prep;
    const overlay = ensureOverlayContainer("prep-panel-overlay");
    if (!p.open) {
      overlay.className = "pp-overlay hidden";
      overlay.innerHTML = "";
      return;
    }
    const o = currentPrepOpp();
    if (!o) return;
    const a = currentArbState();
    const n = currentNow();
    const ev = o.event || {};
    const title = `${ev.home || "?"} – ${ev.away || "?"}`;
    const isActionable = isRealizableLive(o, a, n);
    const emptySlipOn = allowProfileEmptySlipClick();
    const stakeInputOn = allowStakeInputPrefill();

    p.lastHeaderSig = "";
    p.lastLifecycleSig = "";
    p.lastCalcSig = "";
    overlay.className = "pp-overlay";
    overlay.innerHTML = `<div class="pp-backdrop" data-pp-close></div>
      <div class="pp-drawer" role="dialog" aria-modal="true" aria-labelledby="pp-title">
        <div class="pp-head">
          <div class="pp-head-main">
            <div class="pp-title-row">
              <h2 id="pp-title">Príprava arbitráže · ${esc(title)}</h2>
              ${renderReturnBadge(o, n, { compact: true })}
            </div>
            <div class="s muted">${esc(sportLabel(ev.sport))}${ev.league ? ` · ${esc(ev.league)}` : ""} · trh <b>${esc(o.label || o.market || "")}</b> · ROI <b class="mono up">${fmtPctSk(o.profit)}</b></div>
          </div>
          <button type="button" class="btn" id="pp-close-btn" data-pp-close aria-label="Zavrieť panel prípravy">Zavrieť</button>
        </div>
        <div class="pp-body">
          <div id="pp-header-meta"></div>
          ${p.notice ? `<div class="banner info">${esc(p.notice)}</div>` : ""}
          ${p.error ? `<div class="banner bad">${esc(p.error)}</div>` : ""}
          ${renderFeasibilityStrip(o, a, n)}

          <div class="pp-section">
            <div class="pp-sec-h">
              <h4>Kroky po nohách (podľa storno poradia)</h4>
              <div class="pp-sec-acts">
                ${p.legs.length === 2 ? `<button type="button" class="btn" id="pp-hud-pair" ${!isActionable || p.busy ? "disabled" : ""} title="Otvorí kontrolné HUD karty pre obe nohy bez podania stávky">Otvoriť obe nohy (HUD)</button>` : ""}
                <button type="button" class="btn" id="pp-open-matrix">Matica podpory</button>
              </div>
            </div>
            <div class="note" style="margin-bottom:8px">Postupuj v poradí storno priority. Prázdny tiket v profile (opt-in): <b>${emptySlipOn ? "ZAPNUTÉ" : "VYPNUTÉ"}</b> · Predvyplnenie vkladu (opt-in): <b>${stakeInputOn ? "ZAPNUTÉ" : "VYPNUTÉ"}</b>. Nikdy sa nepodáva automaticky.</div>
            <div class="pp-legs-list" id="pp-legs-list">
              ${p.legs.map((l, idx) => renderPrepLegCard(l, idx, o, a, n)).join("")}
            </div>
          </div>

          <div id="pp-calc-slot"></div>
          <div id="pp-lifecycle-slot"></div>
        </div>
      </div>`;
    renderPrepPanelHeaderMeta();
    wirePrepPanelEvents();
    refreshPrepCalcAndLifecycle({ force: true });
  }

  function lifecycleRenderSig() {
    const p = state.prep;
    const totalChecks = p.legs.length * 3;
    const doneChecks = p.legs.reduce((acc, l) => acc + (l.matchOpened ? 1 : 0) + (l.marketConfirmed ? 1 : 0) + (l.selectionConfirmed ? 1 : 0), 0);
    return [
      p.oppKey || "",
      p.stage || "",
      p.busy ? "1" : "0",
      p.acceptedConfirmChecked ? "1" : "0",
      doneChecks,
      totalChecks,
      p.prepDurationSec == null ? "" : String(p.prepDurationSec),
    ].join("|");
  }

  function calcRenderSig(o, a, n) {
    const p = state.prep;
    const pol = calcPolicyFor(a);
    const expired = isVerificationExpiredLive(o, a, n);
    const realizable = isRealizableLive(o, a, n);
    return [
      p.oppKey || "",
      expired ? "1" : "0",
      realizable ? "1" : "0",
      pol?.stake ?? "",
      pol?.leg_limit ?? "",
      ...p.legs.map((l) => `${l.bookmaker}:${l.livePrice ?? ""}:${l.stakeCents}:${l.accepted ? 1 : 0}`),
    ].join("|");
  }

  function refreshPrepCalcAndLifecycle(opts = {}) {
    const p = state.prep;
    if (!p.open) return;
    const force = Boolean(opts.force);
    const o = currentPrepOpp();
    const a = currentArbState();
    const n = currentNow();
    const calcSlot = document.querySelector("#pp-calc-slot");
    if (calcSlot && o) {
      const activeAttr = document.activeElement?.getAttribute?.("data-pp-stake");
      const activeId = document.activeElement?.id || "";
      const cSig = calcRenderSig(o, a, n);
      const calcEmpty = !(calcSlot.children && calcSlot.children.length);
      if (activeAttr == null) {
        if (force || calcEmpty || (activeId !== "pp-calc-mode" && cSig !== p.lastCalcSig)) {
          calcSlot.innerHTML = renderPrepCalculatorHtml(o, a, n);
          p.lastCalcSig = cSig;
          wirePrepCalcEvents();
        }
      } else {
        p.lastCalcSig = cSig;
        // Iba aktualizuj výsledkové polia a neaktívny input, nech fokus ostane stabilný.
        const calc = globalThis.SurebetExecution?.calc;
        if (calc && p.legs.length === 2) {
          const cap = calc.capsWhole(calcPolicyFor(a));
          const [l0, l1] = p.legs;
          const nets = calc.scenarioNets(l0.stakeCents, l0.livePrice, l1.stakeCents, l1.livePrice);
          const worst = nets ? Math.min(nets[0], nets[1]) : null;
          const overCapFixed = (l0.stakeCents + l1.stakeCents > cap.totalCapCents)
            || p.legs.some((l) => l.stakeCents > cap.legCapEuros * 100);
          const expired = isVerificationExpiredLive(o, a, n);
          const realizable = isRealizableLive(o, a, n);
          const worstEl = calcSlot.querySelector("[data-pp-worst]");
          if (worstEl) {
            worstEl.textContent = worst == null ? "–" : calc.fmtEUR(worst);
            worstEl.className = `mono ${worst != null && worst > 0 ? "up" : "down"}`;
          }
          const netsEl = calcSlot.querySelector("[data-pp-nets]");
          if (netsEl) {
            netsEl.textContent = nets ? `Ak vyhrá 1. noha: ${calc.fmtEUR(nets[0])} · Ak vyhrá 2. noha: ${calc.fmtEUR(nets[1])}` : "Zadajte platné kurzy a vklady.";
          }
          const verdEl = calcSlot.querySelector("[data-pp-verdict]");
          if (verdEl) {
            let vCls = "muted", vTxt = "Len prepočet — over oba tikety a platnosť";
            if (l0.accepted && l1.accepted) vTxt = "Oba tikety označené ako prijaté — skontroluj oba doklady. Neruš iba jednu nohu.";
            else if (worst === null || worst <= 0 || overCapFixed) {
              const accIdx = p.legs.findIndex((l) => l.accepted);
              vCls = "bad";
              vTxt = accIdx < 0 ? "Zrušiť — nepodávať (záporný výsledok alebo prekročený limit)" : `Nepokračovať / overiť storno ${accIdx + 1}. nohy`;
            } else if (expired) { vCls = "bad"; vTxt = "Platnosť potvrdenia vypršala — najprv znova over kurzy"; }
            else if (realizable) { vCls = "ok"; vTxt = "Pokračovať (celé eurá sú ziskové)"; }
            verdEl.className = `pp-verdict ${vCls}`;
            verdEl.textContent = vTxt;
          }
          p.legs.forEach((l, li) => {
            const noteEl = calcSlot.querySelector(`[data-pp-leg-note="${li}"]`);
            if (noteEl) {
              noteEl.textContent = l.accepted
                ? "Prijatá suma ponechaná presne na centy."
                : (l.stakeCents > 0 ? `Celé eurá: ${calc.fmtEUR(l.stakeCents)}` : "Zadajte kladný vklad.");
            }
          });
          const otherIdx = 1 - Number(activeAttr);
          const otherInp = calcSlot.querySelector(`input[data-pp-stake="${otherIdx}"]`);
          if (otherInp && document.activeElement !== otherInp) {
            const ol = p.legs[otherIdx];
            otherInp.value = ol.accepted
              ? `${Math.floor(ol.stakeCents / 100)},${String(Math.round(ol.stakeCents) % 100).padStart(2, "0")}`
              : (ol.stakeCents > 0 ? String(Math.floor(ol.stakeCents / 100)) : "");
          }
        }
      }
    }
    const lcSlot = document.querySelector("#pp-lifecycle-slot");
    if (lcSlot) {
      const lcSig = lifecycleRenderSig();
      const lcEmpty = !(lcSlot.children && lcSlot.children.length);
      if (force || lcEmpty || lcSig !== p.lastLifecycleSig) {
        lcSlot.innerHTML = renderPrepLifecycleHtml();
        p.lastLifecycleSig = lcSig;
        wirePrepLifecycleEvents();
      }
    }
  }

  function wirePrepCalcEvents() {
    const calcSlot = document.querySelector("#pp-calc-slot");
    if (!calcSlot) return;
    const calc = globalThis.SurebetExecution?.calc;
    const modeSel = calcSlot.querySelector("#pp-calc-mode");
    if (modeSel) {
      modeSel.addEventListener("change", () => {
        const v = modeSel.value;
        state.prep.legs[0].accepted = v === "both" || v === "0";
        state.prep.legs[1].accepted = v === "both" || v === "1";
        if (calc) {
          const cap = calc.capsWhole(calcPolicyFor(currentArbState()));
          for (let i = 0; i < 2; i++) {
            if (state.prep.legs[i].accepted) continue;
            const otherCents = state.prep.legs[1 - i].stakeCents;
            const room = Number.isFinite(cap.totalCapCents) ? calc.wholeEuros(cap.totalCapCents - otherCents) : Infinity;
            state.prep.legs[i].stakeCents = Math.max(0, Math.min(calc.clampWhole(state.prep.legs[i].stakeCents, cap), room)) * 100;
          }
        }
        rebalancePrepStakes();
        refreshPrepCalcAndLifecycle();
      });
    }
    calcSlot.querySelectorAll("input[data-pp-stake]").forEach((inp) => {
      inp.addEventListener("input", () => {
        if (!calc) return;
        const idx = Number(inp.getAttribute("data-pp-stake"));
        const raw = inp.value.trim();
        const cents = /^\d+(?:[.,]\d{0,2})?$/.test(raw) ? calc.parseCents(raw) : 0;
        const amount = Number.isSafeInteger(cents) ? cents : 0;
        state.prep.legs[idx].stakeCents = state.prep.legs[idx].accepted ? amount : calc.wholeEuros(amount) * 100;
        state.prep.calcAnchor = idx;
        rebalancePrepStakes();
        refreshPrepCalcAndLifecycle();
      });
    });
  }

  function wirePrepLifecycleEvents() {
    const p = state.prep;
    const accChk = document.querySelector("#pp-accepted-confirm");
    if (accChk) {
      accChk.addEventListener("change", () => {
        p.acceptedConfirmChecked = Boolean(accChk.checked);
        const btn = document.querySelector("#pp-mark-accepted");
        if (btn) btn.disabled = !p.acceptedConfirmChecked || p.stage === "accepted" || p.busy;
      });
    }
    const prepBtn = document.querySelector("#pp-mark-prepared");
    if (prepBtn) {
      prepBtn.addEventListener("click", () => finishPrepLifecycle("prepared", true));
    }
    const accBtn = document.querySelector("#pp-mark-accepted");
    if (accBtn) {
      accBtn.addEventListener("click", () => finishPrepLifecycle("accepted", false));
    }
    const oddsBtn = document.querySelector("#pp-mark-odds-changed");
    if (oddsBtn) {
      oddsBtn.addEventListener("click", () => finishPrepLifecycle("odds_changed", false, "operator_reported_odds_changed"));
    }
    const abortBtn = document.querySelector("#pp-mark-aborted");
    if (abortBtn) {
      abortBtn.addEventListener("click", () => finishPrepLifecycle("aborted", false, "operator_aborted"));
    }
  }

  async function finishPrepLifecycle(status, verifiedPrep, failureReason = null) {
    const p = state.prep;
    if (p.busy) return;
    const o = currentPrepOpp();
    p.busy = true;
    p.error = "";
    const durationMs = p.prepStartedAt ? Math.max(0, Math.round((currentNow() - p.prepStartedAt) * 1000)) : null;
    const sport = o?.event?.sport || "";
    const marketFamily = normalizeMarketFamily(o?.market, p.legs[0]?.marketName);
    const books = p.legs.map((l) => l.bookmaker).filter(Boolean);

    try {
      const body = {
        key: p.oppKey,
        episode_since: p.episodeSince,
        group_key: p.groupKey,
        prep_id: p.prepId,
        status,
        verified_prep: Boolean(verifiedPrep),
        source: "prep_panel",
        sport,
        market_family: marketFamily,
        books,
      };
      if (durationMs !== null) body.duration_ms = durationMs;
      if (failureReason) body.failure_reason = failureReason;

      const res = await apiPostJson("/api/arb/prep/finish", body);
      if (res.ok && res.data?.ok) {
        p.stage = status;
        if (res.data.prep_id) p.prepId = res.data.prep_id;
        if (Number.isFinite(Number(res.data.prep_duration_sec))) p.prepDurationSec = Number(res.data.prep_duration_sec);
        if (res.data.prep_stats) {
          p.lastPrepStats = res.data.prep_stats;
          const a = currentArbState();
          if (a) a.prep_stats = res.data.prep_stats;
        }
        p.notice = status === "prepared"
          ? "Pripravený tiket zaznamenaný. Stávka ešte nebola podaná."
          : status === "accepted"
          ? "Prijatá stávka zaznamenaná (oddelene od prípravy)."
          : "Stav prípravy uložený.";
      } else {
        // Aj bez backendu v offline teste zachovaj lokálnu stavovú logiku jasne a čestne.
        p.stage = status;
        if (durationMs !== null && status === "prepared") p.prepDurationSec = Math.round(durationMs / 100) / 10;
        p.error = res.data?.error ? `Uloženie na server zlyhalo (${res.data.error}), stav je len lokálny.` : "";
      }

      if (status === "prepared" && verifiedPrep) {
        const anyDrift = p.legs.some((l) => oddsDriftInfo(l).changed);
        await logTelemetry({
          event_kind: "prep_verified",
          bookmaker: books[0] || "",
          sport,
          market_family: marketFamily,
          opportunity_key: p.oppKey,
          group_key: p.groupKey,
          episode_since: p.episodeSince,
          duration_ms: durationMs,
          expected_odds: p.legs[0]?.expectedPrice,
          observed_odds: p.legs[0]?.livePrice,
          odds_changed: anyDrift,
          outcome: "ok",
          helper_version: state.helper.status?.version || null,
          matrix_version: state.matrix.data?.version || null,
          support_level: o?.feasibility?.technical?.support_summary?.level || null,
        });
      } else if (status === "aborted" || status === "odds_changed") {
        await logTelemetry({
          event_kind: "prep_aborted",
          bookmaker: books[0] || "",
          sport,
          market_family: marketFamily,
          opportunity_key: p.oppKey,
          group_key: p.groupKey,
          episode_since: p.episodeSince,
          duration_ms: durationMs,
          odds_changed: status === "odds_changed",
          outcome: status,
          failure_reason: failureReason || status,
          helper_version: state.helper.status?.version || null,
          matrix_version: state.matrix.data?.version || null,
        });
      }
    } catch {
      p.stage = status;
      p.error = "Server prípravy je dočasne nedostupný.";
    } finally {
      p.busy = false;
      renderPrepPanelFull();
    }
  }

  async function runPrepHelperAction(action, legPos) {
    const p = state.prep;
    if (p.busy) return;
    const o = currentPrepOpp();
    if (!o) return;
    const leg = legPos != null ? p.legs[legPos] : null;
    const b = bridge();
    const n = currentNow();
    if (action !== "attempt" && isVerificationExpiredLive(o, currentArbState(), n)) {
      p.error = "Platnosť potvrdenia vypršala — najprv znova over kurzy.";
      renderPrepPanelFull();
      return;
    }
    const sport = o.event?.sport || "";
    const marketFamily = normalizeMarketFamily(o.market, leg?.marketName || p.legs[0]?.marketName);
    const t0 = Date.now();
    p.busy = true;
    p.error = "";
    p.notice = "";
    renderPrepPanelFull();

    try {
      let url = `${helperOrigin()}/${action}`;
      let payload = {};
      let eventKind = action === "hud-pair" ? "hud_pair" : action;

      if (action === "attempt" && leg) {
        const raw = leg.rawLeg || {};
        payload = {
          leg: {
            bookmaker: raw.bookmaker,
            source: raw.source,
            fixture: raw.fixture,
            market_id: raw.market_id,
            selection_id: raw.selection_id,
            outcome: raw.outcome,
            price: leg.expectedPrice,
            event_name: raw.event_name,
            market_name: raw.market_name,
            selection_name: raw.selection_name,
            type_id: raw.type_id,
            native_start: raw.native_start,
            native_competition: raw.native_competition,
          },
          live: Boolean(o.live),
          pick: true,
        };
      } else if ((action === "prefill" || action === "hud") && leg) {
        const untilCands = [o.actionable_until, o.identity_valid_until, leg.rawLeg?.native_start]
          .filter((v) => v != null && Number.isFinite(Number(v)))
          .map(Number);
        const until = untilCands.length ? Math.min(...untilCands) : null;
        if (until === null || until <= n
            || o.actionable_until == null || !Number.isFinite(Number(o.actionable_until))
            || o.identity_valid_until == null || !Number.isFinite(Number(o.identity_valid_until))) {
          p.busy = false;
          p.error = "Chýba platný termín potvrdenia — akcia zablokovaná.";
          renderPrepPanelFull();
          return;
        }
        payload = {
          key: o.key,
          episode: p.episodeSince,
          index: leg.legIndex,
          until,
          legs: b && typeof b.pairLegs === "function" ? b.pairLegs(o) : [],
        };
        if (action === "hud") {
          payload.allow_profile_empty_slip_click = allowProfileEmptySlipClick(leg.bookmaker);
        }
        if (allowStakeInputPrefill(leg.bookmaker) === true) {
          payload.prefill_stake_input = true;
        }
      } else if (action === "hud-pair") {
        const until = effectiveValidUntil(o);
        if (until === null || !Number.isFinite(until) || until <= n) {
          p.busy = false;
          p.error = "Chýba platný termín potvrdenia (valid_until) — najprv over kurzy.";
          renderPrepPanelFull();
          return;
        }
        const pairBooks = p.legs.map((l) => l.bookmaker);
        payload = {
          mode: "MANUAL",
          key: o.key,
          episode: p.episodeSince,
          until,
          legs: b && typeof b.pairLegs === "function" ? b.pairLegs(o) : [],
          allow_profile_empty_slip_click: allowProfileEmptySlipClick(pairBooks),
        };
        if (allowStakeInputPrefill(pairBooks) === true) {
          payload.prefill_stake_input = true;
        }
      }

      const res = await apiPostJson(url, payload, 15000);
      const durationMs = Date.now() - t0;
      const d = res.data || {};
      const observedOdds = Number.isFinite(Number(d.price)) ? Number(d.price) : null;
      const oddsChanged = observedOdds !== null && leg && Number.isFinite(leg.expectedPrice)
        ? Math.abs(observedOdds - leg.expectedPrice) > 1e-4
        : false;

      let actionOk = res.ok;
      if (leg) {
        if (observedOdds !== null && observedOdds > 1) {
          leg.livePrice = observedOdds;
          leg.livePriceInput = String(observedOdds).replace(".", ",");
          rebalancePrepStakes();
        }
        actionOk = isHelperLegOk(res.ok, d);
        const prefix = action === "attempt" ? "Pokus (/attempt) — nepočíta sa ako overená príprava: " : "";
        leg.lastAttempt = {
          ok: actionOk,
          text: `${prefix}${d.message || (actionOk ? "Dokončené — skontroluj okno stávkovky." : (d.status ? `Pomocník zlyhal (${d.status}).` : `Chyba HTTP ${res.status}`))}`,
          stakePrefill: normalizeStakePrefillInfo(d.stake_prefill),
          iframeTarget: normalizeIframeTargetInfo(d.iframe_target),
        };
      } else {
        p.notice = d.message || (res.ok ? "Obe nohy otvorené na ručnú kontrolu." : `Chyba HTTP ${res.status}`);
        if (Array.isArray(d.legs)) {
          let anyLegOk = false;
          for (const respLeg of d.legs) {
            if (!respLeg || typeof respLeg !== "object") continue;
            const targetLeg = p.legs.find((x) => x.bookmaker === respLeg.bookmaker);
            if (!targetLeg) continue;
            const legOk = isHelperLegOk(res.ok, respLeg);
            if (legOk) anyLegOk = true;
            const spInfo = normalizeStakePrefillInfo(respLeg.stake_prefill);
            const ifrInfo = normalizeIframeTargetInfo(respLeg.iframe_target);
            if (spInfo || ifrInfo || respLeg.message || respLeg.status) {
              targetLeg.lastAttempt = {
                ok: legOk,
                text: respLeg.message || targetLeg.lastAttempt?.text || (legOk ? "HUD otvorený." : (respLeg.status ? `HUD zlyhal (${respLeg.status}).` : `Chyba HTTP ${res.status}`)),
                stakePrefill: spInfo,
                iframeTarget: ifrInfo,
              };
            }
          }
          if (d.legs.length > 0 && !anyLegOk) actionOk = false;
        }
      }

      await logTelemetry({
        event_kind: eventKind,
        bookmaker: leg ? leg.bookmaker : (p.legs[0]?.bookmaker || ""),
        sport,
        market_family: marketFamily,
        opportunity_key: o.key,
        group_key: p.groupKey,
        episode_since: p.episodeSince,
        duration_ms: durationMs,
        expected_odds: leg ? leg.expectedPrice : null,
        observed_odds: observedOdds,
        odds_changed: oddsChanged,
        outcome: actionOk ? (d.added === true ? "added" : "ok") : "failed",
        failure_reason: actionOk ? null : (d.error || d.status || `http_${res.status}`),
        helper_version: state.helper.status?.version || null,
        matrix_version: state.matrix.data?.version || null,
        support_level: leg?.support?.supported_level || o.feasibility?.technical?.support_summary?.level || null,
      });
    } catch {
      const durationMs = Date.now() - t0;
      if (leg) {
        leg.lastAttempt = {
          ok: false,
          text: "Lokálny pomocník (127.0.0.1:18791) nie je dostupný. Skontroluj python3 tools/prefill.py.",
        };
      } else {
        p.error = "Lokálny pomocník (127.0.0.1:18791) nie je dostupný.";
      }
      await logTelemetry({
        event_kind: action === "hud-pair" ? "hud_pair" : action,
        bookmaker: leg ? leg.bookmaker : (p.legs[0]?.bookmaker || ""),
        sport,
        market_family: marketFamily,
        opportunity_key: o.key,
        group_key: p.groupKey,
        episode_since: p.episodeSince,
        duration_ms: durationMs,
        expected_odds: leg ? leg.expectedPrice : null,
        outcome: "unreachable",
        failure_reason: "helper_unreachable",
        helper_version: state.helper.status?.version || null,
        matrix_version: state.matrix.data?.version || null,
      });
    } finally {
      p.busy = false;
      renderPrepPanelFull();
    }
  }

  function wirePrepPanelEvents() {
    const overlay = document.querySelector("#prep-panel-overlay");
    if (!overlay) return;
    overlay.querySelectorAll("[data-pp-close]").forEach((el) => {
      el.addEventListener("click", () => closePrepPanel());
    });
    const openMxBtn = overlay.querySelector("#pp-open-matrix");
    if (openMxBtn) openMxBtn.addEventListener("click", () => openSupportModal("matrix", { opener: openMxBtn }));
    const hudPairBtn = overlay.querySelector("#pp-hud-pair");
    if (hudPairBtn) hudPairBtn.addEventListener("click", () => runPrepHelperAction("hud-pair", null));

    overlay.querySelectorAll("input[data-pp-chk]").forEach((chk) => {
      chk.addEventListener("change", () => {
        const idx = Number(chk.getAttribute("data-pp-leg-idx"));
        const field = chk.getAttribute("data-pp-chk");
        if (state.prep.legs[idx] && field) {
          state.prep.legs[idx][field] = Boolean(chk.checked);
          const leg = state.prep.legs[idx];
          const doneCnt = (leg.matchOpened ? 1 : 0) + (leg.marketConfirmed ? 1 : 0) + (leg.selectionConfirmed ? 1 : 0);
          const stEl = overlay.querySelector(`[data-pp-leg-status="${idx}"]`);
          if (stEl) {
            stEl.className = `tag ${doneCnt === 3 ? "ok" : doneCnt > 0 ? "warn" : "stale"}`;
            stEl.textContent = doneCnt === 3 ? "Pripravená noha" : `${doneCnt}/3 overené`;
          }
          const cardEl = overlay.querySelector(`[data-pp-leg="${idx}"]`);
          if (cardEl && cardEl.classList && typeof cardEl.classList.toggle === "function") {
            cardEl.classList.toggle("ready", doneCnt === 3);
          }
          refreshPrepCalcAndLifecycle();
        }
      });
    });

    const calc = globalThis.SurebetExecution?.calc;
    overlay.querySelectorAll("input[data-pp-price]").forEach((inp) => {
      inp.addEventListener("input", () => {
        const idx = Number(inp.getAttribute("data-pp-price"));
        const leg = state.prep.legs[idx];
        if (!leg) return;
        leg.livePriceInput = inp.value;
        leg.userEditedPrice = true;
        const parsed = calc ? calc.parsePrice(inp.value) : Number(String(inp.value).replace(",", "."));
        leg.livePrice = Number.isFinite(parsed) && parsed > 1 ? parsed : null;
        const drift = oddsDriftInfo(leg);
        const driftEl = overlay.querySelector(`[data-pp-drift="${idx}"]`);
        if (driftEl) {
          driftEl.className = `tag ${drift.cls}`;
          driftEl.textContent = drift.text;
        }
        rebalancePrepStakes();
        refreshPrepCalcAndLifecycle();
      });
    });

    overlay.querySelectorAll("button[data-pp-action]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const act = btn.getAttribute("data-pp-action");
        const idx = Number(btn.getAttribute("data-pp-leg-idx"));
        runPrepHelperAction(act, idx);
      });
    });
  }

  function syncFromArb(a, n) {
    const p = state.prep;
    if (!p.open) return;
    if (a?.prep_stats) p.lastPrepStats = a.prep_stats;
    const live = (a?.opportunities || []).find((x) => x.key === p.oppKey);
    if (live) {
      p.oppSnapshot = live;
      const b = bridge();
      const alloc = b && typeof b.oppAllocation === "function" ? b.oppAllocation(live) : (live.allocation || live.preliminary_allocation || null);
      for (const leg of p.legs) {
        const raw = live.legs?.[leg.legIndex];
        if (!raw) continue;
        leg.rawLeg = raw;
        const al = b && typeof b.allocLegFor === "function" ? b.allocLegFor(alloc, raw) : null;
        const freshPrice = Number(al?.price ?? raw.price);
        if (Number.isFinite(freshPrice) && freshPrice > 1 && !leg.userEditedPrice && !leg.accepted) {
          if (leg.livePrice !== freshPrice) {
            leg.livePrice = freshPrice;
            leg.livePriceInput = String(freshPrice).replace(".", ",");
            rebalancePrepStakes();
          }
        }
      }
    }
    renderPrepPanelHeaderMeta();
    refreshPrepCalcAndLifecycle();
  }

  // ------------------------------------------------------------------ Funkcia 5: Modal matice podpory & telemetrie
  function openSupportModal(tab = "matrix", opts = {}) {
    const opener = opts?.opener || (typeof document !== "undefined" ? document.activeElement : null) || null;
    state.modal.openerEl = opener;
    state.modal.openerId = opener?.id || null;
    state.modal.open = true;
    state.modal.tab = tab;
    renderSupportModalShell();
    const smDialog = document.querySelector?.("#support-matrix-overlay .sm-modal");
    const initialFocus = document.querySelector?.("#sm-close-btn") || getFocusableElements(smDialog)[0] || null;
    focusSafe(initialFocus);
    if (helperAutoPollAllowed()) pollHelperStatus({ force: true });
    loadSupportMatrix(true);
    loadTelemetry(true);
  }

  function closeSupportModal() {
    const openerEl = state.modal.openerEl;
    const openerId = state.modal.openerId;
    state.modal.openerEl = null;
    state.modal.openerId = null;
    state.modal.open = false;
    const el = document.querySelector("#support-matrix-overlay");
    if (el) {
      el.className = "pp-overlay hidden";
      el.innerHTML = "";
    }
    if (openerEl && openerEl.isConnected !== false && typeof openerEl.focus === "function") {
      focusSafe(openerEl);
    } else if (openerId && typeof document !== "undefined") {
      focusSafe(document.querySelector?.(`#${openerId}`));
    }
  }

  function renderSupportModalShell() {
    const overlay = ensureOverlayContainer("support-matrix-overlay");
    overlay.className = "pp-overlay";
    overlay.innerHTML = `<div class="pp-backdrop" data-sm-close></div>
      <div class="sm-modal" role="dialog" aria-modal="true" aria-labelledby="sm-title">
        <div class="pp-head">
          <div>
            <h2 id="sm-title">Lokálny pomocník, matica podpory a telemetria</h2>
            <div class="s muted">Pasívna diagnostika bez pingovania stávkoviek · nulové tajomstvá v logu</div>
          </div>
          <button type="button" class="btn" id="sm-close-btn" data-sm-close aria-label="Zavrieť">Zavrieť</button>
        </div>
        <div class="pp-body" id="sm-body"></div>
      </div>`;
    overlay.querySelectorAll("[data-sm-close]").forEach((el) => el.addEventListener("click", closeSupportModal));
    renderSupportModalBody();
  }

  function renderHelperHealthCardHtml() {
    const h = state.helper;
    const st = h.status || {};
    const mx = state.matrix.data || {};
    const matMatch = matrixMatchesHelper();
    const guestCnt = Number(st.open_guest_windows || 0);
    const guestWarn = Boolean(h.reachable && (st.open_guest_window_warning || guestCnt > 0));
    const emptySlipCap = helperSupportsEmptySlipClick();
    const stakeInputCap = helperSupportsStakeInputPrefill();
    const activeBooks = Array.isArray(st.active_books) && st.active_books.length ? st.active_books.map(bookLabel).join(", ") : "žiadne";

    return `<div class="sm-health-card" data-helper-health-panel>
      <div class="pp-sec-h">
        <h4>Pasívny stav lokálneho pomocníka (127.0.0.1:18791/status)</h4>
        <button type="button" class="btn" id="sm-refresh-helper">Obnoviť stav</button>
      </div>
      <div class="bw-tiles" style="margin:8px 0">
        <div class="bw-tile">
          <span>Dostupnosť</span>
          <b class="${h.reachable ? "up" : "down"}">${h.reachable ? "Dostupný" : "Nedostupný"}</b>
          <small>${h.reachable ? "pasívny /status OK" : "spusti tools/prefill.py"}</small>
        </div>
        <div class="bw-tile">
          <span>Chrome for Testing</span>
          <b class="${!h.reachable ? "muted" : st.chrome_ready ? "up" : "down"}">${!h.reachable ? "–" : st.chrome_ready ? "Pripravený" : "Chýba"}</b>
          <small>bez otvorenia okna</small>
        </div>
        <div class="bw-tile">
          <span>Verzia pomocníka</span>
          <b class="mono">${esc(h.reachable ? (st.version || "–") : "–")}</b>
          <small>min. ${esc(mx.helper_min_version || "–")}</small>
        </div>
        <div class="bw-tile">
          <span>Matica podpory</span>
          <b class="mono ${matMatch === false ? "warn" : matMatch === true ? "up" : ""}">${esc(h.reachable ? (st.support_matrix_version || "–") : (mx.version || "–"))}</b>
          <small>${matMatch === true ? "zhoda s Inspectorom" : matMatch === false ? `nesúlad (Inspector ${mx.version})` : `Inspector: ${mx.version || "–"}`}</small>
        </div>
        <div class="bw-tile">
          <span>Stav frontu</span>
          <b class="${!h.reachable ? "muted" : st.busy ? "warn" : "up"}">${!h.reachable ? "–" : st.busy ? "Zaneprázdnený" : "Voľný"}</b>
          <small>aktívne: ${esc(activeBooks)}</small>
        </div>
        <div class="bw-tile">
          <span>Hosťovské okná</span>
          <b class="mono ${guestWarn ? "warn" : ""}">${h.reachable ? guestCnt : "–"}</b>
          <small>${guestWarn ? "pozor: otvorené okno" : "žiadne otvorené"}</small>
        </div>
      </div>
      ${guestWarn ? `<div class="banner warn" style="margin-bottom:8px">Pozor: lokálny pomocník hlási otvorené hosťovské okná (${guestCnt}). Pred ďalším pokusom ich skontroluj a zatvor.</div>` : ""}
      ${matMatch === false ? `<div class="banner warn" style="margin-bottom:8px">Nesúlad verzie matice podpory: pomocník používa ${esc(st.support_matrix_version)}, Inspector má ${esc(mx.version)}. Reštartuj tools/prefill.py.</div>` : ""}
      <div class="sm-optin-row">
        <label class="chk">
          <input type="checkbox" id="sm-optin-empty-slip" data-optin-empty-slip ${allowProfileEmptySlipClick() ? "checked" : ""} ${emptySlipCap ? "" : "disabled"}>
          <span>Povoliť pridanie výberu na prázdny tiket v trvalom profile (<code>allow_profile_empty_slip_click</code>, predvolene VYPNUTÉ) — klikne IBA pri 100 % prázdnom tikete, max 1 klik, nikdy nevkladá vklad a nikdy nepodáva tiket.</span>
        </label>
        <span class="tag ${emptySlipCap ? "ok" : "stale"}" data-optin-empty-slip-status>${emptySlipCap ? "podporované pomocníkom" : "pomocník nepodporuje / stráž prázdneho tiketu vypnutá"}</span>
      </div>
      <div class="sm-optin-row">
        <label class="chk">
          <input type="checkbox" id="sm-optin-stake-input" data-optin-stake-input ${allowStakeInputPrefill() ? "checked" : ""} ${stakeInputCap ? "" : "disabled"}>
          <span>Povoliť predvyplnenie poľa vkladu (<code>prefill_stake_input</code>, predvolene VYPNUTÉ) — vpíše len celé eurá do poľa vkladu IBA na overenom prázdnom/jednonohovom tikete a nikdy nepodáva tiket.</span>
        </label>
        <span class="tag ${stakeInputCap ? "ok" : "stale"}" data-optin-stake-input-status>${stakeInputCap ? "podporované pomocníkom" : "pomocník nepodporuje / stráž vkladu vypnutá"}</span>
      </div>
    </div>`;
  }

  function renderMatrixTabHtml() {
    const m = state.matrix;
    if (m.loading && !m.data) return '<div class="feed-foot">Načítavam maticu podpory…</div>';
    if (m.error && !m.data) return `<div class="banner bad">${esc(m.error)}</div>`;
    const data = m.data || {};
    const allEntries = Array.isArray(data.entries) ? data.entries : [];
    const books = Array.isArray(data.bookmakers) ? data.bookmakers : [...new Set(allEntries.map((e) => e.bookmaker))];
    const fams = Array.isArray(data.market_families) ? data.market_families : [...new Set(allEntries.map((e) => e.market_family))];

    const filtered = allEntries.filter((e) => {
      if (state.modal.bookFilter && e.bookmaker !== state.modal.bookFilter) return false;
      if (state.modal.familyFilter && e.market_family !== state.modal.familyFilter) return false;
      return true;
    });
    const yesNo = (v) => v ? '<span class="tag ok">áno</span>' : '<span class="tag stale">nie</span>';

    return `<div data-sm-matrix>
      <div class="ctl" style="margin:10px 0">
        <label class="field">Stávkovka
          <select class="sel" id="sm-f-book">
            <option value="">Všetky</option>
            ${books.map((bk) => `<option value="${esc(bk)}"${state.modal.bookFilter === bk ? " selected" : ""}>${esc(bookLabel(bk))}</option>`).join("")}
          </select>
        </label>
        <label class="field">Rodina trhu
          <select class="sel" id="sm-f-fam">
            <option value="">Všetky</option>
            ${fams.map((fm) => `<option value="${esc(fm)}"${state.modal.familyFilter === fm ? " selected" : ""}>${esc(fm)}</option>`).join("")}
          </select>
        </label>
        <span class="spacer"></span>
        <span class="note mono">Schéma ${esc(data.schema || "–")} · v${esc(data.version || "–")} · záznamov ${filtered.length}</span>
      </div>
      <div class="ops-scroll">
        <table class="tbl">
          <thead>
            <tr>
              <th>Stávkovka</th><th>Šport</th><th>Rodina trhu</th>
              <th>Otvoriť</th><th>Predvyplniť</th><th>HUD</th><th>Prázdny tiket</th><th>Vklad (€)</th><th>Transport</th>
              <th>Posledné overenie</th><th>Poznámka</th>
            </tr>
          </thead>
          <tbody>
            ${filtered.length ? filtered.map((e) => `<tr>
              <td><b>${esc(bookLabel(e.bookmaker))}</b></td>
              <td>${esc(sportLabel(e.sport))}</td>
              <td>${esc(e.market_family)}</td>
              <td>${yesNo(e.open)}</td>
              <td>${yesNo(e.prefill)}</td>
              <td>${yesNo(e.hud_verify)}</td>
              <td>${yesNo(e.profile_empty_slip_click)}</td>
              <td>${yesNo(Boolean(e.stake_input_prefill))}</td>
              <td><span class="tag">${esc(transportLabel(e.transport))}</span></td>
              <td class="mono dim">${esc(e.last_verified || "neoverené")}</td>
              <td class="note">${esc(e.notes || "–")}</td>
            </tr>`).join("") : '<tr><td colspan="11" class="muted">Žiadne záznamy pre zvolený filter.</td></tr>'}
          </tbody>
        </table>
      </div>
    </div>`;
  }

  function renderTelemetryTabHtml() {
    const t = state.telemetry;
    if (t.loading && !t.data) return '<div class="feed-foot">Načítavam telemetriu pokusov…</div>';
    if (t.error && !t.data) return `<div class="banner bad">${esc(t.error)}</div>`;
    const data = t.data || {};
    const sum = data.summary || {};
    const entries = Array.isArray(data.entries) ? data.entries : [];

    return `<div data-sm-telemetry>
      <div class="bw-tiles" style="margin:10px 0">
        <div class="bw-tile"><span>Záznamov spolu</span><b>${Number(sum.total || 0)}</b><small>lokálny JSONL log</small></div>
        <div class="bw-tile"><span>Pokusy (/attempt)</span><b>${Number(sum.attempt_count || 0)}</b><small>nepočítajú sa do príprav</small></div>
        <div class="bw-tile"><span>Overené prípravy</span><b class="up">${Number(sum.verified_prep_count || 0)}</b><small>iba z panela prípravy</small></div>
        <div class="bw-tile"><span>Zmeny kurzu</span><b class="warn">${Number(sum.odds_changed_count || 0)}</b><small>očakávaný ≠ zistený</small></div>
        <div class="bw-tile"><span>Zlyhania</span><b class="${Number(sum.failure_count || 0) > 0 ? "down" : ""}">${Number(sum.failure_count || 0)}</b><small>bez tajomstiev</small></div>
      </div>
      <div class="ctl" style="margin-bottom:8px">
        <label class="field">Typ udalosti
          <select class="sel" id="sm-t-kind">
            <option value="">Všetky</option>
            ${Object.entries(EVENT_KIND_SK).map(([k, lbl]) => `<option value="${esc(k)}"${t.kindFilter === k ? " selected" : ""}>${esc(lbl)}</option>`).join("")}
          </select>
        </label>
        <button type="button" class="btn" id="sm-t-refresh">Obnoviť log</button>
        <span class="note">Log nikdy neukladá cookies, tokeny, heslá ani prístupy k proxy.</span>
      </div>
      <div class="ops-scroll">
        <table class="tbl">
          <thead>
            <tr>
              <th>Čas</th><th>Typ</th><th>Stávkovka</th><th>Šport / Trh</th>
              <th class="num">Trvanie</th><th>Kurz</th><th>Výsledok</th><th>Verzia</th>
            </tr>
          </thead>
          <tbody>
            ${entries.length ? entries.map((e) => {
              const oddsTxt = (e.expected_odds != null || e.observed_odds != null)
                ? `${fmtDecimalSk(e.expected_odds, 2)} → ${fmtDecimalSk(e.observed_odds, 2)}`
                : "–";
              return `<tr>
                <td class="mono dim">${esc(fmtTimeShort(e.ts))}</td>
                <td><span class="tag ${e.event_kind === "prep_verified" ? "ok" : e.event_kind === "attempt" ? "stale" : "rs"}">${esc(EVENT_KIND_SK[e.event_kind] || e.event_kind)}</span></td>
                <td><b>${esc(bookLabel(e.bookmaker))}</b></td>
                <td>${esc(sportLabel(e.sport))}${e.market_family ? ` · ${esc(e.market_family)}` : ""}</td>
                <td class="num mono">${e.duration_ms != null ? `${Math.round(Number(e.duration_ms))} ms` : "–"}</td>
                <td class="mono">${esc(oddsTxt)}${e.odds_changed ? ' <span class="tag warn">zmena</span>' : ""}</td>
                <td>${esc(e.outcome || "–")}${e.failure_reason ? ` <span class="dim">(${esc(e.failure_reason)})</span>` : ""}</td>
                <td class="mono dim">${esc(e.helper_version || "–")}</td>
              </tr>`;
            }).join("") : '<tr><td colspan="8" class="muted">Zatiaľ neboli zaznamenané žiadne pokusy.</td></tr>'}
          </tbody>
        </table>
      </div>
    </div>`;
  }

  function renderSupportModalBody() {
    const body = document.querySelector("#sm-body");
    if (!body) return;
    body.innerHTML = `${renderHelperHealthCardHtml()}
      <div class="subtabs" role="tablist">
        <button type="button" class="${state.modal.tab === "matrix" ? "on" : ""}" data-sm-tab="matrix">Matica podpory</button>
        <button type="button" class="${state.modal.tab === "telemetry" ? "on" : ""}" data-sm-tab="telemetry">Telemetria pokusov</button>
      </div>
      ${state.modal.tab === "matrix" ? renderMatrixTabHtml() : renderTelemetryTabHtml()}`;

    const refBtn = body.querySelector("#sm-refresh-helper");
    if (refBtn) refBtn.addEventListener("click", () => pollHelperStatus({ force: true }));
    const optChk = body.querySelector("#sm-optin-empty-slip");
    if (optChk) optChk.addEventListener("change", () => {
      saveEmptySlipPref(optChk.checked);
      paintOptInToggles();
      if (state.prep.open) renderPrepPanelFull();
    });
    const optStakeChk = body.querySelector("#sm-optin-stake-input");
    if (optStakeChk) optStakeChk.addEventListener("change", () => {
      saveStakeInputPref(optStakeChk.checked);
      paintOptInToggles();
      if (state.prep.open) renderPrepPanelFull();
    });
    body.querySelectorAll("[data-sm-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.modal.tab = btn.getAttribute("data-sm-tab");
        if (state.modal.tab === "telemetry") loadTelemetry(true);
        else loadSupportMatrix();
        renderSupportModalBody();
      });
    });
    const fBook = body.querySelector("#sm-f-book");
    if (fBook) fBook.addEventListener("change", () => { state.modal.bookFilter = fBook.value; renderSupportModalBody(); });
    const fFam = body.querySelector("#sm-f-fam");
    if (fFam) fFam.addEventListener("change", () => { state.modal.familyFilter = fFam.value; renderSupportModalBody(); });
    const tKind = body.querySelector("#sm-t-kind");
    if (tKind) tKind.addEventListener("change", () => { state.telemetry.kindFilter = tKind.value; loadTelemetry(true); });
    const tRef = body.querySelector("#sm-t-refresh");
    if (tRef) tRef.addEventListener("click", () => loadTelemetry(true));
  }

  // ------------------------------------------------------------------ Živý 1s tick (odpočet platnosti bez resetu DOM)
  function tick(n) {
    const cur = Number.isFinite(Number(n)) ? Number(n) : currentNow();
    if (typeof document === "undefined") return;
    for (const el of document.querySelectorAll("[data-aw-until]")) {
      const raw = el.getAttribute("data-aw-until");
      if (!raw) continue;
      const vu = Number(raw);
      if (!Number.isFinite(vu)) continue;
      if (el.getAttribute("data-aw-margin") !== null) {
        const med = Number(el.getAttribute("data-aw-median"));
        const rem = Math.max(0, Math.ceil(vu - cur));
        const mg = formatMarginDisplay(rem, Number.isFinite(med) ? med : null);
        if (mg) {
          el.textContent = mg.text;
          el.className = `tag ${mg.cls}`;
        }
        continue;
      }
      const policy = Number(el.getAttribute("data-aw-policy") || 30);
      const cd = formatCountdownDisplay(vu, policy, cur);
      const isPrep = el.getAttribute("data-pp-countdown") !== null;
      el.textContent = isPrep ? `Platnosť potvrdenia: ${cd.text}` : cd.text;
      el.className = `tag ${cd.cls} mono`;
    }
    if (state.prep.open) {
      if (state.prep.prepStartedAt) {
        const elp = document.querySelector("[data-pp-elapsed]");
        if (elp) elp.textContent = `Čas v paneli: ${Math.max(0, Math.round(cur - state.prep.prepStartedAt))} s`;
      }
      const sf = globalThis.SurebetFreshness;
      const opp = currentPrepOpp();
      if (sf && opp) {
        const a = currentArbState();
        const frEl = document.querySelector("[data-pp-freshness]");
        if (frEl && typeof sf.classifyOpportunityFreshness === "function") {
          const fresh = sf.classifyOpportunityFreshness(opp, a?.execution, cur);
          frEl.textContent = fresh.badge_sk;
          frEl.className = `tag ${fresh.tag_class}`;
          frEl.setAttribute?.("data-fresh-phase", fresh.phase);
          frEl.setAttribute?.("data-fresh-zone", fresh.reaction_zone);
          frEl.setAttribute?.("title", fresh.tooltip_sk || "");
        }
        if (typeof sf.classifyLegFreshness === "function") {
          state.prep.legs.forEach((leg, pos) => {
            const lfEl = document.querySelector(`[data-pp-leg-freshness="${pos}"]`);
            if (!lfEl) return;
            const lf = sf.classifyLegFreshness(leg.rawLeg, opp, undefined, undefined, a?.execution, cur);
            lfEl.textContent = lf.cell_label_sk;
            lfEl.className = `tag ${lf.tag_class} pp-leg-fresh`;
            lfEl.setAttribute?.("data-fresh-zone", lf.reaction_zone);
            lfEl.setAttribute?.("title", lf.tooltip_sk || "");
          });
        }
      }
    }
    if (!document.hidden && helperAutoPollAllowed() && Date.now() >= state.helper.nextPollAt) {
      pollHelperStatus();
    }
  }

  function init() {
    if (typeof document === "undefined") return;
    const badge = document.querySelector("#helper-health-badge");
    if (badge && !badge._prepBound) {
      badge._prepBound = true;
      badge.addEventListener("click", () => openSupportModal("matrix", { opener: badge }));
    }
    if (!document._prepKeydownBound) {
      document._prepKeydownBound = true;
      document.addEventListener("keydown", (e) => {
        if (!e) return;
        const shortcutsOpen = Boolean(globalThis.__InspectorShortcuts?.isOpen?.());
        if (e.key === "Tab") {
          if (shortcutsOpen) return;
          if (state.modal.open) {
            const ov = document.querySelector?.("#support-matrix-overlay");
            const dlg = ov?.querySelector?.(".sm-modal");
            const trapRoot = (dlg && getFocusableElements(dlg).length) ? dlg : ov;
            if (trapRoot) trapFocusTab(e, trapRoot);
          } else if (state.prep.open) {
            const ov = document.querySelector?.("#prep-panel-overlay");
            const dlg = ov?.querySelector?.(".pp-drawer");
            const trapRoot = (dlg && getFocusableElements(dlg).length) ? dlg : ov;
            if (trapRoot) trapFocusTab(e, trapRoot);
          }
          return;
        }
        if (e.key === "Escape") {
          if (e.defaultPrevented || e._surebetHandled || shortcutsOpen) return;
          if (state.modal.open) {
            e._surebetHandled = true;
            e.preventDefault?.();
            closeSupportModal();
          } else if (state.prep.open) {
            e._surebetHandled = true;
            e.preventDefault?.();
            closePrepPanel();
          }
        }
      });
    }
    paintHelperBadge();
    loadSupportMatrix();
    if (helperAutoPollAllowed()) {
      pollHelperStatus({ force: true });
    } else {
      state.helper.checked = true;
      state.helper.reachable = false;
      state.helper.nextPollAt = Infinity;
      paintHelperBadge();
    }
  }

  globalThis.PrepPanel = {
    init,
    tick,
    syncFromArb,
    isRealizableLive,
    deriveFeasibility,
    renderFeasibilityStrip,
    renderActionableWindow,
    renderReturnBadge,
    openPrepPanel,
    closePrepPanel,
    openSupportModal,
    closeSupportModal,
    pollHelperStatus,
    helperAutoPollAllowed,
    loadSupportMatrix,
    loadTelemetry,
    paintHelperBadge,
    paintOptInToggles,
    setAllowEmptySlipPref: (val) => { saveEmptySlipPref(val); paintOptInToggles(); if (state.prep.open) renderPrepPanelFull(); },
    setAllowStakeInputPrefillPref: (val) => { saveStakeInputPref(val); paintOptInToggles(); if (state.prep.open) renderPrepPanelFull(); },
    logTelemetry,
    sanitizeTelemetryPayload,
    allowProfileEmptySlipClick,
    helperSupportsEmptySlipClick,
    allowStakeInputPrefill,
    helperSupportsStakeInputPrefill,
    supportsMatrixPick,
    isValidMonacoBetLeg,
    isValidMonacoBetDeepLink,
    transportLabel,
    stakeSkipReasonLabel,
    isHelperLegOk,
    validatedEventUrl,
    normalizeMarketFamily,
    translateCause,
    _state: state,
  };
})();

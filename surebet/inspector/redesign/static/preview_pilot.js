// Automat · SK — R21 Micro-Pilot & Session Management pre preview.html (BetTracker).
// Prísne ohraničené pod odomknutým BetTrackerom: žiadne heslá v UI, žiadne ukladanie kľúča,
// všetky snímky obrazovky načítané cez Bearer fetch -> blob: URL s okamžitým revokeObjectURL() pri zamknutí.
import { h, render, clear, fmt, ico, btn, bookBadge } from "./core.js";

import { automationStrip } from "./analytics.js";
import "./bettracker_eur_ledger.js";
import { PILOT_BOOKS, WARM_BOOK_SHORT, AUTO_RELOGIN_BOOKS, BOOK_ALIASES } from "./session_books.js";
export { PILOT_BOOKS, AUTO_RELOGIN_BOOKS };

const TZ = "Europe/Bratislava";

export const DEFAULT_VNC_URL = "vnc://127.0.0.1:5999";
export const DEFAULT_DAILY_LIMIT = 3;
export const DEFAULT_MAX_STAKE_EUR = 15;
export const DEFAULT_KEEPALIVE_INTERVAL_SEC = 1200;
export const DEFAULT_KEEPALIVE_STAGGER_SEC = 25;
export const DEFAULT_RELOGIN_COOLDOWN_SEC = 1200;

export const PILOT_POLICY_LEGACY_V1 = "legacy_micro/v1";
export const PILOT_POLICY_V2 = "pilot_policy/v2";
export const PILOT_POLICY_V2_LIMITS = Object.freeze({
  maxTotalStakeEur: 25,
  maxLegStakeEur: 24,
  dailyTicketsPerBook: 3,
  minRoiPct: 1,
  minRoiBp: 100,
  maxLossPerAttemptEur: 25,
  dailyTurnoverCapEur: 1000,
  minConfidencePct: 60,
  activeHoursStartLocal: "08:00",
  activeHoursCutoffMaxLocal: "01:30",
  activeHoursLabelSk: "08:00–plávajúci koniec do 01:30",
});
export const PILOT_POLICY_V2_RISK_NOTE_SK =
  "Riziko neoverených pravidiel vyhodnotenia: pravidlá vyhodnotenia nie sú plne overené a môžu sa medzi stávkovkami líšiť. Známe nekompatibilné páry zostávajú zablokované.";

const PILOT_POLICY_SPECS = Object.freeze({
  [PILOT_POLICY_LEGACY_V1]: Object.freeze({
    id: PILOT_POLICY_LEGACY_V1,
    labelSk: "Legacy mikro v1",
    shortLabelSk: "Legacy v1",
    isV2: false,
    isLegacy: true,
    known: true,
    unknown: false,
    bounds: null,
    riskNoteSk: null,
  }),
  [PILOT_POLICY_V2]: Object.freeze({
    id: PILOT_POLICY_V2,
    labelSk: "Pilot v2",
    shortLabelSk: "Pilot v2",
    isV2: true,
    isLegacy: false,
    known: true,
    unknown: false,
    bounds: Object.freeze([
      Object.freeze({ key: "max_total", labelSk: "Max vklad spolu", valueSk: "25 € spolu" }),
      Object.freeze({ key: "max_leg", labelSk: "Max na nohu", valueSk: "24 € na nohu" }),
      Object.freeze({ key: "daily_per_book", labelSk: "Denný limit", valueSk: "3 tikety na stávkovku denne" }),
      Object.freeze({ key: "min_roi", labelSk: "Min. čisté ROI", valueSk: "1 % ROI" }),
      Object.freeze({ key: "max_loss", labelSk: "Max strata na pokus", valueSk: "25 € strata/pokus" }),
      Object.freeze({ key: "daily_cap", labelSk: "Denný limit straty", valueSk: "1000 €/deň" }),
      Object.freeze({ key: "min_confidence", labelSk: "Min. dôvera", valueSk: "60 % dôvera" }),
      Object.freeze({ key: "active_hours", labelSk: "Aktívne hodiny", valueSk: PILOT_POLICY_V2_LIMITS.activeHoursLabelSk }),
    ]),
    riskNoteSk: PILOT_POLICY_V2_RISK_NOTE_SK,
  }),
});

export const PILOT_ENDPOINTS = Object.freeze({
  status: "/api/pilot/status",
  config: "/api/pilot/config",
  emergencyStop: "/api/pilot/emergency-stop",
  sessionsKeepalive: "/api/pilot/sessions/keepalive",
  recoverSession: "/api/pilot/sessions/recover-action",
  sessionLoginStart: (bookmaker) => `/api/pilot/session/${encodeURIComponent(bookmaker)}/login-start`,
  sessionLoginStop: (bookmaker) => `/api/pilot/session/${encodeURIComponent(bookmaker)}/login-stop`,
  sessionCheck: (bookmaker) => `/api/pilot/session/${encodeURIComponent(bookmaker)}/check`,
  sessionLogout: (bookmaker) => `/api/pilot/session/${encodeURIComponent(bookmaker)}/logout`,
  attemptsList: ({ category = null, bookmaker = null, hours = 0 } = {}) => {
    const q = new URLSearchParams({ limit: "50", offset: "0" });
    if (category) q.set("category", category);
    if (bookmaker) q.set("bookmaker", bookmaker);
    if (hours) q.set("hours", String(hours));
    return `/api/pilot/attempts?${q}`;
  },
  auditDetail: (id) => `/api/pilot/audits/${encodeURIComponent(id)}`,
  auditScreenshot: (id, file) => `/api/pilot/audits/${encodeURIComponent(id)}/screenshot/${encodeURIComponent(file)}`,
});

const SAFE_ATTEMPT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$/;
const SAFE_SCREENSHOT_FILE_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png$/;
const SAFE_SCREENSHOT_URL_RE = /^\/api\/pilot\/audits\/([A-Za-z0-9][A-Za-z0-9_-]{1,127})\/screenshot\/([A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png)$/;
const VNC_LOOPBACK_RE = /^vnc:\/\/(127\.0\.0\.1|localhost)(?::([1-9][0-9]{0,4}))?$/i;

const BLOCKER_LABELS_SK = Object.freeze({
  master_env_disabled: "Živý režim je uzamknutý konfiguráciou servera (master env vypnuté).",
  exec_broker_live_disabled: "Exec broker nepotvrdil pripravenosť na LIVE. Skontroluj režim, zdroje, náklady a overenie tiketov.",
  insufficient_live_books: "Pre LIVE zatiaľ nie je pripravená žiadna dvojica kancelárií.",
  exec_broker_unavailable: "Izolovaný exec-broker (surebet-exec) momentálne nebeží.",
  browser_close_unconfirmed: "Ukončenie prehliadača nie je potvrdené.",
  halted: "Mikro-pilot je zastavený bezpečnostným spínačom — najprv potvrď zastavenie.",
  session_FortunaSK_not_logged_in: "Účet FortunaSK nie je prihlásený.",
  session_NikeSK_not_logged_in: "Účet NikeSK nie je prihlásený.",
  session_FortunaSK_stale: "Kontrola relácie FortunaSK je zastaraná — klikni na „Skontrolovať“.",
  session_NikeSK_stale: "Kontrola relácie NikeSK je zastaraná — klikni na „Skontrolovať“.",
  session_FortunaSK_manual_vnc_required: "Účet FortunaSK vyžaduje ručnú kontrolu cez VNC.",
  session_NikeSK_manual_vnc_required: "Účet NikeSK vyžaduje ručnú kontrolu cez VNC.",
  manual_vnc_required: "Relácia vyžaduje ručné prihlásenie cez VNC.",
  execution_in_progress: "Prebieha pokus alebo kontrola relácie. Počkaj na dokončenie.",
  vnc_login_active: "Prebieha VNC prihlásenie — najprv ho dokonči tlačidlom „Hotovo / Skontrolovať“.",
  daily_limit_reached: "Denný limit arbitráží bol vyčerpaný.",
  unknown_pilot_policy: "Politika pilota nie je rozpoznaná. Obnov stav alebo zvoľ podporovanú politiku.",
});

const SKIP_REASON_LABELS_SK = Object.freeze({
  outside_active_hours: "Mimo aktívnych hodín",
});

const KEEPALIVE_STATUS_LABELS_SK = Object.freeze({
  idle: "Keep-alive neaktívny",
  ok: "Keep-alive OK",
  deferred_cpu_psi: "Keep-alive odložené (zaťaženie CPU)",
  deferred_busy: "Keep-alive odložené (prebieha akcia)",
  logged_out: "Zistené odhlásenie",
  relogin_ok: "Auto-relogin OK",
  relogin_failed: "Auto-relogin zlyhal",
  needs_attention: "Reláciu treba skontrolovať",
  error: "Chyba keep-alive",
});

const AUTO_RELOGIN_REASON_LABELS_SK = Object.freeze({
  ok: "Auto-relogin úspešný",
  auto_relogin_outcome_unknown: "Výsledok posledného automatického prihlásenia nie je známy",
  auto_relogin_daily_limit: "Denný strop automatických prihlásení je vyčerpaný",
  autofill_empty: "Chrome autofill nevyplnil prihlasovacie údaje",
  challenge_2fa: "Vyžaduje 2FA / SMS overenie",
  captcha: "Zachytila sa CAPTCHA",
  challenge_2fa_captcha: "Prihlásenie vyžaduje dodatočné overenie",
  geo_block: "Stránka nie je v tejto oblasti dostupná",
  maintenance: "Na stránke prebieha údržba",
  transport_error: "Spojenie sa prerušilo",
  main_document_load_failed: "Stránku sa nepodarilo načítať",
  http_403_forbidden: "Stránka odmietla prístup",
  http_429_rate_limit: "Stránka dočasne obmedzila počet požiadaviek",
  waf_blocked: "Blokované ochranou (WAF)",
  logout_rg: "Stávkovka ukončila reláciu cez logout-rg. Automatické prihlásenie je pozastavené.",
  cloudflare_waf: "Kontrolu zastavila ochrana Cloudflare. Odhlásenie sa nepotvrdilo.",
  login_failed: "Prihlásenie cez autofill zlyhalo",
  login_form_not_found: "Prihlasovací formulár sa nenašiel",
  cooldown_active: "Čaká na uplynutie cooldownu",
  manual_vnc_required: "Účet čaká na ručnú kontrolu",
  http_redirect_302: "Stávkovka presmerovala kontrolu na inú stránku. Odhlásenie sa nepotvrdilo.",
  access_denied_waf: "Prístup zastavila ochrana stránky. Odhlásenie sa nepotvrdilo.",
});

const ACTION_LABELS_SK = Object.freeze({
  open_match: "Otvorenie zápasu",
  check_login: "Kontrola prihlásenia",
  read_odds: "Čítanie kurzu",
  click_selection: "Klik na výber",
  fill_stake: "Vyplnenie vkladu",
  pre_submit_check: "Kontrola pred podaním",
  submit_click: "Podanie tiketu",
  read_receipt: "Čítanie potvrdenky",
  open_tickets: "Otvorenie tiketov",
  storno_click: "Klik na storno",
  storno_confirm: "Potvrdenie storna",
  dry_run_halt: "Dry-run zastavenie pred podaním",
  clear_betslip: "Vyčistenie tiketu",
  dry_run_cleanup: "Vyčistenie tiketov po skúške",
  dismiss_overlay: "Zatvorenie prekrytia",
  error: "Chyba kroku",
});

const AUDIT_STATUS_META = Object.freeze({
  hedged: { label: "Zaistené", tone: "ok" },
  storno_confirmed: { label: "Storno potvrdené", tone: "warn" },
  aborted: { label: "Nedokončené", tone: "warn" },
  manual_intervention_required: { label: "Vyžaduje ručný zásah", tone: "bad" },
  dry_run_complete: { label: "Dry-run dokončený", tone: "info" },
  in_progress: { label: "Prebieha", tone: "info" },
  failed: { label: "Zlyhalo", tone: "bad" },
  ok: { label: "Úspešné", tone: "ok" },
  completed: { label: "Úspešné", tone: "ok" },
  success: { label: "Úspešné", tone: "ok" },
  placed: { label: "Podané", tone: "ok" },
  both_placed: { label: "Podané", tone: "ok" },
  dry_run_ok: { label: "Dry-run OK", tone: "info" },
  dry_run: { label: "Dry-run", tone: "info" },
  simulated: { label: "Dry-run OK", tone: "info" },
  storno_ok: { label: "Stornované", tone: "warn" },
  rolled_back: { label: "Stornované", tone: "warn" },
  skipped: { label: "Preskočené", tone: "" },
  halted: { label: "Zastavené", tone: "bad" },
  error: { label: "Chyba", tone: "bad" },
  partial: { label: "Čiastočné", tone: "bad" },
});

// Rovnaké kategórie ako surebet/execution/pilot_outcome.py.
export const ATTEMPT_CATEGORIES = Object.freeze({
  success: { label: "Dokončené", icon: "check" },
  market: { label: "Zmena trhu", icon: "refresh" },
  guard: { label: "Účet / ochrana", icon: "info" },
  technical: { label: "Technická chyba", icon: "warn" },
  access: { label: "Prístupová brána", icon: "warn" },
});
const ATTEMPT_PERIODS = Object.freeze([[24, "24 h"], [168, "7 dní"], [0, "Všetko"]]);

const OUTCOME_META = Object.freeze({
  ok: { label: "OK", tone: "ok" },
  success: { label: "OK", tone: "ok" },
  passed: { label: "OK", tone: "ok" },
  dry_run_halt: { label: "Dry-run STOP", tone: "info" },
  incomplete: { label: "Nedokončené", tone: "bad" },
  clear_incomplete: { label: "Vyčistenie nepotvrdené", tone: "bad" },
  dry_run: { label: "Dry-run", tone: "info" },
  skipped: { label: "Preskočené", tone: "" },
  warn: { label: "Upozornenie", tone: "warn" },
  drift: { label: "Posun kurzu", tone: "warn" },
  aborted: { label: "Nedokončené", tone: "warn" },
  halted: { label: "Zastavené", tone: "bad" },
  error: { label: "Chyba", tone: "bad" },
  failed: { label: "Zlyhalo", tone: "bad" },
  rejected: { label: "Zamietnuté", tone: "bad" },
});

const WARM_POOL_STATES = Object.freeze(["off", "warming", "ready", "degraded", "tearing_down"]);
const WARM_BROWSER_STATES = Object.freeze(["off", "warming", "ready", "busy", "error"]);
// Compatibility for older status payloads and standalone audit formatters.
export const SESSION_BOOKS = Object.freeze(Object.keys(WARM_BOOK_SHORT));

function bookLabel(status, book) {
  return status?.bookLabels?.[book] || book;
}

function sessionBookId(value, books = SESSION_BOOKS) {
  const bk = books.includes(value) ? value : normalizeBookmakerSlug(value);
  return books.includes(bk) ? bk : null;
}

const WARM_POOL_REASON_LABELS_SK = Object.freeze({
  mode_dry_run: "Testovací režim (DRY-RUN)",
  mode_live: "Živý mikro-pilot",
  mode_off: "Mikro-pilot je vypnutý",
  pilot_halted: "Mikro-pilot je zastavený",
  outside_active_hours: "Mimo aktívnych hodín",
  vnc_login_active: "Prebieha VNC prihlásenie",
  exec_broker_unavailable: "Exec-broker nie je dostupný",
  exec_broker_not_configured: "Exec-broker nie je nakonfigurovaný",
  browser_close_unconfirmed: "Ukončenie prehliadača nie je potvrdené",
  cpu_psi_guard: "Ochrana zaťaženia CPU (PSI)",
  mem_guard: "Ochrana dostupnej pamäte RAM",
  teardown_requested: "Ukončovanie prehliadačov",
});
const WARM_BROWSER_STATE_LABELS_SK = Object.freeze({
  off: "vypnutý",
  warming: "predhrieva sa",
  ready: "pripravený",
  busy: "pracuje",
  error: "chyba",
});

const WATERFALL_BROWSER_MODE_META = Object.freeze({
  warm: { code: "warm", labelSk: "Predhriate (warm)", shortSk: "warm", tone: "ok" },
  cold_fallback: { code: "cold_fallback", labelSk: "Studený štart (cold_fallback)", shortSk: "cold", tone: "warn" },
  mixed: { code: "mixed", labelSk: "Zmiešané", shortSk: "zmiešané", tone: "warn" },
});

const WATERFALL_STAGE_META = Object.freeze([
  { key: "browserReadyMs", labelSk: "Prehliadač", cls: "is-browser" },
  { key: "openMatchDoneMs", labelSk: "Otvorenie zápasu", cls: "is-open" },
  { key: "checkLoginMs", labelSk: "Login", cls: "is-login" },
  { key: "selectAndOddsMs", labelSk: "Výber & kurz", cls: "is-select" },
  { key: "fillStakeMs", labelSk: "Vklad", cls: "is-stake" },
]);

// ---------------------------------------------------------------------------------------------- čisté validátory a formátovače

export function isSafeAttemptId(val) {
  if (typeof val !== "string") return false;
  if (!val || val !== val.trim() || val.includes("..")) return false;
  return SAFE_ATTEMPT_ID_RE.test(val);
}

export function isSafeScreenshotFilename(val) {
  if (typeof val !== "string") return false;
  if (!val || val !== val.trim() || val.includes("..")) return false;
  return SAFE_SCREENSHOT_FILE_RE.test(val);
}

export function normalizeBookmakerSlug(raw) {
  if (SESSION_BOOKS.includes(raw)) return raw;
  const clean = String(raw || "").trim().toLowerCase().replace(/[^a-z]/g, "");
  return Object.hasOwn(BOOK_ALIASES, clean) ? BOOK_ALIASES[clean] : null;
}

export function validateVncUrl(raw) {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  const match = VNC_LOOPBACK_RE.exec(trimmed);
  if (!match) return null;
  const host = match[1].toLowerCase();
  if (match[2] !== undefined) {
    const port = Number(match[2]);
    if (!Number.isInteger(port) || port < 1 || port > 65535) return null;
    return `vnc://${host}:${port}`;
  }
  return `vnc://${host}`;
}

export function resolveVncInfo(payload) {
  const vncObj = payload?.vnc && typeof payload.vnc === "object" ? payload.vnc : payload;
  const urlCandidates = [vncObj?.vnc_url, vncObj?.url, payload?.vnc_url, payload?.url];
  let url = null;
  for (const c of urlCandidates) {
    const valid = validateVncUrl(c);
    if (valid) {
      url = valid;
      break;
    }
  }
  if (!url) {
    const rawPort = vncObj?.port ?? payload?.vnc_port ?? payload?.port;
    const port = Number(rawPort);
    url = Number.isInteger(port) && port >= 1 && port <= 65535
      ? `vnc://127.0.0.1:${port}`
      : DEFAULT_VNC_URL;
  }
  // Construct clipboard commands from validated fields only. Never append shell code to a broker string.
  const port = Number(VNC_LOOPBACK_RE.exec(url)?.[2]);
  const ssh = /^ssh (?:-N )?-L (?:127\.0\.0\.1:)?(59[0-9]{2}):127\.0\.0\.1:\1 (proxmox2)$/
    .exec(typeof vncObj?.ssh_tunnel_cmd === "string" ? vncObj.ssh_tunnel_cmd : "");
  const target = ssh && Number(ssh[1]) === port && ![5901, 5902, 5903].includes(port) ? ssh[2] : null;
  const forward = `127.0.0.1:${port}:127.0.0.1:${port}`;
  const sshTunnelCmd = target ? `ssh -N -L ${forward} ${target}` : null;
  const idleRaw = Number(vncObj?.idle_timeout_sec);
  const idleTimeoutSec = Number.isFinite(idleRaw) && idleRaw > 0 ? Math.round(idleRaw) : null;
  return {
    url,
    sshTunnelCmd,
    macShortcut: Boolean(target && url === DEFAULT_VNC_URL),
    idleTimeoutSec,
    startedAt: vncObj?.started_at ?? null,
    message: typeof payload?.message === "string" && payload.message.trim() ? payload.message.trim() : null,
  };
}

export function validateScreenshotUrl(rawUrl) {
  if (typeof rawUrl !== "string") return null;
  const trimmed = rawUrl.trim();
  if (trimmed.includes("..")) return null;
  const m = SAFE_SCREENSHOT_URL_RE.exec(trimmed);
  if (!m) return null;
  return PILOT_ENDPOINTS.auditScreenshot(m[1], m[2]);
}

export function buildScreenshotUrl(attemptId, filename, explicitUrl = null) {
  const safeExplicit = validateScreenshotUrl(explicitUrl);
  if (safeExplicit) return safeExplicit;
  if (!isSafeAttemptId(attemptId) || !isSafeScreenshotFilename(filename)) return null;
  return PILOT_ENDPOINTS.auditScreenshot(attemptId, filename);
}

export function parsePilotEpochMs(ts) {
  if (ts == null || ts === "" || typeof ts === "boolean") return null;
  if (typeof ts === "number" && Number.isFinite(ts) && ts > 0) {
    return ts > 1e12 ? ts : ts * 1000;
  }
  if (typeof ts === "string") {
    const trimmed = ts.trim();
    if (!trimmed) return null;
    const asNum = Number(trimmed);
    if (Number.isFinite(asNum) && asNum > 0 && /^\d+(?:\.\d+)?$/.test(trimmed)) {
      return asNum > 1e12 ? asNum : asNum * 1000;
    }
    const parsed = Date.parse(trimmed);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

export function formatRelativeAgeSk(ts, nowRef = null) {
  const tsMs = parsePilotEpochMs(ts);
  if (tsMs === null) return null;
  const nowMs = parsePilotEpochMs(nowRef) ?? Date.now();
  const diffSec = Math.max(0, Math.floor((nowMs - tsMs) / 1000));
  if (diffSec < 60) return "pred chvíľou";
  if (diffSec < 3600) return `pred ${Math.floor(diffSec / 60)} min`;
  if (diffSec < 86400) {
    const hVal = Math.floor(diffSec / 3600);
    const mVal = Math.floor((diffSec % 3600) / 60);
    return mVal > 0 ? `pred ${hVal} h ${mVal} min` : `pred ${hVal} h`;
  }
  return `pred ${Math.floor(diffSec / 86400)} d`;
}

export function formatCooldownSk(remainingSec, cooldownUntilTs = null, nowRef = null) {
  let rem = Number.NaN;
  if (remainingSec != null && remainingSec !== "" && typeof remainingSec !== "boolean") {
    const parsed = Number(remainingSec);
    if (Number.isFinite(parsed)) rem = Math.max(0, Math.ceil(parsed));
  }
  const untilMs = parsePilotEpochMs(cooldownUntilTs);
  if (!Number.isFinite(rem) && untilMs !== null) {
    const nowMs = parsePilotEpochMs(nowRef) ?? Date.now();
    rem = Math.max(0, Math.ceil((untilMs - nowMs) / 1000));
  }
  if (!Number.isFinite(rem) || rem <= 0) return null;
  const minsText = rem < 60 ? "cooldown < 1 min" : `cooldown ešte ${Math.ceil(rem / 60)} min`;
  if (untilMs !== null) {
    try {
      const untilHm = new Intl.DateTimeFormat("sk-SK", {
        timeZone: TZ,
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      }).format(new Date(untilMs));
      return `${minsText} (do ${untilHm})`;
    } catch { /* fallback bez času */ }
  }
  return minsText;
}

export function formatAutoReloginReasonSk(reason) {
  if (typeof reason !== "string") return null;
  const trimmed = reason.trim();
  if (!trimmed) return null;
  const key = trimmed.toLowerCase().replace(/^(?:relogin_not_submitted:|access_gate_blocked:)+/, "");
  return Object.hasOwn(AUTO_RELOGIN_REASON_LABELS_SK, key)
    ? AUTO_RELOGIN_REASON_LABELS_SK[key] : "Relácia vyžaduje kontrolu";
}

export function formatPilotTimestamp(ts, { seconds = false } = {}) {
  const tsMs = parsePilotEpochMs(ts);
  if (tsMs === null) return "–";
  const date = new Date(tsMs);
  if (Number.isNaN(date.getTime())) return "–";
  try {
    return new Intl.DateTimeFormat("sk-SK", {
      timeZone: TZ,
      day: "2-digit",
      month: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      ...(seconds ? { second: "2-digit" } : {}),
    }).format(date);
  } catch {
    return date.toISOString().slice(0, seconds ? 19 : 16).replace("T", " ");
  }
}

export function formatStepTime(ts) {
  if (ts == null || ts === "" || typeof ts === "boolean") return "–";
  let date = null;
  if (typeof ts === "number" && Number.isFinite(ts) && ts > 0) {
    date = new Date(ts > 1e12 ? ts : ts * 1000);
  } else if (typeof ts === "string") {
    const parsed = Date.parse(ts.trim());
    if (Number.isFinite(parsed)) date = new Date(parsed);
  }
  if (!date || Number.isNaN(date.getTime())) return "–";
  try {
    return new Intl.DateTimeFormat("sk-SK", {
      timeZone: TZ,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(date);
  } catch {
    return date.toISOString().slice(11, 19);
  }
}

function parseNonNegInt(val) {
  if (val == null || val === "" || typeof val === "boolean") return null;
  const n = Number(val);
  if (!Number.isFinite(n) || n < 0) return null;
  return Math.round(n);
}

function parseNonNegFloat(val) {
  if (val == null || val === "" || typeof val === "boolean") return null;
  const n = Number(val);
  if (!Number.isFinite(n) || n < 0) return null;
  return n;
}

export function formatStepTimeMs(ts) {
  const tsMs = parsePilotEpochMs(ts);
  if (tsMs === null) return "–";
  const roundedMs = Math.round(tsMs);
  const date = new Date(roundedMs);
  if (Number.isNaN(date.getTime())) return "–";
  const msPart = String(((roundedMs % 1000) + 1000) % 1000).padStart(3, "0");
  try {
    const hms = new Intl.DateTimeFormat("sk-SK", {
      timeZone: TZ,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(date);
    return `${hms}.${msPart}`;
  } catch {
    return `${date.toISOString().slice(11, 19)}.${msPart}`;
  }
}

export function formatLatencyMs(ms, { withSeconds = false } = {}) {
  const rounded = parseNonNegInt(ms);
  if (rounded === null) return "–";
  if (!withSeconds || rounded < 1000) return `${rounded} ms`;
  const secStr = (Math.round(rounded / 10) / 100).toFixed(2).replace(".", ",");
  return `${secStr} s (${rounded} ms)`;
}

export function formatMibLabel(mib, { approx = false } = {}) {
  const n = parseNonNegFloat(mib);
  if (n === null) return null;
  return `${approx ? "~" : ""}${Math.round(n)} MB`;
}

export function formatCpuPsiLabel(psi) {
  const n = parseNonNegFloat(psi);
  if (n === null) return null;
  return `${n.toFixed(1).replace(".", ",")} %`;
}

export function normalizeWarmPoolStatus(raw, sessionBooks = SESSION_BOOKS) {
  const src = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : null;
  const rawState = typeof src?.state === "string" ? src.state.trim().toLowerCase() : "off";
  const state = WARM_POOL_STATES.includes(rawState) ? rawState : "off";
  const desiredWarm = Boolean(src?.desired_warm);
  const reason = typeof src?.reason === "string" && src.reason.trim()
    ? src.reason.trim().toLowerCase()
    : null;
  const reasonLabelSk = reason ? (WARM_POOL_REASON_LABELS_SK[reason] || reason) : null;

  const rawBrowsers = src?.browsers && typeof src.browsers === "object" && !Array.isArray(src.browsers)
    ? src.browsers
    : {};
  const browsers = {};
  let rssSum = 0;
  let hasAnyBrowserRss = false;
  const orderedBooks = [
    ...PILOT_BOOKS,
    ...sessionBooks.filter((bk) => {
      if (PILOT_BOOKS.includes(bk)) return false;
      const entry = rawBrowsers[bk];
      return Boolean(entry && typeof entry === "object" && !Array.isArray(entry));
    }),
  ];
  for (const bk of orderedBooks) {
    const bRaw = rawBrowsers[bk] && typeof rawBrowsers[bk] === "object" ? rawBrowsers[bk] : {};
    const bRawState = typeof bRaw.state === "string" ? bRaw.state.trim().toLowerCase() : "off";
    const bState = WARM_BROWSER_STATES.includes(bRawState) ? bRawState : "off";
    const bMode = String(bRaw.browser_mode || "").trim().toLowerCase() === "warm" ? "warm" : "off";
    const rssMib = parseNonNegFloat(bRaw.rss_mib);
    if (rssMib !== null) {
      rssSum += rssMib;
      hasAnyBrowserRss = true;
    }
    const parkedUrl = typeof bRaw.parked_url === "string" && bRaw.parked_url.trim()
      ? bRaw.parked_url.trim().split("?")[0].slice(0, 64)
      : null;
    const lastError = typeof bRaw.last_error === "string" && bRaw.last_error.trim()
      ? bRaw.last_error.trim().slice(0, 140)
      : null;
    browsers[bk] = {
      bookmaker: bk,
      state: bState,
      browserMode: bMode,
      parkedUrl,
      rssMib,
      tabCount: parseNonNegInt(bRaw.tab_count) ?? 0,
      warmedAt: bRaw.warmed_at ?? null,
      lastUsedAt: bRaw.last_used_at ?? null,
      lastError,
    };
  }

  const rawTotalRss = parseNonNegFloat(src?.total_rss_mib);
  const totalRssMib = rawTotalRss !== null ? rawTotalRss : (hasAnyBrowserRss ? rssSum : null);

  return {
    present: Boolean(src),
    desiredWarm,
    reason,
    reasonLabelSk,
    state,
    browsers,
    totalRssMib,
    updatedAt: src?.updated_at ?? null,
  };
}

export function deriveWarmPoolDisplay(warmPool) {
  const wp = warmPool && typeof warmPool === "object" ? warmPool : normalizeWarmPoolStatus(null);
  const poolBooks = [
    ...PILOT_BOOKS,
    ...Object.keys(wp.browsers || {}).filter((bk) => !PILOT_BOOKS.includes(bk) && wp.browsers[bk] && typeof wp.browsers[bk] === "object"),
  ];
  const warmBooks = poolBooks.filter((bk) => {
    const st = wp.browsers?.[bk]?.state;
    return st === "ready" || st === "busy";
  });
  const errorBooks = poolBooks.filter((bk) => wp.browsers?.[bk]?.state === "error");
  const warmNames = warmBooks.map((bk) => WARM_BOOK_SHORT[bk] || bk);
  const ramText = wp.totalRssMib != null && wp.totalRssMib > 0
    ? formatMibLabel(wp.totalRssMib, { approx: true })
    : null;

  let effectiveState = wp.state || "off";
  if (effectiveState === "off" && wp.desiredWarm) {
    effectiveState = "degraded";
  }

  let tone = "muted";
  let labelValue = "Vypnuté";
  let showRam = false;

  if (effectiveState === "ready") {
    tone = "ok";
    labelValue = warmNames.length
      ? `Predhriate (${warmNames.join(" + ")})`
      : "Predhriate (Fortuna + Niké)";
    showRam = Boolean(ramText);
  } else if (effectiveState === "warming") {
    tone = "warn";
    labelValue = "Predhrievajú sa…";
    showRam = Boolean(ramText);
  } else if (effectiveState === "tearing_down") {
    tone = "muted";
    labelValue = "Ukončujú sa…";
  } else if (effectiveState === "degraded") {
    const hardDegraded = warmBooks.length === 0
      && (errorBooks.length > 0
        || wp.reason === "exec_broker_unavailable"
        || wp.reason === "exec_broker_not_configured"
        || wp.reason === "browser_close_unconfirmed");
    tone = hardDegraded ? "bad" : "warn";
    labelValue = "Studený štart / Degradované";
    showRam = Boolean(ramText);
  } else {
    tone = "muted";
    labelValue = "Vypnuté";
  }

  const tooltipParts = [];
  if (wp.reasonLabelSk) tooltipParts.push(`Stav: ${wp.reasonLabelSk}`);
  for (const bk of poolBooks) {
    const b = wp.browsers?.[bk];
    if (!b) continue;
    const stSk = WARM_BROWSER_STATE_LABELS_SK[b.state] || b.state;
    const extras = [];
    if (b.rssMib != null && b.rssMib > 0) extras.push(formatMibLabel(b.rssMib));
    if (b.parkedUrl) extras.push(b.parkedUrl);
    if (b.lastError) extras.push(`chyba: ${b.lastError}`);
    tooltipParts.push(`${bk}: ${stSk}${extras.length ? ` (${extras.join(", ")})` : ""}`);
  }

  return {
    state: effectiveState,
    rawState: wp.state || "off",
    tone,
    labelPrefix: "Prehliadače:",
    labelValue,
    fullText: `Prehliadače: ${labelValue}`,
    ramText: showRam ? ramText : null,
    tooltip: tooltipParts.join(" · ") || `Prehliadače: ${labelValue}`,
  };
}

function normalizeWaterfallOutcomeTone(rawOutcome) {
  const key = String(rawOutcome || "").trim().toLowerCase();
  if (!key) return "";
  if (key === "ready" || key === "ok" || key === "accepted" || key === "hedged" || key === "dry_run_complete") return "ok";
  if (key === "aborted" || key === "drift" || key === "skipped" || key === "dry_run_halt" || key === "stale") return "warn";
  if (key === "error" || key === "failed" || key === "timeout" || key === "logged_out" || key === "halted" || key === "rejected") return "bad";
  return "";
}

export function normalizeLatencyWaterfall(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const hasPayload = typeof raw.schema_version === "string"
    || (raw.legs && typeof raw.legs === "object")
    || raw.detected_to_ready_ms != null
    || raw.oldest_odds_to_ready_ms != null
    || raw.parallel_prep_wall_ms != null
    || raw.arb_detected_at != null;
  if (!hasPayload) return null;

  const leg1Bookmaker = normalizeBookmakerSlug(raw.leg1_bookmaker) || PILOT_BOOKS[0];
  const leg2Bookmaker = normalizeBookmakerSlug(raw.leg2_bookmaker) || PILOT_BOOKS[1];
  const mode = String(raw.mode || "").trim().toLowerCase() === "live" ? "live" : "dry_run";

  const rawLegs = raw.legs && typeof raw.legs === "object" && !Array.isArray(raw.legs) ? raw.legs : {};
  const orderedBooks = leg1Bookmaker === leg2Bookmaker ? [leg1Bookmaker] : [leg1Bookmaker, leg2Bookmaker];
  const legs = [];
  const legModes = new Set();

  for (const bk of orderedBooks) {
    const lRaw = rawLegs[bk] && typeof rawLegs[bk] === "object" ? rawLegs[bk] : null;
    if (!lRaw) continue;
    const bModeRaw = String(lRaw.browser_mode || "").trim().toLowerCase();
    const bMode = bModeRaw === "warm" ? "warm" : "cold_fallback";
    legModes.add(bMode);
    const browserReadyMs = parseNonNegInt(lRaw.browser_ready_ms);
    const openMatchDoneMs = parseNonNegInt(lRaw.open_match_done_ms);
    const checkLoginMs = parseNonNegInt(lRaw.check_login_ms);
    const selectAndOddsMs = parseNonNegInt(lRaw.select_and_odds_ms);
    const fillStakeMs = parseNonNegInt(lRaw.fill_stake_ms);
    const stageValues = { browserReadyMs, openMatchDoneMs, checkLoginMs, selectAndOddsMs, fillStakeMs };
    const stages = WATERFALL_STAGE_META.map((meta) => ({
      ...meta,
      ms: stageValues[meta.key],
    }));
    const stagesSumMs = stages.reduce((acc, s) => acc + (s.ms ?? 0), 0);
    const totalPrepMs = parseNonNegInt(lRaw.total_prep_ms);
    const effectivePrepMs = totalPrepMs ?? (stagesSumMs > 0 ? stagesSumMs : null);
    const outcome = typeof lRaw.outcome === "string" && lRaw.outcome.trim() ? lRaw.outcome.trim() : null;
    legs.push({
      bookmaker: bk,
      browserMode: bMode,
      browserModeMeta: WATERFALL_BROWSER_MODE_META[bMode],
      browserReadyMs,
      openMatchStartedAt: lRaw.open_match_started_at ?? null,
      openMatchStartedText: formatStepTimeMs(lRaw.open_match_started_at),
      openMatchDoneMs,
      checkLoginMs,
      selectAndOddsMs,
      fillStakeMs,
      readyForSubmitAt: lRaw.ready_for_submit_at ?? null,
      readyForSubmitText: formatStepTimeMs(lRaw.ready_for_submit_at),
      totalPrepMs,
      effectivePrepMs,
      stages,
      stagesSumMs,
      outcome,
      outcomeTone: normalizeWaterfallOutcomeTone(outcome),
    });
  }

  let browserMode = String(raw.browser_mode || "").trim().toLowerCase();
  if (!WATERFALL_BROWSER_MODE_META[browserMode]) {
    if (legModes.size > 1) browserMode = "mixed";
    else if (legModes.has("warm")) browserMode = "warm";
    else browserMode = "cold_fallback";
  }

  const rawLiveSubmit = raw.live_submit && typeof raw.live_submit === "object" && !Array.isArray(raw.live_submit)
    ? raw.live_submit
    : null;
  const liveSubmit = rawLiveSubmit
    ? {
      leg1SubmitStartedAt: rawLiveSubmit.leg1_submit_started_at ?? null,
      leg1SubmitStartedText: formatStepTimeMs(rawLiveSubmit.leg1_submit_started_at),
      leg1ConfirmedAt: rawLiveSubmit.leg1_confirmed_at ?? null,
      leg1ConfirmedText: formatStepTimeMs(rawLiveSubmit.leg1_confirmed_at),
      leg1SubmitMs: parseNonNegInt(rawLiveSubmit.leg1_submit_ms),
      leg2SubmitStartedAt: rawLiveSubmit.leg2_submit_started_at ?? null,
      leg2SubmitStartedText: formatStepTimeMs(rawLiveSubmit.leg2_submit_started_at),
      leg2ConfirmedAt: rawLiveSubmit.leg2_confirmed_at ?? null,
      leg2ConfirmedText: formatStepTimeMs(rawLiveSubmit.leg2_confirmed_at),
      leg2SubmitMs: parseNonNegInt(rawLiveSubmit.leg2_submit_ms),
      leg1ToLeg2GapMs: parseNonNegInt(rawLiveSubmit.leg1_to_leg2_gap_ms),
    }
    : null;

  return {
    schemaVersion: typeof raw.schema_version === "string" && raw.schema_version.trim()
      ? raw.schema_version.trim()
      : "surebet.pilot.latency_waterfall.v1",
    mode,
    browserMode,
    browserModeMeta: WATERFALL_BROWSER_MODE_META[browserMode],
    leg1Bookmaker,
    leg2Bookmaker,
    leg1OddsObservedAt: raw.leg1_odds_observed_at ?? null,
    leg1OddsObservedText: formatStepTimeMs(raw.leg1_odds_observed_at),
    leg2OddsObservedAt: raw.leg2_odds_observed_at ?? null,
    leg2OddsObservedText: formatStepTimeMs(raw.leg2_odds_observed_at),
    oldestOddsAt: raw.oldest_odds_at ?? null,
    oldestOddsText: formatStepTimeMs(raw.oldest_odds_at),
    arbDetectedAt: raw.arb_detected_at ?? null,
    arbDetectedText: formatStepTimeMs(raw.arb_detected_at),
    leg1AgeAtDetectionMs: parseNonNegInt(raw.leg1_age_at_detection_ms),
    leg2AgeAtDetectionMs: parseNonNegInt(raw.leg2_age_at_detection_ms),
    pilotDispatchedAt: raw.pilot_dispatched_at ?? null,
    pilotDispatchedText: formatStepTimeMs(raw.pilot_dispatched_at),
    execBrokerReceivedAt: raw.exec_broker_received_at ?? null,
    execBrokerReceivedText: formatStepTimeMs(raw.exec_broker_received_at),
    parallelPrepStartedAt: raw.parallel_prep_started_at ?? null,
    parallelPrepStartedText: formatStepTimeMs(raw.parallel_prep_started_at),
    barrierPassedAt: raw.barrier_passed_at ?? null,
    barrierPassedText: formatStepTimeMs(raw.barrier_passed_at),
    finishedAt: raw.finished_at ?? null,
    finishedText: formatStepTimeMs(raw.finished_at),
    legs,
    liveSubmit,
    detectedToReadyMs: parseNonNegInt(raw.detected_to_ready_ms),
    oldestOddsToReadyMs: parseNonNegInt(raw.oldest_odds_to_ready_ms),
    dispatchToBrokerMs: parseNonNegInt(raw.dispatch_to_broker_ms),
    parallelPrepWallMs: parseNonNegInt(raw.parallel_prep_wall_ms),
    peakCpuPsiAvg10: parseNonNegFloat(raw.peak_cpu_psi_avg10),
    peakMemMib: parseNonNegFloat(raw.peak_mem_mib),
  };
}

export function formatSessionBalance(sessionObj) {
  if (!sessionObj || typeof sessionObj !== "object") return "–";
  if (typeof sessionObj.balance_display === "string" && sessionObj.balance_display.trim()) {
    return sessionObj.balance_display.trim();
  }
  if (sessionObj.balance_eur != null && sessionObj.balance_eur !== "" && typeof sessionObj.balance_eur !== "boolean") {
    const n = Number(sessionObj.balance_eur);
    if (Number.isFinite(n)) return fmt.eur(n);
  }
  if (Number.isSafeInteger(sessionObj.balance_minor)) {
    return fmt.eur(sessionObj.balance_minor / 100);
  }
  return "–";
}

export function formatClickCoords(clickXy) {
  if (Array.isArray(clickXy) && clickXy.length >= 2) {
    const x = Number(clickXy[0]);
    const y = Number(clickXy[1]);
    if (Number.isFinite(x) && Number.isFinite(y)) {
      return `(${Math.round(x)}, ${Math.round(y)})`;
    }
  }
  if (clickXy && typeof clickXy === "object") {
    const x = Number(clickXy.x);
    const y = Number(clickXy.y);
    if (Number.isFinite(x) && Number.isFinite(y)) {
      return `(${Math.round(x)}, ${Math.round(y)})`;
    }
  }
  return "–";
}

export function formatOddsComparison(expectedOdds, observedOdds) {
  const exp = expectedOdds != null && expectedOdds !== "" && typeof expectedOdds !== "boolean" ? Number(expectedOdds) : NaN;
  const obs = observedOdds != null && observedOdds !== "" && typeof observedOdds !== "boolean" ? Number(observedOdds) : NaN;
  const hasExp = Number.isFinite(exp);
  const hasObs = Number.isFinite(obs);
  if (!hasExp && !hasObs) return { text: "–", drifted: false };
  if (hasExp && hasObs) {
    const drifted = Math.abs(exp - obs) > 1e-6;
    return { text: `${exp.toFixed(2)} → ${obs.toFixed(2)}`, drifted };
  }
  if (hasExp) return { text: `očak. ${exp.toFixed(2)}`, drifted: false };
  return { text: `zist. ${obs.toFixed(2)}`, drifted: false };
}

export function extractStatusEnvelope(payload) {
  if (!payload || typeof payload !== "object") return null;
  if (payload.status && typeof payload.status === "object" && !Array.isArray(payload.status)) {
    return payload.status;
  }
  if (payload.schema === "surebet.pilot.status.v1" || "mode" in payload || "sessions" in payload || "live_enabled" in payload) {
    return payload;
  }
  return null;
}

export function derivePilotMode(raw) {
  const data = raw && typeof raw === "object" ? raw : {};
  const rawMode = String(data.mode || data.state || "").trim().toLowerCase();
  const haltedReason = typeof data.halted_reason === "string" && data.halted_reason.trim()
    ? data.halted_reason.trim()
    : (typeof data.halt_reason === "string" && data.halt_reason.trim() ? data.halt_reason.trim() : null);
  const haltedCode = typeof data.halted_code === "string" && data.halted_code.trim()
    ? data.halted_code.trim()
    : null;
  const haltedAttemptId = typeof data.halted_attempt_id === "string" && data.halted_attempt_id.trim()
    ? data.halted_attempt_id.trim()
    : null;
  const isHalted = rawMode === "halted"
    || data.halted === true
    || data.circuit_breaker_halted === true
    || (data.circuit_breaker && data.circuit_breaker.halted === true);

  if (isHalted) {
    return {
      code: "halted",
      labelSk: "ZASTAVENÝ CHYBOU",
      tone: "bad",
      isLive: false,
      isDryRun: false,
      isHalted: true,
      haltedCode,
      haltedReason: haltedReason || "Bezpečnostný spínač zastavil mikro-pilot po chybe.",
      haltedAtText: formatPilotTimestamp(data.halted_at, { seconds: true }),
      haltedAttemptId,
    };
  }
  if (rawMode === "live" || rawMode === "active" || data.live_enabled === true) {
    return {
      code: "live",
      labelSk: "AKTÍVNY",
      tone: "ok",
      isLive: true,
      isDryRun: false,
      isHalted: false,
      haltedCode: null,
      haltedReason: null,
      haltedAtText: "–",
      haltedAttemptId: null,
    };
  }
  if (rawMode === "dry_run" || rawMode === "dry-run" || data.dry_run === true) {
    return {
      code: "dry_run",
      labelSk: "DRY-RUN",
      tone: "info",
      isLive: false,
      isDryRun: true,
      isHalted: false,
      haltedCode: null,
      haltedReason: null,
      haltedAtText: "–",
      haltedAttemptId: null,
    };
  }
  return {
    code: "off",
    labelSk: "VYPNUTÝ",
    tone: "",
    isLive: false,
    isDryRun: false,
    isHalted: false,
    haltedCode: null,
    haltedReason: null,
    haltedAtText: "–",
    haltedAttemptId: null,
  };
}

function hasWarmPoolCloseUnconfirmed(wp) {
  if (!wp || typeof wp !== "object" || Array.isArray(wp)) return false;
  if (String(wp.reason || "").trim().toLowerCase() === "browser_close_unconfirmed") return true;
  const browsers = wp.browsers && typeof wp.browsers === "object" && !Array.isArray(wp.browsers)
    ? wp.browsers
    : null;
  if (!browsers) return false;
  return Object.values(browsers).some(
    (slot) => slot && typeof slot === "object"
      && String(slot.last_error || "").trim().toLowerCase() === "browser_close_unconfirmed",
  );
}

function deriveWarmPoolBlockReason(wp) {
  if (hasWarmPoolCloseUnconfirmed(wp)) return "browser_close_unconfirmed";
  const r = String(wp?.reason || "").trim().toLowerCase();
  if (r === "cpu_psi_guard" || r === "mem_guard") return r;
  return null;
}

// Skutočná pripravenosť automatiky nad surovým status envelope. Fail-closed:
// odlišuje iba ULOŽENÝ režim (dry_run/live v konfigurácii) od skutočne bežiacej
// automatiky; chýbajúci exec klient, nedostupný broker, nebežiaci dispatcher,
// zastavené vyhľadávanie alebo blokácia prehliadača/CPU/RAM nikdy neukážu
// úspešný beh. health.halted=True z práve naštartovaného brokera (čaká na prvú
// synchronizáciu z PilotStore) je dočasné „connecting“, NIE HALT pilota.
// Výstup sú iba fixné krátke slovenské texty — žiadne echo ľubovoľných
// reťazcov zo statusu (žiadne logy ani citlivé údaje).
export function deriveAutomationNotice(raw) {
  const data = raw && typeof raw === "object" ? raw : {};
  const a = data.automation && typeof data.automation === "object" && !Array.isArray(data.automation)
    ? data.automation
    : null;
  const mode = String(data.mode || "").trim().toLowerCase();
  if (!a) {
    return { code: "unknown", tone: "warn", textSk: "Stav automatiky nie je overený." };
  }
  if (data.halted === true || mode === "halted" || a.state === "halted") {
    return { code: "halted", tone: "bad", textSk: "Automatika je zastavená chybou." };
  }
  const drySaved = (mode === "dry_run" || mode === "dry-run") && data.dry_run === true && data.live_enabled !== true;
  const liveSaved = mode === "live" && data.live_enabled === true;
  const modeActive = drySaved || liveSaved;
  if (!modeActive) {
    if (data.dry_run === true || mode === "dry_run" || mode === "dry-run") {
      return { code: "saved_not_running", tone: "warn", textSk: "DRY-RUN je iba uložený — automatika nebeží." };
    }
    if (data.live_enabled === true || mode === "live") {
      return { code: "saved_not_running", tone: "warn", textSk: "LIVE je iba uložený — automatika nebeží." };
    }
    return { code: "off", tone: "dim", textSk: "Automatika je vypnutá." };
  }
  const savedLabel = liveSaved ? "LIVE" : "DRY-RUN";
  const dispatcherRunning = a.dispatcher_running === true;
  const searchRunning = a.search_running === true;
  const execAvailable = a.exec_available === true;
  const brokerHalted = a.broker_halted === true;
  const rawReason = String(a.reason || "").trim().toLowerCase();
  if (!dispatcherRunning || !execAvailable) {
    return { code: "saved_not_running", tone: "warn", textSk: `${savedLabel} je iba uložený — automatika nebeží.` };
  }
  const wpBlock = deriveWarmPoolBlockReason(data.warm_pool);
  const blockReason = wpBlock === "browser_close_unconfirmed" || rawReason === "browser_close_unconfirmed"
    ? "browser_close_unconfirmed"
    : (wpBlock === "cpu_psi_guard" || rawReason === "cpu_psi_guard"
      ? "cpu_psi_guard"
      : (wpBlock === "mem_guard" || rawReason === "mem_guard" ? "mem_guard" : null));
  if (blockReason === "browser_close_unconfirmed") {
    return {
      code: "saved_not_running",
      tone: "warn",
      textSk: `${savedLabel} je iba uložený — ukončenie prehliadača nie je potvrdené.`,
    };
  }
  if (blockReason === "cpu_psi_guard") {
    return {
      code: "saved_not_running",
      tone: "warn",
      textSk: `${savedLabel} je iba uložený — ochrana zaťaženia CPU.`,
    };
  }
  if (blockReason === "mem_guard") {
    return {
      code: "saved_not_running",
      tone: "warn",
      textSk: `${savedLabel} je iba uložený — ochrana dostupnej pamäte RAM.`,
    };
  }
  if (!searchRunning || rawReason === "search_stopped") {
    return {
      code: "saved_not_running",
      tone: "warn",
      textSk: `${savedLabel} je iba uložený — vyhľadávanie arbitráží nebeží.`,
    };
  }
  if (brokerHalted) {
    // Broker beží, ale ešte nebol zosynchronizovaný z PilotStore — dočasné
    // čakanie na pripojenie, nie chyba a nie HALT.
    return { code: "connecting", tone: "warn", textSk: "Čaká sa na pripojenie exekúcie…" };
  }
  const ready = a.ready === true && a.state === "ready" && dispatcherRunning && searchRunning && execAvailable;
  if (ready) {
    return liveSaved
      ? { code: "ready", tone: "ok", textSk: "LIVE pripravený — automatika beží." }
      : { code: "ready", tone: "ok", textSk: "DRY-RUN pripravený — automatika beží." };
  }
  return { code: "saved_not_running", tone: "warn", textSk: `${savedLabel} je iba uložený — automatika nebeží.` };
}

export function deriveConfigFeedback(patch, okMessage, status, statusError = null) {
  const current = {
    pilot_policy: status?.pilotPolicy?.id,
    live_enabled: status?.liveEnabled,
    dry_run: status?.dryRun,
    acknowledge_halt: status?.mode?.code === "off",
    allow_unverified_pilot: status?.allowUnverified,
    auto_keepalive_enabled: status?.autoKeepaliveEnabled,
    auto_relogin_enabled: status?.autoReloginEnabled,
    active_hours_enabled: status?.activeHoursEnabled,
  };
  if (statusError || !Object.entries(patch || {}).every(([key, value]) => current[key] === value)) {
    return { tone: "warn", text: "Výsledok zmeny nie je overený. Obnov stav mikro-pilota." };
  }
  if (patch?.dry_run === true || patch?.live_enabled === true) {
    const auto = status?.automation;
    const savedLabel = patch?.live_enabled === true ? "LIVE" : "DRY-RUN";
    if (auto?.code === "ready") return { tone: "ok", text: okMessage };
    if (auto?.code === "connecting") {
      return { tone: "warn", text: `${savedLabel} je uložený — čaká sa na pripojenie exekúcie.` };
    }
    if (auto?.code === "halted") {
      return { tone: "bad", text: "Automatika je zastavená chybou." };
    }
    if (auto?.code === "saved_not_running") {
      return { tone: "warn", text: auto.textSk };
    }
    return { tone: "warn", text: `${savedLabel} je uložený, ale stav automatiky nie je overený.` };
  }
  return { tone: "ok", text: okMessage };
}

export function normalizeSessionEntry(bookmaker, raw, nowRef = null, sessionBooks = SESSION_BOOKS) {
  const bk = sessionBookId(bookmaker, sessionBooks);
  const src = raw && typeof raw === "object" ? raw : {};
  if (!bk) return null;
  const rawStatus = String(src.status || src.session_state || "").trim().toLowerCase();
  const vncActiveFlag = Boolean(src.login_active || src.vnc_login_active || src.vnc?.active);
  const contradictoryLoggedOut = src.logged_in === false && (rawStatus === "logged_in" || rawStatus === "active");

  const accessStopped = src.access_stopped === true;
  const autoLoginHold = src.auto_login_hold === true;
  const sessionStale = src.session_stale === true;
  let state = rawStatus === "logged_out" && src.logged_in !== true ? "logged_out" : "inconclusive";
  if (rawStatus === "login_in_progress" || vncActiveFlag) {
    state = "login_in_progress";
  } else if (
    accessStopped
    || rawStatus === "needs_attention"
    || rawStatus === "attention"
    || rawStatus === "check_required"
    || src.needs_attention === true
    || src.gate_blocked === true
  ) {
    state = "needs_attention";
  } else if (!sessionStale && !autoLoginHold && src.logged_in === true && ["", "logged_in", "active"].includes(rawStatus)) {
    state = "logged_in";
  }

  const loggedIn = state === "logged_in" && src.logged_in !== false;
  const fallbackLabel = state === "logged_in"
    ? "Prihlásený"
    : state === "needs_attention"
      ? "Vyžaduje kontrolu"
      : state === "login_in_progress"
        ? "Prebieha prihlásenie (VNC)"
        : state === "inconclusive"
          ? "Neoverené"
          : "Odhlásený";
  const labelSk = accessStopped ? "Prístup pozastavený"
    : state === rawStatus && !contradictoryLoggedOut && typeof src.status_label_sk === "string" && src.status_label_sk.trim()
    ? src.status_label_sk.trim()
    : fallbackLabel;
  const dotTone = state === "logged_in"
    ? "ok"
    : state === "needs_attention"
      ? "warn"
      : state === "login_in_progress"
        ? "info"
        : state === "inconclusive"
          ? "warn"
          : "bad";
  const pillTone = dotTone;
  const reason = [src.attention_reason, src.reason]
    .find((v) => typeof v === "string" && v.trim())?.trim() || null;

  const keepaliveStatus = typeof src.keepalive_status === "string" && src.keepalive_status.trim()
    ? src.keepalive_status.trim().toLowerCase()
    : "idle";
  const keepaliveReason = typeof src.keepalive_reason === "string" && src.keepalive_reason.trim()
    ? src.keepalive_reason.trim()
    : null;
  const autoReloginStatus = typeof src.auto_relogin_status === "string" && src.auto_relogin_status.trim()
    ? src.auto_relogin_status.trim().toLowerCase()
    : "idle";
  const autoReloginReason = typeof src.auto_relogin_reason === "string" && src.auto_relogin_reason.trim()
    ? src.auto_relogin_reason.trim()
    : null;
  const lastKeepaliveAt = src.last_keepalive_at ?? null;
  const autoReloginAttemptedAt = src.auto_relogin_attempted_at ?? null;
  const autoReloginCooldownUntil = src.auto_relogin_cooldown_until ?? null;

  let autoReloginCooldownRemainingSec = 0;
  if (
    src.auto_relogin_cooldown_remaining_sec != null
    && src.auto_relogin_cooldown_remaining_sec !== ""
    && typeof src.auto_relogin_cooldown_remaining_sec !== "boolean"
  ) {
    const n = Number(src.auto_relogin_cooldown_remaining_sec);
    if (Number.isFinite(n) && n > 0) autoReloginCooldownRemainingSec = Math.floor(n);
  } else {
    const untilMs = parsePilotEpochMs(autoReloginCooldownUntil);
    if (untilMs !== null) {
      const nowMs = parsePilotEpochMs(nowRef) ?? Date.now();
      autoReloginCooldownRemainingSec = Math.max(0, Math.ceil((untilMs - nowMs) / 1000));
    }
  }
  const manualVncRequired = !accessStopped && !loggedIn && (src.manual_vnc_required === true
    || autoReloginStatus === "manual_vnc_required");

  return {
    bookmaker: bk,
    state,
    loggedIn,
    sessionStale,
    accessStopped,
    autoLoginHold,
    labelSk,
    dotTone,
    pillTone,
    lastCheckedAt: src.last_checked_at ?? src.checked_at ?? null,
    lastCheckedText: formatPilotTimestamp(src.last_checked_at ?? src.checked_at ?? null, { seconds: true }),
    balanceText: loggedIn ? formatSessionBalance(src) : "–",
    reason,
    reasonLabelSk: formatAutoReloginReasonSk(reason),
    gateBlocked: Boolean(src.gate_blocked),
    gateKind: typeof src.gate_kind === "string" && src.gate_kind.trim() ? src.gate_kind.trim() : null,
    vncLoginActive: vncActiveFlag,
    vnc: vncActiveFlag ? resolveVncInfo(src) : null,
    lastKeepaliveAt,
    lastKeepaliveAgeText: formatRelativeAgeSk(lastKeepaliveAt, nowRef),
    lastKeepaliveTimeText: formatPilotTimestamp(lastKeepaliveAt, { seconds: false }),
    keepaliveStatus,
    keepaliveReason,
    autoReloginStatus,
    autoReloginReason,
    autoReloginReasonLabelSk: formatAutoReloginReasonSk(autoReloginReason),
    autoReloginAttemptedAt,
    autoReloginAgeText: formatRelativeAgeSk(autoReloginAttemptedAt, nowRef),
    autoReloginCooldownUntil,
    autoReloginCooldownRemainingSec,
    cooldownText: formatCooldownSk(autoReloginCooldownRemainingSec, autoReloginCooldownUntil, nowRef),
    manualVncRequired,
  };
}

export function deriveSessionResilienceDisplay(sessionObj, pilotStatus = null) {
  const sess = sessionObj && typeof sessionObj === "object" ? sessionObj : {};
  const isPilotBook = PILOT_BOOKS.includes(sess.bookmaker);
  const hasAutoRelogin = (pilotStatus?.autoReloginBooks || AUTO_RELOGIN_BOOKS).includes(sess.bookmaker);
  if (sess.accessStopped) {
    return { kind: "access_stop", tone: "warn", urgent: false, icon: "lock",
      headline: "Kontroly účtu aj prihlásenie sú pozastavené.", detail: null };
  }
  if (sess.autoLoginHold && !sess.manualVncRequired && sess.state !== "login_in_progress") {
    return { kind: "login_hold", tone: "warn", urgent: false, icon: "lock",
      headline: "Automatické prihlásenie je pozastavené.", detail: null };
  }
  if (sess.sessionStale && !sess.manualVncRequired) {
    return { kind: "stale", tone: "warn", urgent: false, icon: "clock",
      headline: "Platnosť poslednej kontroly vypršala.", detail: null };
  }
  if (!isPilotBook && sess.state === "inconclusive") {
    return {
      kind: "inconclusive",
      tone: "warn",
      urgent: false,
      icon: "warn",
      headline: "Stav relácie nie je dostupný — nie je to overené prihlásenie.",
      detail: "Klikni na „Skontrolovať“ pre ručné overenie.",
    };
  }
  if (!hasAutoRelogin) {
    if (sess.state === "inconclusive") {
      return {
        kind: "inconclusive",
        tone: "warn",
        urgent: false,
        icon: "warn",
        headline: "Stav relácie nie je dostupný — nie je to overené prihlásenie.",
        detail: "Klikni na „Skontrolovať“ pre ručné overenie.",
      };
    }
    if (sess.loggedIn) {
      return {
        kind: "session_only",
        tone: "ok",
        urgent: false,
        icon: "check",
        headline: "Prihlásenie overené (len relácia, bez exekúcie).",
        detail: null,
      };
    }
    return {
      kind: "session_only",
      tone: "muted",
      urgent: false,
      icon: "clock",
      headline: "Len relácia pre DRY-RUN — bez živej exekúcie a bez auto-relogin.",
      detail: null,
    };
  }
  const intervalSec = Number(pilotStatus?.effectiveKeepaliveIntervalSec ?? pilotStatus?.keepaliveIntervalSec);
  const intervalMin = Number.isFinite(intervalSec) && intervalSec > 0
    ? Math.max(1, Math.round(intervalSec / 60))
    : Math.round(DEFAULT_KEEPALIVE_INTERVAL_SEC / 60);
  const keepaliveEnabled = pilotStatus?.autoKeepaliveEnabled !== false;

  if (sess.manualVncRequired) {
    const detailParts = [
      sess.autoReloginReasonLabelSk || formatAutoReloginReasonSk(sess.autoReloginReason || sess.reason),
      sess.keepaliveStatus === "needs_attention" || sess.autoLoginHold ? null : sess.cooldownText,
    ].filter(Boolean);
    return {
      kind: "manual_vnc_required",
      tone: "bad",
      urgent: true,
      icon: "warn",
      headline: "Skontroluj účet cez VNC",
      detail: detailParts.length ? detailParts.join(" · ") : "Prihlás sa ručne cez VNC tlačidlom Prihlásiť.",
    };
  }

  if ((sess.autoReloginStatus === "ok" || sess.keepaliveStatus === "relogin_ok") && sess.loggedIn) {
    const age = sess.autoReloginAgeText || sess.lastKeepaliveAgeText;
    return {
      kind: "relogin_ok",
      tone: "ok",
      urgent: false,
      icon: "shield",
      headline: age ? `Auto-relogin OK · ${age}` : "Auto-relogin OK",
      detail: null,
    };
  }

  if (sess.autoReloginStatus === "cooldown" || (sess.autoReloginStatus === "failed" && !sess.loggedIn)) {
    const parts = [
      sess.autoReloginReasonLabelSk || formatAutoReloginReasonSk(sess.autoReloginReason),
      sess.cooldownText,
    ].filter(Boolean);
    return {
      kind: sess.autoReloginStatus === "cooldown" ? "cooldown" : "relogin_failed",
      tone: "warn",
      urgent: false,
      icon: "warn",
      headline: sess.autoReloginStatus === "cooldown" ? "Auto-relogin v cooldowne" : "Auto-relogin zlyhal",
      detail: parts.length ? parts.join(" · ") : null,
    };
  }

  if (sess.keepaliveStatus === "ok") {
    return {
      kind: "keepalive_ok",
      tone: "ok",
      urgent: false,
      icon: "check",
      headline: sess.lastKeepaliveAgeText ? `Keep-alive OK · ${sess.lastKeepaliveAgeText}` : "Keep-alive OK",
      detail: null,
    };
  }

  if (sess.keepaliveStatus === "deferred_cpu_psi" || sess.keepaliveStatus === "deferred_busy") {
    const base = KEEPALIVE_STATUS_LABELS_SK[sess.keepaliveStatus];
    return {
      kind: "deferred",
      tone: "muted",
      urgent: false,
      icon: "clock",
      headline: sess.lastKeepaliveAgeText ? `${base} · posledný OK ${sess.lastKeepaliveAgeText}` : base,
      detail: null,
    };
  }

  if (
    sess.keepaliveStatus === "error"
    || sess.keepaliveStatus === "needs_attention"
    || sess.keepaliveStatus === "relogin_failed"
    || sess.keepaliveStatus === "logged_out"
  ) {
    const base = KEEPALIVE_STATUS_LABELS_SK[sess.keepaliveStatus] || "Keep-alive vyžaduje pozornosť";
    const extra = [
      sess.keepaliveReason ? formatAutoReloginReasonSk(sess.keepaliveReason) : null,
      sess.cooldownText,
    ].filter(Boolean).join(" · ");
    return {
      kind: sess.keepaliveStatus,
      tone: "warn",
      urgent: false,
      icon: "warn",
      headline: extra ? `${base} · ${extra}` : base,
      detail: null,
    };
  }

  if (sess.cooldownText) {
    return {
      kind: "cooldown",
      tone: "warn",
      urgent: false,
      icon: "clock",
      headline: `Auto-relogin · ${sess.cooldownText}`,
      detail: null,
    };
  }

  if (sess.loggedIn) {
    if (sess.lastKeepaliveAgeText) {
      return {
        kind: "keepalive_ok",
        tone: "ok",
        urgent: false,
        icon: "check",
        headline: `Keep-alive OK · ${sess.lastKeepaliveAgeText}`,
        detail: null,
      };
    }
    return {
      kind: keepaliveEnabled ? "idle_active" : "idle_off",
      tone: "muted",
      urgent: false,
      icon: "clock",
      headline: keepaliveEnabled ? `Kontrola približne každých ${intervalMin} min` : "Keep-alive vypnutý",
      detail: null,
    };
  }

  if (!isPilotBook && !sess.loggedIn && !sess.manualVncRequired && sess.keepaliveStatus === "idle") {
    return {
      kind: keepaliveEnabled ? "idle_out" : "idle_off",
      tone: "muted",
      urgent: false,
      icon: "clock",
      headline: "DRY-RUN · auto-relogin (Chrome autofill) aktívny, bez živej exekúcie",
      detail: null,
    };
  }

  return {
    kind: keepaliveEnabled ? "idle_out" : "idle_off",
    tone: "muted",
    urgent: false,
    icon: "clock",
    headline: keepaliveEnabled ? "Keep-alive neaktívny" : "Keep-alive vypnutý",
    detail: null,
  };
}

export function buildKeepaliveFeedback(payload, targetBookmaker = null) {
  const resultsObj = payload?.results && typeof payload.results === "object" ? payload.results : {};
  const entries = Object.entries(resultsObj)
    .map(([key, val]) => {
      const slug = normalizeBookmakerSlug(val?.bookmaker || key) || key;
      return { slug, ...(val && typeof val === "object" ? val : {}) };
    });

  const vncBooks = entries.filter((r) => r.manual_vnc_required === true).map((r) => r.slug);
  if (vncBooks.length) {
    return {
      tone: "bad",
      text: `Skontroluj účet cez VNC (${vncBooks.join(", ")}).`,
    };
  }
  const reloggedBooks = entries
    .filter((r) => r.relogin_attempted === true && (r.logged_in === true || r.outcome === "relogin_ok"))
    .map((r) => r.slug);
  if (reloggedBooks.length) {
    return {
      tone: "ok",
      text: `Auto-relogin cez Chrome autofill úspešný (${reloggedBooks.join(", ")}).`,
    };
  }
  const deferredBooks = entries
    .filter((r) => r.outcome === "deferred_cpu_psi" || r.outcome === "deferred_busy")
    .map((r) => r.slug);
  if (deferredBooks.length) {
    return {
      tone: "info",
      text: `Keep-alive odložený pre ${deferredBooks.join(", ")} (zaťaženie CPU alebo aktívna akcia).`,
    };
  }
  const warnBooks = entries
    .filter((r) => ["logged_out", "relogin_failed", "needs_attention", "error"].includes(r.outcome))
    .map((r) => r.slug);
  if (warnBooks.length) {
    return {
      tone: "warn",
      text: `Keep-alive dokončený — skontroluj prihlásenie pre ${warnBooks.join(", ")}.`,
    };
  }
  return {
    tone: "ok",
    text: targetBookmaker
      ? `Keep-alive pre ${targetBookmaker} je OK.`
      : "Keep-alive relácií dokončený.",
  };
}

export function normalizePilotPolicy(raw) {
  if (raw === undefined || raw === null || raw === "") {
    return { ...PILOT_POLICY_SPECS[PILOT_POLICY_LEGACY_V1], explicit: false };
  }
  let rawId = "__invalid__";
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!trimmed) return { ...PILOT_POLICY_SPECS[PILOT_POLICY_LEGACY_V1], explicit: false };
    rawId = trimmed;
  } else if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    for (const key of ["id", "policy", "schema", "version", "code"]) {
      const val = raw[key];
      if (typeof val === "string" && val.trim()) {
        rawId = val.trim();
        break;
      }
    }
  }
  if (Object.hasOwn(PILOT_POLICY_SPECS, rawId)) {
    return { ...PILOT_POLICY_SPECS[rawId], explicit: true };
  }
  return {
    id: "unknown",
    labelSk: "Neznáma politika",
    shortLabelSk: "Neznáma",
    isV2: false,
    isLegacy: false,
    known: false,
    unknown: true,
    explicit: true,
    bounds: null,
    riskNoteSk: null,
  };
}

export function evaluatePolicySwitchGate(statusModel, targetPolicyId) {
  if (!Object.hasOwn(PILOT_POLICY_SPECS, targetPolicyId)) {
    return { allowed: false, alreadyActive: false, reasonSk: "Nepodporovaná politika pilota." };
  }
  if (!statusModel || typeof statusModel !== "object") {
    return { allowed: false, alreadyActive: false, reasonSk: "Stav mikro-pilota ešte nie je načítaný." };
  }
  if (statusModel.liveEnabled || statusModel.mode?.isLive || statusModel.mode?.code === "live") {
    return { allowed: false, alreadyActive: false, reasonSk: "Politiku pilota možno meniť len mimo režimu LIVE." };
  }
  if (statusModel.pilotPolicy?.known && statusModel.pilotPolicy.id === targetPolicyId) {
    return { allowed: false, alreadyActive: true, reasonSk: "" };
  }
  return { allowed: true, alreadyActive: false, reasonSk: "" };
}

function withinV2LivePolicyCaps(policy) {
  const bounded = (n, min, max) => Number.isInteger(n) && n >= min && n <= max;
  if (!policy || typeof policy !== "object" || Array.isArray(policy)
    || !policy.books || typeof policy.books !== "object" || Array.isArray(policy.books)) {
    return false;
  }
  if (!bounded(policy.min_roi_bp, PILOT_POLICY_V2_LIMITS.minRoiBp, 10000)
    || !bounded(policy.global_eur, 0, PILOT_POLICY_V2_LIMITS.dailyTurnoverCapEur)) {
    return false;
  }
  return Object.values(policy.books).every((row) => (
    row && typeof row === "object" && !Array.isArray(row)
    && typeof row.enabled === "boolean"
    && bounded(row.daily, 1, PILOT_POLICY_V2_LIMITS.dailyTicketsPerBook)
    && bounded(row.max_eur, 2, PILOT_POLICY_V2_LIMITS.maxTotalStakeEur)
    && bounded(row.exposure_eur, 0, PILOT_POLICY_V2_LIMITS.dailyTurnoverCapEur)
  ));
}

// Mirror execution/live_policy.py validation before displaying or confirming LIVE.
function validLivePolicy(policy, liveBooks) {
  const bounded = (n, min, max) => Number.isInteger(n) && n >= min && n <= max;
  const record = (obj, count) => obj && typeof obj === "object" && !Array.isArray(obj) &&
    Object.keys(obj).length === count;
  return liveBooks.length > 0 && record(policy, 3) && bounded(policy.min_roi_bp, 100, 10000) &&
    bounded(policy.global_eur, 0, 10000) && record(policy.books, liveBooks.length) &&
    liveBooks.every(book => {
      const row = policy.books[book];
      return record(row, 4) && typeof row.enabled === "boolean" && bounded(row.daily, 1, 100) &&
        bounded(row.max_eur, 2, 45) && bounded(row.exposure_eur, 0, 4500);
    });
}

export function normalizePilotStatus(raw) {
  const data = raw && typeof raw === "object" ? raw : {};
  const mode = derivePilotMode(data);
  const sessionBooks = Array.isArray(data.session_books)
    ? [...new Set(data.session_books.filter(b => typeof b === "string" && /^[A-Z][A-Za-z0-9]+$/.test(b)))]
    : SESSION_BOOKS;
  const policyBooks = data.live_policy?.books;
  const skList = Array.isArray(data.sk_books) ? data.sk_books
    : policyBooks ? Object.keys(policyBooks) : AUTO_RELOGIN_BOOKS;
  const skBooks = [...new Set(skList.filter(b => b !== "Stake" && sessionBooks.includes(b)))];
  const bookLabels = Object.fromEntries(sessionBooks.map(b =>
    [b, typeof data.book_labels?.[b] === "string" ? data.book_labels[b] : b]));
  const needsPolicy = ["session_books", "sk_books", "book_labels", "live_books", "auto_relogin_books",
    "enabled_books", "live_policy"].some(key => Object.hasOwn(data, key));
  // Older payloads predate capability lists and only support the original SK adapters.
  const capabilities = data.live_books === undefined
    ? skBooks.filter(b => AUTO_RELOGIN_BOOKS.includes(b))
    : Array.isArray(data.live_books) ? data.live_books : [];
  const liveBooks = skBooks.filter(b => capabilities.includes(b));
  const autoReloginBooks = Array.isArray(data.auto_relogin_books)
    ? skBooks.filter(b => data.auto_relogin_books.includes(b)) : liveBooks;
  const enabledBooks = needsPolicy ? liveBooks.filter(b => policyBooks?.[b]?.enabled === true) : PILOT_BOOKS;
  const incompletePolicy = needsPolicy && (!validLivePolicy(data.live_policy, liveBooks) ||
    capabilities.length !== liveBooks.length || (data.enabled_books !== undefined &&
      (!Array.isArray(data.enabled_books) || data.enabled_books.length !== enabledBooks.length ||
       enabledBooks.some(b => !data.enabled_books.includes(b)))));

  const rawSessions = data.sessions;
  const byBook = {};
  const sessionId = book => sessionBookId(book, sessionBooks);
  if (Array.isArray(rawSessions)) {
    for (const item of rawSessions) {
      const slug = sessionId(item?.bookmaker || item?.book || item?.name);
      if (slug) byBook[slug] = item;
    }
  } else if (rawSessions && typeof rawSessions === "object") {
    for (const [k, v] of Object.entries(rawSessions)) {
      const slug = sessionId(k) || sessionId(v?.bookmaker);
      if (slug) byBook[slug] = v;
    }
  }

  const nowRef = data.now ?? data.updated_at ?? null;
  const sessions = {};
  for (const bk of sessionBooks) {
    sessions[bk] = normalizeSessionEntry(bk, byBook[bk], nowRef, sessionBooks);
  }

  const todayCountRaw = Number(data.today_count ?? data.daily_count ?? data.executions_today ?? 0);
  const todayCount = Number.isFinite(todayCountRaw) && todayCountRaw >= 0 ? Math.floor(todayCountRaw) : 0;

  const todayDryRunCountRaw = data.today_dry_run_count != null && data.today_dry_run_count !== "" && typeof data.today_dry_run_count !== "boolean"
    ? Number(data.today_dry_run_count)
    : Number.NaN;
  const todayDryRunCount = Number.isFinite(todayDryRunCountRaw) && todayDryRunCountRaw >= 0
    ? Math.floor(todayDryRunCountRaw)
    : 0;

  const dailyLimitRaw = Number(data.daily_limit ?? data.max_daily_arbs ?? DEFAULT_DAILY_LIMIT);
  const dailyLimit = Number.isFinite(dailyLimitRaw) && dailyLimitRaw > 0 ? Math.floor(dailyLimitRaw) : DEFAULT_DAILY_LIMIT;

  const maxStakeRaw = Number(data.max_stake_eur ?? data.max_stake ?? DEFAULT_MAX_STAKE_EUR);
  const maxStakeEur = Number.isFinite(maxStakeRaw) && maxStakeRaw > 0 ? maxStakeRaw : DEFAULT_MAX_STAKE_EUR;

  const allowUnverified = Boolean(
    data.allow_unverified_pilot ?? data.allow_unverified ?? data.allow_unverified_fn ?? false,
  );
  const autoKeepaliveEnabled = data.auto_keepalive_enabled !== undefined
    ? Boolean(data.auto_keepalive_enabled)
    : true;
  const autoReloginEnabled = Boolean(data.auto_relogin_enabled ?? false);
  const keepaliveIntervalRaw = Number(data.keepalive_interval_sec);
  const keepaliveIntervalSec = Number.isFinite(keepaliveIntervalRaw) && keepaliveIntervalRaw >= 300 && keepaliveIntervalRaw <= 3600
    ? Math.round(keepaliveIntervalRaw)
    : DEFAULT_KEEPALIVE_INTERVAL_SEC;
  const keepaliveStaggerRaw = Number(data.keepalive_stagger_sec);
  const effectiveRaw = Number(data.effective_keepalive_interval_sec);
  const effectiveKeepaliveIntervalSec = effectiveRaw > 0 && effectiveRaw <= keepaliveIntervalSec
    ? Math.max(1, Math.round(effectiveRaw)) : keepaliveIntervalSec;
  const keepaliveStaggerSec = Number.isFinite(keepaliveStaggerRaw) && keepaliveStaggerRaw >= 0
    ? Math.round(keepaliveStaggerRaw)
    : DEFAULT_KEEPALIVE_STAGGER_SEC;
  const reloginCooldownRaw = Number(data.relogin_cooldown_sec);
  const reloginCooldownSec = Number.isFinite(reloginCooldownRaw) && reloginCooldownRaw >= 0
    ? Math.round(reloginCooldownRaw)
    : DEFAULT_RELOGIN_COOLDOWN_SEC;
  const rawAh = data.active_hours && typeof data.active_hours === "object" && !Array.isArray(data.active_hours)
    ? data.active_hours
    : null;
  const activeHoursEnabled = data.active_hours_enabled !== undefined
    ? Boolean(data.active_hours_enabled)
    : (rawAh?.enabled !== undefined ? Boolean(rawAh.enabled) : true);
  const ahStartLocal = typeof rawAh?.start_local === "string" && /^\d{2}:\d{2}$/.test(rawAh.start_local.trim())
    ? rawAh.start_local.trim()
    : "08:00";
  const ahCutoffLocal = typeof rawAh?.cutoff_local === "string" && /^\d{2}:\d{2}$/.test(rawAh.cutoff_local.trim())
    ? rawAh.cutoff_local.trim()
    : null;
  const ahWindowLabel = typeof rawAh?.window_label === "string" && rawAh.window_label.trim()
    ? rawAh.window_label.trim()
    : (ahCutoffLocal ? `${ahStartLocal} – ${ahCutoffLocal}` : null);
  const activeHours = {
    enabled: activeHoursEnabled,
    timezone: typeof rawAh?.timezone === "string" && rawAh.timezone.trim() ? rawAh.timezone.trim() : TZ,
    serviceDay: typeof rawAh?.service_day === "string" && rawAh.service_day.trim() ? rawAh.service_day.trim() : null,
    startLocal: ahStartLocal,
    cutoffLocal: ahCutoffLocal,
    cutoffAt: rawAh?.cutoff_at ?? null,
    inWindow: typeof rawAh?.in_window === "boolean" ? rawAh.in_window : null,
    nextOpenAt: rawAh?.next_open_at ?? null,
    windowLabel: ahWindowLabel,
  };
  const masterEnvLiveAllowed = data.master_env_live_allowed === true;
  const canEnableLive = typeof data.can_enable_live === "boolean" ? data.can_enable_live : null;
  const enableLiveBlockers = Array.isArray(data.enable_live_blockers)
    ? data.enable_live_blockers.map((b) => String(b)).filter(Boolean)
    : [];
  const vncActiveBookmaker = sessionId(data.vnc_active_bookmaker);

  const normalizeSkip = (rawSkip) => {
    if (!rawSkip || typeof rawSkip !== "object") return null;
    const match = typeof rawSkip.match === "string" && rawSkip.match.trim()
      ? rawSkip.match.trim()
      : (typeof rawSkip.match_name === "string" && rawSkip.match_name.trim() ? rawSkip.match_name.trim() : PILOT_BOOKS.join(" × "));
    const reasonCode = typeof rawSkip.reason_code === "string" && rawSkip.reason_code.trim()
      ? rawSkip.reason_code.trim().toLowerCase()
      : "other";
    const rawReasonLabel = typeof rawSkip.reason_label_sk === "string" ? rawSkip.reason_label_sk.trim() : "";
    const reasonLabelSk = rawReasonLabel && rawReasonLabel.toLowerCase() !== reasonCode
      ? rawReasonLabel
      : (SKIP_REASON_LABELS_SK[reasonCode] || rawReasonLabel || reasonCode);
    const roiNum = Number(rawSkip.roi_pct);
    const roiText = rawSkip.roi_pct != null && Number.isFinite(roiNum)
      ? `${roiNum.toFixed(2).replace(".", ",")} %`
      : null;
    return {
      match,
      sport: typeof rawSkip.sport === "string" ? rawSkip.sport.trim() : "",
      market: typeof rawSkip.market === "string" ? rawSkip.market.trim() : "",
      roiText,
      mode: String(rawSkip.mode || "DRY_RUN").toUpperCase() === "LIVE" ? "LIVE" : "DRY_RUN",
      reasonCode,
      reasonLabelSk,
      detail: typeof rawSkip.detail === "string" ? rawSkip.detail.trim() : "",
      skippedAt: rawSkip.skipped_at ?? null,
      skippedAtText: formatPilotTimestamp(rawSkip.skipped_at ?? null, { seconds: true }),
    };
  };

  const recentSkips = Array.isArray(data.recent_skips)
    ? data.recent_skips.slice(0, 10).map(normalizeSkip).filter(Boolean)
    : [];
  const lastSkip = normalizeSkip(data.last_skip) || recentSkips[0] || null;

  const warmPool = normalizeWarmPoolStatus(data.warm_pool, sessionBooks);
  const pilotPolicy = normalizePilotPolicy(data.pilot_policy);

  return {
    mode,
    liveEnabled: mode.isLive,
    sessionActionActive: data.session_action_active === true,
    sessionActionStartedAt: Number.isFinite(data.session_action_started_at) ? data.session_action_started_at : null,
    dryRun: mode.isDryRun,
    todayCount,
    todayDryRunCount,
    sessionBooks, skBooks, liveBooks, autoReloginBooks, bookLabels, incompletePolicy,
    pilotPolicy,
    livePolicy: data.live_policy, enabledBooks,
    ticketsToday: Object.fromEntries(liveBooks.flatMap(book => {
      const count = data.pilot_tickets_today?.[book];
      return Number.isSafeInteger(count) && count >= 0 ? [[book, count]] : [];
    })),
    legRoles: data.leg_roles || {},
    dailyLimit,
    maxStakeEur,
    allowUnverified,
    autoKeepaliveEnabled,
    autoReloginEnabled,
    keepaliveIntervalSec,
    effectiveKeepaliveIntervalSec,
    keepaliveStaggerSec,
    reloginCooldownSec,
    activeHoursEnabled,
    activeHours,
    warmPool,
    masterEnvLiveAllowed,
    execBrokerConfigured: data.exec_broker_configured === true,
    execBrokerOk: data.exec_broker_ok === true,
    execBrokerLiveAllowed: data.exec_broker_live_allowed === true,
    canEnableLive,
    enableLiveBlockers,
    pilotLivePairs: Array.isArray(data.pilot_live_pairs) ? data.pilot_live_pairs : [],
    vncActiveBookmaker,
    sessions,
    lastSkip,
    recentSkips,
    automation: deriveAutomationNotice(data),
    updatedAt: data.updated_at ?? data.now ?? null,
  };
}

export function evaluateLiveToggleGate(statusModel) {
  if (!statusModel || typeof statusModel !== "object") {
    return { allowed: false, reasonSk: "Stav mikro-pilota ešte nie je načítaný.", blockers: ["unloaded"] };
  }
  if (statusModel.liveEnabled) {
    return { allowed: true, reasonSk: "", blockers: [] };
  }

  const blockers = [];
  const addBlocker = (code) => {
    if (code && !blockers.includes(code)) blockers.push(code);
  };

  if (statusModel.mode?.isHalted) addBlocker("halted");
  if (statusModel.masterEnvLiveAllowed !== true) addBlocker("master_env_disabled");
  if (statusModel.incompletePolicy) addBlocker("incomplete_policy");
  if (statusModel.pilotPolicy?.unknown) addBlocker("unknown_pilot_policy");
  const enabled = statusModel.enabledBooks || PILOT_BOOKS;
  const v2 = statusModel.pilotPolicy?.isV2;
  const readyPair = v2 && statusModel.pilotLivePairs?.find(pair =>
    Array.isArray(pair) && pair.length === 2 && pair[0] !== pair[1] && pair.every(b => {
      const session = statusModel.sessions?.[b];
      return enabled.includes(b) && session?.loggedIn && !session.accessStopped
        && !session.manualVncRequired && !session.sessionStale;
    }));
  if (v2 && (!readyPair || statusModel.canEnableLive !== true || !statusModel.execBrokerLiveAllowed)) {
    addBlocker("insufficient_live_books");
  }
  for (const bk of readyPair || enabled) {
    if (statusModel.sessions?.[bk]?.manualVncRequired) addBlocker(`session_${bk}_manual_vnc_required`);
    if (!statusModel.sessions?.[bk]?.loggedIn) addBlocker(`session_${bk}_not_logged_in`);
    if (statusModel.sessions?.[bk]?.sessionStale) addBlocker(`session_${bk}_stale`);
  }
  if (Object.values(statusModel.sessions || {}).some(sess => sess?.vncLoginActive)) addBlocker("vnc_login_active");
  if (statusModel.vncActiveBookmaker) addBlocker("vnc_login_active");
  for (const b of statusModel.enableLiveBlockers || []) addBlocker(b);

  if (blockers.length > 0 || statusModel.canEnableLive === false) {
    const manualVncBooks = enabled.filter((bk) => blockers.includes(`session_${bk}_manual_vnc_required`));
    const missingBooks = enabled.filter((bk) => blockers.includes(`session_${bk}_not_logged_in`)
      && !blockers.includes(`session_${bk}_stale`));
    const staleBooks = enabled.filter((bk) => blockers.includes(`session_${bk}_stale`));
    const names = books => books.map(b => bookLabel(statusModel, b)).join(", ");
    let reasonSk = "";
    if (blockers.includes("halted")) {
      reasonSk = BLOCKER_LABELS_SK.halted;
    } else if (blockers.includes("master_env_disabled")) {
      reasonSk = BLOCKER_LABELS_SK.master_env_disabled;
    } else if (blockers.includes("vnc_login_active")) {
      reasonSk = BLOCKER_LABELS_SK.vnc_login_active;
    } else if (statusModel.incompletePolicy) {
      reasonSk = "Chýbajú úplné limity SK stávkoviek. Obnov stav.";
    } else if (statusModel.pilotPolicy?.unknown) {
      reasonSk = BLOCKER_LABELS_SK.unknown_pilot_policy;
    } else if (manualVncBooks.length) {
      reasonSk = `${names(manualVncBooks)}: vyžaduje sa ručná kontrola cez VNC.`;
    } else if (missingBooks.length) {
      reasonSk = `Najprv prihlás ${missingBooks.length === 1 ? "účet" : "účty"} ${names(missingBooks)}.`;
    } else if (staleBooks.length) {
      reasonSk = `${names(staleBooks)}: kontrola relácie je zastaraná — klikni na „Skontrolovať“.`;
    } else if (blockers.includes("daily_limit_reached")) {
      reasonSk = BLOCKER_LABELS_SK.daily_limit_reached;
    } else if (blockers.length > 0) {
      reasonSk = BLOCKER_LABELS_SK[blockers[0]] || "Aktivácia nie je možná. Skontrolujte účty a limity.";
    } else {
      reasonSk = "Aktivácia živého mikro-pilota momentálne nie je povolená.";
    }
    return { allowed: false, reasonSk, blockers };
  }

  return { allowed: true, reasonSk: "", blockers: [] };
}

export function buildLiveConfirmSummary(statusModel) {
  if (statusModel?.pilotPolicy?.unknown) return "Politika pilota nie je rozpoznaná. Obnov stav.";
  if (statusModel?.incompletePolicy) return "Limity LIVE nie sú úplné. Obnov stav.";
  if (statusModel?.pilotPolicy?.isV2) {
    const p = statusModel.livePolicy;
    const books = p && p.books && typeof p.books === "object"
      ? (statusModel.skBooks || Object.keys(p.books))
        .filter((b) => p.books?.[b]?.enabled)
        .map((b) => bookLabel(statusModel, b))
      : [];
    const booksPart = books.length ? ` · účty: ${books.join(", ")}` : "";
    return `Politika v2 · 25 € spolu · 24 € na nohu · 3 tikety na stávkovku denne · 1 % ROI · 25 € strata/pokus · 1000 €/deň · 60 % dôvera · ${PILOT_POLICY_V2_LIMITS.activeHoursLabelSk}${booksPart} · okamžitý STOP pri chybe`;
  }
  if (statusModel?.livePolicy) {
    const p = statusModel.livePolicy;
    const books = statusModel.skBooks || Object.keys(p.books);
    return `Min. ROI ${p.min_roi_bp/100} % · expozícia ${p.global_eur} € · ` + books.filter(b => p.books?.[b]?.enabled)
      .map(b => {
        const v = p.books[b];
        return `${bookLabel(statusModel, b)}: ${v.daily}/deň, ${v.max_eur} €, expozícia ${v.exposure_eur} €`;
      }).join(' · ');
  }
  const stake = Number.isFinite(Number(statusModel?.maxStakeEur)) && Number(statusModel.maxStakeEur) > 0
    ? Number(statusModel.maxStakeEur)
    : DEFAULT_MAX_STAKE_EUR;
  const stakeStr = Number.isInteger(stake) ? String(stake) : stake.toFixed(2).replace(".", ",");
  const limit = Number.isInteger(statusModel?.dailyLimit) && statusModel.dailyLimit > 0
    ? statusModel.dailyLimit
    : DEFAULT_DAILY_LIMIT;
  return `${PILOT_BOOKS.join(" × ")} · max ${stakeStr} € · max ${limit}/deň · okamžitý STOP pri chybe`;
}

export function normalizeAttemptOutcome(raw) {
  if (!raw || typeof raw !== "object" || !Object.hasOwn(ATTEMPT_CATEGORIES, raw.category)) return null;
  const leg = raw.leg === 1 || raw.leg === 2 ? raw.leg : null;
  return {
    category: raw.category,
    ...ATTEMPT_CATEGORIES[raw.category],
    code: typeof raw.code === "string" ? raw.code : "",
    reason: typeof raw.reason_sk === "string" ? raw.reason_sk : "",
    leg,
    bookmaker: leg ? normalizeBookmakerSlug(raw.bookmaker) : null,
  };
}

export function normalizeAttemptStats(raw) {
  if (!raw || typeof raw !== "object" || !Number.isSafeInteger(raw.total) || raw.total < 0) return null;
  const pct = (v) => (typeof v === "number" && v >= 0 && v <= 100 ? `${v.toFixed(1).replace(".", ",")} %` : "–");
  const count = (v) => (Number.isSafeInteger(v) && v >= 0 ? v : 0);
  return {
    total: raw.total,
    completed: count(raw.completed),
    eligible: count(raw.reliability_eligible),
    completion: pct(raw.completion_pct),
    reliability: pct(raw.technical_reliability_pct),
    counts: Object.fromEntries(Object.keys(ATTEMPT_CATEGORIES).map((c) => [c, count(raw.by_category?.[c])])),
  };
}

export function normalizeAuditSummary(raw) {
  if (!raw || typeof raw !== "object") return null;
  const id = String(raw.attempt_id || raw.id || "").trim();
  if (!id) return null;
  let matchLabel = "Zápas";
  if (typeof raw.match === "string" && raw.match.trim()) {
    matchLabel = raw.match.trim();
  } else if (raw.match && typeof raw.match === "object") {
    const home = raw.match.home || raw.match.home_team || "";
    const away = raw.match.away || raw.match.away_team || "";
    if (home && away) matchLabel = `${home} – ${away}`;
    else if (raw.match.label || raw.match.name) matchLabel = String(raw.match.label || raw.match.name);
  } else if (typeof raw.event_label === "string" && raw.event_label.trim()) {
    matchLabel = raw.event_label.trim();
  }
  const modeStr = String(raw.mode || "").trim().toLowerCase();
  const statusKey = String(raw.status || (raw.dry_run || modeStr === "dry_run" ? "dry_run_ok" : "ok")).trim().toLowerCase();
  const stMeta = AUDIT_STATUS_META[statusKey] || { label: raw.status || "Neznáme", tone: "" };
  const dryRun = Boolean(raw.dry_run === true || modeStr === "dry_run" || statusKey.startsWith("dry_run"));
  const ts = raw.started_at_utc ?? raw.started_at ?? raw.created_at ?? raw.ts_utc ?? null;

  const leg1Ticket = raw.leg1?.ticket_id ?? raw.leg1_ticket_id ?? null;
  const leg2Ticket = raw.leg2?.ticket_id ?? raw.leg2_ticket_id ?? null;
  const leg1Book = normalizeBookmakerSlug(raw.leg1?.bookmaker) || "Leg 1";
  const leg2Book = normalizeBookmakerSlug(raw.leg2?.bookmaker) || "Leg 2";

  const errorText = [raw.error_message, raw.error, raw.error_code]
    .find((v) => typeof v === "string" && v.trim())?.trim() || null;
  const waterfall = normalizeLatencyWaterfall(raw.latency_waterfall);
  const legTime = (book) => {
    const ms = waterfall?.legs.find((l) => l.bookmaker === book)?.totalPrepMs;
    return ms != null ? formatLatencyMs(ms) : null;
  };

  return {
    attemptId: id,
    match: matchLabel,
    market: typeof raw.market === "string" ? raw.market : null,
    outcome: normalizeAttemptOutcome(raw.outcome),
    leg1Time: legTime(leg1Book),
    leg2Time: legTime(leg2Book),
    status: statusKey,
    statusLabel: stMeta.label,
    statusTone: stMeta.tone,
    dryRun,
    startedAt: ts,
    startedAtText: formatPilotTimestamp(ts, { seconds: true }),
    finishedAtText: formatPilotTimestamp(raw.finished_at_utc ?? raw.finished_at ?? null, { seconds: true }),
    durationMs: Number.isFinite(Number(raw.duration_ms)) ? Math.round(Number(raw.duration_ms)) : null,
    leg1Book,
    leg2Book,
    leg1TicketId: leg1Ticket != null && String(leg1Ticket).trim() ? String(leg1Ticket).trim() : null,
    leg2TicketId: leg2Ticket != null && String(leg2Ticket).trim() ? String(leg2Ticket).trim() : null,
    stepCount: Number.isSafeInteger(raw.step_count) ? raw.step_count : null,
    screenshotCount: Number.isSafeInteger(raw.screenshot_count) ? raw.screenshot_count : null,
    error: errorText,
    waterfall,
  };
}

function normalizeStepLeg(raw) {
  if (raw === 1 || raw === "1") return { leg: "LEG1", legLabel: "Leg 1" };
  if (raw === 2 || raw === "2") return { leg: "LEG2", legLabel: "Leg 2" };
  if (typeof raw === "string") {
    const clean = raw.trim().toUpperCase();
    if (clean === "LEG1" || clean === "LEG_1") return { leg: "LEG1", legLabel: "Leg 1" };
    if (clean === "LEG2" || clean === "LEG_2") return { leg: "LEG2", legLabel: "Leg 2" };
    if (clean === "STORNO") return { leg: "STORNO", legLabel: "Storno" };
  }
  return { leg: null, legLabel: null };
}

export function normalizeTimelineStep(raw, idx = 0, attemptId = "") {
  const s = raw && typeof raw === "object" ? raw : {};
  const seq = Number.isSafeInteger(s.step_seq) ? s.step_seq : idx + 1;
  const actionKey = String(s.action || s.step || "krok").trim();
  const actionLabel = ACTION_LABELS_SK[actionKey] || actionKey;
  const outcomeKey = String(s.outcome || (s.error || s.error_code ? "error" : "ok")).trim().toLowerCase();
  const outcomeMeta = OUTCOME_META[outcomeKey] || { label: s.outcome || "OK", tone: "" };

  const screenshots = [];
  const pushShot = (file, explicitUrl, kind, label) => {
    const url = buildScreenshotUrl(attemptId, file, explicitUrl);
    const cleanFile = typeof file === "string" && isSafeScreenshotFilename(file)
      ? file
      : (url ? url.split("/").pop() : null);
    if (url && cleanFile) {
      screenshots.push({ filename: cleanFile, url, kind, label });
    }
  };
  pushShot(s.before_screenshot, s.before_screenshot_url, "before", "Pred klikom");
  pushShot(s.marked_screenshot, s.marked_screenshot_url, "marked", "Klik (červený krúžok)");
  pushShot(s.after_screenshot, s.after_screenshot_url, "after", "Po kliku");

  const odds = formatOddsComparison(s.expected_odds, s.observed_odds);
  let stakeText = null;
  if (s.stake_eur != null && s.stake_eur !== "" && typeof s.stake_eur !== "boolean" && Number.isFinite(Number(s.stake_eur))) {
    stakeText = fmt.eur(Number(s.stake_eur));
  } else if (Number.isSafeInteger(s.stake_cents)) {
    stakeText = fmt.eur(s.stake_cents / 100);
  }
  const errorText = [s.error, s.error_code]
    .find((v) => typeof v === "string" && v.trim())?.trim() || null;
  const { leg, legLabel } = normalizeStepLeg(s.leg);

  return {
    seq,
    tsText: formatStepTime(s.ts_utc ?? s.ts ?? s.timestamp),
    elapsedMs: Number.isFinite(Number(s.elapsed_ms)) ? Math.round(Number(s.elapsed_ms)) : null,
    bookmaker: normalizeBookmakerSlug(s.bookmaker) || (s.bookmaker ? String(s.bookmaker) : null),
    leg,
    legLabel,
    state: s.state ? String(s.state) : null,
    actionKey,
    actionLabel,
    selector: typeof s.selector === "string" && s.selector.trim() ? s.selector.trim() : "–",
    domName: typeof s.dom_snapshot === "string" && /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.html$/.test(s.dom_snapshot)
      ? s.dom_snapshot : null,
    domOutline: typeof s.meta?.dom_outline === "string" && /^(?:<\/?(?:div|span|button|input|label|svg|use|section|header|ul|li|p|a)>){1,128}$/.test(s.meta.dom_outline)
      ? s.meta.dom_outline : null,
    elementText: typeof s.element_text === "string" && s.element_text.trim() ? s.element_text.trim() : null,
    clickText: formatClickCoords(s.click_xy),
    oddsText: odds.text,
    oddsDrifted: odds.drifted,
    stakeText,
    ticketId: s.ticket_id != null && String(s.ticket_id).trim() ? String(s.ticket_id).trim() : null,
    outcomeKey,
    outcomeLabel: outcomeMeta.label,
    outcomeTone: outcomeMeta.tone,
    error: errorText,
    screenshots,
  };
}

// ---------------------------------------------------------------------------------------------- kopírovanie do schránky

async function copyTextToClipboard(text) {
  try {
    if (globalThis.navigator?.clipboard && typeof globalThis.navigator.clipboard.writeText === "function") {
      await globalThis.navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* fallback nižšie */ }
  try {
    if (typeof document !== "undefined" && document.body && typeof document.createElement === "function") {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select?.();
      const ok = typeof document.execCommand === "function" ? document.execCommand("copy") : false;
      ta.remove?.();
      return Boolean(ok);
    }
  } catch { /* ignore */ }
  return false;
}

// ---------------------------------------------------------------------------------------------- hlavný kontrolér mikro-pilota

export function createPilotController({
  getAuthKey,
  fetchFn = null,
  onChange = null,
  onSynced = null,
  getOverview = () => null,
  diagnostics = false,
  onAuthRejected = null,
} = {}) {
  let gen = 0;
  let statusEpoch = 0;
  let statusAbortCtrl = null;
  let status = null;
  let statusError = null;
  let loading = false;
  let busyAction = null;
  let feedback = null; // { tone: "ok"|"warn"|"bad"|"info", text: string }

  let audits = [];
  let attemptStats = null;
  let attemptTotal = 0;
  const attemptFilter = { category: null, bookmaker: null, hours: 24 };
  let auditSeq = 0;
  let auditsLoading = false;
  let auditsError = null;

  // Aktívna VNC relácia pre prihlásenie (zo servera alebo po kliknutí na Prihlásiť)
  const vncActive = {}; // { [bookmaker]: { url, sshTunnelCmd, idleTimeoutSec, message } }
  const anyVncActive = () => Boolean(status?.vncActiveBookmaker) || Object.keys(vncActive).length > 0;
  const ownVncActive = (bk) => Boolean(vncActive[bk] || status?.sessions?.[bk]?.vncLoginActive);
  // Konflikt: cudzie VNC blokuje všetko, vlastné VNC povoľuje len dokončenie/zrušenie.
  const isSessionActionDisabled = (bk, action) => {
    if (statusError || busyAction) return true;
    if (ownVncActive(bk)) return action !== "login-stop";
    if (status?.sessions?.[bk]?.accessStopped || status?.sessionActionActive) return true;
    if (Object.keys(vncActive).some((k) => k !== bk) || (status?.vncActiveBookmaker && status.vncActiveBookmaker !== bk)) return true;
    return action === "login-stop";
  };
  const copiedTimers = {};
  const copiedFlag = {};
  let unverifiedTipOpen = false;
  let autoReloginTipOpen = false;

  // Modály & Lightbox
  let confirmModal = null; // { kind: "live-on"|"logout", bookmaker?, title, summary, note, confirmLabel, confirmCls }
  let detailModal = null; // { attemptId, summary, steps, extraScreenshots, timelineTruncated, loading, error }
  let detailSeq = 0;
  let lightbox = null; // { url, objectUrl, caption, zoomed }

  // Sledovanie všetkých blob: URL pre garantované URL.revokeObjectURL()
  const blobCache = new Map(); // requestUrl -> { state: "loading"|"ready"|"error", objectUrl: string|null }
  const thumbSlots = new Map(); // requestUrl -> Set<{ frame: Element, shot: object }>
  let overlayRoot = null;
  let overlaySlots = null; // { detail, confirm, lightbox }
  let escBound = false;

  function getFetch() {
    return fetchFn || globalThis.fetch;
  }

  function isUnlocked() {
    return typeof getAuthKey === "function" && Boolean(getAuthKey());
  }

  function notify() {
    if (!isUnlocked()) {
      removeOverlayRoot();
    }
    if (typeof onChange === "function") {
      try { onChange(); } catch { /* izolácia volajúceho */ }
    }
  }

  function revokeAllBlobs() {
    for (const entry of blobCache.values()) {
      if (entry?.objectUrl && typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
        try { URL.revokeObjectURL(entry.objectUrl); } catch { /* ignore */ }
      }
    }
    blobCache.clear();
  }

  function clearCopiedTimers() {
    for (const k of Object.keys(copiedTimers)) {
      clearTimeout(copiedTimers[k]);
      delete copiedTimers[k];
      delete copiedFlag[k];
    }
  }

  function bindEscListener() {
    if (escBound || typeof document === "undefined" || typeof document.addEventListener !== "function") return;
    escBound = true;
    document.addEventListener("keydown", onEscKey);
  }

  function unbindEscListener() {
    if (!escBound || typeof document === "undefined" || typeof document.removeEventListener !== "function") return;
    escBound = false;
    document.removeEventListener("keydown", onEscKey);
  }

  function onEscKey(e) {
    if (e.key !== "Escape") return;
    if (lightbox) {
      e.preventDefault?.();
      lightbox = null;
      syncOverlays({ detail: false, confirm: false, lightbox: true });
      return;
    }
    if (confirmModal) {
      e.preventDefault?.();
      confirmModal = null;
      syncOverlays({ detail: false, confirm: true, lightbox: false });
      return;
    }
    if (detailModal) {
      e.preventDefault?.();
      closeDetailModal();
    }
  }

  function removeOverlayRoot() {
    thumbSlots.clear();
    if (overlayRoot) {
      clear(overlayRoot);
      overlayRoot.parentNode?.removeChild?.(overlayRoot);
      overlayRoot = null;
    }
    overlaySlots = null;
    unbindEscListener();
  }

  function closeDetailModal() {
    detailSeq += 1;
    detailModal = null;
    lightbox = null;
    revokeAllBlobs();
    syncOverlays({ detail: true, confirm: false, lightbox: true });
  }

  function unmountOverlays() {
    detailSeq += 1;
    confirmModal = null;
    detailModal = null;
    lightbox = null;
    revokeAllBlobs();
    removeOverlayRoot();
  }

  function abortPendingStatusRefresh() {
    loading = false;
    if (statusAbortCtrl) {
      try { statusAbortCtrl.abort(); } catch { /* ignore */ }
      statusAbortCtrl = null;
    }
  }

  function wipe() {
    gen += 1;
    summarySeq++; summary = undefined; draft = null; activePanel = "accounts"; routes = editing = verifiedEdit = null; syncMessage = routeMessage = ''; maintenance = saving = false; policyMessage = '';
    statusEpoch += 1;
    detailSeq += 1;
    abortPendingStatusRefresh();
    status = null;
    statusError = null;
    loading = false;
    busyAction = null;
    feedback = null;
    audits = [];
    auditsLoading = false;
    auditsError = null;
    for (const k of Object.keys(vncActive)) delete vncActive[k];
    clearCopiedTimers();
    unverifiedTipOpen = false;
    autoReloginTipOpen = false;
    confirmModal = null;
    detailModal = null;
    lightbox = null;
    revokeAllBlobs();
    removeOverlayRoot();
  }

  async function pilotRequest(method, url, { body = undefined, accept = "application/json", binary = false, signal = undefined } = {}) {
    const localGen = gen;
    const key = typeof getAuthKey === "function" ? getAuthKey() : null;
    if (!key) {
      const err = new Error("Zamknuté");
      err.locked = true;
      throw err;
    }
    const headers = {
      Authorization: `Bearer ${key}`,
      Accept: accept,
    };
    const init = {
      method,
      cache: "no-store",
      redirect: "error",
      credentials: "omit",
      headers,
    };
    if (signal) init.signal = signal;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    const fn = getFetch();
    let res;
    try {
      res = await fn(url, init);
    } catch (err) {
      if (err?.name === "AbortError" || signal?.aborted) {
        const abortErr = new Error("Zrušené");
        abortErr.aborted = true;
        throw abortErr;
      }
      throw new Error("Spojenie so serverom zlyhalo.");
    }
    if (localGen !== gen || !isUnlocked()) {
      const err = new Error("Zamknuté");
      err.stale = true;
      throw err;
    }
    if (res.status === 401 || res.status === 403) {
      wipe();
      if (typeof onAuthRejected === "function") {
        try { onAuthRejected(res.status); } catch { /* ignore */ }
      }
      const err = new Error("Oprávnenie bolo odmietnuté.");
      err.status = res.status;
      throw err;
    }
    if (binary) {
      if (!res.ok) {
        const err = new Error(`HTTP ${res.status}`);
        err.status = res.status;
        throw err;
      }
      const blob = typeof res.blob === "function"
        ? await res.blob()
        : new Blob([await res.arrayBuffer()], { type: "image/png" });
      if (localGen !== gen || !isUnlocked()) {
        const err = new Error("Zamknuté");
        err.stale = true;
        throw err;
      }
      return blob;
    }
    let data = null;
    try {
      if (res && typeof res.json === "function") data = await res.json();
    } catch { /* ne-JSON odpoveď */ }
    if (localGen !== gen || !isUnlocked()) {
      const err = new Error("Zamknuté");
      err.stale = true;
      throw err;
    }
    if (!res.ok) {
      const msg = `Požiadavka zlyhala (HTTP ${res.status}).`;
      const err = new Error(msg);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function liveGate() {
    if (statusError) {
      return { allowed: false, reasonSk: "Pred aktiváciou obnov stav mikro-pilota.", blockers: ["stale_status"] };
    }
    return evaluateLiveToggleGate(status);
  }

  function invalidateStaleConfirmation() {
    if (confirmModal?.kind !== "live-on") return;
    const curPolicyId = status?.pilotPolicy?.id || PILOT_POLICY_LEGACY_V1;
    if (status?.liveEnabled || !liveGate().allowed || confirmModal.policyId !== curPolicyId || confirmModal.summary !== buildLiveConfirmSummary(status)) {
      confirmModal = null;
      syncOverlays({ detail: false, confirm: true, lightbox: false });
    }
  }

  function applyStatusPayload(raw) {
    const env = extractStatusEnvelope(raw);
    if (!env || !["off", "live", "dry_run", "halted"].includes(env.mode)) return false;
    status = normalizePilotStatus(env);
    statusError = null;
    invalidateStaleConfirmation();
    for (const bk of status.sessionBooks) {
      const sess = status.sessions[bk];
      if (sess?.vncLoginActive) {
        vncActive[bk] = {
          ...(vncActive[bk] || {}),
          ...(sess.vnc || resolveVncInfo(null)),
        };
      } else if (sess && !sess.vncLoginActive && vncActive[bk]) {
        delete vncActive[bk];
      }
    }
    return true;
  }

  async function refreshStatus({ silent = false, expectedEpoch = null } = {}) {
    if (!isUnlocked() || (expectedEpoch === null && busyAction)) return null;
    const localGen = gen;
    // AbortController je iba optimalizácia. Staršie GET môžu doručiť už
    // rozčítanú odpoveď aj po abort(); nepustíme ju cez novší GET ani POST.
    const reqEpoch = expectedEpoch ?? ++statusEpoch;
    let localAbort = null;
    if (expectedEpoch === null) {
      abortPendingStatusRefresh();
      if (typeof AbortController === "function") {
        localAbort = new AbortController();
        statusAbortCtrl = localAbort;
      }
    }
    if (!silent) {
      loading = true;
      notify();
    }
    try {
      const data = await pilotRequest("GET", PILOT_ENDPOINTS.status, { signal: localAbort?.signal });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return null;
      if (!applyStatusPayload(data)) throw new Error("Server nevrátil platný stav mikro-pilota.");
      return status;
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return null;
      statusError = err?.message || "Nepodarilo sa načítať stav mikro-pilota.";
      invalidateStaleConfirmation();
      return null;
    } finally {
      if (localAbort && statusAbortCtrl === localAbort) statusAbortCtrl = null;
      if (localGen === gen && reqEpoch === statusEpoch && isUnlocked()) {
        loading = false;
        notify();
      }
    }
  }

  async function refreshAudits({ silent = false } = {}) {
    if (!isUnlocked()) return [];
    const localGen = gen;
    const seq = ++auditSeq;
    if (!silent) {
      auditsLoading = true;
      auditsError = null;
      notify();
    }
    try {
      const data = await pilotRequest("GET", PILOT_ENDPOINTS.attemptsList(attemptFilter));
      if (localGen !== gen || seq !== auditSeq || !isUnlocked()) return [];
      const rawItems = Array.isArray(data)
        ? data
        : (Array.isArray(data?.items) ? data.items : data?.audits);
      if (!Array.isArray(rawItems)) throw new Error("Server nevrátil platnú históriu pokusov.");
      audits = rawItems.map(normalizeAuditSummary).filter(Boolean);
      attemptStats = normalizeAttemptStats(data?.summary);
      attemptTotal = Number.isSafeInteger(data?.total) ? data.total : audits.length;
      auditsError = null;
      return audits;
    } catch (err) {
      if (localGen !== gen || seq !== auditSeq || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return [];
      auditsError = err?.message || "Históriu pokusov sa nepodarilo načítať.";
      return [];
    } finally {
      if (localGen === gen && seq === auditSeq && isUnlocked()) {
        auditsLoading = false;
        notify();
      }
    }
  }

  async function load({ includeAudits = true } = {}) {
    if (!isUnlocked()) return;
    if (includeAudits) {
      const epoch = gen;
      await Promise.all([refreshStatus(), diagnostics && refreshAudits(), refreshSummary()]);
      if (epoch === gen && isUnlocked() && status?.livePolicy) await proxyAction();
    } else {
      await refreshStatus();
    }
  }

  function setAttemptFilter(patch) {
    Object.assign(attemptFilter, patch);
    refreshAudits();
  }

  function outcomeBadge(outcome) {
    return h("span", { class: "p-pl-cat", "data-cat": outcome.category },
      ico(outcome.icon, { size: 12 }), outcome.label);
  }

  function renderAttemptTools() {
    const s = attemptStats;
    const metric = (key, label, value, note, title) => h("div", { class: "p-pl-metric", "data-attempt-metric": key, "data-cat": key === "guard" ? "guard" : null, title },
      h("span", { class: "p-pl-metric-lbl" }, label),
      h("strong", { class: "p-pl-metric-val" }, value),
      h("span", { class: "p-pl-metric-note" }, note));
    const select = (key, label, options) => h("label", { class: "p-pl-filter" },
      h("span", label),
      h("select", {
        "data-attempt-filter": key,
        onchange: (e) => setAttemptFilter({ [key]: key === "hours" ? Number(e.target.value) : e.target.value || null }),
      }, ...options.map(([value, text]) =>
        h("option", { value: String(value ?? ""), selected: (attemptFilter[key] ?? "") === (value ?? "") }, text))));
    return h("div", { class: "p-pl-attempt-tools" },
      s
        ? h("div", { class: "p-pl-metrics" },
          metric("completion", "Celková úspešnosť", s.completion, `${s.completed} z ${s.total} pokusov`,
            "Dokončené pokusy zo všetkých ukončených"),
          metric("reliability", "Spoľahlivosť adaptérov", s.reliability, `${s.completed} z ${s.eligible} · dokončené a technické chyby`,
            "Dokončené / (dokončené + technické chyby). Nepočíta zmeny trhu, ochrany účtu a servera ani prístupové brány."),
          metric("guard", "Účet / ochrana", String(s.counts.guard), "nepočíta sa ako chyba adaptéra",
            "Pokusy zastavené pre účet, zostatok, CPU, pamäť alebo obsadený exec-broker"),
          h("div", { class: "p-pl-catbar", role: "group", "aria-label": "Filter podľa výsledku" },
            ...Object.entries(ATTEMPT_CATEGORIES).map(([cat, meta]) => h("button", {
              type: "button",
              class: "p-pl-cat is-filter",
              "data-cat": cat,
              "data-attempt-category": cat,
              "aria-pressed": String(attemptFilter.category === cat),
              onclick: () => setAttemptFilter({ category: attemptFilter.category === cat ? null : cat }),
            }, meta.label, h("b", String(s.counts[cat]))))))
        : null,
      h("div", { class: "p-pl-filters" },
        select("bookmaker", "Stávkovka", [[null, "Všetky"], ...(status?.sessionBooks || SESSION_BOOKS).map(bk => [bk, bookLabel(status, bk)])]),
        select("hours", "Obdobie", ATTEMPT_PERIODS)));
  }

  function renderAttemptRow(a) {
    const o = a.outcome;
    const leg = (n, book, time, ticket) => h("span", { class: `p-pl-leg ${o?.leg === n ? "is-failed" : ""}`.trim(), "data-attempt-leg": String(n) },
      h("b", `L${n}`),
      h("span", { class: "p-pl-leg-book" }, [WARM_BOOK_SHORT[book] || book, ticket].filter(Boolean).join(" · ")),
      h("span", { class: "p-pl-leg-time" }, time || "nemerané"));
    const where = o?.bookmaker ? `L${o.leg} ${WARM_BOOK_SHORT[o.bookmaker]}: ` : "";
    return h("button", {
      type: "button",
      class: "p-pl-audit-row",
      "data-pilot-audit-id": a.attemptId,
      "data-cat": o?.category || "",
      onclick: () => openAuditDetail(a),
    },
      h("div", { class: "p-pl-audit-main" },
        h("span", { class: "p-pl-audit-match" }, a.match),
        h("span", { class: "p-pl-audit-sub" }, [
          a.startedAtText, a.market,
          a.waterfall ? a.waterfall.browserModeMeta.shortSk : "",
          a.dryRun ? "" : "LIVE",
        ].filter(Boolean).join(" · "))),
      h("div", { class: "p-pl-audit-result" },
        o ? outcomeBadge(o) : h("span", { class: `pill ${a.statusTone}` }, a.statusLabel),
        o && o.category !== "success"
          ? h("span", { class: "p-pl-audit-reason", title: o.code }, `${where}${o.reason}`)
          : null),
      h("div", { class: "p-pl-audit-legs" }, leg(1, a.leg1Book, a.leg1Time, a.leg1TicketId), leg(2, a.leg2Book, a.leg2Time, a.leg2TicketId)),
      ico("right", { size: 15, cls: "p-pl-audit-chev" }));
  }

  // ---------------------------------------------------------------------------------------------- akcie relácií (Prihlásiť / Hotovo / Skontrolovať / Odhlásiť)

  function sessionBook(bookmaker) {
    return sessionBookId(bookmaker, status?.sessionBooks);
  }

  // Odpoveď bez vlastného verdiktu (session/status) nesmie vyzerať ako úspešná kontrola.
  function checkVerdict(bk, data, refreshedStatus) {
    const raw = data?.session ?? extractStatusEnvelope(data)?.sessions?.[bk];
    const mismatch = (data?.bookmaker != null && data.bookmaker !== bk)
      || (raw?.bookmaker != null && raw.bookmaker !== bk);
    let verdict = normalizeSessionEntry(bk, mismatch ? null : raw, null, status?.sessionBooks);
    // Po krátkej odpovedi musí prihlásenie potvrdiť aj aktuálny stav vrátane veku kontroly a blokácií.
    if (verdict.loggedIn && refreshedStatus !== undefined) {
      verdict = refreshedStatus?.sessions?.[bk] ?? normalizeSessionEntry(bk, null, null, status?.sessionBooks);
    }
    if (status?.sessions) status.sessions[bk] = verdict;
    return verdict;
  }

  async function startLogin(bookmaker) {
    const bk = sessionBook(bookmaker);
    if (!bk || !isUnlocked()) return;
    if (isSessionActionDisabled(bk, "login-start")) {
      feedback = { tone: "warn", text: "Najprv dokonči aktívne VNC prihlásenie alebo počkaj na prebiehajúcu akciu." };
      notify();
      return;
    }
    const localGen = gen;
    const reqEpoch = ++statusEpoch;
    abortPendingStatusRefresh();
    const actionKey = `session:${bk}`;
    busyAction = actionKey;
    feedback = null;
    notify();
    try {
      const data = await pilotRequest("POST", PILOT_ENDPOINTS.sessionLoginStart(bk), { body: {} });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      const vncInfo = resolveVncInfo(data);
      applyStatusPayload(data);
      vncActive[bk] = vncInfo;
      feedback = {
        tone: "info",
        text: `VNC pre ${bk} je pripravené na serveri. Pripoj sa podľa pokynov na karte účtu.`,
      };
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      feedback = { tone: "bad", text: `Spustenie VNC prihlásenia pre ${bk} zlyhalo: ${err?.message || "chyba"}` };
    } finally {
      if (localGen === gen && isUnlocked()) {
        if (busyAction === actionKey) busyAction = null;
        if (reqEpoch === statusEpoch) notify();
      }
    }
  }

  function unverifiedVncStop(bk, reply, wasStopped) {
    return checkVerdict(bk, { session: {
      status: "needs_attention", auto_login_hold: true,
      access_stopped: Boolean(wasStopped || reply.session?.access_stopped || status?.sessions?.[bk]?.accessStopped),
    } });
  }

  async function finishLoginAndCheck(bookmaker) {
    const bk = sessionBook(bookmaker);
    if (!bk || !isUnlocked()) return;
    if (isSessionActionDisabled(bk, "login-stop")) return;
    const wasStopped = status?.sessions?.[bk]?.accessStopped;
    const restricted = wasStopped || status?.sessionActionActive;
    const localGen = gen;
    const reqEpoch = ++statusEpoch;
    abortPendingStatusRefresh();
    const actionKey = `session:${bk}`;
    busyAction = actionKey;
    feedback = null;
    notify();
    try {
      const stopRes = await pilotRequest("POST", PILOT_ENDPOINTS.sessionLoginStop(bk), { body: {} });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      delete vncActive[bk];
      applyStatusPayload(stopRes);

      // Only a legacy response without the field can require a second request.
      const legacyCheck = !("check_completed" in stopRes) && !restricted
        && !stopRes.session?.access_stopped && !status?.sessions?.[bk]?.accessStopped && !status?.sessionActionActive;
      const checkRes = legacyCheck
        ? await pilotRequest("POST", PILOT_ENDPOINTS.sessionCheck(bk), { body: {} }) : stopRes;
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      let refreshedStatus;
      if (!applyStatusPayload(checkRes)) {
        const current = await refreshStatus({ silent: true, expectedEpoch: reqEpoch });
        if (checkRes === stopRes) refreshedStatus = current;
      }
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      const sess = wasStopped || (!legacyCheck && stopRes.check_completed !== true)
        ? unverifiedVncStop(bk, stopRes, wasStopped)
        : checkVerdict(bk, checkRes, refreshedStatus);
      feedback = statusError || sess.state === "inconclusive"
        ? { tone: "warn", text: `Reláciu ${bk} sa po ukončení VNC nepodarilo overiť — neoverené ≠ prihlásené.` }
        : sess.loggedIn
        ? { tone: "ok", text: `VNC zastavené · ${bk}: ${sess.labelSk}.` }
        : { tone: "warn", text: `VNC zastavené · ${bk}: ${sess.labelSk}${sess.reasonLabelSk ? ` (${sess.reasonLabelSk})` : ""}.` };
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      feedback = { tone: "bad", text: `Dokončenie prihlásenia ${bk} zlyhalo: ${err?.message || "chyba"}` };
    } finally {
      if (localGen === gen && isUnlocked()) {
        if (busyAction === actionKey) busyAction = null;
        if (reqEpoch === statusEpoch) notify();
      }
    }
  }

  async function cancelVnc(bookmaker) {
    const bk = sessionBook(bookmaker);
    if (!bk || !isUnlocked()) return;
    if (isSessionActionDisabled(bk, "login-stop")) return;
    const wasStopped = status?.sessions?.[bk]?.accessStopped;
    const localGen = gen;
    const reqEpoch = ++statusEpoch;
    abortPendingStatusRefresh();
    const actionKey = `session:${bk}`;
    busyAction = actionKey;
    notify();
    try {
      const stopRes = await pilotRequest("POST", PILOT_ENDPOINTS.sessionLoginStop(bk), { body: {} });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      delete vncActive[bk];
      if (!applyStatusPayload(stopRes)) {
        await refreshStatus({ silent: true, expectedEpoch: reqEpoch });
      }
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      if (!vncActive[bk] && (wasStopped || stopRes.check_completed === false || stopRes.session?.access_stopped)) {
        unverifiedVncStop(bk, stopRes, wasStopped);
      }
      feedback = statusError || vncActive[bk]
        ? { tone: "warn", text: `Ukončenie VNC pre ${bk} nie je potvrdené. Obnov stav.` }
        : { tone: "info", text: `VNC prihlásenie pre ${bk} bolo zastavené.` };
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      feedback = { tone: "bad", text: `Zastavenie VNC pre ${bk} zlyhalo: ${err?.message || "chyba"}` };
    } finally {
      if (localGen === gen && isUnlocked()) {
        if (busyAction === actionKey) busyAction = null;
        if (reqEpoch === statusEpoch) notify();
      }
    }
  }

  async function checkSession(bookmaker) {
    const bk = sessionBook(bookmaker);
    if (!bk || !isUnlocked()) return;
    if (isSessionActionDisabled(bk, "check")) {
      feedback = { tone: "warn", text: "Kontrola je blokovaná, kým beží VNC alebo iná akcia. Neoverené ≠ prihlásené." };
      notify();
      return;
    }
    const localGen = gen;
    const reqEpoch = ++statusEpoch;
    abortPendingStatusRefresh();
    const actionKey = `session:${bk}`;
    busyAction = actionKey;
    feedback = null;
    notify();
    try {
      const data = await pilotRequest("POST", PILOT_ENDPOINTS.sessionCheck(bk), { body: {} });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      if (!applyStatusPayload(data)) {
        await refreshStatus({ silent: true, expectedEpoch: reqEpoch });
      }
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      const sess = checkVerdict(bk, data);
      feedback = statusError || sess.state === "inconclusive"
        ? { tone: "warn", text: `Reláciu ${bk} sa nepodarilo overiť — neoverené ≠ prihlásené.` }
        : {
        tone: sess.loggedIn ? "ok" : "warn",
        text: `Kontrola ${bk}: ${sess.labelSk}${sess.reasonLabelSk ? ` (${sess.reasonLabelSk})` : ""}.`,
      };
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      feedback = { tone: "bad", text: `Kontrola ${bk} zlyhala: ${err?.message || "chyba"}` };
    } finally {
      if (localGen === gen && isUnlocked()) {
        if (busyAction === actionKey) busyAction = null;
        if (reqEpoch === statusEpoch) notify();
      }
    }
  }

  function requestLogout(bookmaker) {
    const bk = sessionBook(bookmaker);
    if (!bk || !isUnlocked()) return;
    if (isSessionActionDisabled(bk, "logout")) {
      feedback = { tone: "warn", text: "Odhlásenie je blokované, kým beží VNC alebo iná akcia." };
      notify();
      return;
    }
    confirmModal = {
      kind: "logout",
      bookmaker: bk,
      title: `Odhlásiť účet ${bk}?`,
      summary: PILOT_BOOKS.includes(bk)
        ? `Vymaže uložené session cookies pre ${bk} na proxmox2 a prepne mikro-pilot na OFF.`
        : `Vymaže uložené session cookies pre ${bk}.`,
      note: PILOT_BOOKS.includes(bk)
        ? "Po odhlásení nebude mikro-pilot aktívny, kým sa znova neprihlásiš cez VNC."
        : "Po odhlásení táto relácia nebude aktívna, kým sa znova neprihlásiš cez VNC.",
      confirmLabel: `Odhlásiť ${bk}`,
      confirmCls: "danger",
    };
    syncOverlays({ detail: false, confirm: true, lightbox: false });
  }

  function requestSessionRecovery(startedAt) {
    if (!isUnlocked() || busyAction || statusError || !status?.sessionActionActive) return;
    confirmModal = {
      kind: "recover-session", startedAt, title: "Uvoľniť prerušenú akciu?",
      summary: "Potvrď, že ručná akcia už nebeží. Spustená: " + formatPilotTimestamp(startedAt, { seconds: true }),
      note: "Pilot zostane vypnutý. STOP aj blokovanie prihlásenia ostanú v platnosti.",
      confirmLabel: "Uvoľniť akciu", confirmCls: "danger",
    };
    syncOverlays({ detail: false, confirm: true, lightbox: false });
  }

  async function recoverSession(startedAt) {
    confirmModal = null;
    syncOverlays({ detail: false, confirm: true, lightbox: false });
    if (!isUnlocked() || busyAction || statusError || !status?.sessionActionActive ||
        status.sessionActionStartedAt !== startedAt) return;
    const localGen = gen;
    const epoch = ++statusEpoch;
    abortPendingStatusRefresh();
    busyAction = "recover-session";
    notify();
    try {
      const res = await pilotRequest("POST", PILOT_ENDPOINTS.recoverSession, {
        body: { expected_started_at: startedAt, operator_confirmed: true },
      });
      if (localGen !== gen || epoch !== statusEpoch || !isUnlocked()) return;
      const refreshed = res.ok === true && (applyStatusPayload(res)
        || await refreshStatus({ silent: true, expectedEpoch: epoch }));
      if (localGen !== gen || epoch !== statusEpoch || !isUnlocked()) return;
      feedback = refreshed && !status.sessionActionActive
        ? { tone: "ok", text: "Akcia je uvoľnená. Skontroluj stav relácie." }
        : { tone: "warn", text: "Uvoľnenie sa nepotvrdilo. Obnov stav." };
    } catch {
      if (localGen === gen && epoch === statusEpoch && isUnlocked()) {
        feedback = { tone: "warn", text: "Akciu sa nepodarilo uvoľniť. Skontroluj, či ešte beží." };
      }
    } finally {
      if (localGen === gen && busyAction === "recover-session") {
        busyAction = null;
        notify();
      }
    }
  }

  async function executeLogout(bookmaker) {
    const bk = sessionBook(bookmaker);
    if (!bk || !isUnlocked()) return;
    const localGen = gen;
    const reqEpoch = ++statusEpoch;
    abortPendingStatusRefresh();
    const actionKey = `session:${bk}`;
    confirmModal = null;
    syncOverlays({ detail: false, confirm: true, lightbox: false });
    busyAction = actionKey;
    feedback = null;
    notify();
    try {
      const data = await pilotRequest("POST", PILOT_ENDPOINTS.sessionLogout(bk), { body: {} });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      delete vncActive[bk];
      if (!applyStatusPayload(data)) {
        await refreshStatus({ silent: true, expectedEpoch: reqEpoch });
      }
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      feedback = statusError || status?.sessions?.[bk]?.loggedIn || (PILOT_BOOKS.includes(bk) && status?.liveEnabled)
        ? { tone: "warn", text: `Odhlásenie ${bk} nie je potvrdené. Obnov stav.` }
        : { tone: "ok", text: PILOT_BOOKS.includes(bk)
          ? `Účet ${bk} bol odhlásený, cookies vymazané a mikro-pilot je OFF.`
          : `Účet ${bk} bol odhlásený a cookies vymazané.` };
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      feedback = { tone: "bad", text: `Odhlásenie ${bk} zlyhalo: ${err?.message || "chyba"}` };
    } finally {
      if (localGen === gen && isUnlocked()) {
        if (busyAction === actionKey) busyAction = null;
        if (reqEpoch === statusEpoch) notify();
      }
    }
  }

  // ---------------------------------------------------------------------------------------------- ovládanie mikro-pilota (ON/OFF, halt ack, unverified, EMERGENCY STOP)

  function handleDryRunToggleClick() {
    if (!isUnlocked() || busyAction || !status || statusError) return;
    if (status.mode?.isHalted) {
      feedback = { tone: "warn", text: BLOCKER_LABELS_SK.halted };
      notify();
      return;
    }
    if (status.dryRun) {
      updatePilotConfig({ dry_run: false }, "Testovací režim (DRY-RUN) bol vypnutý.", "dryrun-toggle");
      return;
    }
    updatePilotConfig(
      { dry_run: true, live_enabled: false },
      "Testovací režim (DRY-RUN) zapnutý — 0 € riziko, zastaví sa 1 mm pred podaním.",
      "dryrun-toggle",
    );
  }

  function handleLiveToggleClick() {
    if (!isUnlocked() || busyAction || !status) return;
    if (status.liveEnabled) {
      updatePilotConfig({ live_enabled: false }, "Živý mikro-pilot bol prepnutý na OFF.", "live-toggle");
      return;
    }
    const gate = liveGate();
    if (!gate.allowed) {
      feedback = { tone: "warn", text: gate.reasonSk };
      notify();
      return;
    }
    const isV2 = Boolean(status.pilotPolicy?.isV2);
    confirmModal = {
      kind: "live-on",
      policyId: status.pilotPolicy?.id || PILOT_POLICY_LEGACY_V1,
      title: "Aktivovať živý mikro-pilot?",
      summary: buildLiveConfirmSummary(status),
      note: isV2
        ? `Aktiváciou povolíš automatické podávanie schválených 2-nohových arbitráží v rámci zobrazených limitov. ${PILOT_POLICY_V2_RISK_NOTE_SK} Kedykoľvek ho zastavíš jedným klikom na NÚDZOVÝ STOP.`
        : "Aktiváciou povolíš automatické podávanie schválených 2-nohových arbitráží v rámci zobrazených limitov. Kedykoľvek ho zastavíš jedným klikom na NÚDZOVÝ STOP.",
      confirmLabel: "Aktivovať živý pilot (ON)",
      confirmCls: "primary",
    };
    syncOverlays({ detail: false, confirm: true, lightbox: false });
  }

  async function updatePilotConfig(patch, okMessage, actionKey = "config") {
    if (!isUnlocked() || busyAction) return;
    if ((!status || statusError) && !(actionKey === "live-toggle" && patch.live_enabled === false)) return;
    const prevMode = status?.mode?.code;
    const prevLive = Boolean(status?.liveEnabled);
    const prevPolicyId = status?.pilotPolicy?.id;
    const localGen = gen;
    const reqEpoch = ++statusEpoch;
    abortPendingStatusRefresh();
    confirmModal = null;
    syncOverlays({ detail: false, confirm: true, lightbox: false });
    busyAction = actionKey;
    feedback = null;
    notify();
    try {
      const data = await pilotRequest("POST", PILOT_ENDPOINTS.config, { body: patch });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      if (!applyStatusPayload(data)) {
        await refreshStatus({ silent: true, expectedEpoch: reqEpoch });
      }
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      const policyModeOk = actionKey !== "pilot-policy"
        || (!status?.liveEnabled && !prevLive && status?.mode?.code === prevMode);
      if (actionKey === "pilot-policy" && !statusError && status?.pilotPolicy?.id !== prevPolicyId) {
        draft = null;
        policyMessage = "";
      }
      feedback = deriveConfigFeedback(patch, okMessage, status, statusError || !policyModeOk);
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      feedback = actionKey === "pilot-policy" && err?.status === 409
        ? { tone: "warn", text: "Zmena politiky pilota nie je teraz povolená (LIVE musí byť vypnutý a automat voľný)." }
        : { tone: "bad", text: `Zmena nastavenia zlyhala: ${err?.message || "chyba"}` };
    } finally {
      if (localGen === gen && isUnlocked()) {
        if (busyAction === actionKey) busyAction = null;
        if (reqEpoch === statusEpoch) notify();
      }
    }
  }

  async function triggerEmergencyStop() {
    if (!isUnlocked() || busyAction === "emergency-stop") return;
    const localGen = gen;
    const reqEpoch = ++statusEpoch;
    abortPendingStatusRefresh();
    confirmModal = null;
    syncOverlays({ detail: false, confirm: true, lightbox: false });
    busyAction = "emergency-stop";
    feedback = null;
    notify();
    try {
      const data = await pilotRequest("POST", PILOT_ENDPOINTS.emergencyStop, { body: {} });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      if (!applyStatusPayload(data)) {
        await refreshStatus({ silent: true, expectedEpoch: reqEpoch });
      }
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      feedback = { tone: "bad", text: !statusError && status?.mode?.isHalted
        ? "NÚDZOVÝ STOP aktivovaný — mikro-pilot je okamžite vypnutý."
        : "NÚDZOVÝ STOP nebol potvrdený. Ihneď over stav mikro-pilota." };
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      statusError = "Stav po núdzovom zastavení nie je overený.";
      feedback = { tone: "bad", text: `NÚDZOVÝ STOP nebol potvrdený: ${err?.message || "chyba siete"}` };
    } finally {
      if (localGen === gen && isUnlocked()) {
        if (busyAction === "emergency-stop") busyAction = null;
        if (reqEpoch === statusEpoch) notify();
      }
    }
  }

  async function acknowledgeHalt() {
    // v1 kontrakt: acknowledge_halt sa NIKDY nesmie posielať spolu s live_enabled: true.
    await updatePilotConfig(
      { acknowledge_halt: true },
      "Zastavenie bezpečnostným spínačom bolo potvrdené. Mikro-pilot zostáva vo VYPNUTOM stave.",
      "ack-halt",
    );
  }

  async function toggleAllowUnverified(nextVal) {
    await updatePilotConfig(
      { allow_unverified_pilot: Boolean(nextVal) },
      nextVal
        ? "Povolené neoverené páry (Fortuna × Niké). Páry INCOMPATIBLE zostávajú natrvalo zablokované."
        : "Povolenie neoverených párov (Fortuna × Niké) bolo vypnuté.",
      "unverified",
    );
  }

  async function toggleAutoKeepalive(nextVal) {
    await updatePilotConfig(
      { auto_keepalive_enabled: Boolean(nextVal) },
      nextVal
        ? "Automatické udržiavanie relácií (keep-alive) bolo zapnuté."
        : "Automatické udržiavanie relácií (keep-alive) bolo vypnuté.",
      "auto-keepalive",
    );
  }

  async function toggleAutoRelogin(nextVal) {
    await updatePilotConfig(
      { auto_relogin_enabled: Boolean(nextVal) },
      nextVal
        ? "Auto-relogin (Chrome autofill) bol zapnutý — max 1 pokus pri odhlásení, bez ukladania hesiel."
        : "Auto-relogin (Chrome autofill) bol vypnutý.",
      "auto-relogin",
    );
  }

  async function toggleActiveHours(nextVal) {
    await updatePilotConfig(
      { active_hours_enabled: Boolean(nextVal) },
      nextVal
        ? "Aktívne hodiny (08:00–~00:00) boli zapnuté. Rozbehnutý pokus sa vždy bezpečne dokončí."
        : "Aktívne hodiny boli vypnuté (povolený režim 24/7).",
      "active-hours",
    );
  }

  async function selectPilotPolicy(targetPolicyId) {
    if (!isUnlocked() || busyAction || !status || statusError) return;
    const gate = evaluatePolicySwitchGate(status, targetPolicyId);
    if (!gate.allowed) {
      if (!gate.alreadyActive && gate.reasonSk) {
        feedback = { tone: "warn", text: gate.reasonSk };
        notify();
      }
      return;
    }
    await updatePilotConfig(
      { pilot_policy: targetPolicyId },
      targetPolicyId === PILOT_POLICY_V2
        ? "Politika pilota bola prepnutá na Pilot v2. Režim pilota sa nezmenil."
        : "Politika pilota bola prepnutá na Legacy mikro v1. Režim pilota sa nezmenil.",
      "pilot-policy",
    );
  }

  async function triggerSessionsKeepalive(bookmaker = null) {
    const bk = bookmaker ? sessionBook(bookmaker) : null;
    if ((bookmaker && !bk) || !isUnlocked() || busyAction) return;
    const localGen = gen;
    const reqEpoch = ++statusEpoch;
    abortPendingStatusRefresh();
    const actionKey = bk ? `keepalive:${bk}` : "sessions-keepalive";
    busyAction = actionKey;
    feedback = null;
    notify();
    try {
      const body = bk ? { bookmaker: bk } : {};
      const data = await pilotRequest("POST", PILOT_ENDPOINTS.sessionsKeepalive, { body });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      if (!applyStatusPayload(data)) {
        await refreshStatus({ silent: true, expectedEpoch: reqEpoch });
      }
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      feedback = buildKeepaliveFeedback(data, bk);
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      const errCode = err?.data?.error;
      if (err?.status === 409 && errCode === "execution_in_progress") {
        feedback = { tone: "warn", text: "Prebieha pokus mikro-pilota — keep-alive relácií bol odložený." };
      } else if (err?.status === 409 && errCode === "vnc_session_active") {
        feedback = { tone: "warn", text: "Prebieha VNC prihlásenie — najprv ho dokonči alebo zruš." };
      } else {
        feedback = { tone: "bad", text: `Obnovenie relácií zlyhalo: ${err?.message || "chyba"}` };
      }
    } finally {
      if (localGen === gen && isUnlocked()) {
        if (busyAction === actionKey) busyAction = null;
        if (reqEpoch === statusEpoch) notify();
      }
    }
  }

  // ---------------------------------------------------------------------------------------------- Forensic Debug Viewer + autentifikované PNG snímky

  function screenshotDecodeError(reqUrl, objectUrl) {
    // Chyba dekódovania prichádza po HTTP 200. Starý obrázok nesmie
    // zrušiť novú snímku s rovnakou cestou ani druhý raz uvoľniť blob.
    if (!objectUrl || blobCache.get(reqUrl)?.objectUrl !== objectUrl) return;
    blobCache.set(reqUrl, { state: "error", objectUrl: null });
    try { URL.revokeObjectURL(objectUrl); } catch { /* ignore */ }
    patchScreenshotSlots(reqUrl);
  }

  function renderThumbFrameContent(entry, shot) {
    if (entry?.state === "ready" && entry.objectUrl) {
      return h("img", {
        class: "p-pl-thumb-img",
        src: entry.objectUrl,
        onerror: () => screenshotDecodeError(shot.url, entry.objectUrl),
        alt: `${shot.label} · ${shot.filename}`,
      });
    }
    return h("span", { class: "muted", style: { fontSize: "11px" } },
      entry?.state === "error" ? "Nedostupné" : "Načítavam…");
  }

  function patchScreenshotSlots(reqUrl) {
    const entry = blobCache.get(reqUrl) || null;
    const slots = thumbSlots.get(reqUrl);
    if (slots) {
      for (const { frame, shot } of slots) {
        render(frame, renderThumbFrameContent(entry, shot));
      }
    }
    if (lightbox && lightbox.url === reqUrl) {
      lightbox.objectUrl = entry?.objectUrl || null;
      lightbox.error = entry?.state === "error";
      syncOverlays({ detail: false, confirm: false, lightbox: true });
    }
  }

  function ensureScreenshotLoaded(reqUrl, attemptId, expectedDetailSeq = detailSeq) {
    const safeUrl = validateScreenshotUrl(reqUrl);
    if (!safeUrl) return null;
    const existing = blobCache.get(safeUrl);
    if (existing) return existing;
    const entry = { state: "loading", objectUrl: null };
    blobCache.set(safeUrl, entry);

    const localGen = gen;
    pilotRequest("GET", safeUrl, { accept: "image/png", binary: true })
      .then((blob) => {
        if (localGen !== gen || expectedDetailSeq !== detailSeq || !isUnlocked() || !detailModal || detailModal.attemptId !== attemptId) {
          return;
        }
        const objectUrl = typeof URL !== "undefined" && typeof URL.createObjectURL === "function"
          ? URL.createObjectURL(blob)
          : null;
        blobCache.set(safeUrl, { state: objectUrl ? "ready" : "error", objectUrl });
        patchScreenshotSlots(safeUrl);
      })
      .catch((err) => {
        if (localGen !== gen || expectedDetailSeq !== detailSeq || err?.stale || err?.locked) return;
        blobCache.set(safeUrl, { state: "error", objectUrl: null });
        patchScreenshotSlots(safeUrl);
      });
    return entry;
  }

  async function openAuditDetail(attemptSummary) {
    if (!isUnlocked() || !attemptSummary?.attemptId || !isSafeAttemptId(attemptSummary.attemptId)) return;
    const localGen = gen;
    const localDetailSeq = ++detailSeq;
    revokeAllBlobs();
    lightbox = null;
    detailModal = {
      attemptId: attemptSummary.attemptId,
      summary: attemptSummary,
      waterfall: attemptSummary.waterfall || null,
      steps: [],
      extraScreenshots: [],
      timelineTruncated: false,
      loading: true,
      error: null,
    };
    syncOverlays({ detail: true, confirm: false, lightbox: true });
    try {
      const data = await pilotRequest("GET", PILOT_ENDPOINTS.auditDetail(attemptSummary.attemptId));
      if (localGen !== gen || localDetailSeq !== detailSeq || !isUnlocked() || !detailModal) return;
      const summarySrc = (data?.summary && typeof data.summary === "object")
        ? data.summary
        : (data?.attempt && typeof data.attempt === "object" ? data.attempt : data);
      const rawWaterfall = summarySrc?.latency_waterfall
        ?? data?.latency_waterfall
        ?? data?.attempt?.latency_waterfall
        ?? null;
      const mergedSummary = normalizeAuditSummary({
        ...attemptSummary,
        ...summarySrc,
        ...(rawWaterfall ? { latency_waterfall: rawWaterfall } : {}),
        attempt_id: data?.attempt_id || summarySrc?.attempt_id || attemptSummary.attemptId,
      }) || attemptSummary;
      const waterfall = normalizeLatencyWaterfall(rawWaterfall) || mergedSummary.waterfall || attemptSummary.waterfall || null;
      const rawSteps = Array.isArray(data?.timeline)
        ? data.timeline
        : (Array.isArray(data?.steps) ? data.steps : []);
      const steps = rawSteps.map((st, idx) => normalizeTimelineStep(st, idx, attemptSummary.attemptId));

      const seenFiles = new Set();
      for (const st of steps) {
        for (const sh of st.screenshots) seenFiles.add(sh.filename);
      }
      const extraScreenshots = [];
      const rawShots = Array.isArray(data?.screenshots) ? data.screenshots : [];
      for (const sh of rawShots) {
        const fname = typeof sh === "string" ? sh : (sh?.filename || sh?.file || sh?.name);
        const explicitUrl = typeof sh === "object" && sh ? (sh.url || sh.screenshot_url || null) : null;
        const url = buildScreenshotUrl(attemptSummary.attemptId, fname, explicitUrl);
        const cleanFile = typeof fname === "string" && isSafeScreenshotFilename(fname)
          ? fname
          : (url ? url.split("/").pop() : null);
        if (url && cleanFile && !seenFiles.has(cleanFile)) {
          seenFiles.add(cleanFile);
          extraScreenshots.push({
            filename: cleanFile,
            url,
            kind: cleanFile.includes("_marked") ? "marked" : cleanFile.includes("_before") ? "before" : "after",
            label: typeof sh === "object" && sh?.label ? String(sh.label) : cleanFile,
          });
        }
      }
      detailModal = {
        attemptId: attemptSummary.attemptId,
        summary: mergedSummary,
        waterfall,
        steps,
        extraScreenshots,
        timelineTruncated: Boolean(data?.timeline_truncated),
        loading: false,
        error: null,
      };
      syncOverlays({ detail: true, confirm: false, lightbox: false });
      for (const st of steps) {
        for (const sh of st.screenshots) ensureScreenshotLoaded(sh.url, attemptSummary.attemptId, localDetailSeq);
      }
      for (const sh of extraScreenshots) ensureScreenshotLoaded(sh.url, attemptSummary.attemptId, localDetailSeq);
    } catch (err) {
      if (localGen !== gen || localDetailSeq !== detailSeq || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      if (detailModal && detailModal.attemptId === attemptSummary.attemptId) {
        detailModal = {
          ...detailModal,
          loading: false,
          error: err?.message || "Detail pokusu sa nepodarilo načítať.",
        };
        syncOverlays({ detail: true, confirm: false, lightbox: false });
      }
    }
  }

  function openLightbox(attemptId, shot, stepCaption = "") {
    const reqUrl = validateScreenshotUrl(shot?.url) || buildScreenshotUrl(attemptId, shot?.filename);
    if (!reqUrl) return;
    const entry = ensureScreenshotLoaded(reqUrl, attemptId);
    lightbox = {
      url: reqUrl,
      objectUrl: entry?.objectUrl || null,
      error: entry?.state === "error",
      caption: [stepCaption, shot.label, shot.filename].filter(Boolean).join(" · "),
      zoomed: false,
    };
    syncOverlays({ detail: false, confirm: false, lightbox: true });
  }

  // ---------------------------------------------------------------------------------------------- vykreslenie prekryvných okien (modály + lightbox)

  function renderConfirmModalNode() {
    if (!confirmModal) return null;
    const cfg = confirmModal;
    const onConfirm = () => {
      if (cfg !== confirmModal) return;
      if (cfg.kind === "live-on") {
        invalidateStaleConfirmation();
        if (cfg !== confirmModal) return;
        updatePilotConfig({ live_enabled: true }, "Živý mikro-pilot je AKTÍVNY.", "live-toggle");
      } else if (cfg.kind === "logout" && cfg.bookmaker) {
        executeLogout(cfg.bookmaker);
      } else if (cfg.kind === "recover-session") {
        recoverSession(cfg.startedAt);
      }
    };
    const onCancel = () => {
      confirmModal = null;
      syncOverlays({ detail: false, confirm: true, lightbox: false });
    };
    return h("div", {
      class: "p-pl-modal-back",
      "data-pilot-modal": cfg.kind === "recover-session" ? cfg.kind : cfg.kind === "live-on" ? "confirm-live" : "confirm-logout",
      onmousedown: (e) => { if (e.target === e.currentTarget) onCancel(); },
    },
      h("div", {
        class: "p-pl-modal",
        role: "dialog",
        "aria-modal": "true",
        "aria-label": cfg.title,
      },
        h("div", { class: "p-pl-modal-head" },
          h("h3", cfg.title),
          h("button", {
            type: "button",
            class: "icon-btn",
            "aria-label": "Zavrieť",
            onclick: onCancel,
          }, ico("x", { size: 17 }))),
        h("div", { class: "p-pl-modal-body" },
          h("div", { class: "p-pl-confirm-summary" }, cfg.summary),
          cfg.note ? h("p", { class: "p-pl-confirm-note" }, cfg.note) : null),
        h("div", { class: "p-pl-modal-foot" },
          btn("Zrušiť", { cls: "ghost", onClick: onCancel }),
          btn(cfg.confirmLabel, {
            cls: cfg.confirmCls || "primary",
            icon: cfg.kind === "live-on" ? "shield" : "lock",
            onClick: onConfirm,
          }))));
  }

  function renderScreenshotStrip(attemptId, shots, stepCaption = "") {
    if (!shots || !shots.length) return null;
    return h("div", { class: "p-pl-thumbs" },
      ...shots.map((shot) => {
        const entry = shot.url ? ensureScreenshotLoaded(shot.url, attemptId) : null;
        const frame = h("span", { class: "p-pl-thumb-frame", "data-pilot-thumb-frame": "true" },
          renderThumbFrameContent(entry, shot));
        if (shot.url) {
          let set = thumbSlots.get(shot.url);
          if (!set) {
            set = new Set();
            thumbSlots.set(shot.url, set);
          }
          set.add({ frame, shot });
        }
        return h("button", {
          type: "button",
          class: "p-pl-thumb-btn",
          "data-pilot-thumb": shot.filename,
          "aria-label": `Zväčšiť snímku ${shot.label} (${shot.filename})`,
          onclick: () => openLightbox(attemptId, shot, stepCaption),
        },
          frame,
          h("span", { class: `p-pl-thumb-cap ${shot.kind === "marked" ? "is-marked" : ""}`.trim() }, shot.label));
      }));
  }

  function renderLatencyWaterfall(wf) {
    if (!wf) {
      return h("div", {
        class: "p-pl-wf-legacy",
        "data-pilot-waterfall": "unavailable",
      },
        ico("clock", { size: 14 }),
        h("span", "Časový vodopád latencie nie je dostupný (starší pokus pred R24)."));
    }

    const psiText = formatCpuPsiLabel(wf.peakCpuPsiAvg10);
    const memText = formatMibLabel(wf.peakMemMib);
    const resourceParts = [
      psiText ? `Peak CPU PSI ${psiText}` : null,
      memText ? `RAM ${memText}` : null,
    ].filter(Boolean);

    const maxAgeMs = Math.max(wf.leg1AgeAtDetectionMs ?? 0, wf.leg2AgeAtDetectionMs ?? 0, 1);
    const ageWidthPct = (ms) => {
      if (ms == null || ms <= 0) return 0;
      return Math.max(6, Math.min(100, Math.round((ms / maxAgeMs) * 100)));
    };

    const maxLegWallMs = Math.max(
      wf.parallelPrepWallMs ?? 0,
      ...wf.legs.map((l) => l.effectivePrepMs ?? 0),
      1,
    );

    const renderMilestoneRow = ({ rowKey, label, tsText, durationText, barPct = null, barCls = "" }) => h("div", {
      class: "p-pl-wf-mrow",
      "data-waterfall-row": rowKey,
    },
      h("div", { class: "p-pl-wf-mhead" },
        h("span", { class: "p-pl-wf-mlbl" }, label),
        h("span", { class: "p-pl-wf-ts" }, tsText)),
      h("div", { class: "p-pl-wf-mtrack" },
        barPct !== null
          ? h("span", {
            class: `p-pl-wf-mbar ${barCls}`.trim(),
            style: { width: `${barPct}%` },
          })
          : h("span", { class: "p-pl-wf-mdot" })),
      h("span", { class: "p-pl-wf-mdur" }, durationText));

    const dispatchTsText = wf.execBrokerReceivedAt != null
      ? `${wf.arbDetectedText} → ${wf.execBrokerReceivedText}`
      : wf.arbDetectedText;

    const legsBlock = wf.legs.length
      ? h("div", { class: "p-pl-wf-legs", "data-waterfall-legs": "true" },
        h("div", { class: "p-pl-wf-subhead" },
          h("span", `Paralelná príprava nôh (${wf.leg1Bookmaker} × ${wf.leg2Bookmaker})`),
          wf.parallelPrepStartedAt != null
            ? h("span", { class: "p-pl-wf-ts" }, `štart ${wf.parallelPrepStartedText}`)
            : null),
        ...wf.legs.map((leg) => {
          const effMs = leg.effectivePrepMs ?? 0;
          const barWidthPct = effMs > 0
            ? Math.max(6, Math.min(100, Math.round((effMs / maxLegWallMs) * 100)))
            : 0;
          const activeStages = leg.stages.filter((s) => s.ms != null && s.ms > 0);
          return h("div", {
            class: "p-pl-wf-leg",
            "data-waterfall-leg": leg.bookmaker,
            "data-leg-browser-mode": leg.browserMode,
          },
            h("div", { class: "p-pl-wf-leg-top" },
              h("div", { class: "p-pl-wf-leg-id" },
                bookBadge(leg.bookmaker, { size: "sm" }),
                h("span", { class: "p-pl-wf-leg-name" }, leg.bookmaker),
                h("span", { class: `pill ${leg.browserModeMeta.tone}` }, leg.browserMode === "warm" ? "warm" : "cold_fallback"),
                leg.outcome
                  ? h("span", { class: `pill ${leg.outcomeTone}` }, leg.outcome)
                  : null),
              h("strong", {
                class: "p-pl-wf-leg-total",
                "data-waterfall-leg-total": leg.bookmaker,
              }, formatLatencyMs(leg.totalPrepMs ?? leg.effectivePrepMs))),
            h("div", { class: "p-pl-wf-track", "aria-hidden": "true" },
              h("div", {
                class: "p-pl-wf-bar-wrap",
                style: { width: `${barWidthPct}%` },
              },
                ...(activeStages.length
                  ? activeStages.map((seg) => h("span", {
                    class: `p-pl-wf-seg ${seg.cls}`,
                    style: { flexGrow: String(seg.ms) },
                    title: `${seg.labelSk}: ${seg.ms} ms`,
                  }))
                  : [h("span", { class: "p-pl-wf-seg is-open", style: { flexGrow: "1" } })]))),
            h("div", { class: "p-pl-wf-breakdown" },
              ...leg.stages.map((seg) => h("span", { class: "p-pl-wf-stage-item" },
                h("span", { class: `p-pl-wf-swatch ${seg.cls}`, "aria-hidden": "true" }),
                h("span", { class: "p-pl-wf-stage-lbl" }, seg.labelSk),
                h("strong", { class: "p-pl-wf-stage-val" }, formatLatencyMs(seg.ms)))),
              (leg.openMatchStartedAt != null || leg.readyForSubmitAt != null)
                ? h("span", { class: "p-pl-wf-leg-span p-pl-wf-ts" },
                  `${leg.openMatchStartedText} → ${leg.readyForSubmitText}`)
                : null));
        }))
      : null;

    const barrierRow = h("div", {
      class: `p-pl-wf-barrier ${wf.barrierPassedAt != null ? "is-passed" : "is-missed"}`,
      "data-waterfall-row": "barrier",
    },
      h("div", { class: "p-pl-wf-barrier-left" },
        h("span", { class: "p-pl-wf-diamond", "aria-hidden": "true" }),
        h("span", { class: "p-pl-wf-barrier-lbl" }, "Synchronizačná bariéra"),
        h("span", { class: "p-pl-wf-ts" }, wf.barrierPassedText)),
      h("span", { class: `pill ${wf.barrierPassedAt != null ? "ok" : "warn"}` },
        wf.barrierPassedAt != null
          ? `Prešla · ${formatLatencyMs(wf.parallelPrepWallMs)}`
          : "Nedosiahnutá"));

    let submitNode;
    if (wf.mode === "dry_run") {
      submitNode = h("div", {
        class: "p-pl-wf-submit is-dryrun",
        "data-waterfall-row": "submit",
        "data-waterfall-submit-mode": "dry_run",
      },
        h("div", { class: "p-pl-wf-submit-main" },
          ico("shield", { size: 15 }),
          h("span", "Zastavené 1 mm pred Podať (0 klikov)")),
        wf.finishedAt != null
          ? h("span", { class: "p-pl-wf-ts" }, `Koniec ${wf.finishedText}`)
          : null);
    } else if (
      wf.liveSubmit
      && (wf.liveSubmit.leg1SubmitMs != null
        || wf.liveSubmit.leg2SubmitMs != null
        || wf.liveSubmit.leg1ToLeg2GapMs != null)
    ) {
      const ls = wf.liveSubmit;
      const submitParts = [
        { key: "leg1", label: `Leg 1 (${wf.leg1Bookmaker})`, ms: ls.leg1SubmitMs, cls: "is-sub-leg1" },
        { key: "gap", label: "Medzera L1→L2", ms: ls.leg1ToLeg2GapMs, cls: "is-sub-gap" },
        { key: "leg2", label: `Leg 2 (${wf.leg2Bookmaker})`, ms: ls.leg2SubmitMs, cls: "is-sub-leg2" },
      ];
      const activeSubmitSegs = submitParts.filter((p) => p.ms != null && p.ms > 0);
      submitNode = h("div", {
        class: "p-pl-wf-submit is-live",
        "data-waterfall-row": "submit",
        "data-waterfall-submit-mode": "live",
      },
        h("div", { class: "p-pl-wf-submit-head" },
          h("span", { class: "p-pl-wf-submit-title" }, "Sekvenčné podanie (LIVE)"),
          wf.finishedAt != null
            ? h("span", { class: "p-pl-wf-ts" }, `Koniec ${wf.finishedText}`)
            : null),
        activeSubmitSegs.length
          ? h("div", { class: "p-pl-wf-track", "aria-hidden": "true" },
            h("div", { class: "p-pl-wf-bar-wrap", style: { width: "100%" } },
              ...activeSubmitSegs.map((seg) => h("span", {
                class: `p-pl-wf-seg ${seg.cls}`,
                style: { flexGrow: String(seg.ms) },
                title: `${seg.label}: ${seg.ms} ms`,
              }))))
          : null,
        h("div", { class: "p-pl-wf-submit-chips" },
          ...submitParts.map((part) => h("span", {
            class: `p-pl-wf-submit-chip ${part.cls}`,
            "data-waterfall-submit": part.key,
          },
            h("span", { class: `p-pl-wf-swatch ${part.cls}`, "aria-hidden": "true" }),
            `${part.label}: `,
            h("strong", formatLatencyMs(part.ms))))));
    } else {
      submitNode = h("div", {
        class: "p-pl-wf-submit is-aborted",
        "data-waterfall-row": "submit",
        "data-waterfall-submit-mode": "live_no_submit",
      },
        h("div", { class: "p-pl-wf-submit-main" },
          ico("warn", { size: 15 }),
          h("span", "Podanie neprebehlo (zastavené pred podaním · 0 klikov)")),
        wf.finishedAt != null
          ? h("span", { class: "p-pl-wf-ts" }, `Koniec ${wf.finishedText}`)
          : null);
    }

    return h("section", {
      class: "p-pl-wf",
      "data-pilot-waterfall": "ready",
      "data-waterfall-mode": wf.mode,
      "data-waterfall-browser-mode": wf.browserMode,
      "aria-label": "Časový vodopád latencie",
    },
      h("div", { class: "p-pl-wf-head" },
        h("h4", { class: "p-pl-wf-title" }, "Časový vodopád latencie"),
        h("div", { class: "p-pl-wf-badges" },
          h("span", {
            class: `pill ${wf.browserModeMeta.tone}`,
            "data-waterfall-badge": "browser-mode",
          }, wf.browserModeMeta.labelSk),
          resourceParts.length
            ? h("span", {
              class: "p-pl-wf-res-pill",
              "data-waterfall-badge": "resources",
            }, resourceParts.join(" · "))
            : null)),
      h("div", { class: "p-pl-wf-kpis" },
        h("div", { class: "p-pl-wf-kpi", "data-waterfall-kpi": "detected-to-ready" },
          h("span", { class: "p-pl-wf-kpi-lbl" }, "Spojenie → Pripravené"),
          h("strong", { class: "p-pl-wf-kpi-val is-primary" }, formatLatencyMs(wf.detectedToReadyMs, { withSeconds: true }))),
        h("div", { class: "p-pl-wf-kpi", "data-waterfall-kpi": "oldest-odds-to-ready" },
          h("span", { class: "p-pl-wf-kpi-lbl" }, "Najstarší kurz → Pripravené"),
          h("strong", { class: "p-pl-wf-kpi-val" }, formatLatencyMs(wf.oldestOddsToReadyMs, { withSeconds: true }))),
        h("div", { class: "p-pl-wf-kpi", "data-waterfall-kpi": "parallel-prep-wall" },
          h("span", { class: "p-pl-wf-kpi-lbl" }, "Paralelná príprava"),
          h("strong", { class: "p-pl-wf-kpi-val" }, formatLatencyMs(wf.parallelPrepWallMs, { withSeconds: true })))),
      h("div", { class: "p-pl-wf-milestones" },
        renderMilestoneRow({
          rowKey: "leg1-odds",
          label: `1. kurz (${wf.leg1Bookmaker})`,
          tsText: wf.leg1OddsObservedText,
          durationText: wf.leg1AgeAtDetectionMs != null
            ? `vek pri spojení ${formatLatencyMs(wf.leg1AgeAtDetectionMs)}`
            : "–",
          barPct: ageWidthPct(wf.leg1AgeAtDetectionMs),
          barCls: "is-odds",
        }),
        renderMilestoneRow({
          rowKey: "leg2-odds",
          label: `2. kurz (${wf.leg2Bookmaker})`,
          tsText: wf.leg2OddsObservedText,
          durationText: wf.leg2AgeAtDetectionMs != null
            ? `vek pri spojení ${formatLatencyMs(wf.leg2AgeAtDetectionMs)}`
            : "–",
          barPct: ageWidthPct(wf.leg2AgeAtDetectionMs),
          barCls: "is-odds",
        }),
        renderMilestoneRow({
          rowKey: "dispatch",
          label: "ArbSearch spojenie → Odoslané brokeru",
          tsText: dispatchTsText,
          durationText: formatLatencyMs(wf.dispatchToBrokerMs),
          barPct: null,
        })),
      legsBlock,
      h("div", { class: "p-pl-wf-tail" },
        barrierRow,
        submitNode));
  }

  function renderDetailModalNode({ animate = true } = {}) {
    if (!detailModal) return null;
    const dm = detailModal;
    const sum = dm.summary;
    const title = `Detail pokusu · ${sum.match}`;
    return h("div", {
      class: "p-pl-modal-back",
      "data-pilot-modal": "audit-detail",
      onmousedown: (e) => { if (e.target === e.currentTarget) closeDetailModal(); },
    },
      h("div", {
        class: `p-pl-modal is-wide ${animate ? "" : "is-settled"}`.trim(),
        role: "dialog",
        "aria-modal": "true",
        "aria-label": title,
      },
        h("div", { class: "p-pl-modal-head" },
          h("div", { class: "p-pl-title-wrap" },
            h("div", { class: "p-pl-title-row" },
              h("h3", sum.match),
              h("span", { class: `pill ${sum.dryRun ? "info" : "ok"}` }, sum.dryRun ? "DRY-RUN" : "LIVE"),
              sum.outcome ? outcomeBadge(sum.outcome) : h("span", { class: `pill ${sum.statusTone}` }, sum.statusLabel)),
            h("div", { class: "p-pl-sub p-bt-mono" }, [
              sum.attemptId,
              sum.startedAtText,
              sum.durationMs != null ? `${sum.durationMs} ms` : "",
            ].filter(Boolean).join(" · "))),
          h("button", {
            type: "button",
            class: "icon-btn",
            "aria-label": "Zavrieť detail pokusu",
            onclick: closeDetailModal,
          }, ico("x", { size: 17 }))),
        h("div", { class: "p-pl-modal-body" },
          h("div", { class: "p-pl-detail-meta" },
            h("div", { class: "p-pl-meta-cell" },
              h("span", { class: "p-pl-meta-lbl" }, `Leg 1 (${sum.leg1Book})`),
              h("span", { class: "p-pl-meta-val p-bt-mono" }, sum.leg1TicketId || "–")),
            h("div", { class: "p-pl-meta-cell" },
              h("span", { class: "p-pl-meta-lbl" }, `Leg 2 (${sum.leg2Book})`),
              h("span", { class: "p-pl-meta-val p-bt-mono" }, sum.leg2TicketId || "–")),
            h("div", { class: "p-pl-meta-cell" },
              h("span", { class: "p-pl-meta-lbl" }, "Začiatok"),
              h("span", { class: "p-pl-meta-val" }, sum.startedAtText)),
            h("div", { class: "p-pl-meta-cell" },
              h("span", { class: "p-pl-meta-lbl" }, "Koniec"),
              h("span", { class: "p-pl-meta-val" }, sum.finishedAtText))),
          sum.error
            ? h("div", { class: `banner ${sum.outcome?.category === "market" ? "warn" : "bad"}`, role: "alert" },
              ico("warn", { size: 16 }),
              h("span", sum.outcome?.reason ? `${sum.outcome.reason} (${sum.error})` : sum.error))
            : null,
          dm.timelineTruncated
            ? h("div", { class: "banner info", role: "note" }, ico("info", { size: 16 }), h("span", "Časová os je skrátená na prvých 500 krokov."))
            : null,
          dm.loading
            ? h("div", { class: "muted", role: "status" }, "Načítavam časovú os krokov a snímky…")
            : dm.error
              ? h("div", { class: "banner bad", role: "alert" }, ico("warn", { size: 16 }), h("span", dm.error))
              : [
                renderLatencyWaterfall(dm.waterfall),
                dm.steps.length
                  ? h("div", { class: "p-pl-timeline", "data-pilot-timeline": "true" },
                    ...dm.steps.map((st) => h("article", {
                      class: `p-pl-step ${st.outcomeTone ? `is-${st.outcomeTone}` : ""}`.trim(),
                      "data-step-seq": String(st.seq),
                    },
                      h("div", { class: "p-pl-step-head" },
                        h("div", { class: "p-pl-step-left" },
                          h("span", { class: "p-pl-step-seq" }, `#${String(st.seq).padStart(2, "0")}`),
                          h("span", { class: "p-pl-step-time" }, st.tsText),
                          st.legLabel ? h("span", {
                            class: `pill ${st.leg === "STORNO" ? "warn" : ""}`.trim(),
                            "data-step-leg": st.leg,
                          }, st.legLabel) : null,
                          st.bookmaker ? bookBadge(st.bookmaker, { size: "sm" }) : null,
                          h("span", { class: "p-pl-step-action" }, st.actionLabel)),
                        h("span", { class: `pill ${st.outcomeTone}` }, st.outcomeLabel)),
                      h("div", { class: "p-pl-step-grid" },
                        h("div", { class: "p-pl-step-field" },
                          h("span", { class: "p-pl-step-lbl" }, "Selektor"),
                          h("code", { class: "p-pl-step-code" }, st.selector)),
                        h("div", { class: "p-pl-step-field" },
                          h("span", { class: "p-pl-step-lbl" }, "Klik (x, y)"),
                          h("span", { class: "p-pl-step-code" }, st.clickText)),
                        h("div", { class: "p-pl-step-field" },
                          h("span", { class: "p-pl-step-lbl" }, "Kurz (očak. → zist.)"),
                          h("span", { class: `p-pl-step-code ${st.oddsDrifted ? "p-pl-odds-drift" : ""}`.trim() }, st.oddsText))),
                      (st.stakeText || st.ticketId || st.elementText)
                        ? h("div", { class: "p-pl-sub p-bt-mono" }, [
                          st.stakeText ? `Vklad ${st.stakeText}` : "",
                          st.ticketId ? `Tiket ${st.ticketId}` : "",
                          st.elementText ? `Text: ${st.elementText}` : "",
                        ].filter(Boolean).join(" · "))
                        : null,
                      st.domName ? h("details", { class: "p-pl-sub" },
                        h("summary", {}, `Redigovaný DOM · ${st.domName}`),
                        st.domOutline ? h("code", { class: "p-pl-step-code" }, st.domOutline)
                          : "Štruktúra nie je dostupná.") : null,
                      st.error ? h("div", { class: "p-pl-step-error" }, st.error) : null,
                      renderScreenshotStrip(dm.attemptId, st.screenshots, `#${st.seq} ${st.actionLabel}`))))
                  : h("p", { class: "muted" }, "Tento pokus neobsahuje žiadne kroky v timeline.jsonl."),
                dm.extraScreenshots.length
                  ? h("div", { class: "p-pl-audits-block" },
                    h("h4", "Ďalšie snímky pokusu"),
                    renderScreenshotStrip(dm.attemptId, dm.extraScreenshots, sum.match))
                  : null,
              ]),
        h("div", { class: "p-pl-modal-foot" },
          btn("Zavrieť", { onClick: closeDetailModal }))));
  }

  function renderLightboxNode() {
    if (!lightbox) return null;
    const lb = lightbox;
    const objectUrl = lb.objectUrl;
    const closeLb = () => {
      lightbox = null;
      syncOverlays({ detail: false, confirm: false, lightbox: true });
    };
    const toggleZoom = () => {
      lb.zoomed = !lb.zoomed;
      syncOverlays({ detail: false, confirm: false, lightbox: true });
    };
    return h("div", {
      class: "p-pl-lightbox-back",
      role: "dialog",
      "aria-modal": "true",
      "aria-label": `Náhľad snímky: ${lb.caption}`,
      "data-pilot-lightbox": "true",
      onmousedown: (e) => { if (e.target === e.currentTarget) closeLb(); },
    },
      h("div", { class: "p-pl-lightbox-bar" },
        h("span", { class: "p-pl-lightbox-cap" }, lb.caption),
        h("div", { class: "p-pl-head-controls" },
          btn(lb.zoomed ? "Prispôsobiť oknu" : "100 % zoom", {
            cls: "sm",
            onClick: toggleZoom,
          }),
          btn("Zavrieť (ESC)", { cls: "sm", icon: "x", onClick: closeLb }))),
      h("div", { class: "p-pl-lightbox-stage" },
        objectUrl
          ? h("img", {
            class: `p-pl-lightbox-img ${lb.zoomed ? "is-zoomed" : ""}`.trim(),
            src: objectUrl,
            onerror: () => screenshotDecodeError(lb.url, objectUrl),
            alt: lb.caption,
            onclick: toggleZoom,
          })
          : lb.error
            ? h("div", { class: "p-bt-panel", role: "alert", "data-pilot-lightbox-error": "true" },
              h("div", { class: "banner bad" },
                ico("warn", { size: 16 }),
                h("span", "Snímku obrazovky sa nepodarilo načítať.")))
            : h("div", { class: "p-bt-panel muted" }, "Načítavam snímku…")));
  }

  function syncOverlays({ detail = true, confirm = true, lightbox: syncLightbox = true } = {}) {
    if (typeof document === "undefined" || !document.body) return;
    const hasOverlay = Boolean(confirmModal || detailModal || lightbox);
    if (!hasOverlay || !isUnlocked()) {
      removeOverlayRoot();
      return;
    }
    if (!overlayRoot) {
      overlayRoot = h("div", { id: "p-pl-overlays", "data-pilot-overlays": "true" });
      overlaySlots = {
        detail: h("div", { "data-pilot-slot": "detail" }),
        confirm: h("div", { "data-pilot-slot": "confirm" }),
        lightbox: h("div", { "data-pilot-slot": "lightbox" }),
      };
      overlayRoot.append(overlaySlots.detail, overlaySlots.confirm, overlaySlots.lightbox);
      document.body.appendChild(overlayRoot);
    }
    bindEscListener();
    if (detail) {
      const wasOpen = Boolean(overlaySlots.detail.firstChild);
      thumbSlots.clear();
      render(overlaySlots.detail, renderDetailModalNode({ animate: !wasOpen }));
    }
    if (confirm) {
      render(overlaySlots.confirm, renderConfirmModalNode());
    }
    if (syncLightbox) {
      render(overlaySlots.lightbox, renderLightboxNode());
    }
  }

  // ---------------------------------------------------------------------------------------------- vykreslenie hlavnej sekcie „Automat · SK“

  function triggerCopyFeedback(key, text) {
    return async () => {
      const localGen = gen;
      const ok = await copyTextToClipboard(text);
      if (!ok || localGen !== gen || !isUnlocked()) return;
      clearTimeout(copiedTimers[key]);
      copiedFlag[key] = true;
      notify();
      copiedTimers[key] = setTimeout(() => {
        delete copiedFlag[key];
        delete copiedTimers[key];
        if (localGen === gen && isUnlocked()) notify();
      }, 2500);
      copiedTimers[key]?.unref?.();
    };
  }

  function renderSessionCard(bk) {
    const sess = status?.sessions?.[bk] || normalizeSessionEntry(bk, null);
    const activeVnc = vncActive[bk] || (sess.vncLoginActive ? (sess.vnc || resolveVncInfo(null)) : null);
    const isBusy = busyAction === `session:${bk}` || busyAction === "sessions-keepalive" || busyAction === `keepalive:${bk}` || busyAction === "emergency-stop";
    const actionDisabled = (action) => isSessionActionDisabled(bk, action) || Boolean(busyAction);
    const resilience = deriveSessionResilienceDisplay(sess, status);
    const cardTone = (sess.manualVncRequired && !activeVnc)
      ? "is-bad"
      : (sess.state === "needs_attention" || sess.sessionStale || sess.state === "inconclusive")
        ? "is-warn"
        : sess.state === "logged_in" ? "is-ok" : "";
    const hideDuplicateReason = Boolean(
      sess.manualVncRequired
      && sess.reason
      && (
        sess.reason.toLowerCase() === "manual_vnc_required"
        || (sess.autoReloginReason && sess.reason.toLowerCase() === sess.autoReloginReason.toLowerCase())
      ),
    );

    const resilienceNode = resilience.urgent && !activeVnc
      ? h("div", {
        class: "p-pl-resilience-alert",
        role: "alert",
        "data-session-resilience": resilience.kind,
        "data-manual-vnc-alert": "true",
      },
        ico("warn", { size: 15 }),
        h("div", { class: "p-pl-resilience-alert-copy" },
          h("strong", resilience.headline),
          resilience.detail ? h("span", resilience.detail) : null))
      : h("div", {
        class: `p-pl-resilience-line ${resilience.tone ? `is-${resilience.tone}` : ""}`.trim(),
        "data-session-resilience": resilience.kind,
      },
        ico(resilience.icon || "clock", { size: 13 }),
        h("span", resilience.headline),
        resilience.detail ? h("span", { class: "p-pl-resilience-detail" }, `· ${resilience.detail}`) : null);

    return h("article", {
      class: `p-pl-session-card ${cardTone}`.trim(),
      "data-pilot-session": bk,
      "data-session-book": bk,
      "data-session-status": sess.state,
      "data-session-stale": sess.sessionStale ? "true" : "false",
      "data-manual-vnc-required": sess.manualVncRequired ? "true" : "false",
      "data-keepalive-status": sess.keepaliveStatus,
      "data-auto-relogin-status": sess.autoReloginStatus,
      "data-session-actions-disabled": actionDisabled("check") ? "true" : "false",
    },
      h("div", { class: "p-pl-session-top" },
        h("div", { class: "p-pl-session-brand" },
          bookBadge(bk, { size: "sm" }),
          h("span", { class: "p-pl-session-name" }, bookLabel(status, bk))),
        h("div", { class: "p-pl-session-pills" },
          h("span", { class: `pill ${sess.pillTone}`, "data-session-label": sess.labelSk },
            h("span", { class: `dot ${sess.dotTone}` }),
            sess.labelSk),
          sess.manualVncRequired && !activeVnc
            ? h("span", { class: "pill bad", "data-session-vnc-required-badge": "true" }, "Vyžaduje VNC")
            : null,
          sess.sessionStale
            ? h("span", { class: "pill warn", "data-session-stale-badge": "true" }, "Zastaraná kontrola")
            : null)),
      h("div", { class: "p-pl-session-meta" },
        h("div", { class: "p-pl-meta-cell" },
          h("span", { class: "p-pl-meta-lbl" }, "Posledná kontrola"),
          h("span", { class: "p-pl-meta-val", "data-session-checked": "true" }, sess.lastCheckedText)),
        h("div", { class: "p-pl-meta-cell" },
          h("span", { class: "p-pl-meta-lbl" }, "Zostatok účtu"),
          h("span", { class: "p-pl-meta-val num", "data-session-balance": "true" }, sess.loggedIn ? "••••" : "–"))),
      resilienceNode,
      sess.sessionStale
        ? h("div", { class: "p-pl-session-reason", "data-session-stale-hint": "true" },
          (status?.liveEnabled || status?.dryRun)
            ? "Kontrola relácie je staršia — pri pokuse sa automaticky obnoví, alebo klikni na „Skontrolovať“."
            : "Kontrola relácie je zastaraná — over ju tlačidlom „Skontrolovať“.")
        : null,
      sess.reason && !hideDuplicateReason && !sess.accessStopped
        ? h("div", { class: "p-pl-session-reason" }, sess.reasonLabelSk)
        : null,
      // VNC login-stop (Hotovo / Skontrolovať, Zrušiť VNC) je len v paneli aktívneho VNC,
      // aby sa rovnaké názvy tlačidiel neopakovali naprieč kartami.
      h("div", { class: "p-pl-session-actions", "data-session-actions": bk },
        btn("Prihlásiť", {
          cls: sess.loggedIn ? "sm" : "sm primary",
          icon: "external",
          disabled: actionDisabled("login-start"),
          onClick: () => startLogin(bk),
        }),
        btn("Skontrolovať", {
          cls: "sm ghost",
          icon: "refresh",
          disabled: actionDisabled("check"),
          onClick: () => checkSession(bk),
        }),
        btn("Odhlásiť", {
          cls: "sm danger",
          icon: "lock",
          disabled: actionDisabled("logout"),
          onClick: () => requestLogout(bk),
        })),
      activeVnc
        ? h("div", { class: "p-pl-vnc-panel", "data-pilot-vnc": bk },
          h("div", { class: "p-pl-vnc-head" },
            h("span", { class: "p-pl-vnc-title" }, `VNC prihlásenie aktívne (${bk})`),
            h("span", { class: "pill ok" }, activeVnc.idleTimeoutSec ? `VNC · limit ${activeVnc.idleTimeoutSec} s` : "VNC pripravené")),
          h("ol", { class: "p-pl-vnc-steps" },
            h("li", activeVnc.macShortcut
              ? "Na Macu otvor BetTracker-VNC.command z Docku. Spustí tunel a Zdieľanie obrazovky."
              : "Pripoj sa cez SSH tunel a otvor adresu VNC."),
            h("li", "Skontroluj účet v prehliadači stávkovky. Prihlás sa len vtedy, ak treba."),
            h("li", "Klikni na „Hotovo / Skontrolovať“. VNC sa vypne a relácia sa overí.")),
          activeVnc.message ? h("div", { class: "p-pl-sub" }, activeVnc.message) : null,
          h("details", { class: "p-pl-vnc-manual", open: activeVnc.macShortcut ? null : "" },
            h("summary", "Ručné pripojenie cez SSH a VNC"),
            activeVnc.sshTunnelCmd
              ? h("div", { class: "p-pl-vnc-link-row p-pl-ssh-row" },
                h("code", { class: "p-pl-ssh-cmd" }, activeVnc.sshTunnelCmd),
                btn(copiedFlag[`ssh:${bk}`] ? "Skopírované" : "SSH príkaz", {
                  cls: "sm ghost",
                  icon: copiedFlag[`ssh:${bk}`] ? "check" : "copy",
                  onClick: triggerCopyFeedback(`ssh:${bk}`, activeVnc.sshTunnelCmd),
                }))
              : null,
            h("div", { class: "p-pl-vnc-link-row" },
              h("a", {
                class: "p-pl-vnc-link",
                href: activeVnc.url,
                "data-pilot-vnc-link": bk,
              }, activeVnc.url),
              btn(copiedFlag[`url:${bk}`] ? "Skopírované" : "Kopírovať", {
                cls: "sm",
                icon: copiedFlag[`url:${bk}`] ? "check" : "copy",
                onClick: triggerCopyFeedback(`url:${bk}`, activeVnc.url),
              }))),
          h("div", { class: "p-pl-vnc-actions", "data-session-vnc-actions": bk },
            btn(isBusy ? "Overujem…" : "Hotovo / Skontrolovať", {
              cls: "sm primary",
              icon: "check",
              disabled: actionDisabled("login-stop") || isBusy,
              onClick: () => finishLoginAndCheck(bk),
            }),
            btn("Zrušiť VNC", {
              cls: "sm ghost",
              icon: "x",
              disabled: actionDisabled("login-stop") || isBusy,
              onClick: () => cancelVnc(bk),
            })))
        : null);
  }

  function renderCompactEmergencyStop() {
    if (!isUnlocked() || !status?.liveEnabled) return null;
    return h("button", {
      type: "button",
      class: "p-pl-estop-btn is-compact",
      "data-pilot-action": "emergency-stop-compact",
      disabled: busyAction === "emergency-stop",
      onclick: triggerEmergencyStop,
    },
      h("span", { class: "p-pl-estop-dot", "aria-hidden": "true" }),
      busyAction === "emergency-stop" ? "Zastavujem…" : "NÚDZOVÝ STOP");
  }

  let routes = null, maintenance = false, syncMessage = '', routeMessage = '', editing = null;
  let verifiedEdit = null;

  const needsDryRun = 'Najprv zapnite DRY-RUN a počkajte na dokončenie podaní.';

  async function syncAccounts(book) {
    if (maintenance || !isUnlocked() || !status?.liveBooks.length || statusError || status.liveEnabled ||
        busyAction || (book && !status.liveBooks.includes(book))) return;
    const epoch = gen;
    maintenance = true; syncMessage = 'Porovnávam s knihou…'; notify();
    try {
      const {results} = await pilotRequest('POST','/api/pilot/sync-accounts',{body:book ? {book} : {}});
      if (epoch !== gen) return;
      syncMessage = Object.entries(results).filter(([bk])=>status.skBooks.includes(bk)).map(([bk,outcome])=>`${bookLabel(status, bk)}: ${outcome === 'active' ? 'aktívny' :
        outcome === 'skipped' ? 'preskočený' : 'nedostupný'}`).join(' · ');
      if (onSynced) await onSynced(); else await refreshStatus();
    } catch (error) {
      if (epoch === gen) syncMessage = error.data?.error === 'live_armed' ? needsDryRun :
        'Synchronizácia nepotvrdená. Obnovte údaje a skontrolujte relácie.';
    } finally {
      if (epoch === gen) { maintenance = false; notify(); }
    }
  }

  function renderSync() {
    if (!isUnlocked()) return null;
    const disabled = !status?.liveBooks.length || !!statusError || maintenance || !!busyAction || status.liveEnabled;
    const overview = getOverview();
    // The server clock can lead the browser. A fresh account must not look stale.
    const nowUs = Math.max(Number(overview?.as_of_us) || 0, Date.now() * 1000);
    const labels = {
      missing: 'Chýba účet', not_active: 'Neaktívny', not_reconciled: 'Nezosúladený',
      stale: 'Neaktuálny', ready: 'Pripravený', unknown: 'Neoverený',
    };
    return h('section', {class:'p-pl-controls45', 'data-ledger-sync':'EUR'},
      h('div', {class:'obs-bar'}, h('h3', 'Pripravenosť účtov EUR'),
        btn(maintenance ? 'Čakajte…' : 'Synchronizovať účty', {
          cls:'primary', icon:'refresh', disabled, onClick:()=>syncAccounts(),
        })),
      h('p', 'Prihlásené relácie do 10 minút zosúladia a aktivujú účty. Rozdiel sa zapíše do knihy. Účty s otvorenou expozíciou sa preskočia.'),
      h('div', {class:'obs-accounts'}, ...(status?.skBooks || []).map(book => {
        const key = overview?.eur_books?.find(b => b.id === book)?.book;
        const blocked = Object.keys(labels).find(code =>
          status.enableLiveBlockers.includes(`ledger_account_${book}_${code}`));
        const state = blocked || (key && Array.isArray(overview.accounts)
          ? globalThis.BTEurLedger.bookStatus(overview.accounts, key, nowUs).state : 'unknown');
        const session = status.sessions[book];
        return h('div', {class:'obs-account'},
          h('button', { type:'button', 'data-sync-book':book, onclick:()=>syncAccounts(book),
            disabled:disabled || !status.liveBooks.includes(book),
            'aria-label':'Synchronizovať účet ' + bookLabel(status, book) }, ico('refresh', {size:14}), bookLabel(status, book)),
          h('span', {class:'pill ' + (state === 'ready' ? 'ok' : 'warn')}, labels[state]),
          h('small', session?.sessionStale ? 'Staré prihlásenie' : session?.labelSk || 'Relácia neoverená'));
      })),
      h('p', {role:'status'}, syncMessage));
  }

  async function proxyAction(body = null) {
    if (maintenance || !isUnlocked()) return;
    const epoch = gen;
    if (body) { maintenance = true; verifiedEdit = null; routeMessage = 'Overujem trasu…'; notify(); }
    try {
      const data = await pilotRequest(body ? 'POST':'GET','/api/pilot/chrome-proxy',{body:body || undefined});
      if (epoch !== gen || (!body && maintenance)) return;
      routes = data;
      if (body?.sealed && data.validated && body.revision === data.revision) {
        verifiedEdit = {...body, action:'save'};
      } else if (verifiedEdit?.revision !== data.revision) verifiedEdit = null;
      if (body) routeMessage = data.validated ? 'Trasa overená bez otvorenia stávkovky.' :
        body.affected.map(b=>`${b}: ${data.routes[b].ready ? 'pripravený' : 'skontroluj stav'}`).join(' · ');
    } catch (error) {
      if (epoch === gen) {
        verifiedEdit = null;
        if (error.data?.error === 'live_armed') routeMessage = needsDryRun;
        else if (error.status === 409) routeMessage = 'Trasa sa zmenila alebo je obsadená. Obnovte prehľad trás.';
        else { routes = null; routeMessage = 'Stav nepotvrdený. Obnov prehľad trás.'; }
      }
    } finally {
      if (epoch === gen) { if (body) maintenance = false; notify(); }
    }
  }

  function editor(book, affected) {
    const saved = routes.routes[book].protocol;
    const choices = ['https','http','socks5'];
    const protocol = h('select',{'aria-label':'Protokol'},choices.map(value=>h('option',{value},value.toUpperCase())));
    protocol.value = choices.includes(saved) ? saved : 'https';
    const input = (title,type='password')=>h('input',{type,required:!choices.includes(saved),autocomplete:'new-password','aria-label':title,placeholder:title});
    const host=input('Hostiteľ'), port=input('Port'), user=input('Používateľ'), pass=input('Heslo');
    port.inputMode = 'numeric'; port.pattern = '[0-9]{1,5}';
    const epoch = gen, {spki,revision} = routes;
    const current = editing;
    return h('form',{onsubmit:async e=>{
      e.preventDefault();
      const action = e.submitter?.dataset?.operation;
      if (!action || maintenance || epoch !== gen || editing !== current || routes?.revision !== revision) return;
      const bytes = new TextEncoder();
      const plaintext = bytes.encode(JSON.stringify({scheme:protocol.value,host:host.value.trim(),port:port.value ? Number(port.value) : null,
        username:user.value,password:pass.value}));
      e.target.reset();
      try {
        const key = await crypto.subtle.importKey('spki',Uint8Array.from(atob(spki),c=>c.charCodeAt(0)),
          {name:'RSA-OAEP',hash:'SHA-256'},false,['encrypt']);
        const sealed = btoa(String.fromCharCode(...new Uint8Array(await crypto.subtle.encrypt(
          {name:'RSA-OAEP',label:bytes.encode(revision+':'+affected.join(','))},key,plaintext))));
        if (epoch !== gen || editing !== current || routes?.revision !== revision) return;
        editing = null;
        await proxyAction({action,book,revision,affected,shared:affected.length>1,sealed});
      } catch {
        if (epoch === gen) { routeMessage='Šifrovanie zlyhalo. Údaje neboli odoslané.'; notify(); }
      } finally { plaintext.fill(0); }
    }},h('strong',`Úprava trasy · týka sa: ${affected.map(b => bookLabel(status, b)).join(', ')}`),
    h('p','Prázdne polia ponechajú uložené údaje. Pri zmene adresy, portu alebo protokolu zadajte meno aj heslo znova.'),
    protocol,host,port,user,pass,
    h('button',{type:'submit','data-operation':'validate'},'Iba overiť'),
    h('button',{type:'submit','data-operation':'save'},'Uložiť a postupne reštartovať'),
    h('button',{type:'button',onclick:()=>{editing=null;notify();}},'Zrušiť'));
  }

  function renderRoutes(st) {
    const disabled = maintenance || st.liveEnabled || !!busyAction || !!statusError;
    return h('section',{class:'p-pl-controls45','data-chrome-routes':'panel'},
      h('h3','Trasy Chrome pre podávanie'),
      h('p','Odporúčame HTTPS. HTTP a SOCKS5 môžu prenášať údaje bez šifrovania. Pri chybe sa prehliadač zastaví bez prechodu na DIRECT.'),
      h('button',{type:'button',disabled:maintenance,onclick:()=>{verifiedEdit=editing=null;routeMessage='';proxyAction();}},'Obnoviť trasy'),
      h('span',{role:'status'},routeMessage),
      !routes && !routeMessage ? h('p', maintenance ? 'Načítavam trasy…' : 'Trasy nie sú načítané.') : null,
      ...st.skBooks.map(book=>{
        const row = routes?.routes?.[book];
        if (!row) return routes ? h('p', {class:'muted'}, bookLabel(st, book), ' · Trasa nedostupná') : null;
        const protocol = ['https','http','socks5'].includes(row.protocol) ? row.protocol.toUpperCase() : null;
        const direct = row.mode === 'direct' && row.protocol === 'direct';
        const missing = !protocol && !direct;
        const edit = affected=>{verifiedEdit=null;editing={book,affected};notify();};
        const run=action=>proxyAction({action,book,affected:[book],revision:routes.revision});
        return h('div',{'data-route-book':book},h('div',{class:'p-pl-row46'},h('strong',bookLabel(st,book)),
          h('span',{class:'obs-route'},protocol ? protocol + ' · ••••••' : direct ? 'DIRECT · správca' : 'Bez trasy'),
          h('span',{class:row.ready?'pill ok':'pill warn'},row.ready?'Pripravený':row.stopped?'STOP':'Nepripravený'),
          h('button',{disabled:disabled||missing||row.mode==='direct',onclick:()=>run('validate')},'Overiť'),
          h('button',{disabled:disabled||missing,onclick:()=>run('recycle')},'Reštartovať slot'),
          h('button',{disabled,onclick:()=>edit([book])},'Zmeniť trasu'),
          row.affected?.length>1 ? h('button',{disabled,onclick:()=>edit(row.affected)},'Upraviť zdieľaný profil') : null),
          verifiedEdit?.book===book && !disabled ? h('div',{},
            h('span',`Overená zmena: ${verifiedEdit.affected.map(b=>bookLabel(st,b)).join(', ')} `),
            h('button',{type:'button',onclick:()=>proxyAction(verifiedEdit)},'Uložiť overenú trasu a reštartovať'),
            h('button',{type:'button',onclick:()=>{verifiedEdit=null;notify();}},'Zrušiť')) : null,
          editing?.book===book && !disabled ? (editing.form ??= editor(book,editing.affected)) : null);
      }));
  }

  let draft = null, summary, summarySeq = 0, activePanel = "accounts";
  let policyMessage = '', saving = false;

  function automation(window) {
    return pilotRequest('GET', '/api/pilot/analytics?window=' + encodeURIComponent(window));
  }

  async function refreshSummary() {
    const seq = ++summarySeq;
    const data = await automation('24h').catch(() => null);
    if (seq === summarySeq) { summary = data; notify(); }
  }

  async function saveLimits() {
    if (saving || !draft || !status || status.incompletePolicy || status.pilotPolicy?.unknown || status.liveEnabled || statusError) return;
    if (status.pilotPolicy?.isV2 && !withinV2LivePolicyCaps(draft)) {
      policyMessage = "Hodnoty nesmú prekročiť stropy politiky v2 (max 3/deň, 25 € spolu, 1000 €/deň, min. 1 % ROI).";
      notify();
      return;
    }
    const epoch = gen;
    saving = true;
    notify();
    try {
      const response = await pilotRequest('POST','/api/pilot/live-policy',{body:draft});
      if (epoch !== gen) return;
      abortPendingStatusRefresh();
      applyStatusPayload(response);
      draft = null;
      policyMessage = 'Uložené. Režim sa nezmenil.';
    } catch {
      if (epoch === gen) policyMessage = 'Neuložené. Skontroluj limity a či je LIVE vypnutý a automat voľný.';
    } finally {
      if (epoch === gen) { saving = false; notify(); }
    }
  }

  function renderLimits(st) {
    if (st.pilotPolicy?.unknown) {
      return h('section',{class:'p-pl-controls45','data-policy':'live'},
        h('h3','LIVE · stávkovky a limity'), h('p',{role:'alert'},BLOCKER_LABELS_SK.unknown_pilot_policy));
    }
    const isV2 = Boolean(st.pilotPolicy?.isV2);
    if (st.incompletePolicy) {
      return h('section',{class:'p-pl-controls45','data-policy':'live'},
        h('h3','LIVE · stávkovky a limity'), h('p',{role:'alert'},buildLiveConfirmSummary(st)),
        ...st.skBooks.map(book => h('div',{'data-policy-book':book,'aria-disabled':'true'},bookLabel(st, book))));
    }
    if (!st.livePolicy) {
      if (isV2) {
        return h('section',{class:'p-pl-controls45','data-policy':'live'},
          h('h3','LIVE · stávkovky a limity'),
          h('p','Aktívna politika Pilot v2: horné stropy (25 € spolu, 24 € na nohu, 3 tikety na stávkovku denne, 1 % ROI, 25 € strata/pokus, 1000 €/deň, 60 % dôvera) nemožno navýšiť.'),
          h('p',{class:'muted'},'Podrobné nastavenie pre jednotlivé stávkovky nie je dostupné.'));
      }
      return h('p', {class:'muted'}, 'Limity nie sú dostupné.');
    }
    const policy = draft || structuredClone(st.livePolicy);
    function change(target,key,value) { target[key] = value; draft = policy; policyMessage = ''; }
    function field(target,key,label,min,max,scale=1) {
      return h('label',label,h('input',{type:'number',min,max,step:1/scale,required:true,
        value:target[key]/scale,oninput:e=>change(target,key,Math.round(e.target.valueAsNumber*scale))}));
    }
    const maxGlobal = isV2 ? PILOT_POLICY_V2_LIMITS.dailyTurnoverCapEur : 10000;
    const maxDaily = isV2 ? PILOT_POLICY_V2_LIMITS.dailyTicketsPerBook : 100;
    const maxTotal = isV2 ? PILOT_POLICY_V2_LIMITS.maxTotalStakeEur : 45;
    const maxExposure = isV2 ? PILOT_POLICY_V2_LIMITS.dailyTurnoverCapEur : 4500;
    return h('section',{class:'p-pl-controls45','data-policy':'live'},
      h('h3','LIVE · stávkovky a limity'),
      h('p', isV2
        ? 'Aktívna politika Pilot v2: horné stropy (3 tikety na stávkovku denne, 25 € spolu, 24 € na nohu, 1000 €/deň, min. 1 % ROI) nemožno navýšiť. Uloženie nezapína LIVE.'
        : 'Predvoľba zmení denné počty a spoločný vklad. Pre dvojicu platí nižší limit. Uloženie nezapína LIVE.'),
      h('form',{onsubmit:e=>{e.preventDefault(); saveLimits();}},h('fieldset',{disabled:saving || st.liveEnabled || !!statusError},
        ...(isV2 ? [] : [[5,25],[8,30],[10,35],[15,45]].map(([daily,max_eur],i)=>h('button',{type:'button',onclick:()=>{
          for (const row of Object.values(policy.books)) Object.assign(row,{daily,max_eur});
          draft=policy; policyMessage=''; notify();
        }},`Týždeň ${i+1} · ${daily} / ${max_eur} €`))),
        h('div',{},field(policy,'min_roi_bp','Min. ROI %',1,100,100),field(policy,'global_eur','Celková expozícia €',0,maxGlobal)),
        ...st.skBooks.map(book => {
          const row = policy.books?.[book];
          const label = bookLabel(st, book);
          if (!st.liveBooks.includes(book)) return h('div',{'data-policy-book':book,'aria-disabled':'true'},
            `${label}: LIVE a synchronizácia účtu nie sú podporované.`);
          if (!row) return h('div',{'data-policy-book':book,role:'alert'},`${label}: chýbajú limity.`);
          return h('div',{'data-policy-book':book},
            h('label',h('input',{type:'checkbox',checked:row.enabled,onchange:e=>change(row,'enabled',e.target.checked)}),label,
              st.legRoles[book] === 'LEG2_ONLY' ? h('span',{class:'pill warn'},'Iba 2. noha') : null),
            isV2 ? h('span',{class:'muted'},`Dnes: ${st.ticketsToday[book] ?? '–'} / ${st.livePolicy.books[book].daily}`) : null,
            field(row,'daily','Denne',1,maxDaily), field(row,'max_eur','Spolu €',2,maxTotal),field(row,'exposure_eur','Expozícia €',0,maxExposure));
        }),
        h('button',{type:'submit',class:'btn primary'},'Uložiť limity'),h('button',{type:'button',onclick:()=>{draft=null; policyMessage=''; notify();}},'Zahodiť zmeny'))),
      h('p',{role:'status'},policyMessage));
  }

  function renderSection() {
    if (!isUnlocked()) return null;

    const st = status || normalizePilotStatus(null);
    const mode = st.mode;
    const verified = Boolean(status && !statusError);
    const badge = verified ? mode : {
      code: "unknown", labelSk: loading ? "NAČÍTAVAM" : "NEOVERENÝ", tone: "warn",
    };
    const gate = loading && !status
      ? { allowed: false, reasonSk: "Načítavam stav mikro-pilota…", blockers: ["loading"] }
      : liveGate();
    const policy = st.pilotPolicy || normalizePilotPolicy(null);
    const liveSwitchDisabled = Boolean(busyAction) || (!st.liveEnabled && !gate.allowed);
    const dryRunSwitchDisabled = Boolean(busyAction) || !verified || Boolean(mode.isHalted);
    const limitReached = !st.livePolicy && !policy.isV2 && !mode.isDryRun && st.todayCount >= st.dailyLimit;
    const maxStakeStr = Number.isInteger(st.maxStakeEur) ? String(st.maxStakeEur) : st.maxStakeEur.toFixed(2).replace(".", ",");
    const sectionStateCls = mode.isLive ? "is-live" : mode.isHalted ? "is-halted" : "";

    const haltDetail = [
      mode.haltedReason || "Skontroluj posledný pokus v histórii a potvrď zastavenie.",
      mode.haltedAttemptId ? `Pokus: ${mode.haltedAttemptId}` : "",
    ].filter(Boolean).join(" · ");

    const automationNotice = verified ? st.automation : null;

    const haltBanner = verified && mode.isHalted
      ? h("div", { class: "p-pl-halt-banner", role: "alert", "data-pilot-halt-banner": "true" },
        h("div", { class: "p-pl-halt-copy" },
          ico("warn", { size: 18 }),
          h("div", null,
            h("strong", "Bezpečnostný spínač zastavil mikro-pilot"),
            h("span", haltDetail))),
        btn(busyAction === "ack-halt" ? "Potvrdzujem…" : "Potvrdiť zastavenie", {
          cls: "sm",
          icon: "check",
          disabled: Boolean(busyAction),
          onClick: acknowledgeHalt,
        }))
      : null;

    const unverifiedTipId = "p-pl-unverified-tip";
    const unverifiedTooltipText = "Povolí iba DRY-RUN aj pre neoverené pravidlá vyhodnotenia a diagnostickú identitu zápasu (s upozornením v Telegrame). Páry označené ako INCOMPATIBLE a zablokované nezhody zápasov zostávajú natrvalo zablokované.";
    const unverifiedCheckbox = h("input", {
      type: "checkbox",
      id: "p-pl-allow-unverified",
      checked: st.allowUnverified,
      disabled: Boolean(busyAction) || !verified,
      "aria-describedby": unverifiedTipId,
      onchange: (e) => toggleAllowUnverified(Boolean(e.target.checked)),
    });
    unverifiedCheckbox.checked = Boolean(st.allowUnverified);

    const activeHoursEnabled = st.activeHoursEnabled !== false;
    const ah = st.activeHours || { enabled: activeHoursEnabled, inWindow: null, windowLabel: null };
    const activeHoursSleep = Boolean(activeHoursEnabled && ah.inWindow === false);
    const activeHoursWindowText = ah.windowLabel || (policy.isV2 ? PILOT_POLICY_V2_LIMITS.activeHoursLabelSk : "08:00 – ~00:00");
    const activeHoursCheckboxLabel = policy.isV2
      ? `Aktívne hodiny (${PILOT_POLICY_V2_LIMITS.activeHoursLabelSk})`
      : "Aktívne hodiny (08:00–~00:00)";
    const activeHoursCheckbox = h("input", {
      type: "checkbox",
      id: "p-pl-active-hours",
      "data-pilot-control": "active-hours",
      checked: activeHoursEnabled,
      disabled: policy.isV2 || Boolean(busyAction) || !verified,
      onchange: (e) => toggleActiveHours(Boolean(e.target.checked)),
    });
    activeHoursCheckbox.checked = Boolean(activeHoursEnabled);

    const activeHoursRow = h("div", {
      class: "p-pl-active-hours-row",
      "data-pilot-active-hours-row": "true",
      "data-active-hours-state": !activeHoursEnabled ? "disabled" : (activeHoursSleep ? "sleep" : "in_window"),
    },
      h("label", {
        class: "p-pl-check-label",
        title: "Povolí vstup nových príležitostí len v dennom okne Europe/Bratislava (08:00 až denný koniec 23:30–01:30). Už rozbehnutý pokus (Leg 1 → Leg 2 / storno) sa nikdy nepreruší.",
      },
        activeHoursCheckbox,
        h("span", activeHoursCheckboxLabel)),
      h("div", { class: "p-pl-pills" },
        h("span", {
          class: `p-pl-metric-pill ${!activeHoursEnabled ? "is-muted" : ""}`.trim(),
          "data-pilot-metric": "active-hours",
        },
          "Aktívne dnes: ",
          h("strong", activeHoursWindowText),
          !activeHoursEnabled ? " (vypnuté · 24/7)" : null),
        activeHoursSleep
          ? h("span", {
            class: "p-pl-metric-pill is-sleep",
            "data-pilot-metric": "active-hours-sleep",
          }, "Spánkový pokoj do 08:00")
          : null));

    const warmPoolDisp = deriveWarmPoolDisplay(st.warmPool);
    const warmPoolToneCls = warmPoolDisp.tone === "ok"
      ? "is-warm-ok"
      : warmPoolDisp.tone === "warn"
        ? "is-warm-warn"
        : warmPoolDisp.tone === "bad"
          ? "is-warm-bad"
          : "is-muted";
    const warmPoolDotCls = warmPoolDisp.tone === "ok"
      ? "ok"
      : warmPoolDisp.tone === "warn"
        ? "warn"
        : warmPoolDisp.tone === "bad"
          ? "bad"
          : "";

    const policySwitchLocked = Boolean(busyAction) || !verified || st.liveEnabled || mode.isLive;
    const policyHintText = (st.liveEnabled || mode.isLive)
      ? "Zmenu politiky možno vykonať len pri vypnutom LIVE."
      : "Prepnutie politiky nemení režim (OFF / DRY-RUN / LIVE).";
    const policyRow = h("div", {
      class: "p-pl-policy-block",
      "data-pilot-policy-panel": policy.id,
      "data-pilot-policy-known": String(policy.known),
    },
      h("div", { class: "p-pl-policy-head" },
        h("div", { class: "p-pl-policy-label-wrap" },
          h("span", { class: "p-pl-policy-label" }, "Politika pilota"),
          h("span", { class: "p-pl-policy-hint", "data-pilot-policy-hint": "true" }, policyHintText)),
        h("div", {
          class: "p-pl-policy-seg",
          role: "group",
          "aria-label": "Výber politiky pilota",
          "data-pilot-policy-selector": "true",
        },
          ...[PILOT_POLICY_LEGACY_V1, PILOT_POLICY_V2].map((policyId) => {
            const spec = PILOT_POLICY_SPECS[policyId];
            const isSelected = policy.known && policy.id === policyId;
            return h("button", {
              type: "button",
              class: `p-pl-policy-opt ${isSelected ? "is-active" : ""}`.trim(),
              "data-pilot-policy-option": policyId,
              "aria-pressed": String(isSelected),
              disabled: policySwitchLocked,
              onclick: () => selectPilotPolicy(policyId),
            }, spec.labelSk);
          }))),
      policy.unknown
        ? h("div", {
          class: "p-pl-policy-risk is-unknown",
          role: "alert",
          "data-pilot-policy-unknown": "true",
        },
          ico("warn", { size: 15 }),
          h("span", BLOCKER_LABELS_SK.unknown_pilot_policy))
        : null,
      policy.isV2
        ? h("div", {
          class: "p-pl-policy-v2-box",
          "data-pilot-policy-v2-bounds": "true",
        },
          h("div", { class: "p-pl-policy-grid" },
            ...policy.bounds.map((item) => h("div", {
              class: "p-pl-policy-cell",
              "data-policy-bound": item.key,
            },
              h("span", { class: "p-pl-policy-cell-lbl" }, item.labelSk),
              h("strong", { class: "p-pl-policy-cell-val" }, item.valueSk)))),
          h("div", {
            class: "p-pl-policy-risk",
            role: "note",
            "data-pilot-policy-risk": "unverified-rules",
          },
            ico("warn", { size: 15 }),
            h("span", policy.riskNoteSk)))
        : null);

    const maxStakePillText = policy.unknown
      ? "Politika pilota: neoverená"
      : policy.isV2
        ? "Strop v2: 25 € spolu · 24 € na nohu"
        : (st.livePolicy || st.incompletePolicy ? buildLiveConfirmSummary(st) : `Max vklad: ${maxStakeStr} €`);

    const controlStrip = h("div", { class: "p-pl-control-strip" },
      h("div", { class: "p-pl-switch-row" },
        h("div", { class: "p-pl-live-control" },
          h("button", {
            type: "button",
            role: "switch",
            class: "p-pl-switch",
            id: "p-pl-live-switch",
            "aria-checked": String(st.liveEnabled),
            "aria-describedby": !st.liveEnabled && !gate.allowed ? "p-pl-gate-hint" : null,
            "data-pilot-action": "live-toggle",
            disabled: liveSwitchDisabled,
            onclick: handleLiveToggleClick,
          },
            h("span", { class: "p-pl-switch-track", "aria-hidden": "true" },
              h("span", { class: "p-pl-switch-thumb" })),
            h("span", "Živý mikro-pilot"),
            h("span", { class: "p-pl-switch-state" }, verified ? (st.liveEnabled ? "ON" : "OFF") : "–")),
          h("button", {
            type: "button",
            role: "switch",
            class: "p-pl-switch is-dryrun",
            id: "p-pl-dryrun-switch",
            "aria-checked": String(st.dryRun),
            "data-pilot-action": "dry-run-toggle",
            disabled: dryRunSwitchDisabled,
            title: "Testovací režim bez reálnych peňazí — otvorí zápas, vyberie kurz, vyplní vklad a zastaví sa 1 mm pred podaním.",
            onclick: handleDryRunToggleClick,
          },
            h("span", { class: "p-pl-switch-track", "aria-hidden": "true" },
              h("span", { class: "p-pl-switch-thumb" })),
            h("span", "Test (DRY-RUN)"),
            h("span", { class: "p-pl-switch-state" }, verified ? (st.dryRun ? "ON" : "OFF") : "–")),
          !st.liveEnabled && !gate.allowed
            ? h("span", { class: "p-pl-gate-hint", id: "p-pl-gate-hint", "data-pilot-gate-hint": "true" },
              ico("warn", { size: 14 }),
              gate.reasonSk)
            : null)),
      policyRow,
      h("div", { class: "p-pl-metrics-row" },
        h("div", { class: "p-pl-pills" },
          h("span", {
            class: `p-pl-metric-pill ${limitReached ? "is-limit" : ""}`.trim(),
            "data-pilot-metric": "daily",
          }, ...(mode.isDryRun
            ? ["Dnes: ", h("strong", String(st.todayDryRunCount)), " (bez limitu v DRY-RUN)"]
            : ["Dnes: ", h("strong", (st.livePolicy || policy.isV2) ? String(st.todayCount) : `${st.todayCount} / ${st.dailyLimit}`), " arbitráží"])),
          h("span", {
            class: "p-pl-metric-pill",
            "data-pilot-metric": "max-stake",
          }, maxStakePillText),
          h("span", {
            class: `p-pl-metric-pill p-pl-warm-pill ${warmPoolToneCls} ${warmPoolDisp.state === "warming" ? "is-warming" : ""}`.trim(),
            "data-pilot-metric": "warm-pool",
            "data-warm-pool-state": warmPoolDisp.state,
            "data-warm-pool-tone": warmPoolDisp.tone,
            "data-warm-scope": "sk",
            title: `${warmPoolDisp.tooltip} · LIVE podľa limitov SK · DRY-RUN pre podporované dvojice SK stávkoviek.`,
          },
            h("span", { class: `dot ${warmPoolDotCls}`.trim(), "aria-hidden": "true" }),
            h("span", `${warmPoolDisp.labelPrefix} `),
            h("strong", warmPoolDisp.labelValue),
            warmPoolDisp.ramText
              ? h("span", { class: "p-pl-warm-ram", "data-warm-pool-ram": "true" }, warmPoolDisp.ramText)
              : null)),
        h("div", { class: "p-pl-unverified-wrap" },
          h("label", { class: "p-pl-check-label", title: unverifiedTooltipText },
            unverifiedCheckbox,
            h("span", "Povoliť neoverené (Fortuna × Niké)")),
          h("button", {
            type: "button",
            class: "p-pl-tip-btn",
            "aria-label": "Vysvetlenie voľby Povoliť neoverené",
            "aria-expanded": String(unverifiedTipOpen),
            "aria-controls": unverifiedTipId,
            title: unverifiedTooltipText,
            onclick: () => { unverifiedTipOpen = !unverifiedTipOpen; notify(); },
          }, ico("info", { size: 14 })),
          h("div", {
            id: unverifiedTipId,
            class: "p-pl-tip-note",
            role: "tooltip",
            hidden: !unverifiedTipOpen,
          }, unverifiedTooltipText))),
      activeHoursRow);

    const keepaliveIntervalMin = Math.max(1, Math.round(st.effectiveKeepaliveIntervalSec / 60));
    const reloginCooldownMin = Math.max(1, Math.round(st.reloginCooldownSec / 60));
    const autoReloginTipId = "p-pl-auto-relogin-tip";
    const autoReloginTooltipText = `Pri zistení odhlásenia skúsi najviac 1 pokus o prihlásenie cez natívny Chrome autofill v izolovanom profile. Žiadne heslá sa nečítajú ani neukladajú. Pri 2FA, CAPTCHA alebo zlyhaní sa okamžite zastaví, zapne ${reloginCooldownMin} min cooldown a odošle upozornenie na ručné prihlásenie cez VNC.`;

    const keepaliveCheckbox = h("input", {
      type: "checkbox",
      id: "p-pl-auto-keepalive",
      "data-pilot-control": "auto-keepalive",
      checked: st.autoKeepaliveEnabled,
      disabled: Boolean(busyAction) || !verified,
      onchange: (e) => toggleAutoKeepalive(Boolean(e.target.checked)),
    });
    keepaliveCheckbox.checked = Boolean(st.autoKeepaliveEnabled);

    const autoReloginCheckbox = h("input", {
      type: "checkbox",
      id: "p-pl-auto-relogin",
      "data-pilot-control": "auto-relogin",
      checked: st.autoReloginEnabled,
      disabled: Boolean(busyAction) || !verified,
      "aria-describedby": autoReloginTipId,
      onchange: (e) => toggleAutoRelogin(Boolean(e.target.checked)),
    });
    autoReloginCheckbox.checked = Boolean(st.autoReloginEnabled);

    const anyVncActive = Boolean(st.vncActiveBookmaker) || Object.keys(vncActive).length > 0;
    const keepaliveRunning = busyAction === "sessions-keepalive" || String(busyAction || "").startsWith("keepalive:");
    const resilienceBar = h("div", { class: "p-pl-resilience-bar", "data-pilot-resilience-bar": "true" },
      h("div", { class: "p-pl-resilience-row" },
        h("div", { class: "p-pl-resilience-toggles" },
          h("div", { class: "p-pl-resilience-item" },
            h("label", {
              class: "p-pl-check-label",
              title: `Nastavený interval je ${Math.round(st.keepaliveIntervalSec / 60)} min. Kontrola môže začať skôr, aby overenie neexpirovalo. Pri zaťažení servera sa môže odložiť.`,
            },
              keepaliveCheckbox,
              h("span", "Automatické udržiavanie relácií")),
            h("span", { class: "p-pl-interval-tag", "data-keepalive-interval": String(st.effectiveKeepaliveIntervalSec) },
              `približne každých ${keepaliveIntervalMin} min`)),
          h("div", { class: "p-pl-resilience-item" },
            h("label", { class: "p-pl-check-label", title: autoReloginTooltipText },
              autoReloginCheckbox,
              h("span", "Auto-relogin (Chrome autofill)")),
            h("button", {
              type: "button",
              id: "p-pl-auto-relogin-tip-btn",
              class: "p-pl-info-btn",
              "aria-label": "Vysvetlenie voľby Auto-relogin (Chrome autofill)",
              "aria-expanded": String(autoReloginTipOpen),
              "aria-controls": autoReloginTipId,
              title: autoReloginTooltipText,
              onclick: () => { autoReloginTipOpen = !autoReloginTipOpen; notify(); },
            }, ico("info", { size: 14 })))),
        h("button", {
          type: "button",
          class: "btn sm ghost",
          "data-pilot-action": "sessions-keepalive",
          disabled: Boolean(busyAction) || !status || anyVncActive,
          title: `Spustiť okamžitú kontrolu a keep-alive pre ${PILOT_BOOKS.join(" a ")} (ostatné prihlásené relácie udržiava periodický keep-alive)`,
          onclick: () => triggerSessionsKeepalive(),
        },
          ico("refresh", { size: 15 }),
          h("span", keepaliveRunning ? "Obnovujem relácie…" : "Obnoviť relácie"))),
      h("div", {
        id: autoReloginTipId,
        class: "p-pl-tip-note",
        role: "tooltip",
        hidden: !autoReloginTipOpen,
      }, autoReloginTooltipText));

    const sessionsGrid = h("div", { class: "p-pl-sessions-grid", "data-pilot-sessions-grid": "true" },
      ...st.sessionBooks.map((bk) => renderSessionCard(bk)));

    const auditsBlock = diagnostics && h("div", { class: "p-pl-audits-block", "data-pilot-audits": "true" },
      h("div", { class: "p-pl-audits-head" },
        h("div", null,
          h("h4", "História pokusov & klikov"),
          h("div", { class: "p-pl-sub" }, "Kliknutím na pokus otvoríš časovú os krokov, súradnice (x, y) a snímky obrazovky")),
        btn(auditsLoading ? "Načítavam…" : "Obnoviť pokusy", {
          cls: "sm ghost",
          icon: "refresh",
          disabled: auditsLoading,
          onClick: () => refreshAudits(),
        })),
      auditsError
        ? h("div", { class: "banner bad", role: "alert" }, ico("warn", { size: 16 }), h("span", auditsError))
        : null,
      renderAttemptTools(),
      audits.length
        ? h("div", { class: "p-pl-audit-list" }, ...audits.map(renderAttemptRow))
        : auditsError
          ? null
          : h("p", { class: "muted p-pl-audit-empty" },
            auditsLoading ? "Načítavam históriu pokusov…"
              : attemptFilter.category || attemptFilter.bookmaker || attemptFilter.hours
                ? "Tomuto filtru nezodpovedá žiadny pokus."
                : "Zatiaľ žiadne zaznamenané pokusy mikro-pilota."),
      attemptTotal > audits.length && audits.length
        ? h("p", { class: "muted p-pl-audit-empty" }, `Zobrazených ${audits.length} najnovších z ${attemptTotal}.`)
        : null);

    return h("section", {
      class: `card p-pl-section ${sectionStateCls}`.trim(),
      id: "p-bt-pilot-section",
      "data-pilot-mode": badge.code,
      "aria-label": "Automat · SK",
    },
      h("div", { class: "p-pl-head" },
        h("div", { class: "p-pl-title-wrap" },
          h("h3", { class: "p-pl-title" }, "Automat · SK"),
          h("p", { class: "p-pl-sub" }, "Výsledky za 24 hodín vrátane testov")),
        h("div", { class: "p-pl-head-controls" },
          h("span", {
            class: "p-pl-mode-badge",
            "data-mode": badge.code,
            "data-pilot-status-badge": badge.labelSk,
          },
            h("span", { class: `dot ${badge.tone}` }),
            badge.labelSk),
          h("button", {
            type: "button",
            class: "p-pl-estop-btn",
            "data-pilot-action": "emergency-stop",
            disabled: busyAction === "emergency-stop",
            onclick: triggerEmergencyStop,
          },
            h("span", { class: "p-pl-estop-dot", "aria-hidden": "true" }),
            busyAction === "emergency-stop" ? "Zastavujem…" : "NÚDZOVÝ STOP"))),
      automationNotice
        ? h("p", {
          class: `p-pl-automation-notice is-${automationNotice.tone}`,
          "data-pilot-automation": automationNotice.code,
          role: "status",
        }, automationNotice.textSk)
        : null,
      statusError
        ? h("div", { class: "banner bad", role: "alert" }, ico("warn", { size: 16 }),
          h("span", status ? `Údaje môžu byť zastarané. ${statusError}` : statusError))
        : null,
      haltBanner,
      feedback
        ? h("div", { class: `banner ${feedback.tone} p-pl-feedback`, role: feedback.tone === "bad" ? "alert" : "status" },
          h("div", { class: "p-pl-feedback-main" },
            ico(feedback.tone === "ok" ? "check" : feedback.tone === "bad" || feedback.tone === "warn" ? "warn" : "info", { size: 16 }),
            h("span", feedback.text)),
          h("button", {
            type: "button",
            class: "icon-btn",
            "aria-label": "Zavrieť správu",
            onclick: () => { feedback = null; notify(); },
          }, ico("x", { size: 14 })))
        : null,
      automationStrip(summary),
      controlStrip,
      h("div", {class:"segments obs-tabs", "aria-label":"Nastavenia automatizácie"},
        Object.entries({ accounts:"Účty EUR", policy:"Limity LIVE", routes:"Trasy Chrome", sessions:"Relácie" })
          .map(([key,label]) => h("button", {type:"button", "aria-current":activePanel === key ? "true" : null,
            onclick:()=>{ activePanel = key; notify(); }}, label))),
      h("div", {hidden:activePanel !== "accounts"}, renderSync()),
      h("div", {hidden:activePanel !== "policy"}, renderLimits(st)),
      h("div", {hidden:activePanel !== "routes"}, renderRoutes(st)),
      h("div", {hidden:activePanel !== "sessions"}, resilienceBar,
        st.sessionActionActive && st.sessionActionStartedAt !== null
          ? h("div", { class: "banner warn" }, "Prebieha ručná akcia relácie. ",
            h("button", {type: "button", class: "btn sm", "data-recover-session": "true",
              disabled: Boolean(busyAction || statusError), onclick: () => requestSessionRecovery(st.sessionActionStartedAt)},
              "Uvoľniť po prerušení…"))
          : null, sessionsGrid),
      auditsBlock);
  }

  return {
    load,
    refreshStatus,
    refreshAudits,
    automation,
    renderSection,
    renderSync,
    renderCompactEmergencyStop,
    wipe,
    unmountOverlays,
    isLive: () => Boolean(status?.liveEnabled),
    getStatus: () => status,
    getAudits: () => audits,
    getAttemptStats: () => attemptStats,
    getOpenOverlays: () => ({
      confirm: Boolean(confirmModal),
      detail: Boolean(detailModal),
      lightbox: Boolean(lightbox),
    }),
    getTrackedBlobCount: () => blobCache.size,
  };
}

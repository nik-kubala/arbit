// Automat (Fortuna × Niké) — R21 Micro-Pilot & Session Management pre preview.html (BetTracker).
// Prísne ohraničené pod odomknutým BetTrackerom: žiadne heslá v UI, žiadne ukladanie kľúča,
// všetky snímky obrazovky načítané cez Bearer fetch -> blob: URL s okamžitým revokeObjectURL() pri zamknutí.
import { h, render, clear, fmt, ico, btn, bookBadge } from "./core.js";

const TZ = "Europe/Bratislava";

export const PILOT_BOOKS = Object.freeze(["FortunaSK", "NikeSK"]);
export const DEFAULT_VNC_URL = "vnc://127.0.0.1:5999";
export const DEFAULT_DAILY_LIMIT = 3;
export const DEFAULT_MAX_STAKE_EUR = 15;
export const DEFAULT_KEEPALIVE_INTERVAL_SEC = 1200;
export const DEFAULT_KEEPALIVE_STAGGER_SEC = 25;
export const DEFAULT_RELOGIN_COOLDOWN_SEC = 1200;

export const PILOT_ENDPOINTS = Object.freeze({
  status: "/api/pilot/status",
  config: "/api/pilot/config",
  emergencyStop: "/api/pilot/emergency-stop",
  sessionsKeepalive: "/api/pilot/sessions/keepalive",
  sessionLoginStart: (bookmaker) => `/api/pilot/session/${encodeURIComponent(bookmaker)}/login-start`,
  sessionLoginStop: (bookmaker) => `/api/pilot/session/${encodeURIComponent(bookmaker)}/login-stop`,
  sessionCheck: (bookmaker) => `/api/pilot/session/${encodeURIComponent(bookmaker)}/check`,
  sessionLogout: (bookmaker) => `/api/pilot/session/${encodeURIComponent(bookmaker)}/logout`,
  auditsList: "/api/pilot/audits?limit=50&offset=0",
  auditDetail: (id) => `/api/pilot/audits/${encodeURIComponent(id)}`,
  auditScreenshot: (id, file) => `/api/pilot/audits/${encodeURIComponent(id)}/screenshot/${encodeURIComponent(file)}`,
});

const SAFE_ATTEMPT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$/;
const SAFE_SCREENSHOT_FILE_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png$/;
const SAFE_SCREENSHOT_URL_RE = /^\/api\/pilot\/audits\/([A-Za-z0-9][A-Za-z0-9_-]{1,127})\/screenshot\/([A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png)$/;
const VNC_LOOPBACK_RE = /^vnc:\/\/(127\.0\.0\.1|localhost)(?::([1-9][0-9]{0,4}))?$/i;

const BLOCKER_LABELS_SK = Object.freeze({
  master_env_disabled: "Živý režim je uzamknutý konfiguráciou servera (master env vypnuté).",
  exec_broker_live_disabled: "Izolovaný exec-broker má PHASE_B_LIVE_EXECUTION=0 — najprv odomkni exec-broker (Test DRY-RUN funguje).",
  exec_broker_unavailable: "Izolovaný exec-broker (surebet-exec) momentálne nebeží.",
  halted: "Mikro-pilot je zastavený bezpečnostným spínačom — najprv potvrď zastavenie.",
  session_FortunaSK_not_logged_in: "Účet FortunaSK nie je prihlásený.",
  session_NikeSK_not_logged_in: "Účet NikeSK nie je prihlásený.",
  session_FortunaSK_stale: "Kontrola relácie FortunaSK je zastaraná — klikni na „Skontrolovať“.",
  session_NikeSK_stale: "Kontrola relácie NikeSK je zastaraná — klikni na „Skontrolovať“.",
  session_FortunaSK_manual_vnc_required: "Účet FortunaSK vyžaduje ručné prihlásenie cez VNC (2FA / zlyhal auto-relogin).",
  session_NikeSK_manual_vnc_required: "Účet NikeSK vyžaduje ručné prihlásenie cez VNC (2FA / zlyhal auto-relogin).",
  manual_vnc_required: "Relácia vyžaduje ručné prihlásenie cez VNC.",
  vnc_login_active: "Prebieha VNC prihlásenie — najprv ho dokonči tlačidlom „Hotovo / Skontrolovať“.",
  daily_limit_reached: "Denný limit arbitráží bol vyčerpaný.",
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
  error: "Chyba keep-alive",
});

const AUTO_RELOGIN_REASON_LABELS_SK = Object.freeze({
  ok: "Auto-relogin úspešný",
  autofill_empty: "Chrome autofill nevyplnil prihlasovacie údaje",
  challenge_2fa: "Vyžaduje 2FA / SMS overenie",
  captcha: "Zachytila sa CAPTCHA",
  waf_blocked: "Blokované ochranou (WAF)",
  login_failed: "Prihlásenie cez autofill zlyhalo",
  login_form_not_found: "Prihlasovací formulár sa nenašiel",
  cooldown_active: "Čaká na uplynutie cooldownu",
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
  error: "Chyba kroku",
});

const AUDIT_STATUS_META = Object.freeze({
  hedged: { label: "Zaistené", tone: "ok" },
  storno_confirmed: { label: "Storno potvrdené", tone: "warn" },
  aborted: { label: "Zrušené", tone: "warn" },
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

const OUTCOME_META = Object.freeze({
  ok: { label: "OK", tone: "ok" },
  success: { label: "OK", tone: "ok" },
  passed: { label: "OK", tone: "ok" },
  dry_run_halt: { label: "Dry-run STOP", tone: "info" },
  dry_run: { label: "Dry-run", tone: "info" },
  skipped: { label: "Preskočené", tone: "" },
  warn: { label: "Upozornenie", tone: "warn" },
  drift: { label: "Posun kurzu", tone: "warn" },
  aborted: { label: "Zrušené", tone: "warn" },
  halted: { label: "Zastavené", tone: "bad" },
  error: { label: "Chyba", tone: "bad" },
  failed: { label: "Zlyhalo", tone: "bad" },
  rejected: { label: "Zamietnuté", tone: "bad" },
});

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
  if (raw === "FortunaSK" || raw === "NikeSK") return raw;
  const clean = String(raw || "").trim().toLowerCase().replace(/[^a-z]/g, "");
  if (clean === "fortuna" || clean === "fortunask") return "FortunaSK";
  if (clean === "nike" || clean === "nikesk") return "NikeSK";
  return null;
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
  const sshTunnelCmd = typeof vncObj?.ssh_tunnel_cmd === "string" && vncObj.ssh_tunnel_cmd.trim()
    ? vncObj.ssh_tunnel_cmd.trim()
    : null;
  const idleRaw = Number(vncObj?.idle_timeout_sec);
  const idleTimeoutSec = Number.isFinite(idleRaw) && idleRaw > 0 ? Math.round(idleRaw) : null;
  return {
    url,
    sshTunnelCmd,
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
  const key = trimmed.toLowerCase();
  return AUTO_RELOGIN_REASON_LABELS_SK[key] || trimmed;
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

export function normalizeSessionEntry(bookmaker, raw, nowRef = null) {
  const bk = normalizeBookmakerSlug(bookmaker) || String(bookmaker || "");
  const src = raw && typeof raw === "object" ? raw : {};
  const rawStatus = String(src.status || src.session_state || "").trim().toLowerCase();
  const vncActiveFlag = Boolean(src.login_active || src.vnc_login_active || src.vnc?.active);
  const contradictoryLoggedOut = src.logged_in === false && (rawStatus === "logged_in" || rawStatus === "active");

  let state = "logged_out";
  if (rawStatus === "login_in_progress" || (vncActiveFlag && !(rawStatus === "logged_in" && src.logged_in !== false))) {
    state = "login_in_progress";
  } else if (
    rawStatus === "needs_attention"
    || rawStatus === "attention"
    || rawStatus === "check_required"
    || src.needs_attention === true
    || src.gate_blocked === true
  ) {
    state = "needs_attention";
  } else if (src.logged_in !== false && (rawStatus === "logged_in" || rawStatus === "active" || (rawStatus === "" && src.logged_in === true))) {
    state = "logged_in";
  }

  const loggedIn = state === "logged_in" && src.logged_in !== false;
  const sessionStale = src.session_stale === true;
  const fallbackLabel = state === "logged_in"
    ? "Prihlásený"
    : state === "needs_attention"
      ? "Vyžaduje kontrolu"
      : state === "login_in_progress"
        ? "Prebieha prihlásenie (VNC)"
        : "Odhlásený";
  const labelSk = !contradictoryLoggedOut && typeof src.status_label_sk === "string" && src.status_label_sk.trim()
    ? src.status_label_sk.trim()
    : fallbackLabel;
  const dotTone = state === "logged_in"
    ? "ok"
    : state === "needs_attention"
      ? "warn"
      : state === "login_in_progress"
        ? "info"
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
  const manualVncRequired = src.manual_vnc_required === true
    || (!loggedIn && autoReloginStatus === "manual_vnc_required");

  return {
    bookmaker: bk,
    state,
    loggedIn,
    sessionStale,
    labelSk,
    dotTone,
    pillTone,
    lastCheckedAt: src.last_checked_at ?? src.checked_at ?? null,
    lastCheckedText: formatPilotTimestamp(src.last_checked_at ?? src.checked_at ?? null, { seconds: true }),
    balanceText: loggedIn ? formatSessionBalance(src) : "–",
    reason,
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
  const intervalSec = Number(pilotStatus?.keepaliveIntervalSec);
  const intervalMin = Number.isFinite(intervalSec) && intervalSec > 0
    ? Math.max(1, Math.round(intervalSec / 60))
    : Math.round(DEFAULT_KEEPALIVE_INTERVAL_SEC / 60);
  const keepaliveEnabled = pilotStatus?.autoKeepaliveEnabled !== false;

  if (sess.manualVncRequired) {
    const detailParts = [
      sess.autoReloginReasonLabelSk || formatAutoReloginReasonSk(sess.autoReloginReason),
      sess.cooldownText,
    ].filter(Boolean);
    return {
      kind: "manual_vnc_required",
      tone: "bad",
      urgent: true,
      icon: "warn",
      headline: "Vyžaduje VNC (2FA / zlyhal auto-relogin)",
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
      headline: keepaliveEnabled ? `Keep-alive aktívny · každých ${intervalMin} min` : "Keep-alive vypnutý",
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
      text: `Vyžaduje ručné VNC prihlásenie (${vncBooks.join(", ")}) — 2FA / CAPTCHA alebo zlyhal auto-relogin.`,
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
    .filter((r) => r.outcome === "logged_out" || r.outcome === "relogin_failed" || r.outcome === "error")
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
      : "Keep-alive relácií dokončený (FortunaSK, NikeSK).",
  };
}

export function normalizePilotStatus(raw) {
  const data = raw && typeof raw === "object" ? raw : {};
  const mode = derivePilotMode(data);

  const rawSessions = data.sessions;
  const byBook = {};
  if (Array.isArray(rawSessions)) {
    for (const item of rawSessions) {
      const slug = normalizeBookmakerSlug(item?.bookmaker || item?.book || item?.name);
      if (slug) byBook[slug] = item;
    }
  } else if (rawSessions && typeof rawSessions === "object") {
    for (const [k, v] of Object.entries(rawSessions)) {
      const slug = normalizeBookmakerSlug(k) || normalizeBookmakerSlug(v?.bookmaker);
      if (slug) byBook[slug] = v;
    }
  }

  const nowRef = data.now ?? data.updated_at ?? null;
  const sessions = {};
  for (const bk of PILOT_BOOKS) {
    sessions[bk] = normalizeSessionEntry(bk, byBook[bk], nowRef);
  }

  const todayCountRaw = Number(data.today_count ?? data.daily_count ?? data.executions_today ?? 0);
  const todayCount = Number.isFinite(todayCountRaw) && todayCountRaw >= 0 ? Math.floor(todayCountRaw) : 0;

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
  const vncActiveBookmaker = normalizeBookmakerSlug(data.vnc_active_bookmaker);

  const normalizeSkip = (rawSkip) => {
    if (!rawSkip || typeof rawSkip !== "object") return null;
    const match = typeof rawSkip.match === "string" && rawSkip.match.trim()
      ? rawSkip.match.trim()
      : (typeof rawSkip.match_name === "string" && rawSkip.match_name.trim() ? rawSkip.match_name.trim() : "FortunaSK × NikeSK");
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

  return {
    mode,
    liveEnabled: mode.isLive,
    dryRun: mode.isDryRun,
    todayCount,
    dailyLimit,
    maxStakeEur,
    allowUnverified,
    autoKeepaliveEnabled,
    autoReloginEnabled,
    keepaliveIntervalSec,
    keepaliveStaggerSec,
    reloginCooldownSec,
    activeHoursEnabled,
    activeHours,
    masterEnvLiveAllowed,
    execBrokerConfigured: data.exec_broker_configured === true,
    execBrokerOk: data.exec_broker_ok === true,
    execBrokerLiveAllowed: data.exec_broker_live_allowed === true,
    canEnableLive,
    enableLiveBlockers,
    vncActiveBookmaker,
    sessions,
    lastSkip,
    recentSkips,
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
  for (const bk of PILOT_BOOKS) {
    if (statusModel.sessions?.[bk]?.manualVncRequired) addBlocker(`session_${bk}_manual_vnc_required`);
    if (!statusModel.sessions?.[bk]?.loggedIn) addBlocker(`session_${bk}_not_logged_in`);
    if (statusModel.sessions?.[bk]?.sessionStale) addBlocker(`session_${bk}_stale`);
    if (statusModel.sessions?.[bk]?.vncLoginActive) addBlocker("vnc_login_active");
  }
  if (statusModel.vncActiveBookmaker) addBlocker("vnc_login_active");
  for (const b of statusModel.enableLiveBlockers || []) addBlocker(b);

  if (blockers.length > 0 || statusModel.canEnableLive === false) {
    const manualVncBooks = PILOT_BOOKS.filter((bk) => blockers.includes(`session_${bk}_manual_vnc_required`));
    const missingBooks = PILOT_BOOKS.filter((bk) => blockers.includes(`session_${bk}_not_logged_in`));
    const staleBooks = PILOT_BOOKS.filter((bk) => blockers.includes(`session_${bk}_stale`));
    let reasonSk = "";
    if (blockers.includes("halted")) {
      reasonSk = BLOCKER_LABELS_SK.halted;
    } else if (blockers.includes("master_env_disabled")) {
      reasonSk = BLOCKER_LABELS_SK.master_env_disabled;
    } else if (blockers.includes("vnc_login_active")) {
      reasonSk = BLOCKER_LABELS_SK.vnc_login_active;
    } else if (manualVncBooks.length === 2) {
      reasonSk = "Účty FortunaSK a NikeSK vyžadujú ručné prihlásenie cez VNC (2FA / zlyhal auto-relogin).";
    } else if (manualVncBooks.length === 1) {
      reasonSk = BLOCKER_LABELS_SK[`session_${manualVncBooks[0]}_manual_vnc_required`];
    } else if (missingBooks.length === 2) {
      reasonSk = "Najprv prihlás oba účty (FortunaSK a NikeSK).";
    } else if (missingBooks.length === 1) {
      reasonSk = `Najprv prihlás účet ${missingBooks[0]}.`;
    } else if (staleBooks.length === 2) {
      reasonSk = "Kontrola relácií FortunaSK a NikeSK je zastaraná — klikni na „Skontrolovať“.";
    } else if (staleBooks.length === 1) {
      reasonSk = BLOCKER_LABELS_SK[`session_${staleBooks[0]}_stale`];
    } else if (blockers.includes("daily_limit_reached")) {
      reasonSk = BLOCKER_LABELS_SK.daily_limit_reached;
    } else if (blockers.length > 0) {
      reasonSk = BLOCKER_LABELS_SK[blockers[0]] || `Aktivácia nie je možná (${blockers[0]}).`;
    } else {
      reasonSk = "Aktivácia živého mikro-pilota momentálne nie je povolená.";
    }
    return { allowed: false, reasonSk, blockers };
  }

  return { allowed: true, reasonSk: "", blockers: [] };
}

export function buildLiveConfirmSummary(statusModel) {
  const stake = Number.isFinite(Number(statusModel?.maxStakeEur)) && Number(statusModel.maxStakeEur) > 0
    ? Number(statusModel.maxStakeEur)
    : DEFAULT_MAX_STAKE_EUR;
  const stakeStr = Number.isInteger(stake) ? String(stake) : stake.toFixed(2).replace(".", ",");
  const limit = Number.isInteger(statusModel?.dailyLimit) && statusModel.dailyLimit > 0
    ? statusModel.dailyLimit
    : DEFAULT_DAILY_LIMIT;
  return `FortunaSK × NikeSK · max ${stakeStr} € · max ${limit}/deň · okamžitý STOP pri chybe`;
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

  return {
    attemptId: id,
    match: matchLabel,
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
  let auditSeq = 0;
  let auditsLoading = false;
  let auditsError = null;

  // Aktívna VNC relácia pre prihlásenie (zo servera alebo po kliknutí na Prihlásiť)
  const vncActive = {}; // { [bookmaker]: { url, sshTunnelCmd, idleTimeoutSec, message } }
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
      throw err;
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
      const msg = (data && (data.message || data.detail || data.error)) || `HTTP ${res.status}`;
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
    if (status?.liveEnabled || !liveGate().allowed || confirmModal.summary !== buildLiveConfirmSummary(status)) {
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
    for (const bk of PILOT_BOOKS) {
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
      const data = await pilotRequest("GET", PILOT_ENDPOINTS.auditsList);
      if (localGen !== gen || seq !== auditSeq || !isUnlocked()) return [];
      const rawItems = Array.isArray(data)
        ? data
        : (Array.isArray(data?.items) ? data.items : data?.audits);
      if (!Array.isArray(rawItems)) throw new Error("Server nevrátil platnú históriu pokusov.");
      audits = rawItems.map(normalizeAuditSummary).filter(Boolean);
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
      await Promise.all([refreshStatus(), refreshAudits()]);
    } else {
      await refreshStatus();
    }
  }

  // ---------------------------------------------------------------------------------------------- akcie relácií (Prihlásiť / Hotovo / Skontrolovať / Odhlásiť)

  async function startLogin(bookmaker) {
    const bk = normalizeBookmakerSlug(bookmaker);
    if (!bk || !isUnlocked() || busyAction) return;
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
        text: `VNC tunel pre ${bk} je aktívny (${vncInfo.url}). Prihlás sa v okne prehliadača a potom klikni na „Hotovo / Skontrolovať“.`,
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

  async function finishLoginAndCheck(bookmaker) {
    const bk = normalizeBookmakerSlug(bookmaker);
    if (!bk || !isUnlocked() || busyAction) return;
    const localGen = gen;
    const reqEpoch = ++statusEpoch;
    abortPendingStatusRefresh();
    const actionKey = `session:${bk}`;
    busyAction = actionKey;
    feedback = null;
    notify();
    try {
      // Podľa v1 kontraktu: 2 sekvenčné POSTy — najprv login-stop, potom check.
      const stopRes = await pilotRequest("POST", PILOT_ENDPOINTS.sessionLoginStop(bk), { body: {} });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      delete vncActive[bk];
      applyStatusPayload(stopRes);

      const checkRes = await pilotRequest("POST", PILOT_ENDPOINTS.sessionCheck(bk), { body: {} });
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      if (!applyStatusPayload(checkRes)) {
        await refreshStatus({ silent: true, expectedEpoch: reqEpoch });
      }
      if (localGen !== gen || reqEpoch !== statusEpoch || !isUnlocked()) return;
      const sess = status?.sessions?.[bk] || normalizeSessionEntry(bk, checkRes?.session || checkRes);
      feedback = statusError
        ? { tone: "warn", text: `Reláciu ${bk} sa po ukončení VNC nepodarilo overiť.` }
        : sess.loggedIn
        ? { tone: "ok", text: `VNC zastavené · ${bk}: ${sess.labelSk}.` }
        : { tone: "warn", text: `VNC zastavené · ${bk}: ${sess.labelSk}${sess.reason ? ` (${sess.reason})` : ""}.` };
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
    const bk = normalizeBookmakerSlug(bookmaker);
    if (!bk || !isUnlocked() || busyAction) return;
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
    const bk = normalizeBookmakerSlug(bookmaker);
    if (!bk || !isUnlocked() || busyAction) return;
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
      const sess = status?.sessions?.[bk] || normalizeSessionEntry(bk, data?.session || data);
      feedback = statusError ? { tone: "warn", text: `Reláciu ${bk} sa nepodarilo overiť.` } : {
        tone: sess.loggedIn ? "ok" : "warn",
        text: `Kontrola ${bk}: ${sess.labelSk}${sess.reason ? ` (${sess.reason})` : ""}.`,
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
    const bk = normalizeBookmakerSlug(bookmaker);
    if (!bk || !isUnlocked() || busyAction) return;
    confirmModal = {
      kind: "logout",
      bookmaker: bk,
      title: `Odhlásiť účet ${bk}?`,
      summary: `Vymaže uložené session cookies pre ${bk} na proxmox2 a prepne mikro-pilot na OFF.`,
      note: "Po odhlásení nebude mikro-pilot aktívny, kým sa znova neprihlásiš cez VNC.",
      confirmLabel: `Odhlásiť ${bk}`,
      confirmCls: "danger",
    };
    syncOverlays({ detail: false, confirm: true, lightbox: false });
  }

  async function executeLogout(bookmaker) {
    const bk = normalizeBookmakerSlug(bookmaker);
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
      feedback = statusError || status?.sessions?.[bk]?.loggedIn || status?.liveEnabled
        ? { tone: "warn", text: `Odhlásenie ${bk} a vypnutie pilota nie sú potvrdené. Obnov stav.` }
        : { tone: "ok", text: `Účet ${bk} bol odhlásený, cookies vymazané a mikro-pilot je OFF.` };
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
    confirmModal = {
      kind: "live-on",
      title: "Aktivovať živý mikro-pilot?",
      summary: buildLiveConfirmSummary(status),
      note: "Aktiváciou povolíš automatické podávanie schválených 2-nohových arbitráží v rámci zobrazených limitov. Kedykoľvek ho zastavíš jedným klikom na NÚDZOVÝ STOP.",
      confirmLabel: "Aktivovať živý pilot (ON)",
      confirmCls: "primary",
    };
    syncOverlays({ detail: false, confirm: true, lightbox: false });
  }

  async function updatePilotConfig(patch, okMessage, actionKey = "config") {
    if (!isUnlocked() || busyAction) return;
    if ((!status || statusError) && !(actionKey === "live-toggle" && patch.live_enabled === false)) return;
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
      const current = {
        live_enabled: status?.liveEnabled,
        dry_run: status?.dryRun,
        acknowledge_halt: status?.mode?.code === "off",
        allow_unverified_pilot: status?.allowUnverified,
        auto_keepalive_enabled: status?.autoKeepaliveEnabled,
        auto_relogin_enabled: status?.autoReloginEnabled,
        active_hours_enabled: status?.activeHoursEnabled,
      };
      feedback = statusError || !Object.entries(patch).every(([key, value]) => current[key] === value)
        ? { tone: "warn", text: "Výsledok zmeny nie je overený. Obnov stav mikro-pilota." }
        : { tone: "ok", text: okMessage };
    } catch (err) {
      if (localGen !== gen || reqEpoch !== statusEpoch || err?.aborted || err?.stale || err?.locked || err?.status === 401 || err?.status === 403) return;
      feedback = { tone: "bad", text: `Zmena nastavenia zlyhala: ${err?.message || "chyba"}` };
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

  async function triggerSessionsKeepalive(bookmaker = null) {
    const bk = bookmaker ? normalizeBookmakerSlug(bookmaker) : null;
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
      const mergedSummary = normalizeAuditSummary({
        ...attemptSummary,
        ...summarySrc,
        attempt_id: data?.attempt_id || summarySrc?.attempt_id || attemptSummary.attemptId,
      }) || attemptSummary;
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
      }
    };
    const onCancel = () => {
      confirmModal = null;
      syncOverlays({ detail: false, confirm: true, lightbox: false });
    };
    return h("div", {
      class: "p-pl-modal-back",
      "data-pilot-modal": cfg.kind === "live-on" ? "confirm-live" : "confirm-logout",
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
              h("span", { class: `pill ${sum.statusTone}` }, sum.statusLabel)),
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
            ? h("div", { class: "banner bad", role: "alert" }, ico("warn", { size: 16 }), h("span", sum.error))
            : null,
          dm.timelineTruncated
            ? h("div", { class: "banner info", role: "note" }, ico("info", { size: 16 }), h("span", "Časová os je skrátená na prvých 500 krokov."))
            : null,
          dm.loading
            ? h("div", { class: "muted", role: "status" }, "Načítavam časovú os krokov a snímky…")
            : dm.error
              ? h("div", { class: "banner bad", role: "alert" }, ico("warn", { size: 16 }), h("span", dm.error))
              : [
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

  // ---------------------------------------------------------------------------------------------- vykreslenie hlavnej sekcie „Automat (Fortuna × Niké)“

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
    const resilience = deriveSessionResilienceDisplay(sess, status);
    const cardTone = (sess.manualVncRequired && !activeVnc)
      ? "is-bad"
      : (sess.state === "needs_attention" || sess.sessionStale)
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
      "data-session-status": sess.state,
      "data-session-stale": sess.sessionStale ? "true" : "false",
      "data-manual-vnc-required": sess.manualVncRequired ? "true" : "false",
      "data-keepalive-status": sess.keepaliveStatus,
      "data-auto-relogin-status": sess.autoReloginStatus,
    },
      h("div", { class: "p-pl-session-top" },
        h("div", { class: "p-pl-session-brand" },
          bookBadge(bk, { size: "sm" }),
          h("span", { class: "p-pl-session-name" }, bk)),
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
          h("span", { class: "p-pl-meta-val num", "data-session-balance": "true" }, sess.balanceText))),
      resilienceNode,
      sess.sessionStale
        ? h("div", { class: "p-pl-session-reason", "data-session-stale-hint": "true" },
          (status?.liveEnabled || status?.dryRun)
            ? "Kontrola relácie je staršia — pri pokuse sa automaticky obnoví, alebo klikni na „Skontrolovať“."
            : "Kontrola relácie je zastaraná — over ju tlačidlom „Skontrolovať“.")
        : null,
      sess.reason && !hideDuplicateReason
        ? h("div", { class: "p-pl-session-reason" }, sess.reason)
        : null,
      h("div", { class: "p-pl-session-actions" },
        btn("Prihlásiť", {
          cls: sess.loggedIn ? "sm" : "sm primary",
          icon: "external",
          disabled: Boolean(busyAction),
          onClick: () => startLogin(bk),
        }),
        btn("Skontrolovať", {
          cls: "sm ghost",
          icon: "refresh",
          disabled: Boolean(busyAction) || Boolean(activeVnc),
          onClick: () => checkSession(bk),
        }),
        btn("Odhlásiť", {
          cls: "sm danger",
          icon: "lock",
          disabled: Boolean(busyAction),
          onClick: () => requestLogout(bk),
        })),
      activeVnc
        ? h("div", { class: "p-pl-vnc-panel", "data-pilot-vnc": bk },
          h("div", { class: "p-pl-vnc-head" },
            h("span", { class: "p-pl-vnc-title" }, `VNC prihlásenie aktívne (${bk})`),
            h("span", { class: "pill ok" }, activeVnc.idleTimeoutSec ? `Tunel · limit ${activeVnc.idleTimeoutSec} s` : "Tunel beží")),
          h("ol", { class: "p-pl-vnc-steps" },
            h("li", "Otvor lokálne VNC pripojenie (alebo skopíruj adresu nižšie)."),
            h("li", "Prihlás sa priamo v okne prehliadača stávkovky — v tomto rozhraní sa žiadne heslo nezadáva ani neukladá."),
            h("li", "Po prihlásení klikni na „Hotovo / Skontrolovať“ (VNC sa bezpečne vypne a overí sa relácia).")),
          activeVnc.message ? h("div", { class: "p-pl-sub" }, activeVnc.message) : null,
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
            })),
          activeVnc.sshTunnelCmd
            ? h("div", { class: "p-pl-vnc-link-row p-pl-ssh-row" },
              h("code", { class: "p-pl-ssh-cmd" }, activeVnc.sshTunnelCmd),
              btn(copiedFlag[`ssh:${bk}`] ? "Skopírované" : "SSH príkaz", {
                cls: "sm ghost",
                icon: copiedFlag[`ssh:${bk}`] ? "check" : "copy",
                onClick: triggerCopyFeedback(`ssh:${bk}`, activeVnc.sshTunnelCmd),
              }))
            : null,
          h("div", { class: "p-pl-vnc-actions" },
            btn(isBusy ? "Overujem…" : "Hotovo / Skontrolovať", {
              cls: "sm primary",
              icon: "check",
              disabled: Boolean(busyAction),
              onClick: () => finishLoginAndCheck(bk),
            }),
            btn("Zrušiť VNC", {
              cls: "sm ghost",
              icon: "x",
              disabled: Boolean(busyAction),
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
    const liveSwitchDisabled = Boolean(busyAction) || (!st.liveEnabled && !gate.allowed);
    const dryRunSwitchDisabled = Boolean(busyAction) || !verified || Boolean(mode.isHalted);
    const limitReached = st.todayCount >= st.dailyLimit;
    const maxStakeStr = Number.isInteger(st.maxStakeEur) ? String(st.maxStakeEur) : st.maxStakeEur.toFixed(2).replace(".", ",");
    const sectionStateCls = mode.isLive ? "is-live" : mode.isHalted ? "is-halted" : "";

    const haltDetail = [
      mode.haltedReason || "Skontroluj posledný pokus v histórii a potvrď zastavenie.",
      mode.haltedAttemptId ? `Pokus: ${mode.haltedAttemptId}` : "",
    ].filter(Boolean).join(" · ");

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
    const unverifiedTooltipText = "Povolí mikro-pilot (FortunaSK × NikeSK) aj pre neoverené pravidlá vyhodnotenia a diagnostickú identitu zápasu (s upozornením v Telegrame). Páry označené ako INCOMPATIBLE a zablokované nezhody zápasov zostávajú natrvalo zablokované.";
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
    const activeHoursWindowText = ah.windowLabel || "08:00 – ~00:00";
    const activeHoursCheckbox = h("input", {
      type: "checkbox",
      id: "p-pl-active-hours",
      "data-pilot-control": "active-hours",
      checked: activeHoursEnabled,
      disabled: Boolean(busyAction) || !verified,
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
        h("span", "Aktívne hodiny (08:00–~00:00)")),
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

    const lastSkipRow = st.lastSkip
      ? h("div", { class: "p-pl-last-skip", "data-pilot-last-skip": "true", "data-skip-reason": st.lastSkip.reasonCode },
        h("span", { class: "p-pl-last-skip-lbl" }, "Posledná preskočená príležitosť:"),
        h("strong", { class: "p-pl-last-skip-match" }, st.lastSkip.match),
        st.lastSkip.roiText ? h("span", { class: "pill" }, st.lastSkip.roiText) : null,
        h("span", { class: "pill warn" }, st.lastSkip.reasonLabelSk),
        h("code", { class: "p-pl-last-skip-code" }, st.lastSkip.reasonCode),
        h("span", { class: "p-pl-last-skip-time" }, st.lastSkip.skippedAtText))
      : null;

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
      lastSkipRow,
      h("div", { class: "p-pl-metrics-row" },
        h("div", { class: "p-pl-pills" },
          h("span", {
            class: `p-pl-metric-pill ${limitReached ? "is-limit" : ""}`.trim(),
            "data-pilot-metric": "daily",
          }, "Dnes: ", h("strong", `${st.todayCount} / ${st.dailyLimit}`), " arbitráží"),
          h("span", {
            class: "p-pl-metric-pill",
            "data-pilot-metric": "max-stake",
          }, "Max vklad: ", h("strong", `${maxStakeStr} €`))),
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

    const keepaliveIntervalMin = Math.max(1, Math.round(st.keepaliveIntervalSec / 60));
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
              title: `Pravidelne udržiava prihlásené relácie FortunaSK a NikeSK nažive (každých ${keepaliveIntervalMin} min, sériovo bez prekryvu).`,
            },
              keepaliveCheckbox,
              h("span", "Automatické udržiavanie relácií")),
            h("span", { class: "p-pl-interval-tag", "data-keepalive-interval": String(st.keepaliveIntervalSec) },
              `každých ${keepaliveIntervalMin} min`)),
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
          title: "Spustiť okamžitú kontrolu a keep-alive pre FortunaSK a NikeSK",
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

    const sessionsGrid = h("div", { class: "p-pl-sessions-grid" },
      ...PILOT_BOOKS.map((bk) => renderSessionCard(bk)));

    const auditsBlock = h("div", { class: "p-pl-audits-block", "data-pilot-audits": "true" },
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
        : audits.length
          ? h("div", { class: "p-pl-audit-list" },
            ...audits.map((a) => h("button", {
              type: "button",
              class: "p-pl-audit-row",
              "data-pilot-audit-id": a.attemptId,
              onclick: () => openAuditDetail(a),
            },
              h("div", { class: "p-pl-audit-main" },
                h("span", { class: "p-pl-audit-match" }, a.match),
                h("span", { class: "p-pl-audit-sub" }, [
                  a.startedAtText,
                  a.stepCount != null ? `${a.stepCount} krokov` : "",
                  a.screenshotCount ? `${a.screenshotCount} snímok` : "",
                ].filter(Boolean).join(" · "))),
              h("div", { class: "p-pl-audit-badges" },
                h("span", { class: `pill ${a.dryRun ? "info" : "ok"}` }, a.dryRun ? "DRY-RUN" : "LIVE"),
                h("span", { class: `pill ${a.statusTone}` }, a.statusLabel)),
              h("div", { class: "p-pl-audit-tickets" },
                h("span", `L1: ${a.leg1TicketId || "–"}`),
                h("span", `L2: ${a.leg2TicketId || "–"}`)),
              ico("right", { size: 15, cls: "p-pl-audit-chev" }))))
          : h("p", { class: "muted", style: { margin: "4px 0 0", fontSize: "13px" } },
            auditsLoading ? "Načítavam históriu pokusov…" : "Zatiaľ žiadne zaznamenané pokusy mikro-pilota."));

    return h("section", {
      class: `card p-pl-section ${sectionStateCls}`.trim(),
      id: "p-bt-pilot-section",
      "data-pilot-mode": badge.code,
      "aria-label": "Automat (Fortuna × Niké)",
    },
      h("div", { class: "p-pl-head" },
        h("div", { class: "p-pl-title-wrap" },
          h("h3", { class: "p-pl-title" }, "Automat (Fortuna × Niké)"),
          h("p", { class: "p-pl-sub" }, "Správa relácií cez VNC bez hesiel v UI, limity mikro-pilota a forenzný audit klikov")),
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
      controlStrip,
      resilienceBar,
      sessionsGrid,
      auditsBlock);
  }

  return {
    load,
    refreshStatus,
    refreshAudits,
    renderSection,
    renderCompactEmergencyStop,
    wipe,
    unmountOverlays,
    isLive: () => Boolean(status?.liveEnabled),
    getStatus: () => status,
    getAudits: () => audits,
    getOpenOverlays: () => ({
      confirm: Boolean(confirmModal),
      detail: Boolean(detailModal),
      lightbox: Boolean(lightbox),
    }),
    getTrackedBlobCount: () => blobCache.size,
  };
}

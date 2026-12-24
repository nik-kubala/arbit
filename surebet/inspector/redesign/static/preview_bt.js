// BetTracker Pro v2 klient pre preview (Tab 4): zamknutie v pamäti, MANUAL_BACKUP_VERIFIED,
// denný limit, pripravenosť, Bankroll/Drawdown, Nedokončené, Očak. vs Realita a offline Výpisy.
// Bezpečnostné pravidlo: kľúč existuje výhradne v lokálnej pamäti modulu; žiadne úložisko ani auto-podávanie.
import { h, render, clear, fmt, ico, btn, bookBadge, bookInfo, sportInfo, emptyState, skeleton } from "./core.js";
import { lineChart } from "./charts.js";
import { createPilotController } from "./preview_pilot.js";

const V2_PREFIX = "/api/bettracker/v2";
const TZ = "Europe/Bratislava";
const DEFAULT_IDLE_MS = 600_000;
export const STATEMENT_MAX_BYTES = 3_670_016; // 3.5 * 1024 * 1024

export const STATEMENT_BOOKS = [
  ["fortuna", "Fortuna"],
  ["nike", "Niké"],
  ["tipos", "Tipos"],
  ["synottip", "SYNOTtip"],
  ["stake", "Stake"],
  ["tipsport", "Tipsport"],
];

export const VALID_STATEMENT_ACTIONS = Object.freeze([
  "attach_external_id",
  "flag_review",
  "acknowledge_match",
  "ignore",
]);

const VALID_STATEMENT_ACTION_SET = new Set(VALID_STATEMENT_ACTIONS);
const HEX64_RE = /^[0-9a-f]{64}$/i;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const CURRENCY_SYMBOLS = {
  EUR: "€",
  USD: "$",
  GBP: "£",
  CZK: "Kč",
};

const SUB_VIEWS = [
  ["tracker", "Prehľad"],
  ["bt-bankroll", "Bankroll"],
  ["bt-actions", "Nedokončené"],
  ["bt-attribution", "Očak. vs Realita"],
  ["bt-statements", "Výpisy"],
];

const VIEW_ALIASES = {
  tracker: "tracker",
  overview: "tracker",
  prehlad: "tracker",
  "bt-bankroll": "bt-bankroll",
  bankroll: "bt-bankroll",
  zostatky: "bt-bankroll",
  "bt-actions": "bt-actions",
  actions: "bt-actions",
  nedokoncene: "bt-actions",
  "bt-attribution": "bt-attribution",
  attribution: "bt-attribution",
  statistiky: "bt-attribution",
  "bt-statements": "bt-statements",
  statements: "bt-statements",
  vypisy: "bt-statements",
};

const ACTION_CATEGORY_LABELS = {
  unknown_submission: "Neisté podanie",
  partial_leg_fill: "Čiastočné vyplnenie",
  settled_unpaid: "Vyhodnotené bez platby",
  stale_balance: "Zastaraný zostatok",
  open_review: "Otvorená revízia",
  in_progress_submission: "Rozpracované podanie",
  restore_pending: "Čaká na obnovu",
  backup_required: "Záloha chýba",
};

const SEVERITY_META = {
  critical: { label: "Kritické", tone: "bad" },
  high: { label: "Vysoké", tone: "warn" },
  medium: { label: "Stredné", tone: "info" },
  low: { label: "Nízke", tone: "" },
};

export const ATTRIBUTION_BUCKETS = [
  ["odds_drift", "Posun kurzu"],
  ["rounding", "Zaokrúhlenie"],
  ["fees_deductions", "Poplatky a zrážky"],
  ["capped_reduced_stake", "Znížený vklad"],
  ["partial_execution", "Čiastočná realizácia"],
  ["refund_void", "Vratka / void"],
  ["settlement_variance", "Rozdiel vyhodnotenia"],
  ["unexplained_variance", "Nevysvetlená odchýlka"],
];

const STATEMENT_CLASS_META = {
  exact_match: { label: "Presná zhoda", tone: "ok" },
  discrepancy: { label: "Rozdiel polí", tone: "bad" },
  ambiguous: { label: "Nejednoznačné", tone: "warn" },
  unmatched_statement: { label: "Len vo výpise", tone: "info" },
  unmatched_ledger: { label: "Len v knihe", tone: "info" },
  balance_only_row: { label: "Len zostatok", tone: "" },
};

const STATEMENT_ACTION_LABELS = {
  attach_external_id: "Pripojiť externé ID",
  acknowledge_match: "Potvrdiť zhodu",
  flag_review: "Otvoriť revíziu",
  ignore: "Ignorovať",
};

const OP_STATE_META = {
  closed: { label: "Vyhodnotené", tone: "ok", open: false },
  fully_settled: { label: "Vyhodnotené", tone: "ok", open: false },
  fully_refunded: { label: "Vrátené", tone: "warn", open: false },
  abandoned: { label: "Zrušené", tone: "", open: false },
  submission_rejected: { label: "Zamietnuté", tone: "bad", open: false },
  all_accepted: { label: "Otvorené", tone: "info", open: true },
  partially_submitted: { label: "Čiastočné", tone: "warn", open: true },
  partially_refunded: { label: "Čiastočne vrátené", tone: "warn", open: true },
  submission_unknown: { label: "Neisté podanie", tone: "bad", open: true },
  recovery_required: { label: "Vyžaduje kontrolu", tone: "bad", open: true },
  awaiting_manual: { label: "Čaká na podanie", tone: "warn", open: true },
  submitting: { label: "Podáva sa", tone: "warn", open: true },
};

// ---------------------------------------------------------------------------------------------- čisté formátovacie a dátové pomocníky

function groupThousands(intStr) {
  let out = "";
  const len = intStr.length;
  for (let i = 0; i < len; i++) {
    if (i > 0 && (len - i) % 3 === 0) out += " ";
    out += intStr[i];
  }
  return out;
}

/**
 * Presné formátovanie celočíselných minor jednotiek v slovenskom formáte.
 * Príklady: formatMinor(1234) -> "12,34 €", formatMinor(-550) -> "-5,50 €", formatMinor(null) -> "–".
 */
export function formatMinor(minor, scale = 2, currency = "EUR", { sign = false } = {}) {
  if (minor == null || typeof minor === "boolean") return "–";
  let n;
  if (typeof minor === "bigint") {
    n = minor;
  } else if (typeof minor === "number" && Number.isSafeInteger(minor)) {
    n = BigInt(minor);
  } else {
    return "–";
  }
  const sc = Number.isInteger(scale) && scale >= 0 && scale <= 8 ? scale : 2;
  const cur = typeof currency === "string" && currency.trim() ? currency.trim().toUpperCase() : "EUR";
  const sym = CURRENCY_SYMBOLS[cur] || cur;
  const neg = n < 0n;
  const abs = neg ? -n : n;
  const factor = 10n ** BigInt(sc);
  const intPart = groupThousands((abs / factor).toString());
  const fracPart = sc > 0 ? "," + (abs % factor).toString().padStart(sc, "0") : "";
  const prefix = neg ? "-" : sign && n > 0n ? "+" : "";
  return `${prefix}${intPart}${fracPart} ${sym}`;
}

/**
 * Očistí medzery a overí 64-znakový hexadecimálny prístupový kľúč.
 */
export function normalizeUnlockKey(raw) {
  if (typeof raw !== "string") {
    return { ok: false, key: null, error: "Zadaj 64-znakový hexadecimálny kľúč." };
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return { ok: false, key: null, error: "Zadaj prístupový kľúč (64 hex znakov)." };
  }
  if (!HEX64_RE.test(trimmed)) {
    return { ok: false, key: null, error: "Kľúč musí mať presne 64 hex znakov (0–9, a–f)." };
  }
  return { ok: true, key: trimmed.toLowerCase(), error: null };
}

/**
 * Odvodí stav zálohy a prevádzkový režim z /readiness, /overview a /daily.
 */
export function deriveBackupStatus(readiness, overview, daily) {
  const stopped = Boolean(readiness?.stopped ?? overview?.stopped ?? daily?.stopped);
  const restorePending = Boolean(readiness?.restore_pending ?? overview?.restore_pending);
  const backup = readiness?.backup || overview?.backup_meta || daily?.backup_meta || null;
  const backupVerified = backup
    ? Boolean(backup.verified)
    : Boolean(overview?.backup_verified ?? daily?.backup_verified);

  let modeLabel = readiness?.mode_label || null;
  if (!modeLabel) {
    if (stopped) modeLabel = "STOPPED";
    else if (restorePending) modeLabel = "RESTORE_PENDING";
    else if (backupVerified) modeLabel = "MANUAL_BACKUP_VERIFIED";
    else modeLabel = "MANUAL_FACTS_ONLY";
  }

  const metaBits = [];
  if (backup?.latest_filename) metaBits.push(`Súbor: ${backup.latest_filename}`);
  if (backup?.last_seq != null) metaBits.push(`seq ${backup.last_seq}`);
  if (backup?.age_seconds != null) metaBits.push(`vek ${fmt.age(Number(backup.age_seconds))}`);
  if (backup?.sha256_prefix) metaBits.push(`SHA-256 ${backup.sha256_prefix}…`);

  if (modeLabel === "STOPPED") {
    return {
      modeLabel: "STOPPED",
      tone: "bad",
      labelSk: "Pozastavené (STOPPED)",
      newExposureAllowed: false,
      detail: "BetTracker je v stave STOP — nová expozícia je zablokovaná.",
    };
  }
  if (modeLabel === "RESTORE_PENDING") {
    return {
      modeLabel: "RESTORE_PENDING",
      tone: "bad",
      labelSk: "Čaká na obnovu",
      newExposureAllowed: false,
      detail: "Po obnove zálohy je potrebné porovnať zostatky všetkých kont.",
    };
  }
  if (modeLabel === "MANUAL_BACKUP_VERIFIED") {
    const allowed = typeof readiness?.new_exposure_allowed === "boolean"
      ? readiness.new_exposure_allowed && !stopped && !restorePending
      : !stopped && !restorePending && backupVerified;
    return {
      modeLabel: "MANUAL_BACKUP_VERIFIED",
      tone: "ok",
      labelSk: "Záloha overená (MANUAL_BACKUP_VERIFIED)",
      newExposureAllowed: allowed,
      detail: metaBits.length
        ? `Overená denná záloha · ${metaBits.join(" · ")}`
        : "Denná záloha je overená; ručná evidencia aj nová expozícia sú povolené.",
    };
  }
  return {
    modeLabel: "MANUAL_FACTS_ONLY",
    tone: "warn",
    labelSk: "Iba evidencia (MANUAL_FACTS_ONLY)",
    newExposureAllowed: false,
    detail: backup?.verify_error
      || "Chýba overená denná záloha — povolená je iba evidencia faktov bez novej expozície.",
  };
}

/**
 * Odvodí zhrnutie pripravenosti pre hlavičkový indikátor a rozbaľovací panel.
 */
export function deriveReadinessSummary(readiness) {
  if (!readiness || typeof readiness !== "object") {
    return {
      ok: false,
      tone: "warn",
      labelSk: "Pripravenosť neznáma",
      blockersCount: 0,
      checks: [],
      remediationSteps: [],
    };
  }
  const checks = (Array.isArray(readiness.checks) ? readiness.checks : []).map((c) => ({
    id: String(c?.id || ""),
    ok: Boolean(c?.ok),
    severity: c?.severity || (c?.ok ? "ok" : "warn"),
    title: String(c?.title || c?.id || "Kontrola"),
    detail: String(c?.detail || ""),
    remediation: String(c?.remediation || ""),
    targetView: c?.target_view || null,
  }));

  const rawRem = Array.isArray(readiness.remediation_steps) && readiness.remediation_steps.length
    ? readiness.remediation_steps
    : (Array.isArray(readiness.backup?.remediation) ? readiness.backup.remediation : []);
  const remediationSteps = rawRem.filter(Boolean).map((s) => {
    if (typeof s === "string") {
      return { priority: null, code: "", title: "Krok nápravy", actionText: s, targetView: null };
    }
    return {
      priority: s.priority ?? null,
      code: String(s.code || ""),
      title: String(s.title || s.code || "Krok nápravy"),
      actionText: String(s.action_text || s.detail || ""),
      command: s.command ? String(s.command) : null,
      targetView: s.target_view || null,
    };
  });

  const failedChecks = checks.filter((c) => !c.ok);
  const stopped = Boolean(readiness.stopped);
  const restorePending = Boolean(readiness.restore_pending);
  const newExposureAllowed = readiness.new_exposure_allowed !== false;
  let blockersCount = failedChecks.length;
  if (blockersCount === 0 && (stopped || restorePending || !newExposureAllowed)) {
    blockersCount = Math.max(remediationSteps.length, 1);
  }
  const ok = !stopped && !restorePending && newExposureAllowed && failedChecks.length === 0;
  const hasCritical = stopped || restorePending || !newExposureAllowed
    || failedChecks.some((c) => c.severity === "critical" || c.severity === "bad");
  const tone = ok ? "ok" : hasCritical ? "bad" : "warn";

  let labelSk = "Pripravené";
  if (stopped) labelSk = "Zastavené (STOP)";
  else if (restorePending) labelSk = "Čaká na obnovu";
  else if (!newExposureAllowed) labelSk = `Blokované (${blockersCount})`;
  else if (!ok) labelSk = `Upozornenia (${blockersCount})`;

  return { ok, tone, labelSk, blockersCount, checks, remediationSteps };
}

/**
 * Extrahuje denný súhrn a denný limit (X / limit) z odpovede /api/bettracker/v2/daily.
 */
export function deriveDailySummary(daily) {
  const byCur = Array.isArray(daily?.totals_by_currency) ? daily.totals_by_currency : [];
  const row = byCur.find((t) => String(t?.currency || "").toUpperCase() === "EUR") || byCur[0] || null;
  const currency = row?.currency ? String(row.currency).toUpperCase() : "EUR";
  const scale = Number.isInteger(row?.scale) ? row.scale : 2;
  const pv = daily?.placed_vs_limit || {};
  const placedCount = Number.isSafeInteger(pv.count) ? pv.count : 0;
  const rawLimit = pv.limit !== undefined ? pv.limit : daily?.policy?.daily_limit;
  const dailyLimit = Number.isSafeInteger(rawLimit) && rawLimit > 0 ? rawLimit : null;
  const limitRemaining = Number.isSafeInteger(pv.remaining)
    ? pv.remaining
    : dailyLimit != null ? Math.max(0, dailyLimit - placedCount) : null;
  const limitExceeded = typeof pv.exceeded === "boolean"
    ? pv.exceeded
    : dailyLimit != null ? placedCount >= dailyLimit : false;
  const limitText = dailyLimit != null ? `${placedCount} / ${dailyLimit}` : `${placedCount} / –`;
  const roiNum = parseFiniteNum(row?.roi_pct);

  return {
    date: daily?.date || null,
    currency,
    scale,
    pnlMinor: Number.isSafeInteger(row?.pnl_minor) ? row.pnl_minor : null,
    turnoverMinor: Number.isSafeInteger(row?.turnover_minor) ? row.turnover_minor : null,
    roiPct: roiNum,
    openCount: Number.isSafeInteger(row?.open_count) ? row.open_count : 0,
    activeExposureMinor: Number.isSafeInteger(row?.active_exposure_minor)
      ? row.active_exposure_minor
      : Number.isSafeInteger(row?.open_stake_minor) ? row.open_stake_minor : 0,
    placedCount,
    dailyLimit,
    limitRemaining,
    limitExceeded,
    limitText,
  };
}

/**
 * Formátuje skutočný realizovaný P/L v atribúcii.
 * Pre nevyhodnotené operácie (status === 'unsettled' alebo final_pnl_minor == null) VŽDY vracia 'Nevyhodnotené' — nikdy '0,00 €'.
 */
export function formatAttributionPnl(item) {
  if (!item || item.status === "unsettled" || item.final_pnl_minor == null) {
    return "Nevyhodnotené";
  }
  if (!Number.isSafeInteger(item.final_pnl_minor)) {
    return "Nevyhodnotené";
  }
  return formatMinor(item.final_pnl_minor, item.scale ?? 2, item.currency || "EUR");
}

/**
 * Validuje súbor výpisu na strane klienta (.csv alebo .xlsx, max 3,5 MiB).
 */
export function validateStatementFile(file) {
  if (!file || typeof file !== "object") {
    return { ok: false, error: "Vyber lokálny súbor výpisu (.csv alebo .xlsx)." };
  }
  const name = String(file.name || "").trim();
  if (!name) {
    return { ok: false, error: "Súbor výpisu nemá platný názov." };
  }
  const lower = name.toLowerCase();
  if (!lower.endsWith(".csv") && !lower.endsWith(".xlsx")) {
    return { ok: false, error: "Nepodporovaný formát súboru. Podporované sú iba .csv a .xlsx." };
  }
  const size = Number(file.size);
  if (!Number.isFinite(size) || size < 0) {
    return { ok: false, error: "Nepodarilo sa overiť veľkosť súboru." };
  }
  if (size === 0) {
    return { ok: false, error: "Súbor výpisu je prázdny." };
  }
  if (size > STATEMENT_MAX_BYTES) {
    return { ok: false, error: "Súbor prekračuje maximálnu veľkosť 3,5 MiB (3 670 016 B)." };
  }
  return { ok: true, error: null, ext: lower.endsWith(".xlsx") ? "xlsx" : "csv", size };
}

/**
 * Zostaví presnú JSON obálku pre POST /api/bettracker/v2/statements/confirm.
 */
export function buildStatementConfirmPayload({
  requestId,
  previewId,
  bookmaker,
  filename,
  contentBase64,
  selections,
  account,
  currency,
  sheet,
} = {}) {
  const rid = typeof requestId === "string" ? requestId.trim().toLowerCase() : "";
  if (!UUID_RE.test(rid)) {
    throw new Error("Neplatné request_id (vyžaduje sa UUID4).");
  }
  const pid = typeof previewId === "string" ? previewId.trim() : "";
  if (!pid) throw new Error("Chýba preview_id.");
  const bk = typeof bookmaker === "string" ? bookmaker.trim().toLowerCase() : "";
  if (!bk) throw new Error("Chýba stávkovka.");
  const fn = typeof filename === "string" ? filename.trim() : "";
  if (!fn || fn.length > 256) throw new Error("Neplatný názov súboru.");
  const b64 = typeof contentBase64 === "string" ? contentBase64 : "";
  if (!b64) throw new Error("Chýba obsah súboru (content_base64).");
  if (!Array.isArray(selections)) throw new Error("Chýba zoznam výberov (selections).");

  const normalizedSelections = selections.map((s) => {
    if (!s || typeof s !== "object") throw new Error("Neplatná položka výberu.");
    const rowId = String(s.row_id ?? s.rowId ?? "").trim();
    if (!rowId) throw new Error("Výberu chýba row_id.");
    const action = String(s.action || "").trim();
    if (!VALID_STATEMENT_ACTION_SET.has(action)) {
      throw new Error(`Nepovolená akcia výpisu: ${action || "(prázdna)"}.`);
    }
    const entry = { row_id: rowId, action };
    const ticketId = s.ticket_id ?? s.ticketId;
    if (action !== "ignore" && ticketId != null && String(ticketId).trim() !== "") {
      entry.ticket_id = String(ticketId).trim();
    }
    if (typeof s.note === "string" && s.note.trim()) {
      entry.note = s.note.trim().slice(0, 200);
    }
    return entry;
  });

  const payload = {
    request_id: rid,
    confirmed: true,
    preview_id: pid,
    bookmaker: bk,
    filename: fn,
    content_base64: b64,
    selections: normalizedSelections,
  };
  if (account != null && String(account).trim() !== "") {
    payload.account = String(account).trim();
  }
  if (currency != null && String(currency).trim() !== "") {
    payload.currency = String(currency).trim().toUpperCase();
  }
  if (sheet !== undefined && sheet !== null && sheet !== "") {
    payload.sheet = sheet;
  }
  return payload;
}

// ---------------------------------------------------------------------------------------------- interné pomocníky UI

function normalizeView(v) {
  const clean = String(v || "").replace(/^#\/?/, "").trim().toLowerCase();
  return VIEW_ALIASES[clean] || "tracker";
}

function generateUuid() {
  if (globalThis.crypto && typeof globalThis.crypto.randomUUID === "function") {
    return globalThis.crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (globalThis.crypto && typeof globalThis.crypto.getRandomValues === "function") {
    globalThis.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i++) bytes[i] = Math.floor(Math.random() * 256);
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function arrayBufferToBase64(buf) {
  const bytes = new Uint8Array(buf);
  const chunk = 0x8000;
  let bin = "";
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

function fmtUsShort(us) {
  if (!Number.isSafeInteger(us)) return "–";
  const d = new Date(us / 1000);
  try {
    return new Intl.DateTimeFormat("sk-SK", {
      timeZone: TZ, day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit",
    }).format(d);
  } catch {
    return fmt.dateTime(us / 1e6);
  }
}

function fmtDateShort(us) {
  if (!Number.isSafeInteger(us)) return "–";
  const d = new Date(us / 1000);
  try {
    return new Intl.DateTimeFormat("sk-SK", {
      timeZone: TZ, day: "2-digit", month: "2-digit",
    }).format(d);
  } catch {
    return `${d.getDate()}. ${d.getMonth() + 1}.`;
  }
}

function parseFiniteNum(v) {
  if (v == null || v === "" || typeof v === "boolean") return null;
  if (typeof v === "string" && v.trim() === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

export function fmtPct(pct, bps) {
  const p = parseFiniteNum(pct);
  if (p !== null) return fmt.pct(p);
  const b = parseFiniteNum(bps);
  if (b !== null) return fmt.pct(b / 100);
  return "–";
}

function pnlToneClass(minor) {
  if (!Number.isSafeInteger(minor) || minor === 0) return "";
  return minor > 0 ? "pos" : "neg";
}

function pickCurrencyRow(list, preferred = "EUR") {
  if (!Array.isArray(list) || !list.length) return null;
  const want = String(preferred || "EUR").toUpperCase();
  return list.find((r) => String(r?.currency || "").toUpperCase() === want) || list[0];
}

function extractWalletFromOverview(overview) {
  const row = pickCurrencyRow(overview?.totals_by_currency, "EUR");
  if (!row) {
    return { locked: false, availableMinor: 0, currency: "EUR", scale: 2, label: formatMinor(0, 2, "EUR") };
  }
  const currency = String(row.currency || "EUR").toUpperCase();
  const scale = Number.isInteger(row.scale) ? row.scale : 2;
  const availableMinor = Number.isSafeInteger(row.available)
    ? row.available
    : Number.isSafeInteger(row.available_minor) ? row.available_minor : 0;
  return {
    locked: false,
    availableMinor,
    currency,
    scale,
    label: formatMinor(availableMinor, scale, currency),
  };
}

function opTitle(op, attr = null) {
  if (op?.event_label) return op.event_label;
  const s = op?.snapshot;
  if (s?.home && s?.away) return `${s.home} – ${s.away}`;
  if (s?.event_name) return s.event_name;
  if (Array.isArray(s?.legs) && s.legs[0]?.event_name) return s.legs[0].event_name;
  if (attr?.event_label) return attr.event_label;
  return op?.id || "Operácia";
}

function opStakeMinor(op, attr = null) {
  if (Number.isSafeInteger(op?.actual_stake_minor)) return op.actual_stake_minor;
  if (Number.isSafeInteger(op?.stake_minor)) return op.stake_minor;
  if (Number.isSafeInteger(op?.plan_stake_minor)) return op.plan_stake_minor;
  if (Number.isSafeInteger(attr?.actual_stake_minor) && attr.actual_stake_minor > 0) return attr.actual_stake_minor;
  if (Number.isSafeInteger(attr?.plan_stake_minor) && attr.plan_stake_minor > 0) return attr.plan_stake_minor;
  if (Array.isArray(op?.tickets) && op.tickets.length) {
    let sum = 0;
    let found = false;
    for (const t of op.tickets) {
      const m = Number.isSafeInteger(t?.accepted_minor) ? t.accepted_minor
        : Number.isSafeInteger(t?.planned_minor) ? t.planned_minor : null;
      if (m != null) { sum += m; found = true; }
    }
    if (found) return sum;
  }
  return null;
}

function opRealizedPnl(op, attr = null) {
  const st = OP_STATE_META[op?.state] || { label: op?.state || "Otvorené", tone: "", open: !op?.closed_us };
  const cur = op?.currency || attr?.currency || "EUR";
  const sc = Number.isInteger(op?.scale) ? op.scale : (Number.isInteger(attr?.scale) ? attr.scale : 2);
  if (attr && typeof attr === "object") {
    if (attr.status === "settled" && Number.isSafeInteger(attr.final_pnl_minor)) {
      return { text: formatMinor(attr.final_pnl_minor, sc, cur, { sign: true }), cls: pnlToneClass(attr.final_pnl_minor) };
    }
    if (attr.status === "unsettled") {
      return { text: st.open ? "Otvorené" : "Nevyhodnotené", cls: "muted" };
    }
  }
  if (!st.open) {
    const raw = Number.isSafeInteger(op?.final_pnl_minor) ? op.final_pnl_minor
      : Number.isSafeInteger(op?.realized_pnl_minor) ? op.realized_pnl_minor
      : Number.isSafeInteger(op?.pnl_minor) ? op.pnl_minor : null;
    if (raw != null) return { text: formatMinor(raw, sc, cur, { sign: true }), cls: pnlToneClass(raw) };
    if (Array.isArray(op?.tickets) && op.tickets.length && op.tickets.every((t) => Number.isSafeInteger(t?.pnl))) {
      const sum = op.tickets.reduce((a, t) => a + t.pnl, 0);
      return { text: formatMinor(sum, sc, cur, { sign: true }), cls: pnlToneClass(sum) };
    }
    return { text: "–", cls: "muted" };
  }
  return { text: "Otvorené", cls: "muted" };
}

function isAcceptedTicket(rec) {
  if (!rec || typeof rec !== "object") return false;
  if (rec.kind === "cashflow") return false;
  return !rec.submission || rec.submission === "accepted";
}

function canAttachExternalId(row, selectedTicketId = null) {
  if (!row || row.classification === "balance_only_row" || row.informational_only === true) return false;
  const stmtHasExt = Boolean(row.statement && (row.statement.external_ticket_id || row.statement.ticket_id));
  if (!stmtHasExt) return false;
  if (row.classification === "ambiguous") {
    const cands = Array.isArray(row.candidates) ? row.candidates : [];
    if (selectedTicketId) {
      const cand = cands.find((c) => (c.ticket_id || c.id) === selectedTicketId);
      return isAcceptedTicket(cand);
    }
    return cands.some((c) => isAcceptedTicket(c));
  }
  return isAcceptedTicket(row.ledger_match);
}

function allowedActionsForRow(row, selectedTicketId = null) {
  if (row?.classification === "balance_only_row") return ["ignore"];
  const allowAttach = canAttachExternalId(row, selectedTicketId);
  let base = null;
  if (Array.isArray(row?.allowed_actions) && row.allowed_actions.length) {
    const filtered = row.allowed_actions.filter((a) => VALID_STATEMENT_ACTION_SET.has(a));
    if (filtered.length) base = filtered;
  }
  if (!base) {
    const cls = row?.classification;
    if (cls === "exact_match") {
      base = ["attach_external_id", "acknowledge_match", "ignore"];
    } else if (cls === "discrepancy") {
      base = ["flag_review", "attach_external_id", "acknowledge_match", "ignore"];
    } else if (cls === "ambiguous") {
      base = ["ignore", "attach_external_id", "acknowledge_match", "flag_review"];
    } else {
      base = ["flag_review", "ignore"];
    }
  }
  const guarded = allowAttach ? base : base.filter((a) => a !== "attach_external_id");
  return guarded.length ? guarded : ["ignore"];
}

function defaultSelectionForRow(row) {
  const allowed = allowedActionsForRow(row);
  if (row?.classification === "balance_only_row") {
    return { action: "ignore", ticket_id: null, note: "" };
  }
  if (row?.classification === "exact_match") {
    const lm = row.ledger_match || {};
    const tid = lm.ticket_id || lm.id || null;
    const ledExt = lm.external_ticket_id || lm.external_id;
    const wantAttach = !ledExt && allowed.includes("attach_external_id") && Boolean(tid);
    const action = wantAttach ? "attach_external_id"
      : allowed.includes("acknowledge_match") ? "acknowledge_match" : allowed[0];
    return { action, ticket_id: tid, note: "" };
  }
  if (row?.classification === "discrepancy") {
    const lm = row.ledger_match || {};
    const action = allowed.includes("flag_review") ? "flag_review" : allowed[0];
    return { action, ticket_id: lm.ticket_id || lm.id || null, note: "" };
  }
  // Nejednoznačný riadok sa nikdy automaticky nespáruje — operátor musí vedome vybrať kandidáta.
  return { action: allowed.includes("ignore") ? "ignore" : allowed[0], ticket_id: null, note: "" };
}

function formatStatementSide(obj, cur, sc) {
  if (!obj || typeof obj !== "object") return "–";
  const bits = [];
  const ext = obj.external_ticket_id || obj.ticket_id || obj.external_id;
  if (ext) bits.push(String(ext));
  const stakeVal = Number.isSafeInteger(obj.stake_minor) ? obj.stake_minor
    : Number.isSafeInteger(obj.accepted_minor) ? obj.accepted_minor : null;
  if (stakeVal != null) bits.push(`vklad ${formatMinor(stakeVal, sc, cur)}`);
  if (Number.isSafeInteger(obj.payout_minor)) bits.push(`výplata ${formatMinor(obj.payout_minor, sc, cur)}`);
  if (Number.isSafeInteger(obj.amount_minor) && obj.stake_minor == null && obj.payout_minor == null) {
    bits.push(`suma ${formatMinor(obj.amount_minor, sc, cur)}`);
  }
  if (obj.odds != null) bits.push(`@ ${obj.odds}`);
  const stLabel = obj.status || obj.canonical_status || obj.submission;
  if (stLabel) bits.push(String(stLabel));
  if (Number.isSafeInteger(obj.balance_minor)) bits.push(`zostatok ${formatMinor(obj.balance_minor, sc, cur)}`);
  if (obj.timestamp_iso || obj.timestamp) bits.push(String(obj.timestamp_iso || obj.timestamp));
  else if (Number.isSafeInteger(obj.timestamp_us)) bits.push(fmtUsShort(obj.timestamp_us));
  return bits.join(" · ") || "–";
}

function kpiCard(label, value, sub, iconName, { valueCls = "", cardCls = "" } = {}) {
  return h("div", { class: `card card-pad bt-stat p-bt-stat ${cardCls}`.trim() },
    h("div", { class: "bt-stat-top" },
      h("span", { class: "bt-stat-label" }, label),
      ico(iconName, { size: 16 })),
    h("div", { class: `bt-stat-value num ${valueCls}`.trim() }, value),
    sub ? h("div", { class: "bt-stat-sub muted" }, sub) : null);
}

// ---------------------------------------------------------------------------------------------- hlavný kontrolér BetTracker v2

export function createBetTrackerV2Controller({
  fetchFn = null,
  metaFetchFn = null,
  onWalletChange = null,
  idleMs = DEFAULT_IDLE_MS,
  pilotAvailable = null,
} = {}) {
  // Kľúč vlastníka existuje VÝHRADNE v tejto uzatvorenej premennej v RAM.
  let authKey = null;
  let generation = 0;
  let viewRequestSeq = 0;
  let mountedRoot = null;
  let currentView = "tracker";
  let readinessOpen = false;
  let lockError = null;
  let unlockBusy = false;
  let viewLoading = false;
  let viewError = null;
  let bankrollCurrency = "";
  let idleTimer = null;
  let idleDeadline = 0;
  let listenersBound = false;

  const initialPilotAvailable = typeof pilotAvailable === "boolean" ? pilotAvailable : null;
  let resolvedPilotAvailable = initialPilotAvailable;
  let pilotMetaChecked = initialPilotAvailable !== null;
  let pilotProbePromise = null;

  const pilotCtrl = createPilotController({
    getAuthKey: () => authKey,
    fetchFn,
    onChange: () => { if (mountedRoot) paint(); },
    onSynced: () => loadViewData(currentView, { force: true }),
    onAuthRejected: () => {
      if (authKey) wipeState("Oprávnenie bolo odmietnuté. Zadaj kľúč znova.");
    },
  });

  const cache = {
    overview: null,
    daily: null,
    readiness: null,
    operations: null,
    overviewAttribution: null,
    bankroll: null,
    actions: null,
    attribution: null,
    stmtFile: null,
    stmtPreview: null,
    stmtSelections: {},
    stmtFilter: "all",
    stmtResult: null,
    stmtError: null,
    stmtBook: "fortuna",
    stmtAccount: "",
    stmtCurrency: "EUR",
    stmtBusy: false,
  };

  function getFetch() {
    return fetchFn || globalThis.fetch;
  }

  function notifyWallet(state) {
    if (typeof onWalletChange === "function") {
      try { onWalletChange(state); } catch { /* izolácia volajúceho */ }
    }
  }

  function notifyLockedWallet() {
    notifyWallet({ locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });
  }

  function clearIdleTimer() {
    if (idleTimer != null) {
      clearTimeout(idleTimer);
      idleTimer = null;
    }
  }

  function armIdle(msOverride = null) {
    clearIdleTimer();
    if (!authKey) return;
    const wait = msOverride != null ? Math.max(1, msOverride) : idleMs;
    if (!Number.isFinite(wait) || wait <= 0) return;
    idleDeadline = Date.now() + wait;
    idleTimer = setTimeout(() => {
      if (authKey) {
        wipeState("Relácia sa po 10 minútach nečinnosti zamkla. Zadaj kľúč znova.");
      }
    }, wait);
    if (idleTimer && typeof idleTimer.unref === "function") {
      idleTimer.unref();
    }
  }

  const onUserActivity = () => {
    if (authKey) armIdle();
  };
  const onPageHide = () => {
    if (authKey || unlockBusy) wipeState(null);
  };

  function bindGlobalListeners() {
    if (listenersBound) return;
    listenersBound = true;
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("pointerdown", onUserActivity, { passive: true });
      document.addEventListener("keydown", onUserActivity, { passive: true });
    }
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("pagehide", onPageHide);
    }
  }

  function unbindGlobalListeners() {
    if (!listenersBound) return;
    listenersBound = false;
    if (typeof document !== "undefined" && typeof document.removeEventListener === "function") {
      document.removeEventListener("pointerdown", onUserActivity);
      document.removeEventListener("keydown", onUserActivity);
    }
    if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("pagehide", onPageHide);
    }
  }

  function resetCache() {
    cache.overview = null;
    cache.daily = null;
    cache.readiness = null;
    cache.operations = null;
    cache.overviewAttribution = null;
    cache.bankroll = null;
    cache.actions = null;
    cache.attribution = null;
    cache.stmtFile = null;
    cache.stmtPreview = null;
    cache.stmtSelections = {};
    cache.stmtFilter = "all";
    cache.stmtResult = null;
    cache.stmtError = null;
    cache.stmtBook = "fortuna";
    cache.stmtAccount = "";
    cache.stmtCurrency = "EUR";
    cache.stmtBusy = false;
    readinessOpen = false;
    viewLoading = false;
    viewError = null;
    bankrollCurrency = "";
  }

  function wipeState(message = null) {
    authKey = null;
    generation += 1;
    viewRequestSeq += 1;
    clearIdleTimer();
    unbindGlobalListeners();
    idleDeadline = 0;
    unlockBusy = false;
    lockError = message || null;
    resolvedPilotAvailable = initialPilotAvailable;
    pilotMetaChecked = initialPilotAvailable !== null;
    pilotProbePromise = null;
    pilotCtrl.wipe();
    resetCache();
    if (mountedRoot) clear(mountedRoot);
    notifyLockedWallet();
    if (mountedRoot) paint();
  }

  async function ensurePilotAvailability({ force = false } = {}) {
    if (!authKey) return false;
    if (force && initialPilotAvailable === null && resolvedPilotAvailable !== true) {
      pilotMetaChecked = false;
    }
    if (pilotMetaChecked) return resolvedPilotAvailable === true;
    const metaFetcher = metaFetchFn || (fetchFn ? null : globalThis.fetch);
    if (typeof metaFetcher !== "function") {
      pilotMetaChecked = true;
      resolvedPilotAvailable = false;
      return false;
    }
    if (!pilotProbePromise) {
      const gen = generation;
      pilotProbePromise = (async () => {
        try {
          // Verejný /api/app/meta — kľúč vlastníka sa sem nikdy neposiela.
          const res = await metaFetcher("/api/app/meta", {
            method: "GET",
            cache: "no-store",
            redirect: "error",
            credentials: "omit",
            headers: { Accept: "application/json" },
          });
          let data = null;
          try {
            if (res && typeof res.json === "function") data = await res.json();
          } catch { /* ignore */ }
          if (!authKey || gen !== generation) return false;
          resolvedPilotAvailable = Boolean(res?.ok && data?.pilot_available === true);
          pilotMetaChecked = true;
          return resolvedPilotAvailable;
        } catch {
          if (gen === generation) {
            resolvedPilotAvailable = false;
            pilotMetaChecked = true;
          }
          return false;
        } finally {
          pilotProbePromise = null;
        }
      })();
    }
    return pilotProbePromise;
  }

  async function apiRequest(method, path, { query = null, body = undefined, token = null } = {}) {
    const gen = generation;
    const explicitToken = typeof token === "string" && token.length > 0 ? token : null;
    const key = explicitToken || authKey;
    if (!key) {
      const err = new Error("Zamknuté");
      err.locked = true;
      throw err;
    }
    let url = V2_PREFIX + path;
    if (query && typeof query === "object") {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(query)) {
        if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
      }
      const s = qs.toString();
      if (s) url += "?" + s;
    }
    const headers = {
      Authorization: `Bearer ${key}`,
      Accept: "application/json",
    };
    const init = {
      method,
      cache: "no-store",
      redirect: "error",
      credentials: "omit",
      headers,
    };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    const fn = getFetch();
    const res = await fn(url, init);
    let data = null;
    try {
      if (res && typeof res.json === "function") data = await res.json();
    } catch { /* ne-JSON odpoveď */ }

    if ((!explicitToken && !authKey) || gen !== generation) {
      const err = new Error("Zamknuté");
      err.stale = true;
      throw err;
    }
    if (res.status === 401 || res.status === 403) {
      wipeState(explicitToken ? "Kľúč bol odmietnutý." : "Oprávnenie bolo odmietnuté. Zadaj kľúč znova.");
      const err = new Error("Kľúč bol odmietnutý.");
      err.status = res.status;
      err.data = data;
      throw err;
    }
    if (!res.ok || (explicitToken && res.status !== 200)) {
      const msg = (data && (data.message || data.error)) || `HTTP ${res.status}`;
      const err = new Error(msg);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  async function safeOptionalGet(path, opts = {}) {
    const gen = generation;
    try {
      const data = await apiRequest("GET", path, opts);
      if (!authKey || gen !== generation) return null;
      return data;
    } catch (err) {
      if (err?.status === 401 || err?.status === 403 || err?.stale || err?.locked) throw err;
      return null;
    }
  }

  async function loadViewData(view, { skipOverview = false, force = false } = {}) {
    if (!authKey) return;
    const gen = generation;
    const seq = ++viewRequestSeq;
    const isStale = () => !authKey || gen !== generation || seq !== viewRequestSeq;
    viewLoading = true;
    viewError = null;
    if (mountedRoot) paint();

    try {
      if (view === "tracker") {
        const pilotTask = ensurePilotAvailability({ force }).then((avail) => {
          if (!isStale() && avail) return pilotCtrl.load({ includeAudits: true });
          return null;
        });
        const [ov, daily, readiness, ops, opsAttr] = await Promise.all([
          !force && skipOverview && cache.overview ? Promise.resolve(cache.overview) : apiRequest("GET", "/overview"),
          safeOptionalGet("/daily"),
          safeOptionalGet("/readiness"),
          safeOptionalGet("/operations", { query: { limit: 20 } }),
          safeOptionalGet("/attribution", { query: { limit: 20 } }),
          pilotTask,
        ]);
        if (isStale()) return;
        cache.overview = ov;
        if (daily !== null) cache.daily = daily;
        if (readiness !== null) cache.readiness = readiness;
        if (ops !== null) cache.operations = ops;
        if (opsAttr !== null) cache.overviewAttribution = opsAttr;
        notifyWallet(extractWalletFromOverview(ov));
      } else if (view === "bt-bankroll") {
        const pilotTask = (force || !pilotMetaChecked || (resolvedPilotAvailable && !pilotCtrl.getStatus()))
          ? ensurePilotAvailability({ force }).then((avail) => {
            if (!isStale() && avail) return pilotCtrl.load({ includeAudits: false });
            return null;
          })
          : Promise.resolve(null);
        const [bankroll, readiness, ov, daily] = await Promise.all([
          apiRequest("GET", "/bankroll"),
          force || !cache.readiness ? safeOptionalGet("/readiness") : Promise.resolve(cache.readiness),
          force ? safeOptionalGet("/overview") : Promise.resolve(null),
          force ? safeOptionalGet("/daily") : Promise.resolve(null),
          pilotTask,
        ]);
        if (isStale()) return;
        cache.bankroll = bankroll;
        if (readiness !== null) cache.readiness = readiness;
        if (ov !== null) {
          cache.overview = ov;
          notifyWallet(extractWalletFromOverview(ov));
        }
        if (daily !== null) cache.daily = daily;
      } else if (view === "bt-actions") {
        const pilotTask = (force || !pilotMetaChecked || (resolvedPilotAvailable && !pilotCtrl.getStatus()))
          ? ensurePilotAvailability({ force }).then((avail) => {
            if (!isStale() && avail) return pilotCtrl.load({ includeAudits: false });
            return null;
          })
          : Promise.resolve(null);
        const [actions, readiness, ov, daily] = await Promise.all([
          apiRequest("GET", "/actions"),
          force || !cache.readiness ? safeOptionalGet("/readiness") : Promise.resolve(cache.readiness),
          force ? safeOptionalGet("/overview") : Promise.resolve(null),
          force ? safeOptionalGet("/daily") : Promise.resolve(null),
          pilotTask,
        ]);
        if (isStale()) return;
        cache.actions = actions;
        if (readiness !== null) cache.readiness = readiness;
        if (ov !== null) {
          cache.overview = ov;
          notifyWallet(extractWalletFromOverview(ov));
        }
        if (daily !== null) cache.daily = daily;
      } else if (view === "bt-attribution") {
        const pilotTask = (force || !pilotMetaChecked || (resolvedPilotAvailable && !pilotCtrl.getStatus()))
          ? ensurePilotAvailability({ force }).then((avail) => {
            if (!isStale() && avail) return pilotCtrl.load({ includeAudits: false });
            return null;
          })
          : Promise.resolve(null);
        const [attribution, readiness, ov, daily] = await Promise.all([
          apiRequest("GET", "/attribution"),
          force || !cache.readiness ? safeOptionalGet("/readiness") : Promise.resolve(cache.readiness),
          force ? safeOptionalGet("/overview") : Promise.resolve(null),
          force ? safeOptionalGet("/daily") : Promise.resolve(null),
          pilotTask,
        ]);
        if (isStale()) return;
        cache.attribution = attribution;
        if (readiness !== null) cache.readiness = readiness;
        if (ov !== null) {
          cache.overview = ov;
          notifyWallet(extractWalletFromOverview(ov));
        }
        if (daily !== null) cache.daily = daily;
      } else if (view === "bt-statements") {
        if (force || !cache.readiness || !pilotMetaChecked) {
          const pilotTask = (force || !pilotMetaChecked || (resolvedPilotAvailable && !pilotCtrl.getStatus()))
            ? ensurePilotAvailability({ force }).then((avail) => {
              if (!isStale() && avail) return pilotCtrl.load({ includeAudits: false });
              return null;
            })
            : Promise.resolve(null);
          const [readiness, ov, daily] = await Promise.all([
            force || !cache.readiness ? safeOptionalGet("/readiness") : Promise.resolve(null),
            force ? safeOptionalGet("/overview") : Promise.resolve(null),
            force ? safeOptionalGet("/daily") : Promise.resolve(null),
            pilotTask,
          ]);
          if (isStale()) return;
          if (readiness !== null) cache.readiness = readiness;
          if (ov !== null) {
            cache.overview = ov;
            notifyWallet(extractWalletFromOverview(ov));
          }
          if (daily !== null) cache.daily = daily;
        }
      }
    } catch (err) {
      if (isStale() || err?.status === 401 || err?.status === 403 || err?.stale) return;
      viewError = err?.message || "Nepodarilo sa načítať dáta BetTrackera.";
    } finally {
      if (!isStale()) {
        viewLoading = false;
        if (mountedRoot) paint();
      }
    }
  }

  async function unlockWithKey(rawKey) {
    const norm = normalizeUnlockKey(rawKey);
    if (!norm.ok) {
      lockError = norm.error;
      if (mountedRoot) paint();
      return { ok: false, error: norm.error };
    }
    if (unlockBusy) {
      return { ok: false, error: "Overovanie kľúča už prebieha." };
    }
    unlockBusy = true;
    lockError = null;
    if (mountedRoot) paint();

    generation += 1;
    const gen = generation;
    try {
      const ov = await apiRequest("GET", "/overview", { token: norm.key });
      if (gen !== generation) {
        return { ok: false, error: "Zamknuté." };
      }
      cache.overview = ov;
      authKey = norm.key;
      unlockBusy = false;
      bindGlobalListeners();
      armIdle();
      notifyWallet(extractWalletFromOverview(ov));
      await loadViewData(currentView, { skipOverview: true });
      if (!authKey || gen !== generation) {
        return { ok: false, status: 403, error: lockError || "Zamknuté." };
      }
      return { ok: true, overview: ov };
    } catch (err) {
      if (gen === generation) {
        const msg = err?.status === 401 || err?.status === 403
          ? "Kľúč bol odmietnutý."
          : `BetTracker sa nepodarilo odomknúť: ${err?.message || "chyba siete"}`;
        wipeState(msg);
      }
      return { ok: false, status: err?.status || null, error: lockError || err?.message || "Odomknutie zlyhalo." };
    }
  }

  function switchView(nextView) {
    const target = normalizeView(nextView);
    currentView = target;
    viewError = null;
    viewRequestSeq += 1;
    if (typeof window !== "undefined" && window.location?.pathname?.endsWith("preview.html")) {
      try { window.history?.replaceState?.(null, "", `static/preview.html#${target}`); } catch { /* ignore */ }
    }
    if (authKey && !unlockBusy) {
      armIdle();
      loadViewData(target);
    } else if (mountedRoot) {
      paint();
    }
  }

  // ---------------------------------------------------------------------------------------------- vykreslenie pohľadov

  function renderLockView() {
    const input = h("input", {
      class: "input p-bt-key-input",
      id: "p-bt-key-input",
      type: "password",
      name: "bt-key",
      autocomplete: "off",
      spellcheck: "false",
      maxlength: "128",
      placeholder: "64 hex znakov (0–9, a–f)",
      "aria-label": "Prístupový kľúč BetTrackera",
      disabled: unlockBusy,
    });
    const form = h("form", {
      class: "p-bt-unlock-form",
      onsubmit: (e) => {
        e.preventDefault();
        const candidate = input.value;
        input.value = "";
        unlockWithKey(candidate);
      },
    },
      h("label", { class: "field" },
        h("span", { class: "lbl" }, "Prístupový kľúč vlastníka"),
        input),
      lockError ? h("div", { class: "banner bad p-bt-lock-err", role: "alert" }, ico("warn", { size: 16 }), h("span", lockError)) : null,
      h("div", { class: "p-bt-unlock-actions" },
        btn(unlockBusy ? "Overujem kľúč…" : "Odomknúť BetTracker", {
          icon: "lock",
          cls: "primary block",
          type: "submit",
          disabled: unlockBusy,
        })));

    return h("div", { class: "p-bt-lock-wrap", "data-bt-state": "locked" },
      h("section", { class: "card p-bt-lock-card", "aria-labelledby": "p-bt-lock-title" },
        h("div", { class: "p-bt-lock-icon" }, ico("lock", { size: 24 })),
        h("h2", { id: "p-bt-lock-title" }, "BetTracker je zamknutý"),
        h("p", { class: "muted p-bt-lock-copy" },
          "Osobné zostatky, P/L a účty sú skryté. Kľúč zostáva výhradne v pamäti karty a po 10 minútach nečinnosti alebo zavretí karty sa okamžite zmaže."),
        form,
        h("div", { class: "p-bt-lock-foot muted" },
          ico("shield", { size: 14 }),
          h("span", "Ručná evidencia bez ukladania kľúča a bez automatického podávania stávok."))));
  }

  function renderReadinessDrawer(rdSum, backupStatus) {
    const backup = cache.readiness?.backup || cache.overview?.backup_meta || cache.daily?.backup_meta || null;
    return h("section", {
      class: "card card-pad p-bt-readiness-drawer",
      id: "p-bt-readiness-drawer",
      "aria-label": "Detail pripravenosti",
    },
      h("div", { class: "p-bt-drawer-head" },
        h("div", null,
          h("h3", "Centrum pripravenosti"),
          h("div", { class: "sub" }, backupStatus.detail)),
        h("span", { class: `pill ${backupStatus.newExposureAllowed ? "ok" : "bad"}` },
          backupStatus.newExposureAllowed ? "Nová expozícia povolená" : "Nová expozícia blokovaná")),
      backup ? h("dl", { class: "kv p-bt-rd-meta" },
        h("dt", "Záloha"), h("dd", backup.verified ? "Overená" : "Chýba / neoverená"),
        backup.latest_filename ? [h("dt", "Súbor"), h("dd", { class: "p-bt-mono" }, backup.latest_filename)] : null,
        backup.last_seq != null ? [h("dt", "Seq"), h("dd", { class: "num p-bt-mono" }, String(backup.last_seq))] : null,
        backup.age_seconds != null ? [h("dt", "Vek"), h("dd", { class: "num" }, fmt.age(Number(backup.age_seconds)))] : null,
        backup.sha256_prefix ? [h("dt", "SHA-256"), h("dd", { class: "p-bt-mono" }, `${backup.sha256_prefix}…`)] : null,
      ) : null,
      rdSum.checks.length ? h("div", { class: "p-bt-rd-block" },
        h("h4", "Kontroly pripravenosti"),
        h("ul", { class: "p-bt-rd-list" },
          ...rdSum.checks.map((c) => h("li", { class: `p-bt-rd-item ${c.ok ? "is-ok" : "is-fail"}` },
            h("span", { class: `dot ${c.ok ? "ok" : c.severity === "critical" || c.severity === "bad" ? "bad" : "warn"}` }),
            h("div", { class: "p-bt-rd-body" },
              h("strong", c.title),
              c.detail ? h("div", { class: "muted" }, c.detail) : null,
              !c.ok && c.remediation ? h("div", { class: "p-bt-rd-remedy" }, c.remediation) : null))))) : null,
      rdSum.remediationSteps.length ? h("div", { class: "p-bt-rd-block" },
        h("h4", "Kroky nápravy"),
        h("ul", { class: "p-bt-rd-list" },
          ...rdSum.remediationSteps.map((s) => h("li", { class: "p-bt-rd-item is-fail" },
            h("span", { class: "dot warn" }),
            h("div", { class: "p-bt-rd-body" },
              h("strong", s.title),
              s.actionText ? h("div", { class: "muted" }, s.actionText) : null,
              s.command ? h("code", { class: "p-bt-code" }, s.command) : null))))) : null);
  }

  function renderStatusHeader() {
    const backupStatus = deriveBackupStatus(cache.readiness, cache.overview, cache.daily);
    const rdSum = deriveReadinessSummary(cache.readiness);
    const actionCount = cache.actions?.counts?.total ?? (Array.isArray(cache.actions?.items) ? cache.actions.items.length : null);

    return h("div", { class: "p-bt-topbar" },
      h("div", { class: "p-bt-status-row" },
        h("div", { class: "p-bt-badges" },
          h("span", {
            class: `pill ${backupStatus.tone} p-bt-mode-pill`,
            title: backupStatus.detail,
            "data-bt-mode": backupStatus.modeLabel,
          }, ico(backupStatus.tone === "ok" ? "shield" : "warn", { size: 13 }), backupStatus.labelSk),
          h("button", {
            type: "button",
            class: `pill ${rdSum.tone} p-bt-rd-toggle`,
            "aria-expanded": String(readinessOpen),
            "aria-controls": "p-bt-readiness-drawer",
            onclick: () => { readinessOpen = !readinessOpen; paint(); },
          },
            h("span", { class: `dot ${rdSum.tone}` }),
            `Pripravenosť: ${rdSum.labelSk}`,
            ico(readinessOpen ? "up" : "down", { size: 13 }))),
        h("div", { class: "p-bt-header-actions" },
          resolvedPilotAvailable ? pilotCtrl.renderCompactEmergencyStop() : null,
          btn("Obnoviť", {
            icon: "refresh",
            cls: "sm ghost",
            disabled: viewLoading,
            onClick: () => loadViewData(currentView, { force: true }),
          }),
          btn("Zamknúť", {
            icon: "lock",
            cls: "sm p-bt-lock-btn",
            onClick: () => wipeState("BetTracker bol zamknutý."),
          }))),
      readinessOpen ? renderReadinessDrawer(rdSum, backupStatus) : null,
      h("div", { class: "bar p-bt-nav-row" },
        h("div", { class: "segments p-bt-segments", role: "tablist", "aria-label": "Sekcie BetTrackera" },
          ...SUB_VIEWS.map(([key, label]) => h("a", {
            href: `static/preview.html#${key}`,
            role: "tab",
            "aria-current": currentView === key ? "page" : null,
            "aria-selected": String(currentView === key),
            "data-bt-view": key,
            onclick: (e) => { e.preventDefault(); switchView(key); },
          },
            label,
            key === "bt-actions" && actionCount > 0
              ? h("span", { class: `p-bt-seg-badge ${cache.actions?.counts?.critical > 0 ? "bad" : "warn"}` }, String(actionCount))
              : null))),
        h("span", { class: "muted p-bt-manual-note" }, "Ručná evidencia · bez auto-podávania")));
  }

  function renderOverviewView() {
    const dailySum = deriveDailySummary(cache.daily);
    const walletRow = pickCurrencyRow(cache.overview?.totals_by_currency, "EUR");
    const wCur = walletRow?.currency || "EUR";
    const wSc = Number.isInteger(walletRow?.scale) ? walletRow.scale : 2;
    const availMinor = Number.isSafeInteger(walletRow?.available) ? walletRow.available : 0;
    const cashMinor = Number.isSafeInteger(walletRow?.cash) ? walletRow.cash : 0;
    const heldMinor = Number.isSafeInteger(walletRow?.held) ? walletRow.held : 0;

    const limitCardCls = dailySum.limitExceeded
      ? "p-bt-stat-exceeded"
      : dailySum.limitRemaining === 1 ? "p-bt-stat-warn" : "";
    const limitValCls = dailySum.limitExceeded ? "neg" : dailySum.limitRemaining === 1 ? "warn" : "";
    const limitSub = dailySum.limitExceeded
      ? "Denný limit vyčerpaný"
      : dailySum.limitRemaining != null
        ? `Zostáva ${dailySum.limitRemaining} z ${dailySum.dailyLimit}`
        : "Bez denného limitu";

    const kpis = h("section", { class: "bt-cards p-bt-kpi-4", "aria-label": "Denný prehľad" },
      kpiCard(
        "Denný P/L",
        formatMinor(dailySum.pnlMinor, dailySum.scale, dailySum.currency, { sign: true }),
        `Obrat ${formatMinor(dailySum.turnoverMinor, dailySum.scale, dailySum.currency)} · ROI ${dailySum.roiPct != null ? fmt.pct(dailySum.roiPct) : "–"}`,
        "trend",
        { valueCls: pnlToneClass(dailySum.pnlMinor) },
      ),
      kpiCard(
        "Denný limit",
        dailySum.limitText,
        limitSub,
        "shield",
        { valueCls: limitValCls, cardCls: limitCardCls },
      ),
      kpiCard(
        "Otvorené stávky / Expozícia",
        `${fmt.num(dailySum.openCount)} · ${formatMinor(dailySum.activeExposureMinor, dailySum.scale, dailySum.currency)}`,
        dailySum.date ? `Deň ${dailySum.date} · aktuálna otvorená expozícia` : "Aktuálna otvorená expozícia",
        "clock",
      ),
      kpiCard(
        "Voľné prostriedky",
        formatMinor(availMinor, wSc, wCur),
        `Hotovosť ${formatMinor(cashMinor, wSc, wCur)} · viazané ${formatMinor(heldMinor, wSc, wCur)}`,
        "wallet",
      ),
    );

    const attrByOpId = new Map();
    for (const src of [cache.attribution?.items, cache.overviewAttribution?.items]) {
      if (!Array.isArray(src)) continue;
      for (const it of src) {
        if (it && typeof it.op_id === "string" && it.op_id) attrByOpId.set(it.op_id, it);
      }
    }

    const ops = Array.isArray(cache.operations?.items) ? cache.operations.items.slice(0, 15) : [];
    const opsSection = h("section", { class: "card card-pad p-bt-panel" },
      h("div", { class: "bt-card-head" },
        h("div", null,
          h("h3", "Posledné operácie"),
          h("div", { class: "sub" }, ops.length ? `Zobrazených ${ops.length} záznamov` : "Evidované operácie z v2 knihy"))),
      ops.length
        ? h("div", { class: "p-bt-op-list" },
          ...ops.map((op) => {
            const attr = attrByOpId.get(op.id || op.op_id) || null;
            const st = OP_STATE_META[op.state] || { label: op.state || "Otvorené", tone: "", open: !op.closed_us };
            const cur = op.currency || attr?.currency || wCur;
            const sc = Number.isInteger(op.scale) ? op.scale : (Number.isInteger(attr?.scale) ? attr.scale : wSc);
            const stake = opStakeMinor(op, attr);
            const realized = opRealizedPnl(op, attr);
            const sportKey = op.snapshot?.sport || attr?.sport;
            const sport = sportKey ? sportInfo(sportKey).label : "";
            const market = op.snapshot?.canonical_market || attr?.market || "";
            const meta = [sport, market, op.created_us ? fmtUsShort(op.created_us) : ""].filter(Boolean).join(" · ");
            return h("div", { class: "p-bt-op-row", "data-op-id": op.id || op.op_id || "" },
              h("div", { class: "p-bt-op-main" },
                h("strong", { class: "p-bt-op-title" }, opTitle(op, attr)),
                meta ? h("span", { class: "muted p-bt-op-meta" }, meta) : null),
              h("span", { class: `pill ${st.tone}` }, st.label),
              h("div", { class: "p-bt-op-nums" },
                stake != null ? h("span", { class: "muted p-bt-op-stake num" }, `Vklad ${formatMinor(stake, sc, cur)}`) : null,
                h("strong", { class: `num ${realized.cls}` }, realized.text)));
          }))
        : emptyState("Zatiaľ žiadne operácie", "Po zaevidovaní prvej operácie v knihe BetTrackera sa zobrazí v tomto prehľade.", "ticket"));

    const pilotSection = resolvedPilotAvailable ? pilotCtrl.renderSection() : null;
    return h("div", { class: "p-bt-stack" }, kpis, opsSection, pilotSection);
  }

  function renderBankrollView() {
    const b = cache.bankroll;
    if (!b || !Array.isArray(b.by_currency) || !b.by_currency.length) {
      return h("section", { class: "card card-pad" },
        emptyState("Zatiaľ bez bankroll dát", "Po pridaní konta a prvého zostatku sa tu zobrazí kapitál, drawdown a koncentrácia.", "wallet"));
    }
    const curObj = pickCurrencyRow(b.by_currency, bankrollCurrency || "EUR");
    const cur = String(curObj.currency || "EUR").toUpperCase();
    const sc = Number.isInteger(curObj.scale) ? curObj.scale : 2;
    const m = (v, opts) => formatMinor(v, sc, cur, opts);

    const ddCurPct = fmtPct(curObj.current_drawdown_pct, curObj.current_drawdown_bps);
    const ddMaxPct = fmtPct(curObj.max_drawdown_pct, curObj.max_drawdown_bps);
    const ddDates = curObj.max_drawdown_peak_us && curObj.max_drawdown_trough_us
      ? `${fmtDateShort(curObj.max_drawdown_peak_us)} → ${fmtDateShort(curObj.max_drawdown_trough_us)}`
      : "Historické maximum";

    const curSwitcher = b.by_currency.length > 1
      ? h("div", { class: "p-bt-chip-row" },
        ...b.by_currency.map((x) => btn(x.currency, {
          cls: `sm chip ${x.currency === cur ? "on" : ""}`,
          onClick: () => { bankrollCurrency = x.currency; paint(); },
        })))
      : null;

    const kpis = h("section", { class: "bt-cards p-bt-kpi-6", "aria-label": "Bankroll a drawdown" },
      kpiCard("Kapitál", m(curObj.capital_minor), `Herné equity ${m(curObj.betting_equity_minor, { sign: true })}`, "wallet"),
      kpiCard("Voľné", m(curObj.available_minor), `Hotovosť ${m(curObj.cash_minor)} · držby ${m(curObj.held_minor)}`, "check"),
      kpiCard("Viazané v stávkach", m(curObj.locked_open_bets_minor), `Otvorené náklady ${m(curObj.open_cost_minor ?? curObj.locked_open_bets_minor)}`, "clock"),
      kpiCard(
        "Aktuálny drawdown",
        `${ddCurPct} · ${m(curObj.current_drawdown_minor)}`,
        `Od vrcholu ${m(curObj.peak_betting_equity_minor)}`,
        "trend",
        { valueCls: (curObj.current_drawdown_minor || 0) > 0 ? "neg" : "pos" },
      ),
      kpiCard(
        "Max. drawdown",
        `${ddMaxPct} · ${m(curObj.max_drawdown_minor)}`,
        ddDates,
        "chart",
        { valueCls: (curObj.max_drawdown_minor || 0) > 0 ? "warn" : "pos" },
      ),
      kpiCard(
        "Zostávajúci rozpočet straty",
        m(curObj.remaining_loss_budget_day_minor),
        `Dnes · týždeň ${m(curObj.remaining_loss_budget_week_minor)}`,
        "shield",
        { valueCls: (curObj.remaining_loss_budget_day_minor ?? 1) <= 0 ? "neg" : "" },
      ),
    );

    const rawCurve = Array.isArray(curObj.equity_curve) ? curObj.equity_curve : [];
    const scaleDiv = 10 ** sc;
    const pts = rawCurve.map((pt, idx) => [
      Number.isSafeInteger(pt.at_us) ? pt.at_us / 1000 : idx,
      Number.isSafeInteger(pt.betting_equity_minor) ? pt.betting_equity_minor / scaleDiv : null,
    ]).filter(([, y]) => y != null);
    const chartWidth = Math.min(760, Math.max(280, (mountedRoot?.clientWidth || 640) - 56));

    const chartCard = h("section", { class: "card card-pad p-bt-panel" },
      h("div", { class: "bt-card-head" },
        h("div", null,
          h("h3", `Krivka herného equity (${cur})`),
          h("div", { class: "sub" }, "Čistý herný výsledok očistený od vkladov a výberov vlastníka")),
        h("span", { class: `pill ${(curObj.betting_equity_minor || 0) >= 0 ? "ok" : "bad"}` },
          m(curObj.betting_equity_minor, { sign: true }))),
      pts.length
        ? lineChart(
          [{ name: "Herné equity", color: "var(--accent)", points: pts, area: true }],
          {
            width: chartWidth,
            height: 220,
            zero: true,
            label: `Krivka herného equity v mene ${cur}`,
            xTicks: pts.length <= 1 ? 1 : Math.min(5, pts.length),
            xFmt: (x) => x > 1e11
              ? fmtDateShort(x > 1e14 ? Math.round(x) : Math.round(x * 1000))
              : `#${Math.round(x)}`,
            yFmt: (y) => formatMinor(Math.round(y * scaleDiv), sc, cur),
          },
        )
        : emptyState("Zatiaľ bez bodov equity", "Krivka sa zobrazí po prvých vyhodnotených operáciách.", "chart"));

    const unbounded = curObj.exposure_bounded === false;
    const exposureCard = h("section", { class: `card card-pad p-bt-exposure-card ${unbounded ? "is-bad" : ""}` },
      h("div", { class: "p-bt-exposure-head" },
        h("div", null,
          h("h3", "Najhoršia otvorená expozícia"),
          h("div", { class: "sub" }, "Vrátane ohraničených neistých podaní a rizika jednostranného void")),
        h("span", { class: `pill ${unbounded ? "bad" : (curObj.worst_case_open_exposure_minor || 0) > 0 ? "warn" : "ok"}` },
          unbounded ? "Neohraničená" : "Ohraničená")),
      h("div", { class: `p-bt-exposure-val num ${unbounded ? "neg" : ""}` },
        unbounded && curObj.worst_case_open_exposure_minor == null
          ? "Neohraničená (skontroluj neisté tikety)"
          : m(curObj.worst_case_open_exposure_minor)));

    const conc = (Array.isArray(b.bookmaker_concentration) ? b.bookmaker_concentration : [])
      .filter((r) => !cur || !r.currency || String(r.currency).toUpperCase() === cur);
    const concCard = h("section", { class: "card card-pad p-bt-panel" },
      h("div", { class: "bt-card-head" },
        h("div", null,
          h("h3", "Koncentrácia podľa stávkovky"),
          h("div", { class: "sub" }, "Podiel kapitálu rozdelený medzi účty"))),
      conc.length
        ? h("div", { class: "p-bt-conc-list" },
          ...conc.map((r) => {
            const rawShare = parseFiniteNum(r.share_bps);
            const pct = rawShare !== null
              ? Math.max(0, Math.min(100, rawShare / 100))
              : 0;
            const barTone = pct >= 55 ? "bad" : pct >= 35 ? "warn" : "ok";
            const rCur = r.currency || cur;
            const rSc = Number.isInteger(r.scale) ? r.scale : sc;
            return h("div", { class: "p-bt-conc-row" },
              h("div", { class: "p-bt-conc-top" },
                bookBadge(r.book, { size: "sm" }),
                h("span", { class: "p-bt-conc-nums muted num" },
                  `Kapitál ${formatMinor(r.capital_minor, rSc, rCur)} · voľné ${formatMinor(r.available_minor, rSc, rCur)}`),
                h("strong", { class: "num p-bt-conc-pct" }, fmt.pct(pct, 1))),
              h("div", { class: "p-bt-bar-track", role: "progressbar", "aria-valuenow": pct.toFixed(1), "aria-valuemin": "0", "aria-valuemax": "100" },
                h("div", { class: `p-bt-bar-fill ${barTone}`, style: { width: `${pct.toFixed(1)}%` } })));
          }))
        : h("p", { class: "muted" }, "Žiadna koncentrácia podľa stávkovky."));

    return h("div", { class: "p-bt-stack" }, curSwitcher, kpis, chartCard, h("div", { class: "p-bt-two-col" }, exposureCard, concCard));
  }

  function renderActionsView() {
    const data = cache.actions;
    const items = Array.isArray(data?.items) ? data.items : [];
    const counts = data?.counts || {
      total: items.length,
      critical: items.filter((x) => x.severity === "critical").length,
      high: items.filter((x) => x.severity === "high").length,
      medium: items.filter((x) => x.severity === "medium").length,
    };

    const header = h("section", { class: "card card-pad p-bt-panel" },
      h("div", { class: "bt-card-head" },
        h("div", null,
          h("h3", `Nedokončené a neisté položky (${counts.total ?? items.length})`),
          h("div", { class: "sub" }, "Položky vyžadujúce ručné overenie u stávkovky pred ďalším krokom")),
        h("div", { class: "p-bt-badges" },
          h("span", { class: `pill ${counts.critical > 0 ? "bad" : ""}` }, `Kritické: ${counts.critical ?? 0}`),
          h("span", { class: `pill ${counts.high > 0 ? "warn" : ""}` }, `Vysoké: ${counts.high ?? 0}`),
          h("span", { class: `pill ${counts.medium > 0 ? "info" : ""}` }, `Stredné: ${counts.medium ?? 0}`))),
      h("div", { class: "banner info p-bt-manual-banner", role: "note" },
        ico("shield", { size: 16 }),
        h("span", "Iba ručné overenie — automatické opakovanie podania (auto-retry) je natrvalo vypnuté.")));

    if (!items.length) {
      return h("div", { class: "p-bt-stack" },
        header,
        h("section", { class: "card card-pad" },
          emptyState("Žiadne nedokončené položky", "Všetky operácie, platby aj výpisy zostatkov sú v poriadku.", "check")));
    }

    const cards = h("div", { class: "p-bt-action-list" },
      ...items.map((it) => {
        const sev = SEVERITY_META[it.severity] || { label: it.severity || "Úloha", tone: "" };
        const catLabel = ACTION_CATEGORY_LABELS[it.category] || it.category || "Kontrola";
        const cur = it.currency || "EUR";
        const sc = Number.isInteger(it.scale) ? it.scale : 2;
        const riskTxt = Number.isSafeInteger(it.amount_at_risk_minor) ? formatMinor(it.amount_at_risk_minor, sc, cur) : "–";
        const waitTxt = it.elapsed_wait_seconds != null ? fmt.age(Number(it.elapsed_wait_seconds)) : "–";

        return h("article", { class: `card card-pad p-bt-action-card is-${sev.tone || "neutral"}`, "data-action-category": it.category || "" },
          h("div", { class: "p-bt-action-top" },
            h("div", { class: "p-bt-badges" },
              h("span", { class: `pill ${sev.tone}` }, sev.label),
              h("span", { class: "pill" }, catLabel),
              it.overdue ? h("span", { class: "pill bad" }, "Po termíne") : null,
              it.book ? bookBadge(it.book, { size: "sm" }) : null),
            h("div", { class: "p-bt-action-meta num" },
              h("span", { class: "muted" }, "V riziku: "),
              h("strong", riskTxt),
              h("span", { class: "muted" }, " · čaká "),
              h("span", waitTxt))),
          h("h4", { class: "p-bt-action-title" }, it.title || it.reason || "Vyžaduje kontrolu"),
          (it.op_id || it.ticket_id)
            ? h("div", { class: "muted p-bt-mono p-bt-action-refs" },
              [it.op_id ? `Operácia: ${it.op_id}` : "", it.ticket_id ? `Tiket: ${it.ticket_id}` : ""].filter(Boolean).join(" · "))
            : null,
          h("div", { class: "p-bt-action-step" },
            h("span", { class: "p-bt-step-lbl" }, "Ďalší ručný krok:"),
            h("p", it.exact_next_manual_check || "Over skutočný stav priamo v účte stávkovky bez opakovaného podania.")));
      }));

    return h("div", { class: "p-bt-stack" }, header, cards);
  }

  function renderAttributionView() {
    const attr = cache.attribution;
    const sumRow = pickCurrencyRow(attr?.summary_by_currency, "EUR");
    const items = Array.isArray(attr?.items) ? attr.items : [];

    if (!sumRow && !items.length) {
      return h("section", { class: "card card-pad" },
        emptyState("Zatiaľ bez atribúcie P/L", "Porovnanie očakávaného a skutočného P/L sa zobrazí po prvých operáciách.", "chart"));
    }

    const cur = sumRow?.currency || "EUR";
    const sc = Number.isInteger(sumRow?.scale) ? sumRow.scale : 2;
    const m = (v, opts) => formatMinor(v, sc, cur, opts);

    const summaryCards = sumRow ? h("section", { class: "bt-cards p-bt-kpi-4", "aria-label": "Očakávaný vs skutočný zisk" },
      kpiCard("Detekovaný očakávaný zisk", m(sumRow.detection_expected_profit_minor, { sign: true }), `Mena ${cur} · pri nájdení príležitosti`, "search"),
      kpiCard("Plánovaný očakávaný zisk", m(sumRow.plan_expected_profit_minor, { sign: true }), "Po schválení plánu a vkladov", "sliders"),
      kpiCard(
        "Skutočný realizovaný P/L",
        m(sumRow.actual_realized_pnl_minor, { sign: true }),
        `Vyhodnotené: ${sumRow.settled_ops_count ?? 0}${sumRow.unsettled_ops_count ? ` · nevyhodnotené: ${sumRow.unsettled_ops_count}` : ""}`,
        "trend",
        { valueCls: pnlToneClass(sumRow.actual_realized_pnl_minor) },
      ),
      kpiCard(
        "Celková odchýlka",
        m(sumRow.total_delta_vs_plan_minor, { sign: true }),
        `Od detekcie: ${m(sumRow.total_delta_vs_detection_minor, { sign: true })}`,
        "chart",
        { valueCls: pnlToneClass(sumRow.total_delta_vs_plan_minor) },
      ),
    ) : null;

    const buckets = sumRow?.buckets && typeof sumRow.buckets === "object" ? sumRow.buckets : null;
    const bucketSection = buckets ? h("section", { class: "card card-pad p-bt-panel" },
      h("div", { class: "bt-card-head" },
        h("div", null,
          h("h3", "Rozpad odchýlky (plán → realita)"),
          h("div", { class: "sub" }, "Príčiny rozdielu medzi plánovaným a skutočným P/L"))),
      h("div", { class: "p-bt-bucket-grid" },
        ...ATTRIBUTION_BUCKETS.map(([key, label]) => {
          const val = buckets[key];
          const nonZero = Number.isSafeInteger(val) && val !== 0;
          return h("div", { class: `p-bt-bucket-chip ${nonZero ? "is-active" : ""}` },
            h("span", { class: "p-bt-bucket-lbl" }, label),
            h("strong", { class: `num ${pnlToneClass(val)}` }, formatMinor(val, sc, cur, { sign: true })));
        }))) : null;

    const listSection = h("section", { class: "card card-pad p-bt-panel" },
      h("div", { class: "bt-card-head" },
        h("div", null,
          h("h3", `Operácie v atribúcii (${items.length})`),
          h("div", { class: "sub" }, "Nevyhodnotené operácie sa vždy zobrazujú ako „Nevyhodnotené“ — nikdy ako 0,00 €"))),
      items.length
        ? h("div", { class: "p-bt-attr-list" },
          ...items.map((it) => {
            const iCur = it.currency || cur;
            const iSc = Number.isInteger(it.scale) ? it.scale : sc;
            const settled = it.status !== "unsettled" && Number.isSafeInteger(it.final_pnl_minor);
            const realizedLabel = formatAttributionPnl(it);
            const sport = it.sport ? sportInfo(it.sport).label : "";
            const meta = [it.op_id, sport, it.market].filter(Boolean).join(" · ");

            return h("div", { class: "p-bt-attr-row", "data-attr-status": settled ? "settled" : "unsettled" },
              h("div", { class: "p-bt-attr-main" },
                h("div", { class: "p-bt-attr-title-row" },
                  h("strong", it.event_label || it.op_id || "Operácia"),
                  h("span", { class: `pill ${settled ? "ok" : "warn"}` }, settled ? "Vyhodnotené" : "Nevyhodnotené")),
                meta ? h("div", { class: "muted p-bt-op-meta" }, meta) : null),
              h("div", { class: "p-bt-attr-cols num" },
                h("div", { class: "p-bt-attr-metric" },
                  h("span", { class: "muted" }, "Detekcia"),
                  h("strong", formatMinor(it.detection_expected_profit_minor, iSc, iCur, { sign: true }))),
                h("div", { class: "p-bt-attr-metric" },
                  h("span", { class: "muted" }, "Plán"),
                  h("strong", formatMinor(it.plan_expected_profit_minor, iSc, iCur, { sign: true }))),
                h("div", { class: "p-bt-attr-metric" },
                  h("span", { class: "muted" }, "Realita"),
                  settled
                    ? h("strong", { class: pnlToneClass(it.final_pnl_minor) }, realizedLabel)
                    : h("span", { class: "pill warn" }, realizedLabel)),
                h("div", { class: "p-bt-attr-metric" },
                  h("span", { class: "muted" }, "Odchýlka"),
                  h("strong", { class: settled ? pnlToneClass(it.delta_plan_to_actual_minor) : "muted" },
                    settled ? formatMinor(it.delta_plan_to_actual_minor, iSc, iCur, { sign: true }) : "–"))));
          }))
        : h("p", { class: "muted" }, "Zatiaľ žiadne operácie v atribúcii."));

    return h("div", { class: "p-bt-stack" }, summaryCards, bucketSection, listSection);
  }

  async function handleStatementPreview(file) {
    if (!authKey || cache.stmtBusy) return;
    const valid = validateStatementFile(file);
    if (!valid.ok) {
      cache.stmtError = valid.error;
      if (mountedRoot) paint();
      return;
    }
    const currency = (cache.stmtCurrency || "EUR").trim().toUpperCase();
    if (!/^[A-Z]{3}$/.test(currency)) {
      cache.stmtError = "Zadaj platný 3-písmenový kód meny (napr. EUR).";
      if (mountedRoot) paint();
      return;
    }
    cache.stmtBusy = true;
    cache.stmtError = null;
    cache.stmtResult = null;
    if (mountedRoot) paint();

    const gen = generation;
    try {
      const buf = await file.arrayBuffer();
      if (!authKey || gen !== generation) return;
      const contentBase64 = arrayBufferToBase64(buf);
      const body = {
        bookmaker: cache.stmtBook,
        filename: file.name,
        content_base64: contentBase64,
        currency,
      };
      if (cache.stmtAccount) body.account = cache.stmtAccount;
      const preview = await apiRequest("POST", "/statements/preview", { body });
      if (!authKey || gen !== generation) return;
      cache.stmtFile = {
        bookmaker: cache.stmtBook,
        account: cache.stmtAccount || null,
        currency,
        filename: file.name,
        contentBase64,
      };
      cache.stmtPreview = preview;
      cache.stmtFilter = "all";
      const nextSelections = {};
      for (const r of preview?.rows || []) {
        nextSelections[r.row_id] = defaultSelectionForRow(r);
      }
      cache.stmtSelections = nextSelections;
    } catch (err) {
      if (!authKey || gen !== generation || err?.status === 401 || err?.status === 403 || err?.stale) return;
      cache.stmtError = `Náhľad výpisu zlyhal: ${err?.message || "chyba"}`;
    } finally {
      if (authKey && gen === generation) {
        cache.stmtBusy = false;
        if (mountedRoot) paint();
      }
    }
  }

  async function handleStatementConfirm() {
    if (!authKey || cache.stmtBusy || !cache.stmtPreview || !cache.stmtFile) return;
    const prev = cache.stmtPreview;
    const fMeta = cache.stmtFile;
    const selections = [];

    for (const row of prev.rows || []) {
      const isBalance = row.classification === "balance_only_row";
      const sel = isBalance
        ? { action: "ignore", ticket_id: null, note: "" }
        : (cache.stmtSelections[row.row_id] || defaultSelectionForRow(row));
      const allowed = allowedActionsForRow(row);
      const rawAction = sel.action || allowed[0];
      if (!isBalance && rawAction === "attach_external_id") {
        if (row.classification === "ambiguous" && !sel.ticket_id) {
          cache.stmtError = `Nejednoznačný riadok #${row.row_number ?? row.row_id}: vyber konkrétny tiket alebo zvoľ „Ignorovať“.`;
          if (mountedRoot) paint();
          return;
        }
        const target = row.classification === "ambiguous"
          ? (row.candidates || []).find((c) => (c.ticket_id || c.id) === sel.ticket_id)
          : row.ledger_match;
        if (target && target.submission && target.submission !== "accepted") {
          cache.stmtError = `Riadok #${row.row_number ?? row.row_id}: externé ID možno pripojiť len k prijatému tiketu (stav ${target.submission}). Najprv potvrď prijatie štandardným dokladom alebo otvor revíziu.`;
          if (mountedRoot) paint();
          return;
        }
        if (!canAttachExternalId(row, sel.ticket_id || null)) {
          cache.stmtError = `Riadok #${row.row_number ?? row.row_id}: externé ID nemožno pripojiť pre tento riadok (vyžaduje prijatý tiket a externé ID vo výpise).`;
          if (mountedRoot) paint();
          return;
        }
      }
      const action = allowed.includes(rawAction) ? rawAction : allowed[0];
      const ticketId = sel.ticket_id || (row.ledger_match && (row.ledger_match.ticket_id || row.ledger_match.id)) || null;
      if (row.classification === "ambiguous" && (action === "attach_external_id" || action === "acknowledge_match") && !sel.ticket_id) {
        cache.stmtError = `Nejednoznačný riadok #${row.row_number ?? row.row_id}: vyber konkrétny tiket alebo zvoľ „Ignorovať“.`;
        if (mountedRoot) paint();
        return;
      }
      selections.push({
        row_id: row.row_id,
        action,
        ticket_id: action === "ignore" ? null : ticketId,
        note: sel.note || "",
      });
    }

    let payload;
    try {
      payload = buildStatementConfirmPayload({
        requestId: generateUuid(),
        previewId: prev.preview_id,
        bookmaker: fMeta.bookmaker,
        filename: fMeta.filename,
        contentBase64: fMeta.contentBase64,
        selections,
        account: fMeta.account,
        currency: fMeta.currency || prev.currency || "EUR",
      });
    } catch (err) {
      cache.stmtError = err?.message || "Neplatné dáta na potvrdenie.";
      if (mountedRoot) paint();
      return;
    }

    cache.stmtBusy = true;
    cache.stmtError = null;
    if (mountedRoot) paint();

    const gen = generation;
    try {
      const res = await apiRequest("POST", "/statements/confirm", { body: payload });
      if (!authKey || gen !== generation) return;
      cache.stmtResult = res;
      cache.stmtPreview = null;
      cache.stmtFile = null;
      cache.stmtSelections = {};
      const ov = await safeOptionalGet("/overview");
      if (authKey && gen === generation && ov) {
        cache.overview = ov;
        notifyWallet(extractWalletFromOverview(ov));
      }
    } catch (err) {
      if (!authKey || gen !== generation || err?.status === 401 || err?.status === 403 || err?.stale) return;
      cache.stmtError = `Potvrdenie importu zlyhalo: ${err?.message || "chyba"}`;
    } finally {
      if (authKey && gen === generation) {
        cache.stmtBusy = false;
        if (mountedRoot) paint();
      }
    }
  }

  function renderStatementsView() {
    const accounts = Array.isArray(cache.overview?.accounts) ? cache.overview.accounts : [];
    const fileInput = h("input", {
      class: "input p-bt-file-input",
      id: "p-bt-stmt-file",
      type: "file",
      accept: ".csv,.xlsx,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
      disabled: cache.stmtBusy,
    });
    const uploadCard = h("section", { class: "card card-pad p-bt-panel" },
      h("div", { class: "bt-card-head" },
        h("div", null,
          h("h3", "Import výpisov stávkoviek (CSV / XLSX)"),
          h("div", { class: "sub" }, "100 % offline párovanie bez prihlásenia k stávkovke · max. 3,5 MiB"))),
      h("form", {
        class: "p-bt-stmt-form",
        onsubmit: (e) => {
          e.preventDefault();
          const file = fileInput.files && fileInput.files[0];
          handleStatementPreview(file);
        },
      },
        h("div", { class: "p-bt-form-grid" },
          h("label", { class: "field" },
            h("span", { class: "lbl" }, "Stávkovka"),
            h("select", {
              class: "select",
              id: "p-bt-stmt-book",
              disabled: cache.stmtBusy,
              onchange: (e) => { cache.stmtBook = e.target.value; },
            }, ...STATEMENT_BOOKS.map(([k, lbl]) => h("option", { value: k, selected: cache.stmtBook === k }, lbl)))),
          accounts.length ? h("label", { class: "field" },
            h("span", { class: "lbl" }, "Konto (voliteľné)"),
            h("select", {
              class: "select",
              id: "p-bt-stmt-account",
              disabled: cache.stmtBusy,
              onchange: (e) => { cache.stmtAccount = e.target.value; },
            },
              h("option", { value: "", selected: !cache.stmtAccount }, "Podľa stávkovky"),
              ...accounts.map((a) => h("option", { value: a.id, selected: cache.stmtAccount === a.id },
                `${bookInfo(a.book).name} · ${a.alias || a.id} (${a.currency || "EUR"})`)))) : null,
          h("label", { class: "field" },
            h("span", { class: "lbl" }, "Mena"),
            h("input", {
              class: "input",
              id: "p-bt-stmt-currency",
              type: "text",
              maxlength: "3",
              value: cache.stmtCurrency,
              disabled: cache.stmtBusy,
              oninput: (e) => { cache.stmtCurrency = e.target.value.toUpperCase(); },
            })),
          h("label", { class: "field p-bt-file-field" },
            h("span", { class: "lbl" }, "Súbor výpisu (.csv / .xlsx, max. 3,5 MiB)"),
            fileInput)),
        cache.stmtError ? h("div", { class: "banner bad", role: "alert" }, ico("warn", { size: 16 }), h("span", cache.stmtError)) : null,
        h("div", { class: "p-bt-form-actions" },
          btn(cache.stmtBusy ? "Spracovávam…" : "Načítať náhľad", {
            icon: "search",
            cls: "primary",
            type: "submit",
            disabled: cache.stmtBusy,
          }))));

    const resultCard = cache.stmtResult ? h("section", { class: "card card-pad p-bt-panel", role: "status" },
      h("div", { class: "bt-card-head" },
        h("div", null,
          h("h3", "Import výpisu bol potvrdený"),
          h("div", { class: "sub" }, `preview_id ${cache.stmtResult.preview_id || "–"} · seq ${cache.stmtResult.last_seq ?? "–"}`)),
        h("span", { class: "pill ok" }, cache.stmtResult.duplicate ? "Idempotentná odpoveď" : "Zapísané")),
      h("div", { class: "p-bt-badges" },
        h("span", { class: "pill ok" }, `Externé ID: ${cache.stmtResult.applied?.attached_external_ids ?? 0}`),
        h("span", { class: "pill warn" }, `Revízie: ${cache.stmtResult.applied?.reviews_opened ?? 0}`),
        h("span", { class: "pill info" }, `Potvrdené zhody: ${cache.stmtResult.applied?.acknowledged ?? 0}`),
        h("span", { class: "pill" }, `Ignorované: ${cache.stmtResult.applied?.ignored ?? 0}`))) : null;

    let previewSection = null;
    if (cache.stmtPreview) {
      const prev = cache.stmtPreview;
      const cur = prev.currency || cache.stmtCurrency || "EUR";
      const sc = Number.isInteger(prev.scale) ? prev.scale : 2;
      const sum = prev.summary || {};
      const allRows = Array.isArray(prev.rows) ? prev.rows : [];
      const unmatchedLedger = Array.isArray(prev.unmatched_ledger_tickets) ? prev.unmatched_ledger_tickets : [];
      const shownRows = cache.stmtFilter === "all"
        ? allRows
        : allRows.filter((r) => r.classification === cache.stmtFilter);

      const filterChips = [
        ["all", `Všetky (${allRows.length})`],
        ["exact_match", `Presná zhoda (${sum.exact_match ?? 0})`],
        ["discrepancy", `Rozdiely (${sum.discrepancy ?? 0})`],
        ["ambiguous", `Nejednoznačné (${sum.ambiguous ?? 0})`],
        ["unmatched_statement", `Len vo výpise (${sum.unmatched_statement ?? 0})`],
        ["balance_only_row", `Len zostatok (${sum.balance_only_row ?? 0})`],
      ];

      previewSection = h("section", { class: "card card-pad p-bt-panel", id: "p-bt-stmt-preview" },
        h("div", { class: "bt-card-head" },
          h("div", null,
            h("h3", `Náhľad výpisu: ${prev.filename || ""}`),
            h("div", { class: "sub p-bt-mono" }, `${prev.row_count ?? allRows.length} riadkov · preview ${String(prev.preview_id || "").slice(0, 16)}`)),
          btn("Zrušiť náhľad", {
            cls: "sm ghost",
            onClick: () => {
              cache.stmtPreview = null;
              cache.stmtFile = null;
              cache.stmtSelections = {};
              cache.stmtError = null;
              paint();
            },
          })),
        Array.isArray(prev.parse_warnings) && prev.parse_warnings.length
          ? h("div", { class: "banner warn p-bt-stmt-warn" },
            ico("warn", { size: 16 }),
            h("span", `Upozornenia parsera (${prev.parse_warnings.length}): ${prev.parse_warnings.join(" · ")}`))
          : null,
        h("div", { class: "p-bt-chip-row", role: "group", "aria-label": "Filter riadkov výpisu" },
          ...filterChips.map(([k, lbl]) => btn(lbl, {
            cls: `sm chip ${cache.stmtFilter === k ? "on" : ""}`,
            onClick: () => { cache.stmtFilter = k; paint(); },
          }))),
        shownRows.length
          ? h("div", { class: "p-bt-stmt-rows" },
            ...shownRows.map((row) => {
              const meta = STATEMENT_CLASS_META[row.classification] || { label: row.classification || "Riadok", tone: "" };
              const sel = cache.stmtSelections[row.row_id] || defaultSelectionForRow(row);
              const allowed = allowedActionsForRow(row);
              const isBalanceOnly = row.classification === "balance_only_row";
              const isAmbig = row.classification === "ambiguous";
              const cands = Array.isArray(row.candidates) ? row.candidates : [];
              const lm = row.ledger_match || null;
              const diffs = Array.isArray(row.diffs) ? row.diffs : [];
              const stmtHasExt = Boolean(row.statement && (row.statement.external_ticket_id || row.statement.ticket_id));
              const lmNotAccepted = Boolean(lm && lm.submission && lm.submission !== "accepted");
              const ambigNoAccepted = isAmbig && cands.length > 0 && !cands.some((c) => isAcceptedTicket(c));
              const showDisabledAttach = !isBalanceOnly && stmtHasExt && !allowed.includes("attach_external_id") && (lmNotAccepted || ambigNoAccepted);
              const initialGuardMsg = lmNotAccepted && stmtHasExt
                ? `Externé ID nemožno pripojiť k neprijatému tiketu (stav ${lm.submission}) — prijatie nemožno odvodiť z výpisu.`
                : ambigNoAccepted && stmtHasExt
                  ? "Žiadny kandidát nie je v stave prijatý (accepted) — externé ID nemožno pripojiť."
                  : "";
              const guardHint = !isBalanceOnly
                ? h("div", {
                  class: "muted p-bt-op-meta",
                  "data-stmt-guard": showDisabledAttach ? "not-accepted" : "candidate",
                }, initialGuardMsg)
                : null;
              const syncCandidateGuard = () => {
                if (!guardHint || !isAmbig) return;
                const curSel = cache.stmtSelections[row.row_id] || sel;
                const picked = cands.find((c) => (c.ticket_id || c.id) === curSel.ticket_id);
                if (curSel.action === "attach_external_id" && picked && picked.submission && picked.submission !== "accepted") {
                  guardHint.textContent = `Vybraný tiket má stav ${picked.submission} — externé ID možno pripojiť len k prijatému tiketu (accepted).`;
                } else {
                  guardHint.textContent = initialGuardMsg;
                }
              };

              return h("div", { class: "p-bt-stmt-row", "data-stmt-row": row.row_id, "data-stmt-class": row.classification },
                h("div", { class: "p-bt-stmt-row-head" },
                  h("span", { class: "p-bt-mono muted" }, `#${row.row_number ?? "–"}`),
                  h("span", { class: `pill ${meta.tone}` }, meta.label),
                  row.match_rule ? h("span", { class: "muted p-bt-op-meta" }, row.match_rule) : null),
                h("div", { class: "p-bt-stmt-detail" },
                  h("div", null,
                    h("span", { class: "muted" }, "Výpis: "),
                    h("span", { class: "num" }, formatStatementSide(row.statement, cur, sc))),
                  lm
                    ? h("div", null,
                      h("span", { class: "muted" }, "Kniha: "),
                      h("span", { class: "num" }, formatStatementSide(lm, cur, sc)))
                    : h("div", { class: "muted" }, row.note || (isBalanceOnly
                      ? "Len snímka zostatku — nepotvrdzuje prijatie tiketu."
                      : isAmbig ? `${cands.length} kandidáti — vyžaduje ručný výber.` : "Bez protistrany v knihe.")),
                  diffs.length ? h("ul", { class: "p-bt-stmt-diffs" },
                    ...diffs.map((d) => h("li",
                      `${d.field}: výpis ${Number.isSafeInteger(d.statement) && String(d.field).endsWith("_minor") ? formatMinor(d.statement, sc, cur) : String(d.statement ?? "–")} ≠ kniha ${Number.isSafeInteger(d.ledger) && String(d.field).endsWith("_minor") ? formatMinor(d.ledger, sc, cur) : String(d.ledger ?? "–")}`))) : null),
                h("div", { class: "p-bt-stmt-ctrl" },
                  isBalanceOnly
                    ? [
                      h("span", { class: "pill" }, "Len informačné"),
                      h("div", { class: "muted p-bt-op-meta" }, "Zostatok nikdy nepotvrdzuje prijatie tiketu (can_infer_acceptance = false)."),
                    ]
                    : [
                      h("select", {
                        class: "select p-bt-stmt-select",
                        "aria-label": `Akcia pre riadok ${row.row_number ?? row.row_id}`,
                        onchange: (e) => {
                          const curSel = cache.stmtSelections[row.row_id] || sel;
                          cache.stmtSelections[row.row_id] = { ...curSel, action: e.target.value };
                          syncCandidateGuard();
                        },
                      },
                        ...allowed.map((act) => h("option", { value: act, selected: sel.action === act },
                          STATEMENT_ACTION_LABELS[act] || act)),
                        showDisabledAttach
                          ? h("option", { value: "attach_external_id", disabled: true }, "Pripojiť externé ID (len prijatý tiket)")
                          : null),
                      isAmbig ? h("select", {
                        class: "select p-bt-stmt-select",
                        "aria-label": `Kandidát tiketu pre riadok ${row.row_number ?? row.row_id}`,
                        onchange: (e) => {
                          const curSel = cache.stmtSelections[row.row_id] || sel;
                          cache.stmtSelections[row.row_id] = { ...curSel, ticket_id: e.target.value || null };
                          syncCandidateGuard();
                        },
                      },
                        h("option", { value: "", selected: !sel.ticket_id }, "— vyber tiket —"),
                        ...cands.map((c) => {
                          const cid = c.ticket_id || c.id || "";
                          const stake = c.stake_minor ?? c.accepted_minor;
                          const lbl = [
                            cid,
                            c.external_ticket_id || c.external_id,
                            Number.isSafeInteger(stake) ? formatMinor(stake, sc, cur) : "",
                            c.submission || "",
                          ].filter(Boolean).join(" · ");
                          return h("option", { value: cid, selected: sel.ticket_id === cid }, lbl);
                        })) : null,
                      showDisabledAttach || isAmbig ? guardHint : null,
                      h("input", {
                        class: "input p-bt-stmt-note",
                        type: "text",
                        maxlength: "200",
                        placeholder: "Poznámka (voliteľné)",
                        value: sel.note || "",
                        oninput: (e) => {
                          const curSel = cache.stmtSelections[row.row_id] || sel;
                          cache.stmtSelections[row.row_id] = { ...curSel, note: e.target.value };
                        },
                      }),
                    ]));
            }))
          : h("p", { class: "muted" }, "Žiadne riadky pre zvolený filter."),
        unmatchedLedger.length
          ? h("div", {
            class: "p-bt-stack",
            id: "p-bt-stmt-unmatched-ledger",
            "data-stmt-unmatched-ledger": String(unmatchedLedger.length),
            style: { marginTop: "16px", paddingTop: "14px", borderTop: "1px solid var(--border)" },
          },
            h("div", { class: "bt-card-head" },
              h("div", null,
                h("h4", `Tikety v knihe mimo výpisu (${unmatchedLedger.length})`),
                h("div", { class: "sub" }, "Tikety z evidencie v období výpisu, ktoré chýbajú v nahranom výpise")),
              h("span", { class: "pill info" }, `Len v knihe: ${unmatchedLedger.length}`)),
            h("div", { class: "p-bt-op-list" },
              ...unmatchedLedger.map((t) => {
                const tid = t.ticket_id || t.id || "–";
                const ext = t.external_ticket_id || t.external_id || null;
                const tCur = t.currency || cur;
                const tSc = Number.isInteger(t.scale) ? t.scale : sc;
                const uStake = t.stake_minor ?? t.accepted_minor;
                const uTs = t.timestamp_us ?? t.accepted_us;
                const statusText = [t.submission, t.result || t.canonical_status].filter(Boolean).join(" / ");
                const metaBits = [
                  ext ? `Externé ID: ${ext}` : "Bez externého ID",
                  t.event_label || "",
                  Number.isSafeInteger(uTs) ? fmtUsShort(uTs) : "",
                ].filter(Boolean);
                return h("div", { class: "p-bt-op-row", "data-unmatched-ticket": String(tid) },
                  h("div", { class: "p-bt-op-main" },
                    h("strong", { class: "p-bt-op-title p-bt-mono" }, String(tid)),
                    h("span", { class: "muted p-bt-op-meta" }, metaBits.join(" · "))),
                  h("span", { class: "pill info" }, statusText || "Len v knihe"),
                  h("div", { class: "p-bt-op-nums" },
                    h("span", { class: "muted p-bt-op-stake" }, "Vklad"),
                    h("strong", { class: "num" }, Number.isSafeInteger(uStake) ? formatMinor(uStake, tSc, tCur) : "–")));
              })))
          : null,
        h("div", { class: "p-bt-confirm-bar" },
          h("span", { class: "muted p-bt-confirm-hint" },
            "Potvrdenie zapíše len tebou zvolené akcie s confirmed: true. Nikdy nepodáva stávky u stávkovky."),
          btn(cache.stmtBusy ? "Potvrdzujem…" : "Potvrdiť import", {
            icon: "check",
            cls: "primary",
            disabled: cache.stmtBusy,
            onClick: handleStatementConfirm,
          })));
    }

    return h("div", { class: "p-bt-stack" }, uploadCard, resultCard, previewSection);
  }

  function renderActiveView() {
    if (viewError) {
      return h("section", { class: "card card-pad" },
        h("div", { class: "banner bad", role: "alert" }, ico("warn", { size: 16 }), h("span", viewError)),
        h("div", { class: "bt-center" }, btn("Skúsiť znova", { icon: "refresh", onClick: () => loadViewData(currentView, { force: true }) })));
    }
    if (viewLoading && (
      (currentView === "tracker" && !cache.daily && !cache.operations)
      || (currentView === "bt-bankroll" && !cache.bankroll)
      || (currentView === "bt-actions" && !cache.actions)
      || (currentView === "bt-attribution" && !cache.attribution)
    )) {
      return skeleton(4);
    }
    if (currentView === "bt-bankroll") return h("div", {class:"p-bt-stack"},
      resolvedPilotAvailable ? pilotCtrl.renderSync() : null, renderBankrollView());
    if (currentView === "bt-actions") return renderActionsView();
    if (currentView === "bt-attribution") return renderAttributionView();
    if (currentView === "bt-statements") return renderStatementsView();
    return renderOverviewView();
  }

  function paint() {
    if (!mountedRoot) return;
    if (!authKey || unlockBusy) {
      render(mountedRoot, h("div", { class: "bt-page p-bt-root" }, renderLockView()));
      return;
    }
    render(mountedRoot, h("div", { class: "bt-page p-bt-root", "data-bt-state": "unlocked" },
      renderStatusHeader(),
      renderActiveView()));
  }

  // ---------------------------------------------------------------------------------------------- verejné API kontroléra

  function mount(root, initialView = "tracker") {
    mountedRoot = root || null;
    currentView = normalizeView(initialView);

    if (authKey && idleDeadline > 0 && Date.now() >= idleDeadline) {
      wipeState("Relácia sa po 10 minútach nečinnosti zamkla. Zadaj kľúč znova.");
      return Promise.resolve();
    }
    if (!authKey || unlockBusy) {
      notifyLockedWallet();
      if (mountedRoot) paint();
      return Promise.resolve();
    }
    bindGlobalListeners();
    const remaining = idleDeadline > 0 ? Math.max(1, idleDeadline - Date.now()) : idleMs;
    armIdle(remaining);
    if (cache.overview) notifyWallet(extractWalletFromOverview(cache.overview));
    if (mountedRoot) paint();
    return loadViewData(currentView);
  }

  function unmount() {
    pilotCtrl.unmountOverlays();
    if (!authKey) {
      clearIdleTimer();
      unbindGlobalListeners();
    }
    if (mountedRoot) {
      clear(mountedRoot);
      mountedRoot = null;
    }
  }

  function lock(message = "BetTracker bol zamknutý.") {
    wipeState(message);
  }

  function isUnlocked() {
    return authKey !== null;
  }

  function getGeneration() {
    return generation;
  }

  return {
    mount,
    unmount,
    lock,
    isUnlocked,
    getGeneration,
    unlockWithKey,
  };
}

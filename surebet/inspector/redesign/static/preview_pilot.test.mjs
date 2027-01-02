// node --test surebet/inspector/redesign/static/preview_pilot.test.mjs
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  PILOT_BOOKS,
  AUTO_RELOGIN_BOOKS,
  SESSION_BOOKS,
  DEFAULT_VNC_URL,
  isSafeAttemptId,
  isSafeScreenshotFilename,
  normalizeBookmakerSlug,
  validateVncUrl,
  resolveVncInfo,
  validateScreenshotUrl,
  buildScreenshotUrl,
  formatClickCoords,
  formatOddsComparison,
  parsePilotEpochMs,
  formatRelativeAgeSk,
  formatCooldownSk,
  formatAutoReloginReasonSk,
  formatStepTimeMs,
  formatLatencyMs,
  formatMibLabel,
  formatCpuPsiLabel,
  normalizeWarmPoolStatus,
  deriveWarmPoolDisplay,
  normalizeLatencyWaterfall,
  derivePilotMode,
  deriveAutomationNotice,
  deriveConfigFeedback,
  normalizeSessionEntry,
  deriveSessionResilienceDisplay,
  buildKeepaliveFeedback,
  normalizePilotStatus,
  evaluateLiveToggleGate,
  buildLiveConfirmSummary,
  normalizeAuditSummary,
  normalizeAttemptOutcome,
  normalizeAttemptStats,
  ATTEMPT_CATEGORIES,
  PILOT_ENDPOINTS,
  normalizeTimelineStep,
  createPilotController,
  PILOT_POLICY_LEGACY_V1,
  PILOT_POLICY_V2,
  PILOT_POLICY_V2_LIMITS,
  PILOT_POLICY_V2_RISK_NOTE_SK,
  normalizePilotPolicy,
  evaluatePolicySwitchGate,
} from "./preview_pilot.js";
import { createBetTrackerV2Controller } from "./preview_bt.js";

const VALID_KEY = "a1b2c3d4".repeat(8); // 64 hex chars

function jsonResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() { return body; },
  };
}

function pngResponse(status = 200, bytes = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async blob() { return new Blob([bytes], { type: "image/png" }); },
    async arrayBuffer() { return bytes.buffer; },
  };
}

function makeStatusPayload({
  mode = "off",
  live_enabled = false,
  dry_run = false,
  halted = false,
  halted_reason = null,
  halted_attempt_id = null,
  master_env_live_allowed = true,
  allow_unverified_pilot = false,
  auto_keepalive_enabled = true,
  auto_relogin_enabled = false,
  keepalive_interval_sec = 1200,
  keepalive_stagger_sec = 25,
  relogin_cooldown_sec = 1200,
  active_hours_enabled = true,
  active_hours = null,
  warm_pool = undefined,
  last_skip = null,
  today_count = 1,
  daily_limit = 3,
  max_stake_eur = 15,
  fortuna = {},
  nike = {},
  can_enable_live,
  enable_live_blockers,
  vnc_active_bookmaker = null,
} = {}) {
  const fSess = {
    bookmaker: "FortunaSK",
    status: "logged_in",
    status_label_sk: "Prihlásený",
    logged_in: true,
    needs_attention: false,
    attention_reason: null,
    balance_minor: 42500,
    balance_eur: "425.00",
    balance_display: "425,00 €",
    currency: "EUR",
    last_checked_at: "2026-12-16T11:30:00Z",
    login_active: false,
    vnc: null,
    ...fortuna,
  };
  const nSess = {
    bookmaker: "NikeSK",
    status: "logged_out",
    status_label_sk: "Odhlásený",
    logged_in: false,
    needs_attention: false,
    attention_reason: null,
    balance_minor: null,
    balance_eur: null,
    balance_display: null,
    currency: "EUR",
    last_checked_at: "2026-12-16T11:30:00Z",
    login_active: false,
    vnc: null,
    ...nike,
  };
  const blockers = enable_live_blockers ?? [
    ...(halted ? ["halted"] : []),
    ...(!master_env_live_allowed ? ["master_env_disabled"] : []),
    ...(!fSess.logged_in ? ["session_FortunaSK_not_logged_in"] : []),
    ...(!nSess.logged_in ? ["session_NikeSK_not_logged_in"] : []),
    ...(vnc_active_bookmaker ? ["vnc_login_active"] : []),
  ];
  return {
    schema: "surebet.pilot.status.v1",
    now: 1765884600,
    mode,
    mode_label_sk: mode === "live" ? "AKTÍVNY" : mode === "dry_run" ? "DRY-RUN" : mode === "halted" ? "ZASTAVENÝ CHYBOU" : "VYPNUTÝ",
    live_enabled,
    dry_run,
    master_env_live_allowed,
    allow_unverified_pilot,
    auto_keepalive_enabled,
    auto_relogin_enabled,
    keepalive_interval_sec,
    keepalive_stagger_sec,
    relogin_cooldown_sec,
    active_hours_enabled,
    ...(active_hours !== null ? { active_hours } : {}),
    ...(warm_pool !== undefined ? { warm_pool } : {}),
    ...(last_skip !== null ? { last_skip, recent_skips: [last_skip] } : {}),
    halted,
    halted_code: halted ? "CIRCUIT_BREAKER" : null,
    halted_reason,
    halted_at: halted ? "2026-12-16T11:31:00Z" : null,
    halted_attempt_id,
    active_attempt_id: null,
    allowed_pair: ["FortunaSK", "NikeSK"],
    leg_order: ["FortunaSK", "NikeSK"],
    timezone: "Europe/Bratislava",
    today_date: "2026-12-16",
    today_count,
    daily_limit,
    max_stake_eur,
    hard_max_stake_eur: 15,
    whole_euro_only: true,
    can_enable_live: can_enable_live ?? (blockers.length === 0),
    enable_live_blockers: blockers,
    vnc_active_bookmaker,
    recent_audit_count: 1,
    sessions: { FortunaSK: fSess, NikeSK: nSess },
  };
}

function createMiniDom() {
  class MiniNode {
    constructor() { this.childNodes = []; this.parentNode = null; }
    get firstChild() { return this.childNodes[0] || null; }
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.childNodes.push(child);
      return child;
    }
    append(...nodes) {
      for (const n of nodes) this.appendChild(n instanceof MiniNode ? n : new MiniText(String(n)));
    }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) { this.childNodes.splice(idx, 1); child.parentNode = null; }
      return child;
    }
    remove() {
      if (this.parentNode) this.parentNode.removeChild(this);
    }
    get textContent() { return this.childNodes.map((c) => c.textContent).join(""); }
    set textContent(v) { this.childNodes = [new MiniText(String(v))]; }
  }
  class MiniText extends MiniNode {
    constructor(text) { super(); this._text = text; }
    get textContent() { return this._text; }
    set textContent(v) { this._text = String(v); }
  }
  class MiniElement extends MiniNode {
    constructor(tag) {
      super();
      this.tagName = String(tag).toUpperCase();
      this.attrs = {};
      this.dataset = {};
      this.listeners = new Map();
      this.clientWidth = 960;
      this._value = "";
      this.checked = false;
      this.files = [];
      this.style = { setProperty: (k, v) => { this.style[k] = v; } };
      this.classList = {
        add: (...cls) => {
          const cur = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
          for (const c of cls) cur.add(c);
          this.className = [...cur].join(" ");
        },
      };
    }
    get value() { return this._value; }
    set value(v) { this._value = String(v ?? ""); }
    setAttribute(k, v) {
      this.attrs[k] = String(v);
      if (k === "value") this._value = String(v);
      if (k === "checked") this.checked = true;
    }
    getAttribute(k) { return Object.hasOwn(this.attrs, k) ? this.attrs[k] : null; }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, new Set());
      this.listeners.get(type).add(fn);
    }
    removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn); }
    dispatch(type, ev = {}) {
      const event = { target: this, currentTarget: this, preventDefault() { this.defaultPrevented = true; }, ...ev };
      for (const fn of [...(this.listeners.get(type) || [])]) fn(event);
      return event;
    }
    findAll(pred, out = []) {
      if (pred(this)) out.push(this);
      for (const c of this.childNodes) if (c instanceof MiniElement) c.findAll(pred, out);
      return out;
    }
    find(pred) { return this.findAll(pred)[0] || null; }
  }
  const docListeners = new Map();
  const winListeners = new Map();
  const body = new MiniElement("body");
  const document = {
    body,
    createElement: (tag) => new MiniElement(tag),
    createElementNS: (_ns, tag) => new MiniElement(tag),
    createTextNode: (t) => new MiniText(t),
    addEventListener: (t, fn) => { if (!docListeners.has(t)) docListeners.set(t, new Set()); docListeners.get(t).add(fn); },
    removeEventListener: (t, fn) => docListeners.get(t)?.delete(fn),
    fireKeydown: (key) => {
      const ev = { key, preventDefault() { this.defaultPrevented = true; } };
      for (const fn of [...(docListeners.get("keydown") || [])]) fn(ev);
      return ev;
    },
  };
  const window = {
    location: { pathname: "/static/preview.html" },
    history: { replaceState() {} },
    addEventListener: (t, fn) => { if (!winListeners.has(t)) winListeners.set(t, new Set()); winListeners.get(t).add(fn); },
    removeEventListener: (t, fn) => winListeners.get(t)?.delete(fn),
    firePageHide: () => { for (const fn of [...(winListeners.get("pagehide") || [])]) fn({}); },
  };
  return { MiniNode, MiniElement, body, document, window };
}

function withDomAndBlobMocks(fn) {
  return async () => {
    const dom = createMiniDom();
    const createdBlobs = [];
    const revokedBlobs = [];
    let blobSeq = 0;

    const prevNode = globalThis.Node;
    const prevDoc = globalThis.document;
    const prevWin = globalThis.window;
    const prevCreateObj = URL.createObjectURL;
    const prevRevokeObj = URL.revokeObjectURL;

    globalThis.Node = dom.MiniNode;
    globalThis.document = dom.document;
    globalThis.window = dom.window;
    URL.createObjectURL = () => {
      const u = `blob:test-${++blobSeq}`;
      createdBlobs.push(u);
      return u;
    };
    URL.revokeObjectURL = (u) => {
      revokedBlobs.push(u);
    };

    try {
      await fn(dom, { createdBlobs, revokedBlobs });
    } finally {
      globalThis.Node = prevNode;
      globalThis.document = prevDoc;
      globalThis.window = prevWin;
      URL.createObjectURL = prevCreateObj;
      URL.revokeObjectURL = prevRevokeObj;
    }
  };
}

describe("preview_pilot pure validators, formatters & contract normalizers", () => {
  it("validates attempt IDs, PNG filenames, and screenshot URLs strictly against path traversal", () => {
    assert.equal(isSafeAttemptId("att_20261216_001"), true);
    assert.equal(isSafeAttemptId("att.dotted"), false);
    assert.equal(isSafeAttemptId("../etc"), false);
    assert.equal(isSafeAttemptId("a/b"), false);
    assert.equal(isSafeAttemptId(""), false);

    assert.equal(isSafeScreenshotFilename("0001_click_selection_marked.png"), true);
    assert.equal(isSafeScreenshotFilename("0001.extra.png"), false);
    assert.equal(isSafeScreenshotFilename("0001_BEFORE.PNG"), false);
    assert.equal(isSafeScreenshotFilename("0001_dom.html"), false);
    assert.equal(isSafeScreenshotFilename("../secret.png"), false);
    assert.equal(isSafeScreenshotFilename("dir/0001.png"), false);

    assert.equal(
      validateScreenshotUrl("/api/pilot/audits/att_1/screenshot/0001_before.png"),
      "/api/pilot/audits/att_1/screenshot/0001_before.png",
    );
    assert.equal(validateScreenshotUrl("/api/pilot/audits/att.1/screenshot/0001_before.png"), null);
    assert.equal(validateScreenshotUrl("/api/pilot/audits/att_1/screenshot/0001_BEFORE.PNG"), null);
    assert.equal(validateScreenshotUrl("https://evil.com/x.png"), null);
    assert.equal(validateScreenshotUrl("//evil.com/api/pilot/audits/a/screenshot/x.png"), null);
    assert.equal(validateScreenshotUrl("/api/pilot/audits/../etc/screenshot/x.png"), null);
    assert.equal(validateScreenshotUrl("/api/pilot/audits/att_1/screenshot/0001.html"), null);

    assert.equal(
      buildScreenshotUrl("att_1", "0001_marked.png", "https://evil.com/pwn.png"),
      "/api/pilot/audits/att_1/screenshot/0001_marked.png",
    );
    assert.equal(buildScreenshotUrl("../pwn", "0001_marked.png"), null);
  });

  it("sanitizes VNC URLs strictly to loopback vnc:// and rejects javascript:/external schemes", () => {
    assert.equal(validateVncUrl("vnc://127.0.0.1:5999"), "vnc://127.0.0.1:5999");
    assert.equal(validateVncUrl("vnc://localhost:5901"), "vnc://localhost:5901");
    assert.equal(validateVncUrl("javascript:alert(1)"), null);
    assert.equal(validateVncUrl("http://127.0.0.1:5999"), null);
    assert.equal(validateVncUrl("vnc://evil.example:5999"), null);
    assert.equal(validateVncUrl("vnc://127.0.0.1:99999"), null);

    const safeFromMalicious = resolveVncInfo({ vnc: { vnc_url: "javascript:alert(1)", port: 5999, ssh_tunnel_cmd: "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2" } });
    assert.equal(safeFromMalicious.url, "vnc://127.0.0.1:5999");
    assert.match(safeFromMalicious.sshTunnelCmd, /ssh -N -L/);
    assert.equal(safeFromMalicious.macShortcut, true);
    assert.equal(safeFromMalicious.macCommand, undefined);
    const alt = resolveVncInfo({ port: 5998, ssh_tunnel_cmd: "ssh -N -L 127.0.0.1:5998:127.0.0.1:5998 proxmox2" });
    assert.equal(alt.macShortcut, false);
    for (const bad of [alt.sshTunnelCmd + "; echo unsafe", alt.sshTunnelCmd + "\nopen foo",
                       alt.sshTunnelCmd.replace("5998", "5999"), alt.sshTunnelCmd.replaceAll("5998", "5901"),
                       alt.sshTunnelCmd.replace("proxmox2", "foreign.invalid")]) {
      const vnc = resolveVncInfo({ port: 5998, ssh_tunnel_cmd: bad });
      assert.equal(vnc.macShortcut, false);
      assert.equal(vnc.sshTunnelCmd, null);
    }
    const waf = normalizeSessionEntry("TipsportSK", {
      status: "needs_attention", auto_relogin_reason: "cloudflare_waf", manual_vnc_required: true,
      auto_relogin_cooldown_remaining_sec: 1200, keepalive_status: "needs_attention",
    });
    const display = deriveSessionResilienceDisplay(waf);
    assert.match(display.detail, /Cloudflare.*Odhlásenie sa nepotvrdilo/);
    assert.doesNotMatch(display.headline + display.detail, /zlyhal|cooldown/);
    assert.equal(resolveVncInfo(null).url, DEFAULT_VNC_URL);
  });

  it("keeps internal session diagnostics out of user-facing labels", () => {
    for (const reason of ["boundary_canary", "access_gate_blocked:boundary_canary", "constructor"]) {
      const session = normalizeSessionEntry("NikeSK", {
        status: "needs_attention", attention_reason: reason, auto_relogin_reason: reason,
        keepalive_status: "needs_attention", keepalive_reason: reason,
      });
      assert.equal(session.reasonLabelSk, "Relácia vyžaduje kontrolu");
      assert.equal(session.autoReloginReasonLabelSk, session.reasonLabelSk);
      assert.doesNotMatch(deriveSessionResilienceDisplay(session).headline, /boundary_canary|constructor/);
    }
  });

  it("never displays stale, stopped, incomplete or held accounts as verified", () => {
    for (const extra of [{session_stale: true}, {access_stopped: true}, {auto_login_hold: true}]) {
      const sess = normalizeSessionEntry("Stake", {
        status: "logged_in", logged_in: true, status_label_sk: "Prihlásený", ...extra,
      });
      assert.notEqual(sess.dotTone, "ok");
      assert.notEqual(sess.labelSk, "Prihlásený");
      assert.notEqual(deriveSessionResilienceDisplay(sess).tone, "ok");
    }
    assert.equal(normalizeSessionEntry("Stake", {status: "unexpected"}).labelSk, "Neoverené");
    const stopped = normalizeSessionEntry("MonacoBetSK", {access_stopped: true, manual_vnc_required: true});
    assert.equal(stopped.manualVncRequired, false);
    assert.equal(deriveSessionResilienceDisplay(stopped).kind, "access_stop");
  });

  it("normalizes canonical slugs, click coordinates ({x,y} & [x,y]), and odds drift", () => {
    assert.deepEqual([...PILOT_BOOKS], ["FortunaSK", "NikeSK"]);
    assert.deepEqual([...AUTO_RELOGIN_BOOKS], ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "MonacoBetSK"]);
    assert.equal(normalizeBookmakerSlug("FortunaSK"), "FortunaSK");
    assert.equal(normalizeBookmakerSlug("NikeSK"), "NikeSK");
    assert.equal(normalizeBookmakerSlug("fortuna"), "FortunaSK");
    assert.equal(normalizeBookmakerSlug("nike"), "NikeSK");
    assert.equal(normalizeBookmakerSlug("TipsportSK"), "TipsportSK");
    assert.equal(normalizeBookmakerSlug("tipsport"), "TipsportSK");
    assert.equal(normalizeBookmakerSlug("tipos"), "Tipos");
    assert.equal(normalizeBookmakerSlug("synottip"), "Synottip");
    assert.equal(normalizeBookmakerSlug("stake"), "Stake");
    assert.equal(normalizeBookmakerSlug("monacobet"), "MonacoBetSK");
    assert.equal(normalizeBookmakerSlug("Betano"), null);

    assert.equal(formatClickCoords({ x: 642.4, y: 317.8 }), "(642, 318)");
    assert.equal(formatClickCoords([120, 45]), "(120, 45)");
    assert.equal(formatClickCoords(null), "–");

    assert.deepEqual(formatOddsComparison(2.15, 2.15), { text: "2.15 → 2.15", drifted: false });
    assert.deepEqual(formatOddsComparison(2.15, 2.12), { text: "2.15 → 2.12", drifted: true });
    assert.deepEqual(formatOddsComparison(null, null), { text: "–", drifted: false });
  });

  it("derives all 4 pilot modes, session statuses, live toggle gates, and exact Slovak confirmation summary", () => {
    assert.equal(derivePilotMode({ mode: "off" }).labelSk, "VYPNUTÝ");
    assert.equal(derivePilotMode({ mode: "dry_run", dry_run: true }).labelSk, "DRY-RUN");
    assert.equal(derivePilotMode({ mode: "live", live_enabled: true }).labelSk, "AKTÍVNY");
    const halted = derivePilotMode({ mode: "halted", halted: true, halted_reason: "Leg 2 rejected", halted_attempt_id: "att_9" });
    assert.equal(halted.labelSk, "ZASTAVENÝ CHYBOU");
    assert.equal(halted.isHalted, true);
    assert.equal(halted.haltedAttemptId, "att_9");

    const sIn = normalizeSessionEntry("FortunaSK", { status: "logged_in", logged_in: true, balance_display: "425,00 €" });
    assert.equal(sIn.labelSk, "Prihlásený");
    assert.equal(sIn.balanceText, "425,00 €");

    const sAttn = normalizeSessionEntry("NikeSK", { status: "needs_attention", logged_in: false, attention_reason: "Captcha" });
    assert.equal(sAttn.labelSk, "Vyžaduje kontrolu");
    assert.equal(sAttn.reason, "Captcha");

    const sOut = normalizeSessionEntry("NikeSK", { status: "logged_out", logged_in: false, balance_display: "99,00 €" });
    assert.equal(sOut.labelSk, "Odhlásený");
    assert.equal(sOut.balanceText, "–");

    const blockedNike = normalizePilotStatus(makeStatusPayload());
    const gate1 = evaluateLiveToggleGate(blockedNike);
    assert.equal(gate1.allowed, false);
    assert.match(gate1.reasonSk, /NikeSK/);

    const blockedHalt = normalizePilotStatus(makeStatusPayload({
      mode: "halted",
      halted: true,
      halted_reason: "Circuit breaker",
      nike: { status: "logged_in", logged_in: true },
    }));
    const gate2 = evaluateLiveToggleGate(blockedHalt);
    assert.equal(gate2.allowed, false);
    assert.match(gate2.reasonSk, /bezpečnostným spínačom/);

    const ready = normalizePilotStatus(makeStatusPayload({
      nike: { status: "logged_in", logged_in: true, balance_display: "310,00 €" },
    }));
    assert.equal(evaluateLiveToggleGate(ready).allowed, true);
    assert.equal(
      buildLiveConfirmSummary(ready),
      "FortunaSK × NikeSK · max 15 € · max 3/deň · okamžitý STOP pri chybe",
    );
  });

  it("normalizes v1 audit list items and timeline steps (including before/marked/after screenshots)", () => {
    const sum = normalizeAuditSummary({
      attempt_id: "att_20261216_01",
      mode: "dry_run",
      status: "dry_run_ok",
      match: "HC Slovan – HC Košice",
      started_at: "2026-12-16T11:20:00Z",
      finished_at: "2026-12-16T11:20:03Z",
      duration_ms: 2850,
      leg1: { bookmaker: "FortunaSK", ticket_id: "FT-9901" },
      leg2: { bookmaker: "NikeSK", ticket_id: "NK-8802" },
      step_count: 5,
    });
    assert.equal(sum.attemptId, "att_20261216_01");
    assert.equal(sum.dryRun, true);
    assert.equal(sum.statusLabel, "Dry-run OK");
    assert.equal(sum.leg1TicketId, "FT-9901");
    assert.equal(sum.leg2TicketId, "NK-8802");

    const step = normalizeTimelineStep({
      step_seq: 3,
      ts_utc: "2026-12-16T11:20:01Z",
      bookmaker: "FortunaSK",
      action: "click_selection",
      selector: "button[data-odd='1']",
      click_xy: { x: 642, y: 318 },
      expected_odds: 2.15,
      observed_odds: 2.14,
      stake_eur: 7,
      outcome: "ok",
      before_screenshot: "0003_click_before.png",
      marked_screenshot: "0003_click_marked.png",
      after_screenshot: "0003_click_after.png",
      before_screenshot_url: "/api/pilot/audits/att_20261216_01/screenshot/0003_click_before.png",
    }, 2, "att_20261216_01");
    assert.equal(step.seq, 3);
    assert.equal(step.clickText, "(642, 318)");
    assert.equal(step.oddsText, "2.15 → 2.14");
    assert.equal(step.oddsDrifted, true);
    assert.equal(step.screenshots.length, 3);
    assert.deepEqual(step.screenshots.map((s) => s.kind), ["before", "marked", "after"]);
  });

  it("shows a structural DOM excerpt but never page text or attributes", () => {
    const raw = { dom_snapshot: "0003_clear_betslip_dom.html", meta: { dom_outline: "<div><svg><use></use></svg></div>" } };
    assert.equal(normalizeTimelineStep(raw).domOutline, raw.meta.dom_outline);
    assert.equal(normalizeTimelineStep({ ...raw, dom_snapshot: "../raw.html" }).domName, null);
    for (const unsafe of ["<input value='sensitive'>", "<script>", "<b>user</b>"]) {
      assert.equal(normalizeTimelineStep({ ...raw, meta: { dom_outline: unsafe } }).domOutline, null);
    }
  });

  it("contains zero browser storage, zero console logging, zero innerHTML, and zero password inputs", () => {
    const src = readFileSync(new URL("./preview_pilot.js", import.meta.url), "utf8");
    assert.doesNotMatch(src, /\blocalStorage\b/);
    assert.doesNotMatch(src, /\bsessionStorage\b/);
    assert.doesNotMatch(src, /\bdocument\.cookie\b/);
    assert.doesNotMatch(src, /\bconsole\./);
    assert.doesNotMatch(src, /\binnerHTML\b/);
    assert.doesNotMatch(src, /\bouterHTML\b/);
    assert.doesNotMatch(src, /\binsertAdjacentHTML\b/);
    assert.doesNotMatch(src, /type\s*:\s*["']password["']/i);
  });
});

describe("BetTracker + Pilot full lifecycle, VNC 2-step flow, E-STOP, forensic blobs & lock wipe", () => {
  it("keeps pilot hidden & fires zero /api/pilot/* calls when locked or when /api/app/meta pilot_available is false", withDomAndBlobMocks(async (dom) => {
    const pilotCalls = [];
    const metaCalls = [];
    const mockFetch = async (url) => {
      if (url.startsWith("/api/pilot/")) pilotCalls.push(url);
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], totals_by_currency: [{ currency: "EUR", scale: 2, available: 50000 }] });
      }
      return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
    };
    const mockMetaFetch = async (url, init) => {
      metaCalls.push({ url, init });
      return jsonResponse(200, { mode: "upstream", preview_tracker: true, bettracker_v2: true, pilot_available: false });
    };

    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, metaFetchFn: mockMetaFetch });
    await ctrl.mount(root, "tracker");
    assert.equal(root.find((e) => e.attrs.id === "p-bt-pilot-section"), null);
    assert.equal(metaCalls.length, 0);
    assert.equal(pilotCalls.length, 0);

    const res = await ctrl.unlockWithKey(VALID_KEY);
    assert.equal(res.ok, true);
    assert.equal(metaCalls.length, 1);
    assert.equal(metaCalls[0].url, "/api/app/meta");
    // Security invariant: owner Bearer key MUST NEVER be sent to public /api/app/meta!
    assert.equal(metaCalls[0].init.headers.Authorization, undefined);
    assert.equal(pilotCalls.length, 0);
    assert.equal(root.find((e) => e.attrs.id === "p-bt-pilot-section"), null);

    ctrl.lock();
    ctrl.unmount();
  }));

  it("handles full unlocked flow: VNC login-start -> 2-step login-stop+check -> live confirm -> 1-click E-STOP -> halt ack -> unverified -> logout -> forensic lightbox & blob revocation", withDomAndBlobMocks(async (dom, { createdBlobs, revokedBlobs }) => {
    const calls = [];
    let currentStatus = makeStatusPayload({
      mode: "off",
      live_enabled: false,
      today_count: 1,
      daily_limit: 3,
      max_stake_eur: 15,
    });
    const auditItem = {
      attempt_id: "att_20261216_001",
      started_at: "2026-12-16T11:25:00Z",
      finished_at: "2026-12-16T11:25:04Z",
      duration_ms: 4000,
      mode: "dry_run",
      status: "dry_run_ok",
      match: "Slovan <script>alert(1)</script> – Košice",
      leg1: { bookmaker: "FortunaSK", ticket_id: "FT-1001" },
      leg2: { bookmaker: "NikeSK", ticket_id: "NK-2002" },
      step_count: 2,
      screenshot_count: 3,
    };

    const mockFetch = async (url, init = {}) => {
      const method = init.method || "GET";
      const body = init.body ? JSON.parse(init.body) : null;
      calls.push({ method, url, init, body });

      // Every single authenticated request MUST carry exact Bearer key & strict security flags
      assert.equal(init.headers.Authorization, `Bearer ${VALID_KEY}`);
      assert.equal(init.cache, "no-store");
      assert.equal(init.credentials, "omit");
      assert.equal(init.redirect, "error");

      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], totals_by_currency: [{ currency: "EUR", scale: 2, available: 73500 }] });
      }
      if (url.startsWith("/api/bettracker/v2/")) {
        return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [], by_currency: [], bookmaker_concentration: [] });
      }
      if (url === "/api/pilot/status" && method === "GET") {
        return jsonResponse(200, currentStatus);
      }
      if (url.startsWith("/api/pilot/attempts?") && method === "GET") {
        return jsonResponse(200, { schema: "surebet.pilot.audits.list.v1", total: 1, limit: 50, offset: 0, items: [auditItem] });
      }
      if (url === "/api/pilot/session/NikeSK/login-start" && method === "POST") {
        currentStatus = makeStatusPayload({
          mode: currentStatus.mode,
          live_enabled: currentStatus.live_enabled,
          halted: currentStatus.halted,
          halted_reason: currentStatus.halted_reason,
          allow_unverified_pilot: currentStatus.allow_unverified_pilot,
          today_count: currentStatus.today_count,
          fortuna: currentStatus.sessions.FortunaSK,
          vnc_active_bookmaker: "NikeSK",
          nike: {
            status: "login_in_progress",
            status_label_sk: "Prebieha prihlásenie (VNC)",
            logged_in: false,
            login_active: true,
            vnc: {
              active: true,
              bind: "127.0.0.1:5999",
              port: 5999,
              vnc_url: "vnc://127.0.0.1:5999",
              ssh_tunnel_cmd: "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2",
              idle_timeout_sec: 300,
            },
          },
        });
        return jsonResponse(200, {
          ok: true,
          bookmaker: "NikeSK",
          action: "login-start",
          vnc: currentStatus.sessions.NikeSK.vnc,
          session: currentStatus.sessions.NikeSK,
          status: currentStatus,
        });
      }
      if (url === "/api/pilot/session/NikeSK/login-stop" && method === "POST") {
        currentStatus = makeStatusPayload({
          mode: currentStatus.mode,
          live_enabled: currentStatus.live_enabled,
          halted: currentStatus.halted,
          halted_reason: currentStatus.halted_reason,
          allow_unverified_pilot: currentStatus.allow_unverified_pilot,
          today_count: currentStatus.today_count,
          fortuna: currentStatus.sessions.FortunaSK,
          vnc_active_bookmaker: null,
          nike: { status: "logged_out", logged_in: false, login_active: false, vnc: null },
        });
        return jsonResponse(200, { ok: true, bookmaker: "NikeSK", action: "login-stop", stopped: true, session: currentStatus.sessions.NikeSK, status: currentStatus });
      }
      if (url === "/api/pilot/session/NikeSK/check" && method === "POST") {
        currentStatus = makeStatusPayload({
          mode: currentStatus.mode,
          live_enabled: currentStatus.live_enabled,
          halted: currentStatus.halted,
          halted_reason: currentStatus.halted_reason,
          allow_unverified_pilot: currentStatus.allow_unverified_pilot,
          today_count: currentStatus.today_count,
          fortuna: currentStatus.sessions.FortunaSK,
          vnc_active_bookmaker: null,
          nike: {
            status: "logged_in",
            status_label_sk: "Prihlásený",
            logged_in: true,
            balance_minor: 31000,
            balance_eur: "310.00",
            balance_display: "310,00 €",
            last_checked_at: "2026-12-16T11:35:00Z",
          },
        });
        return jsonResponse(200, { ok: true, bookmaker: "NikeSK", action: "check", session: currentStatus.sessions.NikeSK, status: currentStatus });
      }
      if (url === "/api/pilot/config" && method === "POST") {
        if (body.live_enabled === true) {
          currentStatus = makeStatusPayload({
            mode: "live",
            live_enabled: true,
            allow_unverified_pilot: currentStatus.allow_unverified_pilot,
            today_count: currentStatus.today_count,
            fortuna: currentStatus.sessions.FortunaSK,
            nike: currentStatus.sessions.NikeSK,
          });
        } else if (body.acknowledge_halt === true) {
          assert.equal(body.live_enabled, undefined, "MUST never combine acknowledge_halt with live_enabled");
          currentStatus = makeStatusPayload({
            mode: "off",
            live_enabled: false,
            halted: false,
            halted_reason: null,
            allow_unverified_pilot: currentStatus.allow_unverified_pilot,
            today_count: currentStatus.today_count,
            fortuna: currentStatus.sessions.FortunaSK,
            nike: currentStatus.sessions.NikeSK,
          });
        } else if (typeof body.allow_unverified_pilot === "boolean") {
          currentStatus = makeStatusPayload({
            mode: currentStatus.mode,
            live_enabled: currentStatus.live_enabled,
            halted: currentStatus.halted,
            halted_reason: currentStatus.halted_reason,
            allow_unverified_pilot: body.allow_unverified_pilot,
            today_count: currentStatus.today_count,
            fortuna: currentStatus.sessions.FortunaSK,
            nike: currentStatus.sessions.NikeSK,
          });
        }
        return jsonResponse(200, { ok: true, status: currentStatus });
      }
      if (url === "/api/pilot/emergency-stop" && method === "POST") {
        currentStatus = makeStatusPayload({
          mode: "halted",
          live_enabled: false,
          halted: true,
          halted_reason: "Manuálny NÚDZOVÝ STOP",
          allow_unverified_pilot: currentStatus.allow_unverified_pilot,
          today_count: currentStatus.today_count,
          fortuna: currentStatus.sessions.FortunaSK,
          nike: currentStatus.sessions.NikeSK,
        });
        return jsonResponse(200, { ok: true, halted: true, status: currentStatus });
      }
      if (url === "/api/pilot/session/FortunaSK/logout" && method === "POST") {
        currentStatus = makeStatusPayload({
          mode: "off",
          live_enabled: false,
          allow_unverified_pilot: currentStatus.allow_unverified_pilot,
          today_count: currentStatus.today_count,
          fortuna: { status: "logged_out", status_label_sk: "Odhlásený", logged_in: false, balance_display: null },
          nike: currentStatus.sessions.NikeSK,
        });
        return jsonResponse(200, { ok: true, bookmaker: "FortunaSK", action: "logout", cookies_wiped: true, pilot_disabled: true, session: currentStatus.sessions.FortunaSK, status: currentStatus });
      }
      if (url === "/api/pilot/audits/att_20261216_001" && method === "GET") {
        return jsonResponse(200, {
          schema: "surebet.pilot.audit.detail.v1",
          attempt_id: "att_20261216_001",
          summary: auditItem,
          screenshots: [],
          timeline_truncated: false,
          timeline: [
            {
              step_seq: 1,
              ts_utc: "2026-12-16T11:25:01Z",
              bookmaker: "FortunaSK",
              action: "click_selection",
              selector: "button.odd-1",
              click_xy: { x: 642, y: 318 },
              expected_odds: 2.15,
              observed_odds: 2.14,
              stake_eur: 7,
              outcome: "ok",
              before_screenshot: "0001_click_before.png",
              marked_screenshot: "0001_click_marked.png",
              after_screenshot: "0001_click_after.png",
              before_screenshot_url: "/api/pilot/audits/att_20261216_001/screenshot/0001_click_before.png",
              marked_screenshot_url: "/api/pilot/audits/att_20261216_001/screenshot/0001_click_marked.png",
              after_screenshot_url: "/api/pilot/audits/att_20261216_001/screenshot/0001_click_after.png",
            },
          ],
        });
      }
      if (url.startsWith("/api/pilot/audits/att_20261216_001/screenshot/") && method === "GET") {
        return pngResponse(200);
      }
      return jsonResponse(404, { error: "not_found" });
    };

    const mockMetaFetch = async () => jsonResponse(200, { pilot_available: true });

    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ diagnostics: true, fetchFn: mockFetch, metaFetchFn: mockMetaFetch, idleMs: 60_000 });
    await ctrl.mount(root, "tracker");
    const unlockRes = await ctrl.unlockWithKey(VALID_KEY);
    assert.equal(unlockRes.ok, true);

    const pilotSection = root.find((e) => e.attrs.id === "p-bt-pilot-section");
    assert.ok(pilotSection, "Pilot section must render when unlocked and pilot_available is true");
    assert.match(pilotSection.textContent, /Automat · SK/);
    assert.match(pilotSection.textContent, /VYPNUTÝ/);
    assert.match(pilotSection.textContent, /Dnes: 1 \/ 3 arbitráží/);
    assert.match(pilotSection.textContent, /Max vklad: 15 €/);
    assert.match(pilotSection.textContent, /••••/);
    // Zero password inputs inside pilot section
    assert.equal(pilotSection.findAll((e) => e.tagName === "INPUT" && e.attrs.type === "password").length, 0);

    // Live toggle MUST be disabled because NikeSK is logged out
    const liveSwitchLocked = pilotSection.find((e) => e.attrs.id === "p-pl-live-switch");
    assert.notEqual(liveSwitchLocked.getAttribute("disabled"), null);
    assert.match(pilotSection.textContent, /Najprv prihlás účet NikeSK/);

    // 1. VNC login-start on NikeSK
    const nikeCard = pilotSection.find((e) => e.attrs["data-pilot-session"] === "NikeSK");
    const loginBtn = nikeCard.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Prihlásiť"));
    loginBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));

    const vncLink = root.find((e) => e.attrs["data-pilot-vnc-link"] === "NikeSK");
    assert.ok(vncLink);
    assert.match(root.textContent, /BetTracker-VNC\.command/);
    assert.doesNotMatch(root.textContent, /Tunel beží|VNC tunel pre/);
    assert.equal(vncLink.attrs.href, "vnc://127.0.0.1:5999");
    assert.match(root.textContent, /ssh -N -L 127\.0\.0\.1:5999/);

    // 2. Hotovo / Skontrolovať -> strict 2-step sequential login-stop THEN check
    const beforeDone = calls.length;
    const doneBtn = root.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Hotovo / Skontrolovať"));
    doneBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 20));

    const doneCalls = calls.slice(beforeDone).map((c) => `${c.method} ${c.url}`);
    assert.deepEqual(doneCalls.slice(0, 2), [
      "POST /api/pilot/session/NikeSK/login-stop",
      "POST /api/pilot/session/NikeSK/check",
    ]);
    assert.equal(root.find(e => e.attrs["data-pilot-session"] === "NikeSK").find(e => e.attrs["data-session-balance"]).textContent, "••••");

    // 3. Toggle Live OFF -> ON opens explicit confirmation modal with required summary
    const liveSwitchReady = root.find((e) => e.attrs.id === "p-pl-live-switch");
    assert.equal(liveSwitchReady.getAttribute("disabled"), null);
    const beforeLiveClick = calls.length;
    liveSwitchReady.dispatch("click");
    assert.equal(calls.length, beforeLiveClick, "OFF->ON must open confirmation modal before sending POST");

    const liveModal = dom.body.find((e) => e.attrs["data-pilot-modal"] === "confirm-live");
    assert.ok(liveModal);
    assert.match(liveModal.textContent, /FortunaSK × NikeSK · max 15 € · max 3\/deň · okamžitý STOP pri chybe/);

    const confirmLiveBtn = liveModal.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Aktivovať živý pilot"));
    confirmLiveBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));

    assert.match(root.textContent, /AKTÍVNY/);
    // Compact red NÚDZOVÝ STOP appears in BetTracker header while live
    assert.ok(root.find((e) => e.attrs["data-pilot-action"] === "emergency-stop-compact"));

    // 4. 1-click NÚDZOVÝ STOP -> ZERO confirmation modal, immediate POST /api/pilot/emergency-stop
    const estopBtn = root.find((e) => e.attrs["data-pilot-action"] === "emergency-stop");
    estopBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(dom.body.find((e) => e.attrs["data-pilot-modal"]), null);
    assert.ok(calls.some((c) => c.method === "POST" && c.url === "/api/pilot/emergency-stop"));
    assert.match(root.textContent, /ZASTAVENÝ CHYBOU/);
    assert.ok(root.find((e) => e.attrs["data-pilot-halt-banner"] === "true"));

    // Live switch disabled while halted
    assert.notEqual(root.find((e) => e.attrs.id === "p-pl-live-switch").getAttribute("disabled"), null);

    // 5. Acknowledge halt -> POST /api/pilot/config { acknowledge_halt: true } ONLY
    const ackBtn = root.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Potvrdiť zastavenie"));
    ackBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.match(root.textContent, /VYPNUTÝ/);

    // 6. Povoliť neoverené toggle + INCOMPATIBLE tooltip
    const unvCheck = root.find((e) => e.attrs.id === "p-pl-allow-unverified");
    unvCheck.checked = true;
    unvCheck.dispatch("change");
    await new Promise((r) => setTimeout(r, 15));
    assert.ok(calls.some((c) => c.url === "/api/pilot/config" && c.body?.allow_unverified_pilot === true));
    const tipText = root.find((e) => e.attrs.id === "p-pl-unverified-tip").textContent;
    assert.match(tipText, /INCOMPATIBLE/);
    assert.match(tipText, /diagnostickú identitu/i);

    // 7. Odhlásiť confirmation modal -> POST /api/pilot/session/FortunaSK/logout
    const fortunaCard = root.find((e) => e.attrs["data-pilot-session"] === "FortunaSK");
    const logoutBtn = fortunaCard.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Odhlásiť"));
    const beforeLogoutClick = calls.length;
    logoutBtn.dispatch("click");
    assert.equal(calls.length, beforeLogoutClick, "Odhlásiť must require explicit confirmation modal");
    const logoutModal = dom.body.find((e) => e.attrs["data-pilot-modal"] === "confirm-logout");
    assert.ok(logoutModal);
    const confirmLogoutBtn = logoutModal.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Odhlásiť FortunaSK"));
    confirmLogoutBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.ok(calls.some((c) => c.method === "POST" && c.url === "/api/pilot/session/FortunaSK/logout"));

    // 8. Forensic Debug Viewer -> authenticated PNG blobs -> lightbox -> layered ESC -> full blob revocation
    const auditRow = root.find((e) => e.attrs["data-pilot-audit-id"] === "att_20261216_001");
    assert.ok(auditRow);
    assert.match(auditRow.textContent, /FT-1001/);
    assert.match(auditRow.textContent, /NK-2002/);
    // XSS payload rendered purely as text, zero injected <script> tag
    assert.equal(root.findAll((e) => e.tagName === "SCRIPT").length, 0);

    auditRow.dispatch("click");
    await new Promise((r) => setTimeout(r, 25));

    const detailModal = dom.body.find((e) => e.attrs["data-pilot-modal"] === "audit-detail");
    assert.ok(detailModal);
    assert.match(detailModal.textContent, /button\.odd-1/);
    assert.match(detailModal.textContent, /\(642, 318\)/);
    assert.match(detailModal.textContent, /2\.15 → 2\.14/);
    assert.equal(createdBlobs.length, 3, "Must load before, marked, and after PNGs via authenticated blob URLs");

    // Click marked thumbnail -> opens lightbox
    const markedThumb = detailModal.find((e) => e.attrs["data-pilot-thumb"] === "0001_click_marked.png");
    assert.ok(markedThumb);
    markedThumb.dispatch("click");
    const lb = dom.body.find((e) => e.attrs["data-pilot-lightbox"] === "true");
    assert.ok(lb);
    assert.ok(lb.find((e) => e.tagName === "IMG" && String(e.attrs.src || "").startsWith("blob:")));

    // First ESC closes ONLY lightbox; forensic modal stays open
    dom.document.fireKeydown("Escape");
    assert.equal(dom.body.find((e) => e.attrs["data-pilot-lightbox"] === "true"), null);
    assert.ok(dom.body.find((e) => e.attrs["data-pilot-modal"] === "audit-detail"));
    assert.equal(revokedBlobs.length, 0);

    // Second ESC closes forensic modal and revokes ALL 3 blob URLs
    dom.document.fireKeydown("Escape");
    assert.equal(dom.body.find((e) => e.attrs["data-pilot-modal"] === "audit-detail"), null);
    assert.equal(revokedBlobs.length, 3);

    // 9. Re-open forensic modal, then Lock BetTracker -> wipes pilot DOM, closes modal, revokes blobs
    root.find((e) => e.attrs["data-pilot-audit-id"] === "att_20261216_001").dispatch("click");
    await new Promise((r) => setTimeout(r, 25));
    assert.equal(createdBlobs.length, 6);
    assert.ok(dom.body.find((e) => e.attrs["data-pilot-modal"] === "audit-detail"));

    ctrl.lock();
    assert.equal(ctrl.isUnlocked(), false);
    assert.equal(root.find((e) => e.attrs.id === "p-bt-pilot-section"), null);
    assert.equal(dom.body.find((e) => e.attrs.id === "p-pl-overlays"), null);
    assert.equal(revokedBlobs.length, 6, "Locking BetTracker MUST revoke every active blob: URL");
    assert.doesNotMatch(root.textContent, /425,00|310,00|FT-1001|Automat/);

    ctrl.unmount();
  }));

  it("locks and wipes BetTracker immediately on HTTP 401/403 from any /api/pilot/* endpoint", withDomAndBlobMocks(async (dom) => {
    let rejectPilot = false;
    const mockFetch = async (url) => {
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], totals_by_currency: [{ currency: "EUR", scale: 2, available: 10000 }] });
      }
      if (url.startsWith("/api/bettracker/v2/")) {
        return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
      }
      if (url === "/api/pilot/status") {
        return jsonResponse(200, makeStatusPayload());
      }
      if (url.startsWith("/api/pilot/audits")) {
        return jsonResponse(200, { items: [] });
      }
      if (url === "/api/pilot/emergency-stop" && rejectPilot) {
        return jsonResponse(401, { error: "unauthorized" });
      }
      return jsonResponse(200, {});
    };

    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, pilotAvailable: true, idleMs: 60_000 });
    await ctrl.mount(root, "tracker");
    await ctrl.unlockWithKey(VALID_KEY);
    assert.equal(ctrl.isUnlocked(), true);
    assert.ok(root.find((e) => e.attrs.id === "p-bt-pilot-section"));

    rejectPilot = true;
    root.find((e) => e.attrs["data-pilot-action"] === "emergency-stop").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));

    assert.equal(ctrl.isUnlocked(), false);
    assert.equal(root.find((e) => e.attrs.id === "p-bt-pilot-section"), null);
    assert.match(root.textContent, /BetTracker je zamknutý/);
    ctrl.unmount();
  }));

  it("standalone createPilotController never fetches when getAuthKey() returns null", async () => {
    let fetchCount = 0;
    const ctrl = createPilotController({
      getAuthKey: () => null,
      fetchFn: async () => { fetchCount += 1; return jsonResponse(200, {}); },
    });
    await ctrl.load();
    assert.equal(fetchCount, 0);
    assert.equal(ctrl.renderSection(), null);
    assert.equal(ctrl.renderCompactEmergencyStop(), null);
  });

  it("patches forensic PNG thumbnails and lightbox in-place without rebuilding .p-pl-modal or resetting scrollTop", withDomAndBlobMocks(async (dom, { createdBlobs, revokedBlobs }) => {
    const pngResolvers = [];
    const auditItem = {
      attempt_id: "att_inplace_01",
      started_at: "2026-12-16T11:40:00Z",
      finished_at: "2026-12-16T11:40:02Z",
      mode: "dry_run",
      status: "dry_run_ok",
      match: "Slovan – Trnava",
      leg1: { bookmaker: "FortunaSK", ticket_id: "FT-1" },
      leg2: { bookmaker: "NikeSK", ticket_id: "NK-2" },
      step_count: 1,
      screenshot_count: 3,
    };
    const mockFetch = (url) => {
      if (url === "/api/bettracker/v2/overview") {
        return Promise.resolve(jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], totals_by_currency: [] }));
      }
      if (url.startsWith("/api/bettracker/v2/")) {
        return Promise.resolve(jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] }));
      }
      if (url === "/api/pilot/status") {
        return Promise.resolve(jsonResponse(200, makeStatusPayload()));
      }
      if (url.startsWith("/api/pilot/attempts?")) {
        return Promise.resolve(jsonResponse(200, { items: [auditItem] }));
      }
      if (url === "/api/pilot/audits/att_inplace_01") {
        return Promise.resolve(jsonResponse(200, {
          schema: "surebet.pilot.audit.detail.v1",
          attempt_id: "att_inplace_01",
          summary: auditItem,
          screenshots: [],
          timeline: [{
            step_seq: 1,
            ts_utc: "2026-12-16T11:40:01Z",
            bookmaker: "FortunaSK",
            action: "click_selection",
            selector: "button.odd",
            click_xy: { x: 100, y: 200 },
            outcome: "ok",
            before_screenshot: "0001_before.png",
            marked_screenshot: "0001_marked.png",
            after_screenshot: "0001_after.png",
          }],
        }));
      }
      if (url.startsWith("/api/pilot/audits/att_inplace_01/screenshot/")) {
        return new Promise((resolve) => { pngResolvers.push(() => resolve(pngResponse(200))); });
      }
      return Promise.resolve(jsonResponse(404, { error: "not_found" }));
    };

    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ diagnostics: true, fetchFn: mockFetch, pilotAvailable: true, idleMs: 60_000 });
    await ctrl.mount(root, "tracker");
    await ctrl.unlockWithKey(VALID_KEY);

    // Open audit detail -> detail JSON resolves while PNG fetches remain pending
    root.find((e) => e.attrs["data-pilot-audit-id"] === "att_inplace_01").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));

    const findDetailDialog = () => dom.body.find((e) => e.attrs.role === "dialog" && String(e.className || "").includes("is-wide"));
    const modalEl = findDetailDialog();
    const bodyEl = dom.body.find((e) => String(e.className || "").includes("p-pl-modal-body"));
    assert.ok(modalEl);
    assert.ok(bodyEl);
    assert.ok(String(modalEl.className).includes("is-settled"), "loading->loaded detail render must suppress entrance re-fade");
    bodyEl.scrollTop = 240;
    assert.equal(pngResolvers.length, 3);

    // Resolve all 3 PNGs one-by-one -> .p-pl-modal DOM node and scrollTop MUST remain identical!
    for (const resolvePng of pngResolvers) {
      resolvePng();
      await new Promise((r) => setTimeout(r, 5));
      assert.equal(findDetailDialog(), modalEl);
      assert.equal(bodyEl.scrollTop, 240);
    }
    assert.equal(createdBlobs.length, 3);
    const thumbImgs = modalEl.findAll((e) => e.tagName === "IMG" && String(e.attrs.src || "").startsWith("blob:"));
    assert.equal(thumbImgs.length, 3);

    // Open & close lightbox -> .p-pl-modal DOM node and scrollTop MUST still remain identical!
    modalEl.find((e) => e.attrs["data-pilot-thumb"] === "0001_marked.png").dispatch("click");
    assert.ok(dom.body.find((e) => e.attrs["data-pilot-lightbox"] === "true"));
    assert.equal(findDetailDialog(), modalEl);
    assert.equal(bodyEl.scrollTop, 240);

    dom.document.fireKeydown("Escape");
    assert.equal(dom.body.find((e) => e.attrs["data-pilot-lightbox"] === "true"), null);
    assert.equal(findDetailDialog(), modalEl);
    assert.equal(bodyEl.scrollTop, 240);

    // Second ESC closes forensic modal and revokes all 3 blobs
    dom.document.fireKeydown("Escape");
    assert.equal(revokedBlobs.length, 3);
    ctrl.lock();
    ctrl.unmount();
  }));
});

describe("Offline reliability: status, audit list & image decoding", () => {
  const tick = () => new Promise((resolve) => setImmediate(resolve));
  const attr = (node, key, value) => node.find((e) => e.attrs[key] === value);
  const ready = () => makeStatusPayload({ nike: { status: "logged_in", logged_in: true } });
  const pilotFor = (fetchFn, diagnostics = false) => createPilotController({ diagnostics, getAuthKey: () => VALID_KEY, fetchFn });

  function registryStatus() {
    const pair = ["MonacoBetSK", "Synottip"];
    return {
      ...ready(), session_books: [...pair, "DemoSK", "Stake"], sk_books: [...pair, "DemoSK"],
      live_books: pair, enabled_books: pair, auto_relogin_books: pair,
      sessions: Object.fromEntries(pair.map(book => [book, {status: "logged_in", logged_in: true}])),
      live_policy: {min_roi_bp: 100, global_eur: 400, books: Object.fromEntries(pair.map(book =>
        [book, {enabled: true, daily: 5, max_eur: 25, exposure_eur: 125}]))},
    };
  }

  it("only offers v2 LIVE with a fresh pair confirmed by the broker and API", () => {
    const data = registryStatus();
    data.pilot_policy = "pilot_policy/v2";
    data.exec_broker_live_allowed = true;
    data.can_enable_live = true;
    data.sk_books = [...data.live_books, "DemoSK"];
    data.live_books = data.enabled_books = [...data.sk_books];
    data.live_policy.books.DemoSK = {enabled: true, daily: 3, max_eur: 20, exposure_eur: 125};
    data.sessions.DemoSK = {access_stopped: true, logged_in: false};
    const gate = () => evaluateLiveToggleGate(normalizePilotStatus(data)).allowed;
    data.pilot_live_pairs = [["MonacoBetSK", "Synottip"]];
    assert.equal(gate(), true);
    data.pilot_live_pairs = [["MonacoBetSK", "DemoSK"]];
    assert.equal(gate(), false);
    delete data.pilot_live_pairs;
    assert.equal(gate(), false);
    data.pilot_live_pairs = [["MonacoBetSK", "Synottip"]];
    data.sessions.Synottip.session_stale = true;
    assert.equal(gate(), false);
  });

  it("blocks missing, partial and inconsistent LIVE limits instead of showing the legacy pair", () => {
    for (const corrupt of [
      data => delete data.live_policy,
      data => { data.live_policy = null; },
      data => { data.live_policy.books.Synottip = {enabled: true}; },
      data => { data.live_policy.books.Synottip.daily = 0; },
      data => { data.live_policy.books.Synottip.max_eur = 46; },
      data => { data.live_policy.books.Synottip.exposure_eur = 1.5; },
      data => { data.live_policy.books.Synottip.enabled = "true"; },
      data => { data.live_policy.global_eur = "400"; },
      data => { data.live_policy.min_roi_bp = 99; },
      data => { data.enabled_books = ["Synottip"]; },
      data => { data.live_books = ["Synottip"]; },
    ]) {
      const data = registryStatus();
      data.sk_books = [...data.live_books];
      corrupt(data);
      const st = normalizePilotStatus(data);
      assert.equal(evaluateLiveToggleGate(st).allowed, false, String(corrupt));
      assert.doesNotMatch(buildLiveConfirmSummary(st), /FortunaSK|NikeSK|undefined|NaN|€/, String(corrupt));
    }
  });

  it("withdraws a live confirmation when the next registry status omits policy", withDomAndBlobMocks(async dom => {
    const data = registryStatus();
    data.sk_books = [...data.live_books];
    const pilot = pilotFor(async () => jsonResponse(200, data));
    await pilot.refreshStatus();
    attr(pilot.renderSection(), "id", "p-pl-live-switch").dispatch("click");
    assert.ok(attr(dom.body, "data-pilot-modal", "confirm-live"));
    delete data.live_policy;
    await pilot.refreshStatus();
    assert.equal(attr(dom.body, "data-pilot-modal", "confirm-live"), null);
    const button = attr(pilot.renderSection(), "id", "p-pl-live-switch");
    assert.notEqual(button.getAttribute("disabled"), null);
    button.dispatch("click");
    assert.equal(attr(dom.body, "data-pilot-modal", "confirm-live"), null);
    pilot.wipe();
  }));

  it("keeps a manual-only SK row visible without locking valid LIVE policy or enabling sync", withDomAndBlobMocks(async () => {
    const pilot = pilotFor(async () => jsonResponse(200, registryStatus()));
    await pilot.refreshStatus();
    const section = pilot.renderSection();
    assert.equal(attr(section, "id", "p-pl-live-switch").getAttribute("disabled"), null);
    const row = attr(section, "data-policy-book", "DemoSK");
    assert.equal(row.find(e => e.tagName === "INPUT"), null);
    assert.match(row.textContent, /DemoSK.*nie sú podporované/i);
    assert.equal(attr(section, "data-policy", "live").find(e => e.tagName === "FIELDSET").getAttribute("disabled"), null);
    const unsupported = attr(section, "data-sync-book", "DemoSK");
    assert.notEqual(unsupported.getAttribute("disabled"), null);
    assert.equal(attr(section, "data-sync-book", "MonacoBetSK").getAttribute("disabled"), null);
    assert.equal(attr(section, "data-sync-book", "Stake"), null);
    pilot.wipe();
  }));

  it("does not infer permission for a new SK session from an older response without capabilities", () => {
    const data = registryStatus();
    delete data.live_books;
    delete data.auto_relogin_books;
    const st = normalizePilotStatus(data);
    assert.deepEqual(st.liveBooks, ["MonacoBetSK", "Synottip"]);
    assert.equal(evaluateLiveToggleGate(st).allowed, true);
    assert.ok(!st.autoReloginBooks.includes("DemoSK"));
  });

  it("tests HTTP and saves the same sealed SOCKS5 edit without exposing credentials", withDomAndBlobMocks(async () => {
    const keys = await crypto.subtle.generateKey({name:'RSA-OAEP',modulusLength:2048,
      publicExponent:new Uint8Array([1,0,1]),hash:'SHA-256'},true,['encrypt','decrypt']);
    const spki = Buffer.from(await crypto.subtle.exportKey('spki',keys.publicKey)).toString('base64');
    const routes = {revision:'rev',spki,routes:{NikeSK:{protocol:'http',affected:['NikeSK']}}};
    const posts = [];
    const pilot = pilotFor(async (url, opts) => {
      if (url.includes('chrome-proxy')) {
        if (opts.body) posts.push(JSON.parse(opts.body));
        return jsonResponse(200, {...routes,validated:posts.length===1 ? ['NikeSK'] : undefined});
      }
      return jsonResponse(200,url.includes('/status') ? {...ready(),live_policy:{books:{
        NikeSK:{enabled:true,daily:5,max_eur:25,exposure_eur:125}}}} : {items:[],rows:[]});
    });
    await pilot.load();
    const row = () => attr(pilot.renderSection(),'data-route-book','NikeSK');
    const button = (text) => row().find(e=>e.tagName==='BUTTON' && e.textContent===text);
    assert.equal(button('Overiť').getAttribute('disabled'),null);
    button('Zmeniť trasu').dispatch('click');
    const form = row().find(e=>e.tagName==='FORM');
    const scheme = form.find(e=>e.tagName==='SELECT');
    assert.deepEqual(scheme.childNodes.map(o=>o.value),['https','http','socks5']);
    scheme.value='socks5';
    const fields = form.findAll(e=>e.tagName==='INPUT');
    fields[0].value='fixture.invalid'; fields[1].value=8000;
    fields[2].value='marker'; fields[3].value='synthetic';
    form.reset=()=>{};
    const [submit] = form.listeners.get('submit');
    await submit({preventDefault(){},target:form,submitter:{dataset:{operation:'validate'}}});
    assert.equal(posts[0].action,'validate');
    assert.doesNotMatch(JSON.stringify(posts),/fixture\.invalid|synthetic/);
    const decrypted = await crypto.subtle.decrypt({name:'RSA-OAEP',label:new TextEncoder().encode('rev:NikeSK')},
      keys.privateKey,Buffer.from(posts[0].sealed,'base64'));
    assert.deepEqual(JSON.parse(new TextDecoder().decode(decrypted)),
      {scheme:'socks5',host:'fixture.invalid',port:8000,username:'marker',password:'synthetic'});
    button('Uložiť overenú trasu a reštartovať').dispatch('click');
    await tick();
    assert.deepEqual(posts[1], {...posts[0],action:'save'});
    pilot.wipe();
  }));

  it("names the actual enabled accounts in the LIVE gate and confirmation", () => {
    const sk = ["MonacoBetSK", "Synottip"];
    const st = normalizePilotStatus({
      ...ready(), sk_books: sk, book_labels: {Synottip: "SYNOTtip"}, enabled_books: sk,
      live_policy: {min_roi_bp: 100, global_eur: 400, books: Object.fromEntries([...sk].reverse()
        .map(book => [book, {enabled: true, daily: 5, max_eur: 25, exposure_eur: 125}]))},
    });
    const gate = evaluateLiveToggleGate(st);
    assert.equal(gate.allowed, false);
    assert.match(gate.reasonSk, /MonacoBetSK.*SYNOTtip/);
    assert.match(buildLiveConfirmSummary(st), /MonacoBetSK: 5.*SYNOTtip: 5/);
  });

  it("uses registry order and labels for sessions, LIVE limits and EUR, even without a session snapshot", withDomAndBlobMocks(async () => {
    const sk = ["MonacoBetSK", "Synottip", "NikeSK", "FortunaSK"];
    const sessions = ["Stake", ...sk];
    const books = Object.fromEntries([...sk].reverse().map(book =>
      [book, {enabled: false, daily: 5, max_eur: 25, exposure_eur: 125}]));
    const pilot = pilotFor(async url => jsonResponse(200, url.includes("/status") ? {
      ...ready(), session_books: sessions, sk_books: sk, book_labels: {Synottip: "SYNOTtip"},
      live_policy: {books, min_roi_bp: 100, global_eur: 400},
    } : {items: []}));
    await pilot.load();
    const section = pilot.renderSection();
    const ids = key => section.findAll(e => e.attrs[key]).map(e => e.attrs[key]);
    assert.deepEqual(ids("data-session-book"), sessions);
    assert.equal(attr(section, "data-session-book", "MonacoBetSK").attrs["data-session-status"], "inconclusive");
    assert.deepEqual(ids("data-sync-book"), sk);
    assert.equal(attr(section, "data-sync-book", "Synottip").textContent, "SYNOTtip");
    assert.deepEqual(ids("data-policy-book"), sk);
    assert.match(attr(section, "data-policy-book", "Synottip").textContent, /SYNOTtip/);
    pilot.wipe();
  }));

  it("keeps an SK book visible without inventing limits for a missing policy entry", withDomAndBlobMocks(async () => {
    const pilot = pilotFor(async url => jsonResponse(200, url.includes("/status") ? {
      ...ready(), sk_books: ["Synottip"], live_policy: {books: {}, min_roi_bp: 100, global_eur: 400},
    } : {items: []}));
    await pilot.load();
    const section = pilot.renderSection();
    const row = attr(section, "data-policy-book", "Synottip");
    assert.ok(row);
    assert.equal(row.find(e => e.tagName === "INPUT"), null);
    assert.notEqual(attr(section, "id", "p-pl-live-switch").getAttribute("disabled"), null);
    pilot.wipe();
  }));

  it('shows only aggregate automation KPIs alongside registry controls', withDomAndBlobMocks(async () => {
    const books = Object.fromEntries(['NikeSK','Tipos','Synottip','MonacoBetSK','TipsportSK','FortunaSK']
      .map(book=>[book,{enabled:true,daily:5,max_eur:25,exposure_eur:125}]));
    const calls = [];
    const pilot = pilotFor(async url => {
      calls.push(url);
      if (url.includes('/analytics?')) return jsonResponse(200, {
        available:true, window:'24h', completed:3, skipped:8, ended_before_submit:4,
      });
      if (url.includes('chrome-proxy')) return jsonResponse(200, {routes:{NikeSK:{
        protocol:'https', affected:['NikeSK'], alias:'PRIVATE_DETAIL', validation:'PRIVATE_DETAIL',
      }, Stake:{protocol:'https', affected:['Stake']}}});
      return jsonResponse(200, {...ready(), leg_roles:{Synottip:'LEG2_ONLY'},
        live_policy:{books,min_roi_bp:100,global_eur:400}});
    });
    await pilot.load();
    const section = pilot.renderSection();
    for (const book of Object.keys(books)) assert.ok(attr(section,'data-sync-book',book));
    assert.ok(attr(section,'data-route-book','NikeSK'));
    assert.equal(attr(section,'data-route-book','Stake'), null);
    assert.equal(attr(section,'data-policy-book','Stake'), null);
    assert.match(attr(section,'data-policy','live').textContent,/Týždeň 4/);
    assert.match(attr(section,'data-automation','24h').textContent,/Dokončené3Preskočené8Skončili pred podaním4/);
    assert.ok(calls.includes('/api/pilot/analytics?window=24h'));
    assert.equal(calls.some(url => /history|attempts|audits/.test(url)), false);
    assert.equal(attr(section,'data-pilot-audits','true'), null);
    assert.doesNotMatch(section.textContent, /PRIVATE_DETAIL|História automatizácie/);
    assert.match(attr(section,'data-policy-book','Synottip').textContent, /Iba 2. noha/);
    assert.doesNotMatch(section.textContent,/Max vklad: 15/);
    pilot.wipe();
  }));

  it('a server clock ahead of the browser does not mark a fresh account stale', withDomAndBlobMocks(async () => {
    const as_of_us = (Date.now() + 60_000) * 1000;
    const account = { book: 'nike', currency: 'EUR', scale: 2, status: 'active', reconciled_us: as_of_us };
    const pilot = createPilotController({ getAuthKey: () => VALID_KEY, fetchFn: async () => jsonResponse(200, ready()),
      getOverview: () => ({ as_of_us, accounts: [account], eur_books: [{ id: 'NikeSK', book: 'nike' }] }) });
    await pilot.refreshStatus();
    assert.match(pilot.renderSync().textContent, /NikeSKPripravený|NikéPripravený/);
    pilot.wipe();
  }));

  it('explains that account sync needs DRY-RUN without echoing server detail', withDomAndBlobMocks(async () => {
    const pilot = pilotFor(async url => url.endsWith('/sync-accounts')
      ? jsonResponse(409, {error:'live_armed', detail:'PRIVATE_DETAIL'}) : jsonResponse(200, ready()));
    await pilot.refreshStatus();
    attr(pilot.renderSync(), 'data-sync-book', 'NikeSK').dispatch('click');
    await tick();
    assert.match(pilot.renderSync().textContent, /Najprv zapnite DRY-RUN/);
    assert.doesNotMatch(pilot.renderSync().textContent, /PRIVATE_DETAIL/);
    pilot.wipe();
  }));

  it("only the newest status and audit list paint even if abort was ignored", withDomAndBlobMocks(async () => {
    const pending = [];
    const pilot = pilotFor(() => new Promise((resolve) => pending.push(resolve)));
    const first = pilot.refreshStatus();
    const second = pilot.refreshStatus({ silent: true });
    const auditsA = pilot.refreshAudits();
    const auditsB = pilot.refreshAudits({ silent: true });
    pending[1](jsonResponse(200, makeStatusPayload({ mode: "halted", halted: true })));
    pending[3](jsonResponse(200, { items: [{ attempt_id: "newest" }] }));
    await Promise.all([second, auditsB]);
    pending[0](jsonResponse(200, ready()));
    pending[2](jsonResponse(200, { items: [] }));
    await Promise.all([first, auditsA]);
    assert.equal(pilot.getStatus().mode.code, "halted");
    assert.equal(pilot.getAudits()[0].attemptId, "newest");

    const stale = pilot.refreshStatus();
    const fresh = pilot.refreshStatus();
    pending[5](jsonResponse(200, ready()));
    await fresh;
    pending[4](jsonResponse(503, { detail: "obsolete" }));
    await stale;
    assert.doesNotMatch(pilot.renderSection().textContent, /obsolete/);
    assert.equal(pilot.getStatus().mode.code, "off");
  }));

  it("malformed successful responses do not look like OFF or an empty history", withDomAndBlobMocks(async () => {
    const pilot = pilotFor(async () => jsonResponse(200, { status: {} }));
    await pilot.load();
    const section = pilot.renderSection();
    assert.equal(section.attrs["data-pilot-mode"], "unknown");
    assert.match(section.textContent, /NEOVERENÝ/);
    assert.match(section.textContent, /Súhrn automatizácie nie je dostupný/);
    assert.doesNotMatch(section.textContent, /Zatiaľ žiadne zaznamenané/);
    assert.equal(attr(section, "data-pilot-action", "emergency-stop").getAttribute("disabled"), null);
    for (const id of ["p-pl-live-switch", "p-pl-dryrun-switch", "p-pl-allow-unverified",
                      "p-pl-auto-keepalive", "p-pl-auto-relogin"]) {
      assert.notEqual(attr(section, "id", id).getAttribute("disabled"), null);
    }
  }));

  it("authority rejection wins even when an older GET was superseded", withDomAndBlobMocks(async () => {
    const pending = [];
    const rejected = [];
    const pilot = createPilotController({
      getAuthKey: () => VALID_KEY,
      fetchFn: () => new Promise((resolve) => pending.push(resolve)),
      onAuthRejected: (status) => rejected.push(status),
    });
    const earlier = pilot.refreshStatus();
    const latest = pilot.refreshStatus();
    pending[1](jsonResponse(200, ready()));
    await latest;
    assert.ok(pilot.getStatus());
    pending[0](jsonResponse(403, {}));
    await earlier;
    assert.deepEqual(rejected, [403]);
    assert.equal(pilot.getStatus(), null);
    assert.deepEqual(pilot.getAudits(), []);
  }));

  it("does not claim a dry run started on a contradictory response", withDomAndBlobMocks(async () => {
    const pilot = pilotFor(async () => jsonResponse(200, { ok: true, status: ready() }));
    await pilot.refreshStatus();
    attr(pilot.renderSection(), "id", "p-pl-dryrun-switch").dispatch("click");
    await tick();
    assert.match(pilot.renderSection().textContent, /Výsledok zmeny nie je overený/);
    assert.doesNotMatch(pilot.renderSection().textContent, /DRY-RUN\) zapnutý/);
  }));

  it("R1 permits both stop buttons only for the active VNC under access stop", withDomAndBlobMocks(async () => {
    for (const label of ["Hotovo", "Zrušiť VNC"]) {
      const posts = [];
      const pilot = pilotFor(async (url, init) => {
        if (init.method === "GET") return jsonResponse(200, {
          ...makeStatusPayload({
            master_env_live_allowed: false, vnc_active_bookmaker: posts.length ? null : "NikeSK",
            nike: {status: posts.length ? "needs_attention" : "login_in_progress",
              login_active: !posts.length, access_stopped: true},
          }), session_action_active: true,
        });
        posts.push(url);
        return jsonResponse(200, {ok: true, stopped: true, check_completed: true,
          session: {bookmaker: "NikeSK", status: "needs_attention", access_stopped: true}});
      });
      await pilot.refreshStatus();
      const section = pilot.renderSection();
      assert.equal(attr(section, "data-pilot-vnc", "FortunaSK"), null);
      for (const book of ["FortunaSK", "NikeSK"]) {
        const actions = attr(section, "data-session-actions", book).findAll(e => e.tagName === "BUTTON");
        assert.equal(actions.length, 3);
        for (const button of actions) assert.notEqual(button.getAttribute("disabled"), null);
      }
      const buttons = attr(section, "data-session-vnc-actions", "NikeSK").findAll(e => e.tagName === "BUTTON");
      assert.equal(buttons.length, 2);
      const button = buttons.find(e => e.textContent.includes(label));
      assert.equal(button.getAttribute("disabled"), null);
      button.dispatch("click");
      await tick();
      assert.deepEqual(posts, ["/api/pilot/session/NikeSK/login-stop"]);
      assert.equal(attr(pilot.renderSection(), "data-pilot-vnc", "NikeSK"), null);
      pilot.wipe();
    }
  }));

  it("R1 never rechecks or reuses stale status after an unverified VNC stop", withDomAndBlobMocks(async () => {
    for (const [blocked, label] of [[false, "Hotovo"], [true, "Hotovo"], [false, "Zrušiť VNC"], [true, "Zrušiť VNC"]]) {
      const posts = [];
      const pilot = pilotFor(async (url, init) => {
        if (init.method === "GET") return jsonResponse(200, makeStatusPayload({
          master_env_live_allowed: false, vnc_active_bookmaker: posts.length ? null : "NikeSK",
          nike: posts.length ? {status: "logged_in", logged_in: true} :
            {status: "login_in_progress", login_active: true, access_stopped: blocked},
        }));
        posts.push(url);
        return jsonResponse(200, {ok: true, stopped: true, ...(blocked ? {} : {check_completed: false})});
      });
      await pilot.refreshStatus();
      const vnc = attr(pilot.renderSection(), "data-pilot-vnc", "NikeSK");
      vnc.findAll(e => e.tagName === "BUTTON").find(b => b.textContent.includes(label)).dispatch("click");
      await tick();
      assert.deepEqual(posts, ["/api/pilot/session/NikeSK/login-stop"]);
      assert.equal(pilot.getStatus().sessions.NikeSK.loggedIn, false);
      assert.equal(pilot.getStatus().sessions.NikeSK.accessStopped, blocked);
      pilot.wipe();
    }
  }));

  it("R1 trusts a checked VNC stop and retains the unrestricted legacy check", withDomAndBlobMocks(async () => {
    for (const legacy of [false, true]) {
      const posts = [];
      const pilot = pilotFor(async (url, init) => {
        const session = {bookmaker: "NikeSK", status: "logged_in", logged_in: true};
        if (init.method === "GET") return jsonResponse(200, makeStatusPayload({
          master_env_live_allowed: false, vnc_active_bookmaker: posts.length ? null : "NikeSK",
          nike: posts.length ? session : {status: "login_in_progress", login_active: true},
        }));
        posts.push(url.split("/").pop());
        if (legacy && posts.length === 1) return jsonResponse(200, {ok: true, stopped: true});
        return jsonResponse(200, {ok: true, stopped: true, check_completed: true, session});
      });
      await pilot.refreshStatus();
      const vnc = attr(pilot.renderSection(), "data-pilot-vnc", "NikeSK");
      vnc.findAll(e => e.tagName === "BUTTON").find(b => b.textContent.includes("Hotovo")).dispatch("click");
      await tick();
      assert.deepEqual(posts, legacy ? ["login-stop", "check"] : ["login-stop"]);
      assert.equal(pilot.getStatus().sessions.NikeSK.loggedIn, true);
      pilot.wipe();
    }
  }));

  it("uses the server's post-VNC verdict without a second check", withDomAndBlobMocks(async () => {
    const posts = [];
    const pilot = pilotFor(async (url, init) => {
      if (init.method === "GET") return jsonResponse(200, makeStatusPayload({
        vnc_active_bookmaker: "NikeSK", nike: {status: "login_in_progress", login_active: true},
      }));
      posts.push(url);
      return jsonResponse(200, {ok: true, check_completed: true, status: ready(), session: ready().sessions.NikeSK});
    });
    await pilot.refreshStatus();
    const vnc = attr(pilot.renderSection(), "data-pilot-vnc", "NikeSK");
    vnc.findAll(e => e.tagName === "BUTTON").find(b => b.textContent.includes("Hotovo")).dispatch("click");
    await tick();
    assert.deepEqual(posts, ["/api/pilot/session/NikeSK/login-stop"]);
    assert.equal(attr(pilot.renderSection(), "data-pilot-vnc", "NikeSK"), null);
  }));

  it("uses a minimal VNC stop receipt without a second check or stale verdict", withDomAndBlobMocks(async () => {
    const posts = [];
    const pilot = pilotFor(async (url, init) => {
      if (init.method === "GET") return jsonResponse(200, posts.length ? ready() : makeStatusPayload({
        vnc_active_bookmaker: "NikeSK", nike: {status: "login_in_progress", login_active: true},
      }));
      posts.push(url);
      return jsonResponse(200, {
        ok: true, stopped: true, check_completed: true, status: {vnc_active_bookmaker: null, dry_run: true},
        session: {bookmaker: "NikeSK", logged_in: true, status: "logged_in"},
      });
    });
    await pilot.refreshStatus();
    const vnc = attr(pilot.renderSection(), "data-pilot-vnc", "NikeSK");
    vnc.findAll(e => e.tagName === "BUTTON").find(b => b.textContent.includes("Hotovo")).dispatch("click");
    await tick();
    assert.deepEqual(posts, ["/api/pilot/session/NikeSK/login-stop"]);
    assert.equal(attr(pilot.renderSection(), "data-pilot-vnc", "NikeSK"), null);
    assert.match(pilot.renderSection().textContent, /VNC zastavené/);
  }));

  it("keeps a stale or denied session unverified after the stop receipt and refresh disagree", withDomAndBlobMocks(async () => {
    for (const confirmed of [true, false]) {
      let stopped = false;
      const pilot = pilotFor(async (url, init) => {
        if (init.method === "GET") return jsonResponse(200, stopped ? makeStatusPayload({
          nike: {status: "logged_in", logged_in: true, session_stale: confirmed},
        }) : makeStatusPayload({
          vnc_active_bookmaker: "NikeSK", nike: {status: "login_in_progress", login_active: true},
        }));
        stopped = true;
        return jsonResponse(200, {
          ok: true, stopped: true, check_completed: true,
          session: {bookmaker: "NikeSK", logged_in: confirmed, status: confirmed ? "logged_in" : "needs_attention"},
        });
      });
      await pilot.refreshStatus();
      const vnc = attr(pilot.renderSection(), "data-pilot-vnc", "NikeSK");
      vnc.findAll(e => e.tagName === "BUTTON").find(b => b.textContent.includes("Hotovo")).dispatch("click");
      await tick();
      const card = attr(pilot.renderSection(), "data-pilot-session", "NikeSK");
      assert.equal(card.attrs["data-session-status"], confirmed ? "inconclusive" : "needs_attention");
      assert.equal(card.attrs["data-session-stale"], String(confirmed));
      assert.doesNotMatch(pilot.renderSection().textContent, /VNC zastavené · NikeSK: Prihlásený/);
    }
  }));

  it("refreshes the authorized status after a minimal recovery receipt", withDomAndBlobMocks(async (dom) => {
    let recovered = false;
    const pilot = pilotFor(async (url, init) => {
      if (init.method === "GET") return jsonResponse(200, {
        ...ready(), session_action_active: !recovered, session_action_started_at: recovered ? null : 42,
      });
      recovered = true;
      return jsonResponse(200, {ok: true});
    });
    await pilot.refreshStatus();
    attr(pilot.renderSection(), "data-recover-session", "true").dispatch("click");
    const modal = attr(dom.body, "data-pilot-modal", "recover-session");
    modal.findAll(e => e.tagName === "BUTTON").find(b => b.textContent.includes("Uvoľniť")).dispatch("click");
    await tick();
    assert.equal(attr(pilot.renderSection(), "data-recover-session", "true"), null);
    assert.match(pilot.renderSection().textContent, /Akcia je uvoľnená/);
  }));

  it("requires explicit confirmation to recover exactly the displayed abandoned action", withDomAndBlobMocks(async (dom) => {
    const posts = [];
    const pilot = pilotFor(async (url, init) => {
      if (init.method === "GET") return jsonResponse(200, {...ready(), session_action_active: true, session_action_started_at: 1700000000.25});
      posts.push([url, JSON.parse(init.body)]);
      return jsonResponse(200, {ok: true, status: makeStatusPayload()});
    });
    await pilot.refreshStatus();
    attr(pilot.renderSection(), "data-recover-session", "true").dispatch("click");
    assert.equal(posts.length, 0);
    const modal = attr(dom.body, "data-pilot-modal", "recover-session");
    modal.findAll(e => e.tagName === "BUTTON").find(b => b.textContent.includes("Uvoľniť")).dispatch("click");
    await tick();
    assert.deepEqual(posts, [["/api/pilot/sessions/recover-action", {expected_started_at: 1700000000.25, operator_confirmed: true}]]);
  }));

  it("keeps VNC visible after failed cancel, then closes it on confirmation", withDomAndBlobMocks(async () => {
    const active = makeStatusPayload({
      vnc_active_bookmaker: "NikeSK",
      nike: { status: "login_in_progress", login_active: true },
    });
    let cancelCount = 0;
    const pilot = pilotFor(async (url, init) => {
      if (init.method === "GET") return jsonResponse(200, active);
      assert.equal(url, "/api/pilot/session/NikeSK/login-stop");
      cancelCount += 1;
      return cancelCount === 1 ? jsonResponse(503, {}) : jsonResponse(200, { status: makeStatusPayload() });
    });
    await pilot.refreshStatus();
    const vnc = () => attr(pilot.renderSection(), "data-pilot-vnc", "NikeSK");
    const cancel = () => vnc().findAll((e) => e.tagName === "BUTTON")
      .find((button) => button.textContent.includes("Zrušiť VNC")).dispatch("click");
    cancel();
    await tick();
    assert.match(pilot.renderSection().textContent, /Zastavenie VNC pre NikeSK zlyhalo/);
    assert.ok(vnc());
    cancel();
    await tick();
    assert.equal(vnc(), null);
    assert.equal(cancelCount, 2);
    assert.match(pilot.renderSection().textContent, /VNC prihlásenie pre NikeSK bolo zastavené/);
  }));

  it("retracts a stale live confirmation on failed status, halt or changed limits", withDomAndBlobMocks(async (dom) => {
    for (const changed of [null, makeStatusPayload({ mode: "halted", halted: true }), { ...ready(), daily_limit: 2 }]) {
      let payload = ready();
      const posts = [];
      const pilot = pilotFor(async (url, init) => {
        if (init.method === "POST") posts.push(url);
        return jsonResponse(payload ? 200 : 503, payload);
      });
      await pilot.refreshStatus();
      attr(pilot.renderSection(), "id", "p-pl-live-switch").dispatch("click");
      const modal = attr(dom.body, "data-pilot-modal", "confirm-live");
      const old = modal.findAll((e) => e.tagName === "BUTTON").find((e) => e.textContent.includes("Aktivovať"));
      payload = changed;
      await pilot.refreshStatus({ silent: true });
      assert.equal(pilot.getOpenOverlays().confirm, false);
      old.dispatch("click");
      assert.deepEqual(posts, []);
      if (!changed) {
        const toggle = attr(pilot.renderSection(), "id", "p-pl-live-switch");
        assert.notEqual(toggle.getAttribute("disabled"), null);
        toggle.dispatch("click");
        assert.equal(pilot.getOpenOverlays().confirm, false);
      }
      pilot.wipe();
    }
  }));

  it("a background poll cannot supersede STOP or confirm it without a halted status", withDomAndBlobMocks(async () => {
    let resolveStop;
    const calls = [];
    const pilot = pilotFor((url, init) => {
      calls.push(init.method);
      if (init.method === "POST") return new Promise((resolve) => { resolveStop = resolve; });
      return Promise.resolve(jsonResponse(503, {}));
    });
    attr(pilot.renderSection(), "data-pilot-action", "emergency-stop").dispatch("click");
    await pilot.refreshStatus({ silent: true });
    assert.deepEqual(calls, ["POST"]);
    resolveStop(jsonResponse(200, { ok: true }));
    await tick();
    assert.deepEqual(calls, ["POST", "GET"]);
    assert.match(pilot.renderSection().textContent, /STOP nebol potvrdený/);
    assert.doesNotMatch(pilot.renderSection().textContent, /STOP aktivovaný/);
  }));

  it("a PNG decode error replaces thumbnail and lightbox exactly once, even after reopening", withDomAndBlobMocks(async (dom, { createdBlobs, revokedBlobs }) => {
    const pilot = pilotFor(async (url) => {
      if (url.endsWith(".png")) return pngResponse();
      if (url.includes("/attempts?")) return jsonResponse(200, { items: [{ attempt_id: "att_decode" }] });
      return jsonResponse(200, {
        attempt_id: "att_decode",
        timeline: [{ step_seq: 1, action: "read", before_screenshot: "0001_before.png" }],
      });
    }, true);
    await pilot.refreshAudits();
    const open = async () => {
      attr(pilot.renderSection(), "data-pilot-audit-id", "att_decode").dispatch("click");
      await tick();
      const thumb = attr(dom.body, "data-pilot-thumb", "0001_before.png");
      thumb.dispatch("click");
      const lightbox = attr(dom.body, "data-pilot-lightbox", "true");
      const img = (node) => node.find((e) => e.tagName === "IMG");
      return { thumb, small: img(thumb), large: img(lightbox) };
    };
    const first = await open();
    first.large.dispatch("error");
    first.small.dispatch("error");
    assert.match(first.thumb.textContent, /Nedostupné/);
    assert.ok(attr(dom.body, "data-pilot-lightbox-error", "true"));
    assert.deepEqual(revokedBlobs, [createdBlobs[0]]);
    dom.document.fireKeydown("Escape");
    assert.equal(pilot.getOpenOverlays().detail, true);
    dom.document.fireKeydown("Escape");
    const second = await open();
    first.small.dispatch("error");
    assert.equal(attr(dom.body, "data-pilot-lightbox-error", "true"), null);
    assert.equal(revokedBlobs.length, 1);
    second.small.dispatch("error");
    assert.ok(attr(dom.body, "data-pilot-lightbox-error", "true"));
    pilot.wipe();
    assert.deepEqual(revokedBlobs, createdBlobs);
  }));
});

describe("AG-REVIEW NO-GO remediation regressions (P1-1..P1-3 & P2-1..P2-5)", () => {
  it("[P1-2 + P2-1] fails closed on contradictory logged_in:false, session_*_stale, and missing master_env_live_allowed", withDomAndBlobMocks(async (dom) => {
    // Contradictory payload claiming status:"logged_in" + status_label_sk:"Prihlásený" while logged_in:false
    const contra = normalizeSessionEntry("FortunaSK", {
      status: "logged_in",
      status_label_sk: "Prihlásený",
      logged_in: false,
      balance_display: "999,00 €",
    });
    assert.equal(contra.state, "inconclusive");
    assert.equal(contra.loggedIn, false);
    assert.equal(contra.labelSk, "Neoverené");
    assert.equal(contra.balanceText, "–");

    // Missing master_env_live_allowed fails closed
    const missingEnv = normalizePilotStatus({
      mode: "off",
      sessions: {
        FortunaSK: { status: "logged_in", logged_in: true },
        NikeSK: { status: "logged_in", logged_in: true },
      },
    });
    assert.equal(missingEnv.masterEnvLiveAllowed, false);
    const envGate = evaluateLiveToggleGate(missingEnv);
    assert.equal(envGate.allowed, false);
    assert.ok(envGate.blockers.includes("master_env_disabled"));

    // session_stale blocks live toggle & renders amber stale warning badge/hint on session card
    const stalePayload = makeStatusPayload({
      fortuna: { status: "logged_in", logged_in: true, session_stale: true },
      nike: { status: "logged_in", logged_in: true, session_stale: false },
      enable_live_blockers: ["session_FortunaSK_stale"],
    });
    const staleStatus = normalizePilotStatus(stalePayload);
    assert.equal(staleStatus.sessions.FortunaSK.sessionStale, true);
    const staleGate = evaluateLiveToggleGate(staleStatus);
    assert.equal(staleGate.allowed, false);
    assert.ok(staleGate.blockers.includes("session_FortunaSK_stale"));
    assert.match(staleGate.reasonSk, /FortunaSK.*zastaraná/i);

    const mockFetch = async (url) => {
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], totals_by_currency: [] });
      }
      if (url.startsWith("/api/bettracker/v2/")) {
        return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
      }
      if (url === "/api/pilot/status") return jsonResponse(200, stalePayload);
      if (url.startsWith("/api/pilot/audits")) return jsonResponse(200, { items: [] });
      return jsonResponse(404, { error: "not_found" });
    };
    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, pilotAvailable: true, idleMs: 60_000 });
    await ctrl.mount(root, "tracker");
    await ctrl.unlockWithKey(VALID_KEY);

    const fCard = root.find((e) => e.attrs["data-pilot-session"] === "FortunaSK");
    assert.equal(fCard.attrs["data-session-stale"], "true");
    assert.ok(String(fCard.className).includes("is-warn"));
    assert.ok(fCard.find((e) => e.attrs["data-session-stale-badge"] === "true"));
    assert.ok(fCard.find((e) => e.attrs["data-session-stale-hint"] === "true"));
    assert.notEqual(root.find((e) => e.attrs.id === "p-pl-live-switch").getAttribute("disabled"), null);
    ctrl.lock();
    ctrl.unmount();
  }));

  it("[P1-3] maps all 7 canonical pilot-core audit statuses, outcome:halted, and string/int legs (LEG1|LEG2|STORNO)", withDomAndBlobMocks(async (dom) => {
    const cases = [
      ["hedged", "ok", "Zaistené", false],
      ["storno_confirmed", "warn", "Storno potvrdené", false],
      ["aborted", "warn", "Nedokončené", false],
      ["manual_intervention_required", "bad", "Vyžaduje ručný zásah", false],
      ["dry_run_complete", "info", "Dry-run dokončený", true],
      ["in_progress", "info", "Prebieha", false],
      ["failed", "bad", "Zlyhalo", false],
    ];
    for (const [status, tone, label, dryRun] of cases) {
      const a = normalizeAuditSummary({ attempt_id: `att_${status}`, status, match: "A – B" });
      assert.equal(a.statusTone, tone, `status=${status}`);
      assert.equal(a.statusLabel, label, `status=${status}`);
      assert.equal(a.dryRun, dryRun, `status=${status}`);
    }

    const s1 = normalizeTimelineStep({ step_seq: 1, leg: "LEG1", action: "click_selection", outcome: "ok" }, 0, "att_1");
    assert.equal(s1.leg, "LEG1");
    assert.equal(s1.legLabel, "Leg 1");

    const s2 = normalizeTimelineStep({ step_seq: 2, leg: "leg2", action: "submit_click", outcome: "halted" }, 1, "att_1");
    assert.equal(s2.leg, "LEG2");
    assert.equal(s2.legLabel, "Leg 2");
    assert.equal(s2.outcomeTone, "bad");
    assert.equal(s2.outcomeLabel, "Zastavené");

    const s3 = normalizeTimelineStep({ step_seq: 3, leg: "STORNO", action: "storno_confirm", outcome: "ok" }, 2, "att_1");
    assert.equal(s3.leg, "STORNO");
    assert.equal(s3.legLabel, "Storno");

    const sInt = normalizeTimelineStep({ step_seq: 4, leg: 2, action: "read_receipt", outcome: "ok" }, 3, "att_1");
    assert.equal(sInt.leg, "LEG2");
    assert.equal(sInt.legLabel, "Leg 2");

    // Verify rendered timeline badges in forensic modal
    const mockFetch = async (url) => {
      if (url === "/api/bettracker/v2/overview") return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], totals_by_currency: [] });
      if (url.startsWith("/api/bettracker/v2/")) return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
      if (url === "/api/pilot/status") return jsonResponse(200, makeStatusPayload());
      if (url.startsWith("/api/pilot/attempts?")) {
        return jsonResponse(200, { items: [{ attempt_id: "att_storno_1", status: "manual_intervention_required", mode: "live", match: "Slovan – Sparta" }] });
      }
      if (url === "/api/pilot/audits/att_storno_1") {
        return jsonResponse(200, {
          attempt_id: "att_storno_1",
          summary: { attempt_id: "att_storno_1", status: "manual_intervention_required", mode: "live", match: "Slovan – Sparta" },
          timeline: [
            { step_seq: 1, leg: "LEG1", bookmaker: "FortunaSK", action: "submit_click", outcome: "ok" },
            { step_seq: 2, leg: "LEG2", bookmaker: "NikeSK", action: "submit_click", outcome: "halted" },
            { step_seq: 3, leg: "STORNO", bookmaker: "FortunaSK", action: "storno_confirm", outcome: "failed" },
          ],
        });
      }
      return jsonResponse(404, { error: "not_found" });
    };
    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ diagnostics: true, fetchFn: mockFetch, pilotAvailable: true, idleMs: 60_000 });
    await ctrl.mount(root, "tracker");
    await ctrl.unlockWithKey(VALID_KEY);
    assert.match(root.textContent, /Vyžaduje ručný zásah/);
    root.find((e) => e.attrs["data-pilot-audit-id"] === "att_storno_1").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    const detail = dom.body.find((e) => e.attrs["data-pilot-modal"] === "audit-detail");
    assert.ok(detail.find((e) => e.attrs["data-step-leg"] === "LEG1"));
    assert.ok(detail.find((e) => e.attrs["data-step-leg"] === "LEG2"));
    assert.ok(detail.find((e) => e.attrs["data-step-leg"] === "STORNO"));
    assert.match(detail.textContent, /Zastavené/);
    ctrl.lock();
    ctrl.unmount();
  }));

  it("[P1-1] prevents slow in-flight GET /status or POST /config from overwriting emergency-stop halted state", withDomAndBlobMocks(async (dom) => {
    let resolveSlowStatus = null;
    let statusSignal = null;
    let resolveSlowConfig = null;
    let statusCallCount = 0;

    const liveStatus = makeStatusPayload({
      mode: "live",
      live_enabled: true,
      nike: { status: "logged_in", logged_in: true, balance_display: "300,00 €" },
    });
    const offReadyStatus = makeStatusPayload({
      mode: "off",
      live_enabled: false,
      nike: { status: "logged_in", logged_in: true, balance_display: "300,00 €" },
    });
    const haltedStatus = makeStatusPayload({
      mode: "halted",
      live_enabled: false,
      halted: true,
      halted_reason: "Manuálny NÚDZOVÝ STOP",
      nike: { status: "logged_in", logged_in: true, balance_display: "300,00 €" },
    });

    const mockFetch = (url, init = {}) => {
      if (url === "/api/pilot/status") {
        statusCallCount += 1;
        if (statusCallCount === 1) return Promise.resolve(jsonResponse(200, offReadyStatus));
        statusSignal = init.signal || null;
        return new Promise((resolve) => { resolveSlowStatus = resolve; });
      }
      if (url === "/api/pilot/config") {
        return new Promise((resolve) => { resolveSlowConfig = resolve; });
      }
      if (url === "/api/pilot/emergency-stop") {
        return Promise.resolve(jsonResponse(200, { ok: true, halted: true, status: haltedStatus }));
      }
      if (url.startsWith("/api/pilot/audits")) return Promise.resolve(jsonResponse(200, { items: [] }));
      return Promise.resolve(jsonResponse(200, {}));
    };

    const root = dom.document.createElement("section");
    let paintCount = 0;
    const pilot = createPilotController({
      getAuthKey: () => VALID_KEY,
      fetchFn: mockFetch,
      onChange: () => {
        paintCount += 1;
        const sec = pilot.renderSection();
        if (sec) { root.childNodes = []; root.appendChild(sec); }
      },
    });

    await pilot.load({ includeAudits: false });
    assert.equal(pilot.getStatus().mode.code, "off");

    // 1. Start slow GET /status AND slow POST /config (live_enabled:true) in flight
    const slowStatusPromise = pilot.refreshStatus();
    const liveSwitch = root.find((e) => e.attrs.id === "p-pl-live-switch");
    liveSwitch.dispatch("click");
    const confirmLive = dom.body.find((e) => e.attrs["data-pilot-modal"] === "confirm-live");
    confirmLive.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Aktivovať živý pilot")).dispatch("click");
    assert.ok(resolveSlowStatus && resolveSlowConfig);
    assert.equal(statusSignal?.aborted, true, "Mutating action must abort pending GET /status");

    // 2. User hits 1-click NÚDZOVÝ STOP while both earlier requests are still pending!
    root.find((e) => e.attrs["data-pilot-action"] === "emergency-stop").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(pilot.getStatus().mode.code, "halted");
    assert.match(root.textContent, /ZASTAVENÝ CHYBOU/);
    assert.match(root.textContent, /NÚDZOVÝ STOP aktivovaný/);

    // 3. Now BOTH slow stale responses resolve with LIVE / AKTÍVNY — MUST be ignored completely!
    resolveSlowStatus(jsonResponse(200, liveStatus));
    resolveSlowConfig(jsonResponse(200, { ok: true, status: liveStatus }));
    await slowStatusPromise;
    await new Promise((r) => setTimeout(r, 15));

    assert.equal(pilot.getStatus().mode.code, "halted");
    assert.equal(pilot.isLive(), false);
    assert.match(root.textContent, /ZASTAVENÝ CHYBOU/);
    assert.match(root.textContent, /NÚDZOVÝ STOP aktivovaný/);
    assert.doesNotMatch(root.textContent, /AKTÍVNY/);
    assert.ok(paintCount > 0);
    pilot.wipe();
  }));

  it("[P2-2 + P2-3 + P2-4] updates open lightbox on PNG error, guards copy feedback after lock, and re-probes /api/app/meta on Obnoviť", withDomAndBlobMocks(async (dom) => {
    // [P2-2] Open lightbox while PNG is loading -> PNG returns 404 -> lightbox shows error banner (never stuck loading)
    let resolvePngErr = null;
    const mockFetchErr = (url) => {
      if (url === "/api/pilot/status") return Promise.resolve(jsonResponse(200, makeStatusPayload()));
      if (url.startsWith("/api/pilot/attempts?")) {
        return Promise.resolve(jsonResponse(200, { items: [{ attempt_id: "att_err_png", status: "failed", match: "X – Y" }] }));
      }
      if (url === "/api/pilot/audits/att_err_png") {
        return Promise.resolve(jsonResponse(200, {
          attempt_id: "att_err_png",
          summary: { attempt_id: "att_err_png", status: "failed", match: "X – Y" },
          timeline: [{ step_seq: 1, action: "click_selection", outcome: "error", before_screenshot: "0001_before.png" }],
        }));
      }
      if (url.endsWith("/0001_before.png")) {
        return new Promise((resolve) => { resolvePngErr = () => resolve(jsonResponse(404, { error: "not_found" })); });
      }
      return Promise.resolve(jsonResponse(404, { error: "not_found" }));
    };

    const rootA = dom.document.createElement("section");
    const pilotA = createPilotController({
      diagnostics: true,
      getAuthKey: () => VALID_KEY,
      fetchFn: mockFetchErr,
      onChange: () => { const s = pilotA.renderSection(); if (s) { rootA.childNodes = []; rootA.appendChild(s); } },
    });
    await pilotA.load({ includeAudits: true });
    rootA.find((e) => e.attrs["data-pilot-audit-id"] === "att_err_png").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    dom.body.find((e) => e.attrs["data-pilot-thumb"] === "0001_before.png").dispatch("click");
    assert.match(dom.body.find((e) => e.attrs["data-pilot-lightbox"] === "true").textContent, /Načítavam snímku/);

    resolvePngErr();
    await new Promise((r) => setTimeout(r, 15));
    const lbAfterErr = dom.body.find((e) => e.attrs["data-pilot-lightbox"] === "true");
    assert.ok(lbAfterErr.find((e) => e.attrs["data-pilot-lightbox-error"] === "true"));
    assert.doesNotMatch(lbAfterErr.textContent, /Načítavam snímku/);
    pilotA.wipe();

    // [P2-3] triggerCopyFeedback ignores post-await resolution if wiped/locked mid-copy
    const prevNav = globalThis.navigator;
    let resolveClip = null;
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { clipboard: { writeText: () => new Promise((r) => { resolveClip = r; }) } },
    });
    try {
      let unlocked = true;
      let changesAfterWipe = 0;
      const vncStatus = makeStatusPayload({
        vnc_active_bookmaker: "NikeSK",
        nike: { status: "login_in_progress", logged_in: false, login_active: true, vnc: { active: true, vnc_url: "vnc://127.0.0.1:5999" } },
      });
      const pilotB = createPilotController({
        getAuthKey: () => (unlocked ? VALID_KEY : null),
        fetchFn: async () => jsonResponse(200, vncStatus),
        onChange: () => { if (!unlocked) changesAfterWipe += 1; },
      });
      await pilotB.load({ includeAudits: false });
      const secB = pilotB.renderSection();
      const copyBtn = secB.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Kopírovať"));
      copyBtn.dispatch("click");
      unlocked = false;
      pilotB.wipe();
      resolveClip();
      await new Promise((r) => setTimeout(r, 15));
      assert.equal(changesAfterWipe, 0);
    } finally {
      Object.defineProperty(globalThis, "navigator", { configurable: true, value: prevNav });
    }

    // [P2-4] Explicit Obnoviť (force=true) re-probes /api/app/meta when initially false
    let metaAvail = false;
    let metaCalls = 0;
    const mockBtFetch = async (url) => {
      if (url === "/api/bettracker/v2/overview") return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], totals_by_currency: [] });
      if (url.startsWith("/api/bettracker/v2/")) return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
      if (url === "/api/pilot/status") return jsonResponse(200, makeStatusPayload());
      if (url.startsWith("/api/pilot/audits")) return jsonResponse(200, { items: [] });
      return jsonResponse(404, { error: "not_found" });
    };
    const mockMeta = async () => {
      metaCalls += 1;
      return jsonResponse(200, { pilot_available: metaAvail });
    };
    const rootC = dom.document.createElement("section");
    const btCtrl = createBetTrackerV2Controller({ fetchFn: mockBtFetch, metaFetchFn: mockMeta, idleMs: 60_000 });
    await btCtrl.mount(rootC, "tracker");
    await btCtrl.unlockWithKey(VALID_KEY);
    assert.equal(metaCalls, 1);
    assert.equal(rootC.find((e) => e.attrs.id === "p-bt-pilot-section"), null);

    metaAvail = true;
    const refreshBtn = rootC.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Obnoviť"));
    refreshBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(metaCalls, 2);
    assert.ok(rootC.find((e) => e.attrs.id === "p-bt-pilot-section"), "Obnoviť must re-probe /api/app/meta and mount pilot once available");
    btCtrl.lock();
    btCtrl.unmount();
  }));

  it("[R21.3] renders Test (DRY-RUN) toggle alongside live switch, toggles dry_run=true even with PHASE_B_LIVE_EXECUTION=0, and hides last_skip diagnostics", withDomAndBlobMocks(async (dom) => {
    const configCalls = [];
    let currentStatus = {
      ...makeStatusPayload({
        mode: "off",
        live_enabled: false,
        dry_run: false,
        master_env_live_allowed: false,
        enable_live_blockers: ["master_env_disabled", "exec_broker_live_disabled"],
      }),
      exec_broker_configured: true,
      exec_broker_ok: true,
      exec_broker_live_allowed: false,
      last_skip: {
        skipped_at: 1797440000,
        opportunity_key: "basket|vilnius|galatasaray|totals_140.5",
        match: "Vilnius Kibirkstis - Galatasaray",
        sport: "basketball",
        market: "totals_140.5",
        roi_pct: 2.15,
        mode: "DRY_RUN",
        reason_code: "diagnostic_identity",
        reason_label_sk: "Neoverená / diagnostická identita zápasu",
        detail: "identity_unverified",
      },
    };
    const mockFetch = async (url, init = {}) => {
      if (url === "/api/pilot/status") return jsonResponse(200, currentStatus);
      if (url === "/api/pilot/config" && init.method === "POST") {
        const body = JSON.parse(init.body);
        configCalls.push(body);
        currentStatus = {
          ...currentStatus,
          mode: body.dry_run ? "dry_run" : "off",
          dry_run: Boolean(body.dry_run),
          live_enabled: false,
        };
        return jsonResponse(200, currentStatus);
      }
      if (url.startsWith("/api/pilot/audits")) return jsonResponse(200, { items: [] });
      return jsonResponse(404, { error: "not_found" });
    };

    const root = dom.document.createElement("section");
    const pilot = createPilotController({
      getAuthKey: () => VALID_KEY,
      fetchFn: mockFetch,
      onChange: () => {
        const sec = pilot.renderSection();
        if (sec) { root.childNodes = []; root.appendChild(sec); }
      },
    });
    await pilot.load({ includeAudits: false });

    assert.equal(root.find(e => e.attrs["data-pilot-last-skip"]), null);
    assert.doesNotMatch(root.textContent, /diagnostic_identity/);

    // Live switch disabled (PHASE_B_LIVE_EXECUTION=0), DRY-RUN switch enabled!
    const liveSw = root.find((e) => e.attrs.id === "p-pl-live-switch");
    const drySw = root.find((e) => e.attrs.id === "p-pl-dryrun-switch");
    assert.ok(drySw, "Test (DRY-RUN) switch must be rendered");
    assert.notEqual(liveSw.getAttribute("disabled"), null);
    assert.equal(drySw.getAttribute("disabled"), null);
    assert.equal(drySw.attrs["aria-checked"], "false");

    // Toggle DRY-RUN ON -> POST /api/pilot/config {dry_run: true, live_enabled: false}
    drySw.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(configCalls.length, 1);
    assert.deepEqual(configCalls[0], { dry_run: true, live_enabled: false });
    assert.equal(pilot.getStatus().dryRun, true);
    assert.equal(pilot.getStatus().mode.code, "dry_run");
    const drySwOn = root.find((e) => e.attrs.id === "p-pl-dryrun-switch");
    assert.equal(drySwOn.attrs["aria-checked"], "true");

    // Toggle DRY-RUN OFF -> POST /api/pilot/config {dry_run: false}
    drySwOn.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.deepEqual(configCalls[1], { dry_run: false });
    assert.equal(pilot.getStatus().dryRun, false);
    pilot.wipe();
  }));
});

describe("R22 Fix #2: Session keep-alive, Chrome autofill auto-relogin & manual VNC fallback", () => {
  it("normalizes all R22 top-level config fields, per-session resilience fields, ages, cooldowns, and displays", () => {
    const nowSec = 1765884600;
    assert.equal(parsePilotEpochMs(nowSec), nowSec * 1000);
    assert.equal(formatRelativeAgeSk(nowSec - 25, nowSec), "pred chvíľou");
    assert.equal(formatRelativeAgeSk(nowSec - 240, nowSec), "pred 4 min");
    assert.equal(formatRelativeAgeSk(nowSec - 3900, nowSec), "pred 1 h 5 min");
    assert.equal(formatCooldownSk(0, nowSec + 600, nowSec), null);
    assert.match(formatCooldownSk(1080, nowSec + 1080, nowSec), /^cooldown ešte 18 min \(do \d{2}:\d{2}\)$/);
    assert.equal(formatAutoReloginReasonSk("challenge_2fa"), "Vyžaduje 2FA / SMS overenie");
    assert.equal(formatAutoReloginReasonSk("autofill_empty"), "Chrome autofill nevyplnil prihlasovacie údaje");
    assert.equal(formatAutoReloginReasonSk("captcha"), "Zachytila sa CAPTCHA");

    // Backward-compatible defaults when older upstream omits R22 keys
    const legacy = normalizePilotStatus({ mode: "off", sessions: {} });
    assert.equal(legacy.autoKeepaliveEnabled, true);
    assert.equal(legacy.autoReloginEnabled, false);
    assert.equal(legacy.keepaliveIntervalSec, 1200);
    assert.equal(legacy.effectiveKeepaliveIntervalSec, 1200);
    const capped = normalizePilotStatus({ keepalive_interval_sec: 1200, effective_keepalive_interval_sec: 600 });
    assert.equal(capped.keepaliveIntervalSec, 1200);
    assert.equal(capped.effectiveKeepaliveIntervalSec, 600);
    const loggedIn = normalizeSessionEntry("FortunaSK", { status: "logged_in", logged_in: true });
    assert.match(deriveSessionResilienceDisplay(loggedIn, capped).headline, /10 min/);
    assert.equal(legacy.keepaliveStaggerSec, 25);
    assert.equal(legacy.reloginCooldownSec, 1200);
    assert.equal(legacy.sessions.FortunaSK.manualVncRequired, false);

    // Full R22 payload: FortunaSK Keep-alive OK · pred 4 min, NikeSK manual_vnc_required with 2FA + cooldown
    const st = normalizePilotStatus(makeStatusPayload({
      auto_keepalive_enabled: true,
      auto_relogin_enabled: true,
      keepalive_interval_sec: 900,
      keepalive_stagger_sec: 30,
      relogin_cooldown_sec: 1200,
      fortuna: {
        status: "logged_in",
        logged_in: true,
        last_keepalive_at: nowSec - 240,
        keepalive_status: "ok",
        keepalive_reason: null,
        auto_relogin_status: "idle",
        auto_relogin_reason: null,
        auto_relogin_attempted_at: null,
        auto_relogin_cooldown_until: null,
        auto_relogin_cooldown_remaining_sec: 0,
        manual_vnc_required: false,
      },
      nike: {
        status: "needs_attention",
        logged_in: false,
        needs_attention: true,
        attention_reason: "challenge_2fa",
        last_keepalive_at: nowSec - 1800,
        keepalive_status: "relogin_failed",
        keepalive_reason: "challenge_2fa",
        auto_relogin_status: "manual_vnc_required",
        auto_relogin_reason: "challenge_2fa",
        auto_relogin_attempted_at: nowSec - 120,
        auto_relogin_cooldown_until: nowSec + 1080,
        auto_relogin_cooldown_remaining_sec: 1080,
        manual_vnc_required: true,
      },
    }));

    assert.equal(st.autoKeepaliveEnabled, true);
    assert.equal(st.autoReloginEnabled, true);
    assert.equal(st.keepaliveIntervalSec, 900);
    assert.equal(st.keepaliveStaggerSec, 30);

    const fnDisp = deriveSessionResilienceDisplay(st.sessions.FortunaSK, st);
    assert.equal(fnDisp.kind, "keepalive_ok");
    assert.equal(fnDisp.tone, "ok");
    assert.equal(fnDisp.urgent, false);
    assert.equal(fnDisp.headline, "Keep-alive OK · pred 4 min");

    const nkDisp = deriveSessionResilienceDisplay(st.sessions.NikeSK, st);
    assert.equal(nkDisp.kind, "manual_vnc_required");
    assert.equal(nkDisp.tone, "bad");
    assert.equal(nkDisp.urgent, true);
    assert.equal(nkDisp.headline, "Skontroluj účet cez VNC");
    assert.match(nkDisp.detail, /Vyžaduje 2FA \/ SMS overenie/);
    assert.match(nkDisp.detail, /cooldown ešte 18 min/);

    // Live gate explicitly names manual VNC requirement on NikeSK
    const gate = evaluateLiveToggleGate(st);
    assert.equal(gate.allowed, false);
    assert.ok(gate.blockers.includes("session_NikeSK_manual_vnc_required"));
    assert.match(gate.reasonSk, /NikeSK.*VNC/i);

    // Auto-relogin OK & deferred_cpu_psi states
    const relogOk = normalizeSessionEntry("NikeSK", {
      status: "logged_in",
      logged_in: true,
      keepalive_status: "relogin_ok",
      auto_relogin_status: "ok",
      auto_relogin_reason: "ok",
      auto_relogin_attempted_at: nowSec - 180,
      manual_vnc_required: false,
    }, nowSec);
    assert.equal(deriveSessionResilienceDisplay(relogOk, st).headline, "Auto-relogin OK · pred 3 min");

    const deferred = normalizeSessionEntry("FortunaSK", {
      status: "logged_in",
      logged_in: true,
      keepalive_status: "deferred_cpu_psi",
      last_keepalive_at: nowSec - 600,
    }, nowSec);
    assert.match(deriveSessionResilienceDisplay(deferred, st).headline, /odložené \(zaťaženie CPU\).*pred 10 min/i);

    // Feedback helper distinguishes manual VNC, relogin OK, deferred, and plain OK
    assert.equal(
      buildKeepaliveFeedback({
        results: {
          FortunaSK: { bookmaker: "FortunaSK", outcome: "ok", logged_in: true, relogin_attempted: false, manual_vnc_required: false },
          NikeSK: { bookmaker: "NikeSK", outcome: "relogin_failed", logged_in: false, relogin_attempted: true, manual_vnc_required: true },
        },
      }).tone,
      "bad",
    );
    assert.match(
      buildKeepaliveFeedback({
        results: {
          NikeSK: { bookmaker: "NikeSK", outcome: "relogin_ok", logged_in: true, relogin_attempted: true, manual_vnc_required: false },
        },
      }).text,
      /Auto-relogin cez Chrome autofill úspešný \(NikeSK\)/,
    );

    // R32b: 4 additional SK bookmakers support auto-relogin while Stake remains session-only without auto-relogin.
    for (const skBk of ["Tipos", "TipsportSK", "Synottip", "MonacoBetSK"]) {
      const skOut = normalizeSessionEntry(skBk, { status: "logged_out", logged_in: false, keepalive_status: "idle" }, nowSec);
      const skDisp = deriveSessionResilienceDisplay(skOut, st);
      assert.match(skDisp.headline, /auto-relogin.*bez živej exekúcie/i);
      const skVnc = normalizeSessionEntry(skBk, {
        status: "needs_attention",
        logged_in: false,
        manual_vnc_required: true,
        auto_relogin_status: "manual_vnc_required",
        auto_relogin_reason: "autofill_empty",
      }, nowSec);
      assert.equal(deriveSessionResilienceDisplay(skVnc, st).kind, "manual_vnc_required");
    }
    const stakeOut = normalizeSessionEntry("Stake", { status: "logged_out", logged_in: false, keepalive_status: "idle" }, nowSec);
    assert.match(deriveSessionResilienceDisplay(stakeOut, st).headline, /bez auto-relogin/i);
  });

  it("wires keep-alive & auto-relogin toggles (even when HALTED), tooltip, manual POST /api/pilot/sessions/keepalive, 409 conflicts, and E-STOP race guard", withDomAndBlobMocks(async (dom) => {
    const calls = [];
    const nowSec = 1765884600;
    let keepaliveBehavior = "ok_relogin";
    let resolveSlowKeepalive = null;
    let resolveSlowConfig = null;
    let currentStatus = makeStatusPayload({
      mode: "halted",
      halted: true,
      halted_reason: "Manual halt test",
      auto_keepalive_enabled: true,
      auto_relogin_enabled: false,
      keepalive_interval_sec: 1200,
      fortuna: {
        status: "logged_in",
        logged_in: true,
        last_keepalive_at: nowSec - 300,
        keepalive_status: "ok",
        auto_relogin_status: "idle",
        manual_vnc_required: false,
      },
      nike: {
        status: "logged_out",
        logged_in: false,
        keepalive_status: "idle",
        auto_relogin_status: "idle",
        manual_vnc_required: false,
      },
    });

    const mockFetch = (url, init = {}) => {
      const method = init.method || "GET";
      const body = init.body ? JSON.parse(init.body) : null;
      calls.push({ method, url, body });

      if (url === "/api/pilot/status") return Promise.resolve(jsonResponse(200, currentStatus));
      if (url.startsWith("/api/pilot/audits")) return Promise.resolve(jsonResponse(200, { items: [] }));
      if (url === "/api/pilot/config" && method === "POST") {
        if (keepaliveBehavior === "slow_race") {
          return new Promise((resolve) => { resolveSlowConfig = resolve; });
        }
        currentStatus = {
          ...currentStatus,
          ...(typeof body.auto_keepalive_enabled === "boolean" ? { auto_keepalive_enabled: body.auto_keepalive_enabled } : {}),
          ...(typeof body.auto_relogin_enabled === "boolean" ? { auto_relogin_enabled: body.auto_relogin_enabled } : {}),
        };
        return Promise.resolve(jsonResponse(200, { ok: true, status: currentStatus }));
      }
      if (url === "/api/pilot/sessions/keepalive" && method === "POST") {
        if (keepaliveBehavior === "slow_race") {
          return new Promise((resolve) => { resolveSlowKeepalive = resolve; });
        }
        if (keepaliveBehavior === "409_exec") {
          return Promise.resolve(jsonResponse(409, { error: "execution_in_progress" }));
        }
        if (keepaliveBehavior === "manual_vnc") {
          currentStatus = {
            ...currentStatus,
            sessions: {
              ...currentStatus.sessions,
              NikeSK: {
                ...currentStatus.sessions.NikeSK,
                status: "needs_attention",
                status_label_sk: "Vyžaduje kontrolu",
                logged_in: false,
                needs_attention: true,
                attention_reason: "challenge_2fa",
                keepalive_status: "relogin_failed",
                auto_relogin_status: "manual_vnc_required",
                auto_relogin_reason: "challenge_2fa",
                auto_relogin_cooldown_until: nowSec + 1200,
                auto_relogin_cooldown_remaining_sec: 1200,
                manual_vnc_required: true,
              },
            },
          };
          return Promise.resolve(jsonResponse(200, {
            ok: true,
            action: "keepalive",
            results: {
              FortunaSK: { bookmaker: "FortunaSK", outcome: "ok", logged_in: true, relogin_attempted: false, manual_vnc_required: false, detail: "ok" },
              NikeSK: { bookmaker: "NikeSK", outcome: "relogin_failed", logged_in: false, relogin_attempted: true, manual_vnc_required: true, detail: "challenge_2fa" },
            },
            status: currentStatus,
          }));
        }
        currentStatus = {
          ...currentStatus,
          sessions: {
            FortunaSK: {
              ...currentStatus.sessions.FortunaSK,
              last_keepalive_at: nowSec,
              keepalive_status: "ok",
            },
            NikeSK: {
              ...currentStatus.sessions.NikeSK,
              status: "logged_in",
              status_label_sk: "Prihlásený",
              logged_in: true,
              balance_display: "310,00 €",
              last_keepalive_at: nowSec,
              keepalive_status: "relogin_ok",
              auto_relogin_status: "ok",
              auto_relogin_reason: "ok",
              auto_relogin_attempted_at: nowSec,
              manual_vnc_required: false,
            },
          },
        };
        return Promise.resolve(jsonResponse(200, {
          ok: true,
          action: "keepalive",
          results: {
            FortunaSK: { bookmaker: "FortunaSK", outcome: "ok", logged_in: true, relogin_attempted: false, manual_vnc_required: false, detail: "ok" },
            NikeSK: { bookmaker: "NikeSK", outcome: "relogin_ok", logged_in: true, relogin_attempted: true, manual_vnc_required: false, detail: "ok" },
          },
          status: currentStatus,
        }));
      }
      if (url === "/api/pilot/emergency-stop" && method === "POST") {
        currentStatus = makeStatusPayload({
          mode: "halted",
          live_enabled: false,
          halted: true,
          halted_reason: "Núdzové zastavenie",
          auto_keepalive_enabled: currentStatus.auto_keepalive_enabled,
          auto_relogin_enabled: currentStatus.auto_relogin_enabled,
        });
        return Promise.resolve(jsonResponse(200, { ok: true, halted: true, status: currentStatus }));
      }
      return Promise.resolve(jsonResponse(404, { error: "not_found" }));
    };

    const root = dom.document.createElement("section");
    const pilot = createPilotController({
      getAuthKey: () => VALID_KEY,
      fetchFn: mockFetch,
      onChange: () => {
        const sec = pilot.renderSection();
        if (sec) { root.childNodes = []; root.appendChild(sec); }
      },
    });
    await pilot.load({ includeAudits: false });

    // Both resilience checkboxes are enabled even while pilot is HALTED!
    const kaChk = root.find((e) => e.attrs.id === "p-pl-auto-keepalive");
    const rlChk = root.find((e) => e.attrs.id === "p-pl-auto-relogin");
    assert.ok(kaChk && rlChk);
    assert.equal(kaChk.getAttribute("disabled"), null);
    assert.equal(rlChk.getAttribute("disabled"), null);
    assert.equal(kaChk.checked, true);
    assert.equal(rlChk.checked, false);
    assert.match(root.textContent, /Keep-alive OK · pred 5 min/);

    // Info tooltip explains 1-attempt autofill, zero passwords, cooldown, VNC fallback
    const tipBtn = root.find((e) => e.attrs.id === "p-pl-auto-relogin-tip-btn");
    const tipNote = root.find((e) => e.attrs.id === "p-pl-auto-relogin-tip");
    assert.equal(tipNote.getAttribute("hidden"), "");
    tipBtn.dispatch("click");
    const tipOpen = root.find((e) => e.attrs.id === "p-pl-auto-relogin-tip");
    assert.equal(tipOpen.getAttribute("hidden"), null);
    assert.match(tipOpen.textContent, /1 pokus.*Chrome autofill/i);
    assert.match(tipOpen.textContent, /Žiadne heslá/);
    assert.match(tipOpen.textContent, /2FA.*CAPTCHA.*VNC/i);

    // Toggle keep-alive OFF -> POST /api/pilot/config {auto_keepalive_enabled: false}
    root.find((e) => e.attrs.id === "p-pl-auto-keepalive").checked = false;
    root.find((e) => e.attrs.id === "p-pl-auto-keepalive").dispatch("change");
    await new Promise((r) => setTimeout(r, 15));
    assert.deepEqual(calls.at(-1), { method: "POST", url: "/api/pilot/config", body: { auto_keepalive_enabled: false } });
    assert.equal(pilot.getStatus().autoKeepaliveEnabled, false);

    // Toggle auto-relogin ON -> POST /api/pilot/config {auto_relogin_enabled: true}
    root.find((e) => e.attrs.id === "p-pl-auto-relogin").checked = true;
    root.find((e) => e.attrs.id === "p-pl-auto-relogin").dispatch("change");
    await new Promise((r) => setTimeout(r, 15));
    assert.deepEqual(calls.at(-1), { method: "POST", url: "/api/pilot/config", body: { auto_relogin_enabled: true } });
    assert.equal(pilot.getStatus().autoReloginEnabled, true);

    // Manual Obnoviť relácie -> POST /api/pilot/sessions/keepalive {} -> Auto-relogin OK
    root.find((e) => e.attrs["data-pilot-action"] === "sessions-keepalive").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.deepEqual(calls.at(-1), { method: "POST", url: "/api/pilot/sessions/keepalive", body: {} });
    assert.match(root.textContent, /Auto-relogin OK/);
    assert.match(root.textContent, /Auto-relogin cez Chrome autofill úspešný \(NikeSK\)/);

    // Manual trigger returns manual_vnc_required -> urgent red alert + cooldown on NikeSK card
    keepaliveBehavior = "manual_vnc";
    root.find((e) => e.attrs["data-pilot-action"] === "sessions-keepalive").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    const nkCard = root.find((e) => e.attrs["data-pilot-session"] === "NikeSK");
    assert.equal(nkCard.attrs["data-manual-vnc-required"], "true");
    assert.ok(String(nkCard.className).includes("is-bad"));
    assert.ok(nkCard.find((e) => e.attrs["data-session-vnc-required-badge"] === "true"));
    const vncAlert = nkCard.find((e) => e.attrs["data-manual-vnc-alert"] === "true");
    assert.ok(vncAlert);
    assert.match(vncAlert.textContent, /Skontroluj účet cez VNC/);
    assert.match(vncAlert.textContent, /cooldown ešte 20 min/);

    // 409 execution_in_progress handled cleanly with Slovak warning feedback
    keepaliveBehavior = "409_exec";
    root.find((e) => e.attrs["data-pilot-action"] === "sessions-keepalive").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.match(root.textContent, /Prebieha pokus mikro-pilota/);

    // E-STOP race guard: slow in-flight POST /api/pilot/sessions/keepalive MUST NOT overwrite emergency-stop!
    keepaliveBehavior = "slow_race";
    root.find((e) => e.attrs["data-pilot-action"] === "sessions-keepalive").dispatch("click");
    assert.ok(resolveSlowKeepalive);

    root.find((e) => e.attrs["data-pilot-action"] === "emergency-stop").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(pilot.getStatus().mode.code, "halted");
    assert.match(root.textContent, /NÚDZOVÝ STOP aktivovaný/);

    // Late keepalive response claiming LIVE mode MUST be dropped!
    resolveSlowKeepalive(jsonResponse(200, {
      ok: true,
      action: "keepalive",
      results: {},
      status: makeStatusPayload({ mode: "live", live_enabled: true }),
    }));
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(pilot.getStatus().mode.code, "halted");
    assert.equal(pilot.isLive(), false);
    assert.doesNotMatch(root.textContent, /AKTÍVNY/);
    assert.equal(resolveSlowConfig, null);

    // Zero password inputs anywhere
    assert.equal(root.findAll((e) => e.tagName === "INPUT" && e.attrs.type === "password").length, 0);
    pilot.wipe();
  }));
});

describe("R23: Owner Availability Active Hours UI & skip label", () => {
  it("normalizes active_hours defaults, sleep window, and outside_active_hours Slovak label", () => {
    const def = normalizePilotStatus({});
    assert.equal(def.activeHoursEnabled, true);
    assert.equal(def.activeHours.enabled, true);
    assert.equal(def.activeHours.timezone, "Europe/Bratislava");
    assert.equal(def.activeHours.startLocal, "08:00");

    const sleeping = normalizePilotStatus({
      active_hours_enabled: true,
      active_hours: {
        enabled: true,
        timezone: "Europe/Bratislava",
        service_day: "2026-12-16",
        start_local: "08:00",
        cutoff_local: "00:42",
        cutoff_at: 1797464520,
        in_window: false,
        next_open_at: 1797490800,
        window_label: "08:00 – 00:42",
      },
      last_skip: {
        skipped_at: 1797464600,
        match: "Slovan – Trnava",
        reason_code: "outside_active_hours",
        reason_label_sk: "outside_active_hours",
      },
    });
    assert.equal(sleeping.activeHoursEnabled, true);
    assert.equal(sleeping.activeHours.cutoffLocal, "00:42");
    assert.equal(sleeping.activeHours.windowLabel, "08:00 – 00:42");
    assert.equal(sleeping.activeHours.inWindow, false);
    assert.equal(sleeping.lastSkip.reasonCode, "outside_active_hours");
    assert.equal(sleeping.lastSkip.reasonLabelSk, "Mimo aktívnych hodín");
  });

  it("renders Aktívne hodiny toggle + window/sleep pills, toggles while HALTED, and preserves E-STOP guard", withDomAndBlobMocks(async (dom) => {
    const calls = [];
    let currentStatus = makeStatusPayload({
      mode: "halted",
      halted: true,
      halted_reason: "Test halt",
      active_hours_enabled: true,
      active_hours: {
        enabled: true,
        timezone: "Europe/Bratislava",
        service_day: "2026-12-16",
        start_local: "08:00",
        cutoff_local: "00:42",
        cutoff_at: 1797464520,
        in_window: false,
        next_open_at: 1797490800,
        window_label: "08:00 – 00:42",
      },
      last_skip: {
        skipped_at: 1797464600,
        match: "Slovan – Trnava",
        roi_pct: 2.15,
        mode: "LIVE",
        reason_code: "outside_active_hours",
        reason_label_sk: "Mimo aktívnych hodín",
      },
    });

    const mockFetch = (url, init = {}) => {
      const method = init.method || "GET";
      const body = init.body ? JSON.parse(init.body) : null;
      calls.push({ method, url, body });
      if (url === "/api/pilot/status") {
        return Promise.resolve(jsonResponse(200, currentStatus));
      }
      if (url === "/api/pilot/config" && method === "POST") {
        const nextEnabled = typeof body.active_hours_enabled === "boolean"
          ? body.active_hours_enabled
          : currentStatus.active_hours_enabled;
        currentStatus = {
          ...currentStatus,
          active_hours_enabled: nextEnabled,
          active_hours: {
            ...currentStatus.active_hours,
            enabled: nextEnabled,
          },
        };
        return Promise.resolve(jsonResponse(200, { ok: true, status: currentStatus }));
      }
      return Promise.resolve(jsonResponse(404, { error: "not_found" }));
    };

    const root = dom.document.createElement("section");
    const pilot = createPilotController({
      getAuthKey: () => VALID_KEY,
      fetchFn: mockFetch,
      onChange: () => {
        const sec = pilot.renderSection();
        if (sec) { root.childNodes = []; root.appendChild(sec); }
      },
    });
    await pilot.load({ includeAudits: false });

    const ahChk = root.find((e) => e.attrs.id === "p-pl-active-hours");
    assert.ok(ahChk);
    assert.equal(ahChk.checked, true);
    // Toggle remains enabled even while HALTED!
    assert.equal(ahChk.getAttribute("disabled"), null);
    assert.match(root.textContent, /Aktívne hodiny \(08:00–~00:00\)/);
    assert.match(root.textContent, /Aktívne dnes:\s*08:00 – 00:42/);
    const sleepPill = root.find((e) => e.attrs["data-pilot-metric"] === "active-hours-sleep");
    assert.ok(sleepPill);
    assert.match(sleepPill.textContent, /Spánkový pokoj do 08:00/);
    assert.equal(root.find(e => e.attrs["data-pilot-last-skip"]), null);

    // Toggle OFF -> POST /api/pilot/config {active_hours_enabled: false}, sleep pill hides
    ahChk.checked = false;
    ahChk.dispatch("change");
    await new Promise((r) => setTimeout(r, 15));
    assert.deepEqual(calls.at(-1), { method: "POST", url: "/api/pilot/config", body: { active_hours_enabled: false } });
    assert.equal(pilot.getStatus().activeHoursEnabled, false);
    assert.equal(root.find((e) => e.attrs["data-pilot-metric"] === "active-hours-sleep"), null);
    assert.match(root.textContent, /vypnuté · 24\/7/);

    // Toggle back ON -> POST /api/pilot/config {active_hours_enabled: true}, sleep pill returns
    const ahChk2 = root.find((e) => e.attrs.id === "p-pl-active-hours");
    ahChk2.checked = true;
    ahChk2.dispatch("change");
    await new Promise((r) => setTimeout(r, 15));
    assert.deepEqual(calls.at(-1), { method: "POST", url: "/api/pilot/config", body: { active_hours_enabled: true } });
    assert.equal(pilot.getStatus().activeHoursEnabled, true);
    assert.ok(root.find((e) => e.attrs["data-pilot-metric"] === "active-hours-sleep"));

    assert.equal(root.findAll((e) => e.tagName === "INPUT" && e.attrs.type === "password").length, 0);
    pilot.wipe();
  }));
});

describe("R24: Warm Pool status indicator & Millisecond Latency Waterfall", () => {
  it("formats millisecond timestamps, exact ms/s latencies, RAM & CPU PSI cleanly", () => {
    assert.equal(formatLatencyMs(640), "640 ms");
    assert.equal(formatLatencyMs(640, { withSeconds: true }), "640 ms");
    assert.equal(formatLatencyMs(1530), "1530 ms");
    assert.equal(formatLatencyMs(1505, { withSeconds: true }), "1,51 s (1505 ms)");
    assert.equal(formatLatencyMs(1530, { withSeconds: true }), "1,53 s (1530 ms)");
    assert.equal(formatLatencyMs(2080, { withSeconds: true }), "2,08 s (2080 ms)");
    assert.equal(formatLatencyMs(0), "0 ms");
    assert.equal(formatLatencyMs(-5), "–");
    assert.equal(formatLatencyMs(null), "–");
    assert.equal(formatLatencyMs(false), "–");

    assert.match(formatStepTimeMs(1765958400.123), /^\d{2}:\d{2}:\d{2}\.123$/);
    assert.match(formatStepTimeMs(1765958400.9997), /^\d{2}:\d{2}:\d{2}\.000$/);
    assert.equal(formatStepTimeMs(null), "–");

    assert.equal(formatMibLabel(810.7, { approx: true }), "~811 MB");
    assert.equal(formatMibLabel(818.4), "818 MB");
    assert.equal(formatMibLabel(null), null);
    assert.equal(formatCpuPsiLabel(14.2), "14,2 %");
    assert.equal(formatCpuPsiLabel(null), null);
  });

  it("normalizes warm_pool across ready, warming, off, degraded, tearing_down, and legacy missing payloads", () => {
    const legacy = normalizePilotStatus({ mode: "off", sessions: {} });
    assert.equal(legacy.warmPool.present, false);
    assert.equal(legacy.warmPool.state, "off");
    const legacyDisp = deriveWarmPoolDisplay(legacy.warmPool);
    assert.equal(legacyDisp.tone, "muted");
    assert.equal(legacyDisp.fullText, "Prehliadače: Vypnuté");
    assert.equal(legacyDisp.ramText, null);

    const ready = normalizeWarmPoolStatus({
      desired_warm: true,
      reason: "mode_dry_run",
      state: "ready",
      browsers: {
        FortunaSK: { state: "ready", browser_mode: "warm", parked_url: "about:blank", rss_mib: 412.5, tab_count: 1, warmed_at: 1765958400.1, last_used_at: 1765958450.4, last_error: null },
        NikeSK: { state: "ready", browser_mode: "warm", parked_url: "about:blank", rss_mib: 398.2, tab_count: 1, warmed_at: 1765958404.2, last_used_at: 1765958450.9, last_error: null },
      },
      total_rss_mib: 810.7,
      updated_at: 1765958455.0,
    });
    const readyDisp = deriveWarmPoolDisplay(ready);
    assert.equal(readyDisp.tone, "ok");
    assert.equal(readyDisp.fullText, "Prehliadače: Predhriate (Fortuna + Niké)");
    assert.equal(readyDisp.ramText, "~811 MB");
    assert.match(readyDisp.tooltip, /FortunaSK: pripravený/);
    assert.match(readyDisp.tooltip, /NikeSK: pripravený/);

    const warmingDisp = deriveWarmPoolDisplay(normalizeWarmPoolStatus({
      desired_warm: true,
      reason: "mode_live",
      state: "warming",
      browsers: {
        FortunaSK: { state: "ready", browser_mode: "warm", rss_mib: 410, tab_count: 1 },
        NikeSK: { state: "warming", browser_mode: "off", rss_mib: null, tab_count: 0 },
      },
      total_rss_mib: 410,
    }));
    assert.equal(warmingDisp.tone, "warn");
    assert.equal(warmingDisp.fullText, "Prehliadače: Predhrievajú sa…");
    assert.equal(warmingDisp.ramText, "~410 MB");

    const degradedPartial = deriveWarmPoolDisplay(normalizeWarmPoolStatus({
      desired_warm: true,
      reason: "cpu_psi_guard",
      state: "degraded",
      browsers: {
        FortunaSK: { state: "ready", browser_mode: "warm", rss_mib: 405, tab_count: 1 },
        NikeSK: { state: "error", browser_mode: "off", rss_mib: null, tab_count: 0, last_error: "cdp_timeout" },
      },
      total_rss_mib: 405,
    }));
    assert.equal(degradedPartial.tone, "warn");
    assert.equal(degradedPartial.fullText, "Prehliadače: Studený štart / Degradované");

    const degradedHard = deriveWarmPoolDisplay(normalizeWarmPoolStatus({
      desired_warm: true,
      reason: "exec_broker_unavailable",
      state: "degraded",
      browsers: {
        FortunaSK: { state: "error", browser_mode: "off", rss_mib: null, tab_count: 0, last_error: "socket_closed" },
        NikeSK: { state: "error", browser_mode: "off", rss_mib: null, tab_count: 0, last_error: "socket_closed" },
      },
      total_rss_mib: null,
    }));
    assert.equal(degradedHard.tone, "bad");
    assert.equal(degradedHard.fullText, "Prehliadače: Studený štart / Degradované");
    assert.equal(degradedHard.ramText, null);

    const tearingDisp = deriveWarmPoolDisplay(normalizeWarmPoolStatus({
      desired_warm: false,
      reason: "teardown_requested",
      state: "tearing_down",
      browsers: {},
      total_rss_mib: null,
    }));
    assert.equal(tearingDisp.tone, "muted");
    assert.equal(tearingDisp.fullText, "Prehliadače: Ukončujú sa…");
  });

  it("normalizes latency_waterfall v1 payloads (live warm, dry_run cold/mixed) and returns null for legacy attempts", () => {
    assert.equal(normalizeLatencyWaterfall(null), null);
    assert.equal(normalizeLatencyWaterfall({}), null);
    assert.equal(normalizeLatencyWaterfall("invalid"), null);

    const wfLive = normalizeLatencyWaterfall({
      schema_version: "surebet.pilot.latency_waterfall.v1",
      mode: "live",
      browser_mode: "warm",
      leg1_bookmaker: "FortunaSK",
      leg2_bookmaker: "NikeSK",
      leg1_odds_observed_at: 1765958400.100,
      leg2_odds_observed_at: 1765958400.420,
      oldest_odds_at: 1765958400.100,
      arb_detected_at: 1765958400.650,
      leg1_age_at_detection_ms: 550,
      leg2_age_at_detection_ms: 230,
      pilot_dispatched_at: 1765958400.665,
      exec_broker_received_at: 1765958400.671,
      parallel_prep_started_at: 1765958400.675,
      barrier_passed_at: 1765958402.180,
      finished_at: 1765958403.015,
      legs: {
        FortunaSK: {
          browser_mode: "warm",
          browser_ready_ms: 12,
          open_match_started_at: 1765958400.687,
          open_match_done_ms: 640,
          check_login_ms: 45,
          select_and_odds_ms: 390,
          fill_stake_ms: 180,
          ready_for_submit_at: 1765958401.942,
          total_prep_ms: 1267,
          outcome: "READY",
        },
        NikeSK: {
          browser_mode: "warm",
          browser_ready_ms: 15,
          open_match_started_at: 1765958400.690,
          open_match_done_ms: 780,
          check_login_ms: 52,
          select_and_odds_ms: 448,
          fill_stake_ms: 210,
          ready_for_submit_at: 1765958402.180,
          total_prep_ms: 1505,
          outcome: "READY",
        },
      },
      live_submit: {
        leg1_submit_started_at: 1765958402.185,
        leg1_confirmed_at: 1765958402.525,
        leg1_submit_ms: 340,
        leg2_submit_started_at: 1765958402.610,
        leg2_confirmed_at: 1765958403.015,
        leg2_submit_ms: 405,
        leg1_to_leg2_gap_ms: 85,
      },
      detected_to_ready_ms: 1530,
      oldest_odds_to_ready_ms: 2080,
      dispatch_to_broker_ms: 6,
      parallel_prep_wall_ms: 1505,
      peak_cpu_psi_avg10: 14.2,
      peak_mem_mib: 818.4,
    });
    assert.ok(wfLive);
    assert.equal(wfLive.mode, "live");
    assert.equal(wfLive.browserMode, "warm");
    assert.equal(wfLive.browserModeMeta.labelSk, "Predhriate (warm)");
    assert.equal(wfLive.legs.length, 2);
    assert.equal(wfLive.legs[0].bookmaker, "FortunaSK");
    assert.equal(wfLive.legs[0].totalPrepMs, 1267);
    assert.equal(wfLive.legs[1].bookmaker, "NikeSK");
    assert.equal(wfLive.legs[1].totalPrepMs, 1505);
    assert.equal(wfLive.liveSubmit.leg1SubmitMs, 340);
    assert.equal(wfLive.liveSubmit.leg1ToLeg2GapMs, 85);
    assert.equal(wfLive.liveSubmit.leg2SubmitMs, 405);
    assert.equal(wfLive.detectedToReadyMs, 1530);
    assert.equal(wfLive.oldestOddsToReadyMs, 2080);

    const wfMixed = normalizeLatencyWaterfall({
      schema_version: "surebet.pilot.latency_waterfall.v1",
      mode: "dry_run",
      browser_mode: "mixed",
      legs: {
        FortunaSK: { browser_mode: "warm", total_prep_ms: 1200, outcome: "READY" },
        NikeSK: { browser_mode: "cold_fallback", total_prep_ms: 4320, outcome: "READY" },
      },
      live_submit: null,
      detected_to_ready_ms: 4380,
      oldest_odds_to_ready_ms: 5100,
    });
    assert.equal(wfMixed.browserModeMeta.labelSk, "Zmiešané");
    assert.equal(wfMixed.liveSubmit, null);
  });

  it("renders Warm Pool pill in Pilot panel and Latency Waterfall (live, dry-run, and legacy fallback) in Forensic Drawer", withDomAndBlobMocks(async (dom) => {
    const liveWaterfall = {
      schema_version: "surebet.pilot.latency_waterfall.v1",
      mode: "live",
      browser_mode: "warm",
      leg1_bookmaker: "FortunaSK",
      leg2_bookmaker: "NikeSK",
      leg1_odds_observed_at: 1765958400.100,
      leg2_odds_observed_at: 1765958400.420,
      oldest_odds_at: 1765958400.100,
      arb_detected_at: 1765958400.650,
      leg1_age_at_detection_ms: 550,
      leg2_age_at_detection_ms: 230,
      pilot_dispatched_at: 1765958400.665,
      exec_broker_received_at: 1765958400.671,
      parallel_prep_started_at: 1765958400.675,
      barrier_passed_at: 1765958402.180,
      finished_at: 1765958403.015,
      legs: {
        FortunaSK: {
          browser_mode: "warm",
          browser_ready_ms: 12,
          open_match_started_at: 1765958400.687,
          open_match_done_ms: 640,
          check_login_ms: 45,
          select_and_odds_ms: 390,
          fill_stake_ms: 180,
          ready_for_submit_at: 1765958401.942,
          total_prep_ms: 1267,
          outcome: "READY",
        },
        NikeSK: {
          browser_mode: "warm",
          browser_ready_ms: 15,
          open_match_started_at: 1765958400.690,
          open_match_done_ms: 780,
          check_login_ms: 52,
          select_and_odds_ms: 448,
          fill_stake_ms: 210,
          ready_for_submit_at: 1765958402.180,
          total_prep_ms: 1505,
          outcome: "READY",
        },
      },
      live_submit: {
        leg1_submit_started_at: 1765958402.185,
        leg1_confirmed_at: 1765958402.525,
        leg1_submit_ms: 340,
        leg2_submit_started_at: 1765958402.610,
        leg2_confirmed_at: 1765958403.015,
        leg2_submit_ms: 405,
        leg1_to_leg2_gap_ms: 85,
      },
      detected_to_ready_ms: 1530,
      oldest_odds_to_ready_ms: 2080,
      dispatch_to_broker_ms: 6,
      parallel_prep_wall_ms: 1505,
      peak_cpu_psi_avg10: 14.2,
      peak_mem_mib: 818.4,
    };

    const dryRunWaterfall = {
      ...liveWaterfall,
      mode: "dry_run",
      browser_mode: "cold_fallback",
      live_submit: null,
      detected_to_ready_ms: 4820,
      oldest_odds_to_ready_ms: 5410,
      parallel_prep_wall_ms: 4780,
      legs: {
        FortunaSK: { ...liveWaterfall.legs.FortunaSK, browser_mode: "cold_fallback", browser_ready_ms: 2400, total_prep_ms: 4120 },
        NikeSK: { ...liveWaterfall.legs.NikeSK, browser_mode: "cold_fallback", browser_ready_ms: 2750, total_prep_ms: 4780 },
      },
    };

    const auditLive = {
      attempt_id: "att_r24_live",
      mode: "live",
      status: "HEDGED",
      match: "Slovan – Trnava",
      started_at: "2026-12-17T08:00:00Z",
      finished_at: "2026-12-17T08:00:03Z",
      duration_ms: 3015,
      leg1: { bookmaker: "FortunaSK", ticket_id: "FT-5501" },
      leg2: { bookmaker: "NikeSK", ticket_id: "NK-6602" },
      step_count: 1,
      latency_waterfall: liveWaterfall,
    };
    const auditDry = {
      attempt_id: "att_r24_dry",
      mode: "dry_run",
      status: "DRY_RUN_COMPLETE",
      match: "Košice – Nitra",
      started_at: "2026-12-17T07:55:00Z",
      finished_at: "2026-12-17T07:55:05Z",
      duration_ms: 4900,
      leg1: { bookmaker: "FortunaSK", ticket_id: null },
      leg2: { bookmaker: "NikeSK", ticket_id: null },
      step_count: 1,
      latency_waterfall: dryRunWaterfall,
    };
    const auditLegacy = {
      attempt_id: "att_r23_legacy",
      mode: "live",
      status: "HEDGED",
      match: "Žilina – Ružomberok",
      started_at: "2026-12-16T18:00:00Z",
      finished_at: "2026-12-16T18:00:09Z",
      duration_ms: 9120,
      leg1: { bookmaker: "FortunaSK", ticket_id: "FT-4400" },
      leg2: { bookmaker: "NikeSK", ticket_id: "NK-4401" },
      step_count: 1,
    };

    const statusPayload = makeStatusPayload({
      mode: "dry_run",
      dry_run: true,
      nike: { status: "logged_in", logged_in: true, balance_display: "310,00 €" },
      warm_pool: {
        desired_warm: true,
        reason: "mode_dry_run",
        state: "ready",
        browsers: {
          FortunaSK: { state: "ready", browser_mode: "warm", parked_url: "about:blank", rss_mib: 412.5, tab_count: 1 },
          NikeSK: { state: "ready", browser_mode: "warm", parked_url: "about:blank", rss_mib: 398.2, tab_count: 1 },
        },
        total_rss_mib: 810.7,
        updated_at: 1765958455.0,
      },
    });

    const mockFetch = async (url) => {
      if (url === "/api/pilot/status") return jsonResponse(200, statusPayload);
      if (url.startsWith("/api/pilot/attempts?")) {
        return jsonResponse(200, { items: [auditLive, auditDry, auditLegacy] });
      }
      if (url === "/api/pilot/audits/att_r24_live") {
        return jsonResponse(200, { attempt_id: "att_r24_live", summary: auditLive, timeline: [{ step_seq: 1, action: "submit_click", bookmaker: "FortunaSK", outcome: "ok" }] });
      }
      if (url === "/api/pilot/audits/att_r24_dry") {
        return jsonResponse(200, { attempt_id: "att_r24_dry", summary: auditDry, timeline: [{ step_seq: 1, action: "dry_run_halt", bookmaker: "FortunaSK", outcome: "dry_run_halt" }] });
      }
      if (url === "/api/pilot/audits/att_r23_legacy") {
        return jsonResponse(200, { attempt_id: "att_r23_legacy", summary: auditLegacy, timeline: [{ step_seq: 1, action: "submit_click", bookmaker: "FortunaSK", outcome: "ok" }] });
      }
      return jsonResponse(404, { error: "not_found" });
    };

    const root = dom.document.createElement("section");
    const pilot = createPilotController({
      diagnostics: true,
      getAuthKey: () => VALID_KEY,
      fetchFn: mockFetch,
      onChange: () => {
        const sec = pilot.renderSection();
        if (sec) { root.childNodes = []; root.appendChild(sec); }
      },
    });
    await pilot.load({ includeAudits: true });

    // Warm Pool status pill
    const wpPill = root.find((e) => e.attrs["data-pilot-metric"] === "warm-pool");
    assert.ok(wpPill, "Warm pool status pill must render");
    assert.equal(wpPill.attrs["data-warm-pool-state"], "ready");
    assert.equal(wpPill.attrs["data-warm-pool-tone"], "ok");
    assert.match(wpPill.textContent, /Prehliadače:\s*Predhriate \(Fortuna \+ Niké\)/);
    assert.match(wpPill.textContent, /~811 MB/);

    // 1) Open LIVE warm attempt drawer
    root.find((e) => e.attrs["data-pilot-audit-id"] === "att_r24_live").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    const wfLiveEl = dom.body.find((e) => e.attrs["data-pilot-waterfall"] === "ready");
    assert.ok(wfLiveEl);
    assert.equal(wfLiveEl.attrs["data-waterfall-mode"], "live");
    assert.equal(wfLiveEl.attrs["data-waterfall-browser-mode"], "warm");
    assert.match(wfLiveEl.textContent, /Časový vodopád latencie/);
    assert.match(wfLiveEl.textContent, /Predhriate \(warm\)/);
    assert.match(wfLiveEl.textContent, /Peak CPU PSI 14,2 % · RAM 818 MB/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-kpi"] === "detected-to-ready").textContent, /1,53 s \(1530 ms\)/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-kpi"] === "oldest-odds-to-ready").textContent, /2,08 s \(2080 ms\)/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-row"] === "leg1-odds").textContent, /550 ms/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-row"] === "leg2-odds").textContent, /230 ms/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-row"] === "dispatch").textContent, /6 ms/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-leg"] === "FortunaSK").textContent, /1267 ms/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-leg"] === "NikeSK").textContent, /1505 ms/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-row"] === "barrier").textContent, /Synchronizačná bariéra/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-submit"] === "leg1").textContent, /340 ms/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-submit"] === "gap").textContent, /85 ms/);
    assert.match(wfLiveEl.find((e) => e.attrs["data-waterfall-submit"] === "leg2").textContent, /405 ms/);

    // 2) Open DRY-RUN cold_fallback attempt drawer
    root.find((e) => e.attrs["data-pilot-audit-id"] === "att_r24_dry").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    const wfDryEl = dom.body.find((e) => e.attrs["data-pilot-waterfall"] === "ready");
    assert.ok(wfDryEl);
    assert.equal(wfDryEl.attrs["data-waterfall-mode"], "dry_run");
    assert.match(wfDryEl.textContent, /Studený štart \(cold_fallback\)/);
    assert.match(wfDryEl.find((e) => e.attrs["data-waterfall-row"] === "submit").textContent, /Zastavené 1 mm pred Podať \(0 klikov\)/);

    // 3) Open legacy pre-R24 attempt WITHOUT latency_waterfall -> graceful fallback
    root.find((e) => e.attrs["data-pilot-audit-id"] === "att_r23_legacy").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(dom.body.find((e) => e.attrs["data-pilot-waterfall"] === "ready"), null);
    const legacyFallback = dom.body.find((e) => e.attrs["data-pilot-waterfall"] === "unavailable");
    assert.ok(legacyFallback, "Legacy attempt without latency_waterfall must render graceful fallback");
    assert.ok(dom.body.find((e) => e.attrs["data-pilot-timeline"] === "true"), "Legacy timeline must still render cleanly");

    assert.equal(dom.body.findAll((e) => e.tagName === "INPUT" && e.attrs.type === "password").length, 0);
    pilot.wipe();
  }));
});

describe("R25: Seven Slovak operator session cards (pair-only execution)", () => {
  function statusWithAllSessions(overrides = {}) {
    const payload = makeStatusPayload({
      nike: { status: "logged_in", logged_in: true, balance_display: "310,00 €" },
    });
    payload.sessions = {
      ...payload.sessions,
      Tipos: {
        bookmaker: "Tipos",
        status: "logged_in",
        status_label_sk: "Prihlásený",
        logged_in: true,
        balance_display: "1 234,00 €",
        last_checked_at: "2026-12-16T11:30:00Z",
      },
      TipsportSK: {
        bookmaker: "TipsportSK",
        status: "logged_out",
        status_label_sk: "Odhlásený",
        logged_in: false,
        last_checked_at: "2026-12-16T11:30:00Z",
      },
      ...overrides,
    };
    return payload;
  }

  it("normalizes all seven books, displays logged-in balances and marks absent data inconclusive", () => {
    assert.deepEqual([...SESSION_BOOKS], ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"]);
    const st = normalizePilotStatus(statusWithAllSessions());
    assert.deepEqual(Object.keys(st.sessions), [...SESSION_BOOKS]);
    assert.equal(st.sessions.FortunaSK.balanceText, "425,00 €");
    assert.equal(st.sessions.Tipos.balanceText, "1 234,00 €");
    assert.equal(st.sessions.Synottip.state, "inconclusive");
    assert.equal(st.sessions.Synottip.labelSk, "Neoverené");
    assert.equal(st.sessions.Synottip.loggedIn, false);
    assert.equal(deriveSessionResilienceDisplay(st.sessions.Tipos, st).kind, "idle_active");
    assert.equal(deriveSessionResilienceDisplay(st.sessions.Synottip, st).kind, "inconclusive");

    // Extra books never widen the live gate / pair-only execution contract
    assert.equal(evaluateLiveToggleGate(st).allowed, true);
    assert.equal(buildLiveConfirmSummary(st), "FortunaSK × NikeSK · max 15 € · max 3/deň · okamžitý STOP pri chybe");

    // A check response without session data must not claim a successful login
    assert.equal(normalizeSessionEntry("Synottip", null).state, "inconclusive");
    assert.equal(normalizeSessionEntry("Synottip", {}).state, "inconclusive");
  });

  it("renders seven cards, pair-only warm pill, disabled conflicts during VNC and session-only check feedback", withDomAndBlobMocks(async (dom) => {
    const calls = [];
    let currentStatus = statusWithAllSessions();
    let checkReply;
    const mockFetch = async (url, init = {}) => {
      const method = init.method || "GET";
      calls.push({ method, url });
      if (url === "/api/pilot/status" && method === "GET") return jsonResponse(200, currentStatus);
      if (url.startsWith("/api/pilot/attempts?")) return jsonResponse(200, { items: [] });
      if (url === "/api/pilot/session/Tipos/login-start" && method === "POST") {
        currentStatus = statusWithAllSessions({
          Tipos: {
            bookmaker: "Tipos",
            status: "login_in_progress",
            status_label_sk: "Prebieha prihlásenie (VNC)",
            logged_in: false,
            login_active: true,
            vnc: { active: true, port: 5999, vnc_url: "vnc://127.0.0.1:5999" },
          },
        });
        return jsonResponse(200, { ok: true, bookmaker: "Tipos", vnc: { vnc_url: "vnc://127.0.0.1:5999" }, status: currentStatus });
      }
      if (url === "/api/pilot/session/Tipos/login-stop" && method === "POST") {
        currentStatus = statusWithAllSessions({
          Tipos: { bookmaker: "Tipos", status: "logged_out", status_label_sk: "Odhlásený", logged_in: false, login_active: false },
        });
        return jsonResponse(200, { ok: true, status: currentStatus });
      }
      if (url === "/api/pilot/session/Tipos/check" && method === "POST") {
        if (checkReply) return jsonResponse(200, checkReply);
        currentStatus = statusWithAllSessions({
          Tipos: { bookmaker: "Tipos", status: "logged_in", status_label_sk: "Prihlásený", logged_in: true, balance_display: "1 234,00 €" },
        });
        return jsonResponse(200, { ok: true, status: currentStatus });
      }
      if (url === "/api/pilot/session/Synottip/check" && method === "POST") {
        return jsonResponse(200, { ok: true, status: statusWithAllSessions() });
      }
      return jsonResponse(404, { error: "not_found" });
    };

    const root = dom.document.createElement("section");
    const pilot = createPilotController({
      getAuthKey: () => VALID_KEY,
      fetchFn: mockFetch,
      onChange: () => {
        const sec = pilot.renderSection();
        if (sec) { root.childNodes = []; root.appendChild(sec); }
      },
    });
    await pilot.load({ includeAudits: false });

    const cards = root.findAll((e) => e.attrs["data-pilot-session"]);
    assert.deepEqual(cards.map((c) => c.attrs["data-session-book"]), [...SESSION_BOOKS]);
    const card = (bk) => root.find((e) => e.attrs["data-pilot-session"] === bk);
    assert.equal(card("Tipos").find((e) => e.attrs["data-session-balance"] === "true").textContent, "••••");
    assert.equal(card("Synottip").attrs["data-session-status"], "inconclusive");
    assert.match(card("Synottip").textContent, /Neoverené/);
    assert.equal(root.find((e) => e.attrs["data-warm-scope"])?.attrs["data-warm-scope"], "sk");
    assert.equal(root.find((e) => e.attrs.id === "p-pl-live-switch").getAttribute("disabled"), null);

    // Start VNC on an extra book -> all other session actions conflict-blocked
    const actionBtn = (bk, label) => card(bk).findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.trim() === label);
    actionBtn("Tipos", "Prihlásiť").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.ok(calls.some((c) => c.method === "POST" && c.url === "/api/pilot/session/Tipos/login-start"));
    assert.ok(card("Tipos").find((e) => e.attrs["data-pilot-vnc"] === "Tipos"));
    assert.notEqual(actionBtn("NikeSK", "Prihlásiť").getAttribute("disabled"), null);
    assert.notEqual(actionBtn("FortunaSK", "Skontrolovať").getAttribute("disabled"), null);
    assert.notEqual(actionBtn("Tipos", "Skontrolovať").getAttribute("disabled"), null);
    assert.notEqual(root.find((e) => e.attrs.id === "p-pl-live-switch").getAttribute("disabled"), null,
      "Active VNC on any session book must keep the live pilot gate closed");

    // Finish VNC -> sequential login-stop + check, extra balance stays shown while logged in
    const vncActions = card("Tipos").find((e) => e.attrs["data-session-vnc-actions"] === "Tipos");
    vncActions.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Hotovo / Skontrolovať")).dispatch("click");
    await new Promise((r) => setTimeout(r, 25));
    const paths = calls.filter((c) => c.method === "POST").map((c) => c.url);
    assert.deepEqual(paths.slice(-2), ["/api/pilot/session/Tipos/login-stop", "/api/pilot/session/Tipos/check"]);
    assert.equal(card("Tipos").find((e) => e.attrs["data-session-balance"] === "true").textContent, "••••");
    assert.match(root.textContent, /VNC zastavené · Tipos: Prihlásený/);
    assert.equal(root.find((e) => e.attrs.id === "p-pl-live-switch").getAttribute("disabled"), null);

    // GET still returns a cached login. Only the check itself may confirm it.
    checkReply = { ok: true, session: { bookmaker: "Tipos", status: "logged_out", logged_in: false } };
    actionBtn("Tipos", "Skontrolovať").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.match(root.textContent, /Kontrola Tipos: Odhlásený/);
    assert.equal(card("Tipos").attrs["data-session-status"], "logged_out");
    for (checkReply of [{ ok: true }, { session: { bookmaker: "Stake", logged_in: true } }]) {
      actionBtn("Tipos", "Skontrolovať").dispatch("click");
      await new Promise((r) => setTimeout(r, 15));
      assert.match(root.textContent, /Reláciu Tipos sa nepodarilo overiť/);
      assert.equal(card("Tipos").attrs["data-session-status"], "inconclusive");
    }

    // Check on a book with absent session data must warn, never claim success
    actionBtn("Synottip", "Skontrolovať").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.match(root.textContent, /neoverené ≠ prihlásené/i);
    assert.doesNotMatch(root.textContent, /Kontrola Synottip: Prihlásený/);
    assert.equal(card("Synottip").attrs["data-session-status"], "inconclusive");

    assert.equal(root.findAll((e) => e.tagName === "INPUT" && e.attrs.type === "password").length, 0);
    pilot.wipe();
  }));

  it("shows formatted balance for logged-in non-pilot books and hides it otherwise", () => {
    const loggedInCases = [
      ["Tipos", { status: "logged_in", logged_in: true, balance_display: "10,00 €" }, "10,00 €"],
      ["Synottip", { status: "logged_in", logged_in: true, balance_eur: "25.50" }, "25,50 €"],
      ["MonacoBetSK", { status: "logged_in", logged_in: true, balance_minor: 4275 }, "42,75 €"],
      ["TipsportSK", { status: "logged_in", logged_in: true, balance_minor: 0 }, "0,00 €"],
      ["Stake", { status: "logged_in", logged_in: true, balance_display: "123,45 EUR" }, "123,45 EUR"],
    ];
    for (const [bk, raw, expected] of loggedInCases) {
      assert.equal(normalizeSessionEntry(bk, raw).balanceText, expected, bk);
    }
    const hiddenCases = [
      ["Tipos", { status: "logged_out", logged_in: false, balance_display: "10,00 €", balance_minor: 1000 }],
      ["Synottip", { status: "needs_attention", logged_in: false, balance_eur: "25.50" }],
      ["MonacoBetSK", { status: "needs_attention", logged_in: true, balance_minor: 4275 }],
      ["TipsportSK", null],
      ["Stake", { status: "inconclusive", balance_display: "123,45 €" }],
    ];
    for (const [bk, raw] of hiddenCases) {
      assert.equal(normalizeSessionEntry(bk, raw).balanceText, "–", bk);
    }
  });
});

describe("R31c: Uncapped DRY-RUN metric & multi-book warm pool display", () => {
  it("parses todayDryRunCount safely and defaults invalid/boolean values to 0", () => {
    assert.equal(normalizePilotStatus(makeStatusPayload()).todayDryRunCount, 0);
    assert.equal(normalizePilotStatus({ ...makeStatusPayload(), today_dry_run_count: 7 }).todayDryRunCount, 7);
    assert.equal(normalizePilotStatus({ ...makeStatusPayload(), today_dry_run_count: 4.9 }).todayDryRunCount, 4);
    assert.equal(normalizePilotStatus({ ...makeStatusPayload(), today_dry_run_count: true }).todayDryRunCount, 0);
    assert.equal(normalizePilotStatus({ ...makeStatusPayload(), today_dry_run_count: -2 }).todayDryRunCount, 0);
    assert.equal(normalizePilotStatus({ ...makeStatusPayload(), today_dry_run_count: "bad" }).todayDryRunCount, 0);
  });

  it("renders uncapped DRY-RUN daily counter and keeps X / 3 cap in LIVE, OFF, and HALTED", withDomAndBlobMocks(async (dom) => {
    const renderMode = async (payload) => {
      const root = dom.document.createElement("section");
      const pilot = createPilotController({
        getAuthKey: () => VALID_KEY,
        fetchFn: async (url) => {
          if (url === "/api/pilot/status") return jsonResponse(200, payload);
          return jsonResponse(404, { error: "not_found" });
        },
        onChange: () => {
          const sec = pilot.renderSection();
          if (sec) { root.childNodes = []; root.appendChild(sec); }
        },
      });
      await pilot.load({ includeAudits: false });
      const dailyPill = root.find((e) => e.attrs["data-pilot-metric"] === "daily");
      const warmPill = root.find((e) => e.attrs["data-pilot-metric"] === "warm-pool");
      pilot.wipe();
      return { dailyPill, warmPill };
    };

    const dry = await renderMode({
      ...makeStatusPayload({
        mode: "dry_run",
        dry_run: true,
        live_enabled: false,
        today_count: 3,
        daily_limit: 3,
        warm_pool: {
          desired_warm: true,
          reason: "mode_dry_run",
          state: "ready",
          browsers: {
            FortunaSK: { state: "ready", browser_mode: "warm", rss_mib: 300 },
            NikeSK: { state: "ready", browser_mode: "warm", rss_mib: 310 },
            Synottip: { state: "ready", browser_mode: "warm", rss_mib: 250 },
            MonacoBetSK: { state: "ready", browser_mode: "warm", rss_mib: 240 },
          },
        },
      }),
      today_dry_run_count: 7,
    });
    assert.equal(dry.dailyPill.textContent, "Dnes: 7 (bez limitu v DRY-RUN)");
    assert.doesNotMatch(dry.dailyPill.className || "", /\bis-limit\b/);
    assert.equal(dry.warmPill.attrs["data-warm-scope"], "sk");
    assert.match(dry.warmPill.textContent, /Predhriate \(Fortuna \+ Niké \+ Synottip \+ MonacoBet\)/);
    assert.doesNotMatch(dry.warmPill.attrs.title || "", /Warm a live len/);
    assert.match(dry.warmPill.attrs.title || "", /LIVE podľa limitov SK/);

    const live = await renderMode({
      ...makeStatusPayload({
        mode: "live",
        live_enabled: true,
        dry_run: false,
        today_count: 3,
        daily_limit: 3,
        fortuna: { logged_in: true, status: "logged_in" },
        nike: { logged_in: true, status: "logged_in" },
      }),
      today_dry_run_count: 9,
    });
    assert.equal(live.dailyPill.textContent, "Dnes: 3 / 3 arbitráží");
    assert.match(live.dailyPill.className || "", /\bis-limit\b/);

    const off = await renderMode({
      ...makeStatusPayload({ mode: "off", live_enabled: false, dry_run: false, today_count: 2, daily_limit: 3 }),
      today_dry_run_count: 9,
    });
    assert.equal(off.dailyPill.textContent, "Dnes: 2 / 3 arbitráží");

    const halted = await renderMode({
      ...makeStatusPayload({ mode: "halted", halted: true, today_count: 1, daily_limit: 3 }),
      today_dry_run_count: 9,
    });
    assert.equal(halted.dailyPill.textContent, "Dnes: 1 / 3 arbitráží");
  }));

  it("keeps normalizeWarmPoolStatus backward-compatible and supports all 7 SESSION_BOOKS", () => {
    const pairOnly = normalizeWarmPoolStatus({
      desired_warm: true,
      state: "ready",
      browsers: {
        FortunaSK: { state: "ready", browser_mode: "warm", rss_mib: 300 },
        NikeSK: { state: "ready", browser_mode: "warm", rss_mib: 320 },
      },
    });
    assert.deepEqual(Object.keys(pairOnly.browsers), ["FortunaSK", "NikeSK"]);
    assert.equal(deriveWarmPoolDisplay(pairOnly).fullText, "Prehliadače: Predhriate (Fortuna + Niké)");

    const multi = normalizeWarmPoolStatus({
      desired_warm: true,
      state: "degraded",
      browsers: {
        FortunaSK: { state: "ready", browser_mode: "warm", rss_mib: 300 },
        NikeSK: { state: "ready", browser_mode: "warm", rss_mib: 300 },
        Tipos: { state: "ready", browser_mode: "warm", rss_mib: 200 },
        TipsportSK: { state: "busy", browser_mode: "warm", rss_mib: 210 },
        Synottip: { state: "error", browser_mode: "off", last_error: "timeout" },
        Stake: "not-an-object",
        MonacoBetSK: { state: "ready", browser_mode: "warm", rss_mib: 220 },
        UnknownBook: { state: "ready", browser_mode: "warm", rss_mib: 999 },
      },
    });
    assert.deepEqual(
      Object.keys(multi.browsers),
      ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "MonacoBetSK"],
    );
    assert.equal(multi.totalRssMib, 1230);
    const disp = deriveWarmPoolDisplay(multi);
    assert.equal(disp.tone, "warn");
    assert.match(disp.tooltip, /Tipos: pripravený/);
    assert.match(disp.tooltip, /TipsportSK: pracuje/);
    assert.match(disp.tooltip, /Synottip: chyba/);
    assert.match(disp.tooltip, /MonacoBetSK: pripravený/);
  });
});

describe("R34c: attempt outcome categories, filters and summary metrics", () => {
  const leg = (total) => ({ browser_mode: "warm", total_prep_ms: total, outcome: "READY" });
  const items = [
    { attempt_id: "a_ok", match: "A – B", status: "DRY_RUN_COMPLETE", mode: "DRY_RUN", market: "h2h", started_at: 1797890909,
      leg1: { bookmaker: "NikeSK" }, leg2: { bookmaker: "Tipos" },
      latency_waterfall: { leg1_bookmaker: "NikeSK", leg2_bookmaker: "Tipos", browser_mode: "warm", legs: { NikeSK: leg(1790), Tipos: leg(1946) } },
      outcome: { category: "success", code: "dry_run_complete", reason_sk: "Obe nohy pripravené", leg: null, bookmaker: null } },
    { attempt_id: "a_bad", match: "C – D", status: "ABORTED", mode: "DRY_RUN", market: "btts", started_at: 1797891121,
      leg1: { bookmaker: "TipsportSK" }, leg2: { bookmaker: "MonacoBetSK" },
      outcome: { category: "technical", code: "oo_frame_invalidated", reason_sk: "Rám s ponukou sa počas čítania vymenil", leg: 2, bookmaker: "MonacoBetSK" } },
  ];
  const summary = { total: 11, completed: 2, completion_pct: 18.2, reliability_eligible: 3, technical_reliability_pct: 66.7,
    by_category: { success: 2, market: 2, guard: 6, technical: 1, access: 0 } };

  it("accepts only known categories and formats both percentages with their exact denominators", () => {
    assert.equal(normalizeAttemptOutcome({ category: "zrušené" }), null);
    assert.equal(normalizeAttemptOutcome({ category: "constructor" }), null);
    assert.equal(normalizeAttemptOutcome(null), null);
    for (const category of Object.keys(ATTEMPT_CATEGORIES)) assert.equal(normalizeAttemptOutcome({ category }).category, category);
    const s = normalizeAttemptStats(summary);
    assert.deepEqual([s.completion, s.reliability, s.completed, s.total, s.eligible], ["18,2 %", "66,7 %", 2, 11, 3]);
    assert.equal(normalizeAttemptStats({ total: 0, completion_pct: null, technical_reliability_pct: null }).completion, "–");
    assert.equal(normalizeAttemptStats({ total: "5" }), null);
    assert.equal(PILOT_ENDPOINTS.attemptsList({ category: "market", bookmaker: "Tipos", hours: 24 }),
      "/api/pilot/attempts?limit=50&offset=0&category=market&bookmaker=Tipos&hours=24");
  });

  it("shows badge, failing leg, both leg times and sends category + bookmaker filters", withDomAndBlobMocks(async () => {
    const urls = [];
    const pilot = createPilotController({
      diagnostics: true,
      getAuthKey: () => VALID_KEY,
      fetchFn: async (url) => {
        urls.push(url);
        if (url.startsWith("/api/pilot/attempts?")) return jsonResponse(200, { total: 2, summary, items });
        return jsonResponse(200, makeStatusPayload({}));
      },
    });
    await pilot.load();
    const root = pilot.renderSection();
    const row = (id) => root.find((e) => e.attrs["data-pilot-audit-id"] === id);
    assert.match(row("a_ok").textContent, /Dokončené/);
    assert.match(row("a_ok").textContent, /L1Niké1,79 s|L1Niké1 790 ms|L1Niké1790 ms/);
    assert.equal(row("a_bad").attrs["data-cat"], "technical");
    assert.match(row("a_bad").textContent, /Technická chybaL2 MonacoBet: Rám s ponukou/);
    assert.match(row("a_bad").textContent, /nemerané/);
    assert.doesNotMatch(root.textContent, /Zrušené/);
    assert.match(root.find((e) => e.attrs["data-attempt-metric"] === "completion").textContent, /18,2 %2 z 11/);
    assert.match(root.find((e) => e.attrs["data-attempt-metric"] === "reliability").textContent, /Spoľahlivosť adaptérov66,7 %2 z 3/);
    assert.match(root.find((e) => e.attrs["data-attempt-metric"] === "guard").textContent, /Účet \/ ochrana6nepočíta sa/);

    root.find((e) => e.attrs["data-attempt-category"] === "technical").dispatch("click");
    await new Promise((r) => setTimeout(r, 5));
    assert.match(urls.at(-1), /category=technical/);
    const again = pilot.renderSection();
    assert.equal(again.find((e) => e.attrs["data-attempt-category"] === "technical").attrs["aria-pressed"], "true");
    const books = again.find((e) => e.attrs["data-attempt-filter"] === "bookmaker");
    books.dispatch("change", { target: { value: "Tipos" } });
    await new Promise((r) => setTimeout(r, 5));
    assert.match(urls.at(-1), /category=technical&bookmaker=Tipos/);
  }));
});

describe("Pilot policy v2 UI & standalone config switching", () => {
  const tick = () => new Promise((resolve) => setImmediate(resolve));
  const attr = (node, key, value) => node.find((e) => e.attrs[key] === value);
  const pilotFor = (fetchFn) => createPilotController({ getAuthKey: () => VALID_KEY, fetchFn });

  it("normalizes pilot_policy strictly (legacy default, v2 bounds, and fail-closed unknown without echoing)", () => {
    for (const missing of [undefined, null, "", "   "]) {
      const p = normalizePilotPolicy(missing);
      assert.equal(p.id, PILOT_POLICY_LEGACY_V1);
      assert.equal(p.isLegacy, true);
      assert.equal(p.isV2, false);
      assert.equal(p.known, true);
      assert.equal(p.unknown, false);
      assert.equal(p.explicit, false);
    }

    for (const raw of ["legacy_micro/v1", { id: "legacy_micro/v1" }, { policy: "legacy_micro/v1" }]) {
      const p = normalizePilotPolicy(raw);
      assert.equal(p.id, "legacy_micro/v1");
      assert.equal(p.explicit, true);
      assert.equal(p.isLegacy, true);
      assert.equal(p.isV2, false);
    }

    for (const raw of ["pilot_policy/v2", { id: "pilot_policy/v2" }, { schema: "pilot_policy/v2" }]) {
      const p = normalizePilotPolicy(raw);
      assert.equal(p.id, "pilot_policy/v2");
      assert.equal(p.explicit, true);
      assert.equal(p.isV2, true);
      assert.equal(p.isLegacy, false);
      assert.equal(p.known, true);
      assert.equal(p.unknown, false);
      assert.equal(p.bounds.length, 8);
      assert.deepEqual(p.bounds.map((b) => b.valueSk), [
        "25 € spolu",
        "24 € na nohu",
        "3 tikety na stávkovku denne",
        "1 % ROI",
        "25 € strata/pokus",
        "1000 €/deň",
        "60 % dôvera",
        "08:00–plávajúci koniec do 01:30",
      ]);
      assert.equal(p.riskNoteSk, PILOT_POLICY_V2_RISK_NOTE_SK);
      assert.equal(PILOT_POLICY_V2_LIMITS.activeHoursLabelSk, "08:00–plávajúci koniec do 01:30");
    }

    for (const bad of ["pilot_policy/v99", "SECRET_POLICY_TOKEN", "constructor", true, 42, [], {}]) {
      const p = normalizePilotPolicy(bad);
      assert.equal(p.id, "unknown");
      assert.equal(p.known, false);
      assert.equal(p.unknown, true);
      assert.equal(p.isV2, false);
      assert.equal(p.isLegacy, false);
      assert.equal(p.bounds, null);

      const st = normalizePilotStatus({
        ...makeStatusPayload({ nike: { status: "logged_in", logged_in: true } }),
        pilot_policy: bad,
      });
      const gate = evaluateLiveToggleGate(st);
      assert.equal(gate.allowed, false);
      assert.ok(gate.blockers.includes("unknown_pilot_policy"));
      assert.doesNotMatch(gate.reasonSk, /SECRET_POLICY_TOKEN|v99|constructor/);
      assert.doesNotMatch(buildLiveConfirmSummary(st), /SECRET_POLICY_TOKEN|v99|constructor/);
    }

    assert.equal(evaluatePolicySwitchGate(null, PILOT_POLICY_V2).allowed, false);
    assert.equal(evaluatePolicySwitchGate(normalizePilotStatus(makeStatusPayload()), "invalid").allowed, false);
    assert.equal(evaluatePolicySwitchGate(normalizePilotStatus(makeStatusPayload({ mode: "live", live_enabled: true })), PILOT_POLICY_V2).allowed, false);
    assert.equal(evaluatePolicySwitchGate(normalizePilotStatus({ ...makeStatusPayload(), pilot_policy: PILOT_POLICY_V2 }), PILOT_POLICY_V2).alreadyActive, true);
    assert.equal(evaluatePolicySwitchGate(normalizePilotStatus(makeStatusPayload()), PILOT_POLICY_V2).allowed, true);
  });

  it("displays all pilot_policy/v2 bounds, unverified-rule risk, no balances/secrets, and fail-closed unknown banner", withDomAndBlobMocks(async (dom) => {
    const v2Payload = {
      ...makeStatusPayload({
        mode: "off",
        live_enabled: false,
        dry_run: false,
        today_count: 1,
        daily_limit: 3,
        max_stake_eur: 15,
        nike: { status: "logged_in", logged_in: true, balance_display: "987,65 €" },
        fortuna: { status: "logged_in", logged_in: true, balance_display: "456,78 €" },
      }),
      pilot_policy: PILOT_POLICY_V2,
    };

    const pilot = pilotFor(async () => jsonResponse(200, v2Payload));
    await pilot.refreshStatus();
    const section = pilot.renderSection();

    assert.equal(attr(section, "data-pilot-policy-panel", PILOT_POLICY_V2).attrs["data-pilot-policy-known"], "true");
    assert.equal(attr(section, "data-pilot-policy-option", PILOT_POLICY_V2).attrs["aria-pressed"], "true");
    assert.equal(attr(section, "data-pilot-policy-option", PILOT_POLICY_LEGACY_V1).attrs["aria-pressed"], "false");

    const boundsBox = attr(section, "data-pilot-policy-v2-bounds", "true");
    assert.ok(boundsBox);
    for (const expected of [
      "25 € spolu",
      "24 € na nohu",
      "3 tikety na stávkovku denne",
      "1 % ROI",
      "25 € strata/pokus",
      "1000 €/deň",
      "60 % dôvera",
      "08:00–plávajúci koniec do 01:30",
    ]) {
      assert.ok(boundsBox.textContent.includes(expected), `Missing v2 bound: ${expected}`);
    }

    const riskBox = attr(section, "data-pilot-policy-risk", "unverified-rules");
    assert.ok(riskBox);
    assert.match(riskBox.textContent, /Riziko neoverených pravidiel/);
    assert.match(riskBox.textContent, /nie sú plne overené/);
    assert.doesNotMatch(section.textContent, /pravidlá vyhodnotenia sú (?:plne )?overené/i);
    assert.doesNotMatch(section.textContent, /\boverené pravidlá/i);
    assert.doesNotMatch(section.textContent, /Max vklad: 15 €/);
    assert.doesNotMatch(section.textContent, /987,65|456,78/);
    assert.equal(section.findAll((e) => e.tagName === "INPUT" && e.attrs.type === "password").length, 0);

    // Unknown policy from status fails closed without echoing raw value
    const unknownPilot = pilotFor(async () => jsonResponse(200, { ...v2Payload, pilot_policy: "SECRET_BAD_POLICY" }));
    await unknownPilot.refreshStatus();
    const unknownSec = unknownPilot.renderSection();
    assert.ok(attr(unknownSec, "data-pilot-policy-unknown", "true"));
    assert.notEqual(attr(unknownSec, "id", "p-pl-live-switch").getAttribute("disabled"), null);
    assert.doesNotMatch(unknownSec.textContent, /SECRET_BAD_POLICY/);
    assert.equal(attr(dom.body, "data-pilot-modal", "confirm-live"), null);
    pilot.wipe();
    unknownPilot.wipe();
  }));

  it("switches legacy_micro/v1 <-> pilot_policy/v2 via standalone POST /api/pilot/config only outside LIVE without arming any mode", withDomAndBlobMocks(async (dom) => {
    const configCalls = [];
    let currentStatus = {
      ...makeStatusPayload({
        mode: "off",
        live_enabled: false,
        dry_run: false,
        nike: { status: "logged_in", logged_in: true, balance_display: "310,00 €" },
      }),
      pilot_policy: PILOT_POLICY_LEGACY_V1,
      pilot_live_pairs: [["FortunaSK", "NikeSK"]],
      exec_broker_live_allowed: true,
      can_enable_live: true,
    };
    let configMode = "normal";
    let resolveSlowPolicy = null;

    const root = dom.document.createElement("section");
    const pilot = createPilotController({
      getAuthKey: () => VALID_KEY,
      fetchFn: (url, init = {}) => {
        const method = init.method || "GET";
        const body = init.body ? JSON.parse(init.body) : null;
        if (url === "/api/pilot/status") return Promise.resolve(jsonResponse(200, currentStatus));
        if (url === "/api/pilot/config" && method === "POST") {
          configCalls.push(body);
          if (configMode === "slow_policy") {
            return new Promise((resolve) => { resolveSlowPolicy = resolve; });
          }
          if (configMode === "conflict_409") {
            return Promise.resolve(jsonResponse(409, { error: "live_armed", detail: "SECRET_SERVER_DETAIL" }));
          }
          if (configMode === "contradict_mode") {
            return Promise.resolve(jsonResponse(200, {
              ok: true,
              status: { ...currentStatus, pilot_policy: body.pilot_policy, mode: "live", live_enabled: true },
            }));
          }
          if (configMode === "contradict_policy") {
            return Promise.resolve(jsonResponse(200, { ok: true, status: currentStatus }));
          }
          if (typeof body.pilot_policy === "string") {
            currentStatus = { ...currentStatus, pilot_policy: body.pilot_policy };
          } else if (typeof body.dry_run === "boolean") {
            currentStatus = { ...currentStatus, mode: body.dry_run ? "dry_run" : "off", dry_run: body.dry_run, live_enabled: false };
          } else if (body.live_enabled === true) {
            currentStatus = { ...currentStatus, mode: "live", live_enabled: true, dry_run: false };
          } else if (body.live_enabled === false) {
            currentStatus = { ...currentStatus, mode: "off", live_enabled: false };
          }
          return Promise.resolve(jsonResponse(200, { ok: true, status: currentStatus }));
        }
        if (url === "/api/pilot/emergency-stop" && method === "POST") {
          currentStatus = { ...currentStatus, mode: "halted", live_enabled: false, dry_run: false, halted: true, halted_reason: "Manuálny stop" };
          return Promise.resolve(jsonResponse(200, { ok: true, halted: true, status: currentStatus }));
        }
        return Promise.resolve(jsonResponse(404, { error: "not_found" }));
      },
      onChange: () => {
        const sec = pilot.renderSection();
        if (sec) { root.childNodes = []; root.appendChild(sec); }
      },
    });

    await pilot.load({ includeAudits: false });
    assert.equal(pilot.getStatus().pilotPolicy.id, PILOT_POLICY_LEGACY_V1);
    assert.equal(pilot.isLive(), false);

    // 1. OFF: switch to v2 sends ONLY { pilot_policy: "pilot_policy/v2" }, mode remains OFF
    attr(root, "data-pilot-policy-option", PILOT_POLICY_V2).dispatch("click");
    await tick();
    assert.deepEqual(configCalls.at(-1), { pilot_policy: PILOT_POLICY_V2 });
    assert.equal(pilot.getStatus().pilotPolicy.id, PILOT_POLICY_V2);
    assert.equal(pilot.getStatus().mode.code, "off");
    assert.equal(pilot.isLive(), false);
    assert.match(root.textContent, /Režim pilota sa nezmenil/);

    // 2. DRY-RUN: switch v2 -> v1 -> v2 sends ONLY { pilot_policy }, preserves DRY-RUN and never arms LIVE
    attr(root, "id", "p-pl-dryrun-switch").dispatch("click");
    await tick();
    assert.equal(pilot.getStatus().dryRun, true);

    attr(root, "data-pilot-policy-option", PILOT_POLICY_LEGACY_V1).dispatch("click");
    await tick();
    assert.deepEqual(configCalls.at(-1), { pilot_policy: PILOT_POLICY_LEGACY_V1 });
    assert.equal(pilot.getStatus().dryRun, true);
    assert.equal(pilot.isLive(), false);

    attr(root, "data-pilot-policy-option", PILOT_POLICY_V2).dispatch("click");
    await tick();
    assert.deepEqual(configCalls.at(-1), { pilot_policy: PILOT_POLICY_V2 });
    assert.equal(pilot.getStatus().dryRun, true);
    assert.equal(pilot.isLive(), false);

    // 3. Invalidating open LIVE confirmation modal if pilot_policy changes underneath
    attr(root, "id", "p-pl-live-switch").dispatch("click");
    const modal1 = attr(dom.body, "data-pilot-modal", "confirm-live");
    assert.ok(modal1);
    assert.match(modal1.textContent, /25 € spolu.*24 € na nohu.*3 tikety na stávkovku denne/);
    assert.match(modal1.textContent, /Riziko neoverených pravidiel/);

    currentStatus = { ...currentStatus, pilot_policy: PILOT_POLICY_LEGACY_V1 };
    await pilot.refreshStatus({ silent: true });
    assert.equal(attr(dom.body, "data-pilot-modal", "confirm-live"), null);

    // Switch back to v2, then arm LIVE via confirmation modal -> sends ONLY { live_enabled: true }
    attr(root, "data-pilot-policy-option", PILOT_POLICY_V2).dispatch("click");
    await tick();
    attr(root, "id", "p-pl-live-switch").dispatch("click");
    const modal2 = attr(dom.body, "data-pilot-modal", "confirm-live");
    assert.ok(modal2);
    modal2.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Aktivovať živý pilot")).dispatch("click");
    await tick();
    assert.deepEqual(configCalls.at(-1), { live_enabled: true });
    assert.equal(pilot.isLive(), true);

    // 4. LIVE: both policy buttons are disabled and programmatic click sends 0 POSTs
    const callsBeforeLivePolicyClick = configCalls.length;
    const optV1Live = attr(root, "data-pilot-policy-option", PILOT_POLICY_LEGACY_V1);
    const optV2Live = attr(root, "data-pilot-policy-option", PILOT_POLICY_V2);
    assert.notEqual(optV1Live.getAttribute("disabled"), null);
    assert.notEqual(optV2Live.getAttribute("disabled"), null);
    optV1Live.dispatch("click");
    await tick();
    assert.equal(configCalls.length, callsBeforeLivePolicyClick);
    assert.match(root.textContent, /len pri vypnutom LIVE/);

    // Turn LIVE off -> policy buttons unlock again
    attr(root, "id", "p-pl-live-switch").dispatch("click");
    await tick();
    assert.equal(pilot.isLive(), false);
    assert.equal(attr(root, "data-pilot-policy-option", PILOT_POLICY_LEGACY_V1).getAttribute("disabled"), null);

    // 5. Contradictory responses & 409 conflict fail safely without echoing server details
    configMode = "contradict_mode";
    attr(root, "data-pilot-policy-option", PILOT_POLICY_LEGACY_V1).dispatch("click");
    await tick();
    assert.match(root.textContent, /Výsledok zmeny nie je overený/);
    // Refresh restores the real server status (OFF) before testing the next mismatch
    await pilot.refreshStatus();
    assert.equal(pilot.isLive(), false);

    configMode = "contradict_policy";
    attr(root, "data-pilot-policy-option", PILOT_POLICY_LEGACY_V1).dispatch("click");
    await tick();
    assert.match(root.textContent, /Výsledok zmeny nie je overený/);

    configMode = "conflict_409";
    attr(root, "data-pilot-policy-option", PILOT_POLICY_LEGACY_V1).dispatch("click");
    await tick();
    assert.match(root.textContent, /LIVE musí byť vypnutý a automat voľný/);
    assert.doesNotMatch(root.textContent, /SECRET_SERVER_DETAIL/);

    // 6. E-STOP race guard: slow policy switch MUST NOT overwrite emergency stop
    configMode = "slow_policy";
    attr(root, "data-pilot-policy-option", PILOT_POLICY_LEGACY_V1).dispatch("click");
    assert.ok(resolveSlowPolicy);
    attr(root, "data-pilot-action", "emergency-stop").dispatch("click");
    await tick();
    assert.equal(pilot.getStatus().mode.code, "halted");
    resolveSlowPolicy(jsonResponse(200, {
      ok: true,
      status: { ...currentStatus, pilot_policy: PILOT_POLICY_LEGACY_V1, mode: "live", live_enabled: true },
    }));
    await tick();
    assert.equal(pilot.getStatus().mode.code, "halted");
    assert.equal(pilot.isLive(), false);
    pilot.wipe();
  }));

  it("caps LIVE limit edits to pilot_policy/v2 ceilings and refuses to POST values above them", withDomAndBlobMocks(async (dom) => {
    const policyPosts = [];
    const baseLivePolicy = {
      min_roi_bp: 100,
      global_eur: 1000,
      books: {
        FortunaSK: { enabled: true, daily: 3, max_eur: 25, exposure_eur: 1000 },
        NikeSK: { enabled: true, daily: 3, max_eur: 25, exposure_eur: 1000 },
      },
    };
    const root = dom.document.createElement("section");
    const pilot = createPilotController({
      getAuthKey: () => VALID_KEY,
      fetchFn: async (url, init = {}) => {
        if (url === "/api/pilot/status") {
          return jsonResponse(200, {
            ...makeStatusPayload({ nike: { status: "logged_in", logged_in: true } }),
            pilot_policy: PILOT_POLICY_V2,
            sk_books: ["FortunaSK", "NikeSK"],
            live_books: ["FortunaSK", "NikeSK"],
            enabled_books: ["FortunaSK", "NikeSK"],
            live_policy: baseLivePolicy,
            pilot_tickets_today: { FortunaSK: 2, NikeSK: 0 },
          });
        }
        if (url === "/api/pilot/live-policy" && init.method === "POST") {
          policyPosts.push(JSON.parse(init.body));
          return jsonResponse(200, { ok: true });
        }
        return jsonResponse(200, { items: [] });
      },
      onChange: () => {
        const sec = pilot.renderSection();
        if (sec) { root.childNodes = []; root.appendChild(sec); }
      },
    });
    await pilot.load({ includeAudits: false });

    const policySec = attr(root, "data-policy", "live");
    assert.ok(policySec);
    assert.doesNotMatch(policySec.textContent, /Týždeň 1|Týždeň 4/);
    assert.match(attr(policySec, "data-policy-book", "FortunaSK").textContent, /Dnes: 2 \/ 3/);
    assert.match(attr(policySec, "data-policy-book", "NikeSK").textContent, /Dnes: 0 \/ 3/);
    assert.notEqual(attr(root, "id", "p-pl-active-hours").getAttribute("disabled"), null);

    const numberInputs = policySec.findAll((e) => e.tagName === "INPUT" && e.attrs.type === "number");
    assert.deepEqual(
      numberInputs.map((i) => [i.attrs.min, i.attrs.max]),
      [
        ["1", "100"],     // Min. ROI %
        ["0", "1000"],    // Celková expozícia €
        ["1", "3"],       // FortunaSK Denne
        ["2", "25"],      // FortunaSK Spolu €
        ["0", "1000"],    // FortunaSK Expozícia €
        ["1", "3"],       // NikeSK Denne
        ["2", "25"],      // NikeSK Spolu €
        ["0", "1000"],    // NikeSK Expozícia €
      ],
    );

    const form = policySec.find((e) => e.tagName === "FORM");
    const submitForm = () => form.dispatch("submit", { preventDefault() {} });

    // Exceeding daily cap (4 > 3) MUST NOT POST
    numberInputs[2].dispatch("input", { target: { valueAsNumber: 4 } });
    submitForm();
    await tick();
    assert.equal(policyPosts.length, 0);
    assert.match(attr(root, "data-policy", "live").textContent, /stropy politiky v2/);

    // Exceeding total stake cap (26 > 25) MUST NOT POST
    numberInputs[2].dispatch("input", { target: { valueAsNumber: 3 } });
    numberInputs[3].dispatch("input", { target: { valueAsNumber: 26 } });
    submitForm();
    await tick();
    assert.equal(policyPosts.length, 0);

    // Exceeding daily global cap (1001 > 1000) MUST NOT POST
    numberInputs[3].dispatch("input", { target: { valueAsNumber: 25 } });
    numberInputs[1].dispatch("input", { target: { valueAsNumber: 1001 } });
    submitForm();
    await tick();
    assert.equal(policyPosts.length, 0);
    pilot.wipe();
  }));
});
import { readFileSync } from "node:fs";

describe("deriveAutomationNotice — skutočná pripravenosť automatiky (fail-closed)", () => {
  const baseAutomation = {
    dispatcher_running: false, search_running: false, exec_available: false, broker_halted: false,
    ready: false, state: "off", reason: "mode_off", label_sk: "Automatika vypnutá",
  };
  const statusWith = (overrides = {}, automation = {}) => ({
    mode: "off", halted: false, dry_run: false, live_enabled: false,
    automation: { ...baseAutomation, ...automation },
    ...overrides,
  });

  it("chýbajúci blok automation hlási neoverený stav (fail closed)", () => {
    for (const bad of [null, undefined, {}, { mode: "dry_run", dry_run: true }, { automation: "x" }, { automation: [] }]) {
      const n = deriveAutomationNotice(bad);
      assert.equal(n.code, "unknown");
      assert.equal(n.tone, "warn");
      assert.match(n.textSk, /nie je overený/);
      assert.doesNotMatch(n.textSk, /beží|pripravený/);
    }
  });

  it("HALT má prednosť a nikdy neukáže úspešný beh", () => {
    const n = deriveAutomationNotice(statusWith(
      { mode: "halted", halted: true },
      { state: "halted", reason: "halted", ready: true, dispatcher_running: true, search_running: true, exec_available: true },
    ));
    assert.equal(n.code, "halted");
    assert.equal(n.tone, "bad");
    assert.match(n.textSk, /zastavená chybou/);
    assert.doesNotMatch(n.textSk, /pripravený|beží/);
  });

  it("vypnutý režim bez uloženého dry_run", () => {
    const n = deriveAutomationNotice(statusWith());
    assert.equal(n.code, "off");
    assert.equal(n.tone, "dim");
    assert.equal(n.textSk, "Automatika je vypnutá.");
  });

  it("uložený DRY-RUN bez bežiaceho dispatchera nie je pripravená automatika", () => {
    const n = deriveAutomationNotice(statusWith(
      { mode: "dry_run", dry_run: true },
      { state: "saved_not_running", reason: "dispatcher_not_running" },
    ));
    assert.equal(n.code, "saved_not_running");
    assert.equal(n.tone, "warn");
    assert.equal(n.textSk, "DRY-RUN je iba uložený — automatika nebeží.");
  });

  it("nedostupný exec alebo nebežiaci dispatcher nikdy nie je úspešný beh", () => {
    for (const automation of [
      { state: "saved_not_running", reason: "exec_unavailable", dispatcher_running: true, search_running: true, exec_available: false },
      { state: "saved_not_running", reason: "dispatcher_not_running", dispatcher_running: false, search_running: true, exec_available: true },
    ]) {
      const n = deriveAutomationNotice(statusWith({ mode: "dry_run", dry_run: true }, automation));
      assert.equal(n.code, "saved_not_running");
      assert.doesNotMatch(n.textSk, /pripravený|automatika beží/);
      assert.match(n.textSk, /nebeží/);
    }
  });

  it("dispatcher_not_running má prednosť pred connecting pri broker_halted=true", () => {
    const n = deriveAutomationNotice(statusWith(
      { mode: "dry_run", dry_run: true },
      { state: "connecting", reason: "broker_sync_pending", dispatcher_running: false, search_running: true, exec_available: true, broker_halted: true },
    ));
    assert.equal(n.code, "saved_not_running");
    assert.equal(n.tone, "warn");
    assert.equal(n.textSk, "DRY-RUN je iba uložený — automatika nebeží.");
    assert.doesNotMatch(n.textSk, /Čaká sa na pripojenie|pripravený/);
  });

  it("broker štartuje s halted=True: dočasné čakanie na pripojenie, nie HALT", () => {
    const n = deriveAutomationNotice(statusWith(
      { mode: "dry_run", dry_run: true },
      { state: "connecting", reason: "broker_sync_pending", dispatcher_running: true, search_running: true, exec_available: true, broker_halted: true },
    ));
    assert.equal(n.code, "connecting");
    assert.equal(n.tone, "warn");
    assert.equal(n.textSk, "Čaká sa na pripojenie exekúcie…");
    assert.doesNotMatch(n.textSk, /zastaven|HALT|nebeží|pripravený/);
  });

  it("connecting sa neaktivuje pri vypnutom režime ani pri nedostupnom exec", () => {
    const offMode = deriveAutomationNotice(statusWith(
      { mode: "off" },
      { state: "connecting", dispatcher_running: true, search_running: true, exec_available: true, broker_halted: true },
    ));
    assert.equal(offMode.code, "off");
    const noExec = deriveAutomationNotice(statusWith(
      { mode: "dry_run", dry_run: true },
      { state: "connecting", dispatcher_running: true, search_running: true, exec_available: false, broker_halted: true },
    ));
    assert.equal(noExec.code, "saved_not_running");
    assert.match(noExec.textSk, /nebeží/);
  });

  it("zastavené alebo chýbajúce vyhľadávanie blokuje ready aj connecting a po obnove prejde", () => {
    for (const automation of [
      { state: "ready", reason: null, ready: true, dispatcher_running: true, search_running: false, exec_available: true, broker_halted: false },
      { state: "ready", reason: null, ready: true, dispatcher_running: true, exec_available: true, broker_halted: false },
      { state: "connecting", reason: "broker_sync_pending", ready: false, dispatcher_running: true, search_running: false, exec_available: true, broker_halted: true },
    ]) {
      const n = deriveAutomationNotice(statusWith({ mode: "dry_run", dry_run: true }, automation));
      assert.equal(n.code, "saved_not_running");
      assert.equal(n.tone, "warn");
      assert.match(n.textSk, /vyhľadávanie/i);
      assert.doesNotMatch(n.textSk, /pripravený|Čaká sa/);
    }
    const recovered = deriveAutomationNotice(statusWith(
      { mode: "dry_run", dry_run: true },
      { state: "ready", reason: null, ready: true, dispatcher_running: true, search_running: true, exec_available: true, broker_halted: false },
    ));
    assert.equal(recovered.code, "ready");
    assert.equal(recovered.tone, "ok");
  });

  it("browser_close_unconfirmed blokuje ready/connecting, zobrazí sa vo warm_pool a po potvrdení sa obnoví", () => {
    const baseReady = {
      state: "ready", reason: null, ready: true,
      dispatcher_running: true, search_running: true, exec_available: true, broker_halted: false,
    };
    const cases = [
      statusWith({ mode: "dry_run", dry_run: true }, { ...baseReady, state: "saved_not_running", ready: false, reason: "browser_close_unconfirmed" }),
      statusWith({ mode: "dry_run", dry_run: true, warm_pool: { state: "degraded", reason: "browser_close_unconfirmed", browsers: {} } }, baseReady),
      statusWith({
        mode: "dry_run",
        dry_run: true,
        warm_pool: { state: "ready", reason: "mode_dry_run", browsers: { NikeSK: { state: "error", last_error: "browser_close_unconfirmed" } } },
      }, baseReady),
      statusWith({
        mode: "dry_run",
        dry_run: true,
        warm_pool: { state: "degraded", reason: "browser_close_unconfirmed", browsers: {} },
      }, { ...baseReady, state: "connecting", ready: false, broker_halted: true }),
    ];
    for (const payload of cases) {
      const n = deriveAutomationNotice(payload);
      assert.equal(n.code, "saved_not_running");
      assert.equal(n.tone, "warn");
      assert.match(n.textSk, /ukončenie prehliadača nie je potvrdené/i);
      assert.doesNotMatch(n.textSk, /pripravený|Čaká sa/);
    }
    const wp = normalizeWarmPoolStatus({ state: "degraded", reason: "browser_close_unconfirmed", browsers: {} });
    const disp = deriveWarmPoolDisplay(wp);
    assert.equal(disp.tone, "bad");
    assert.equal(wp.reasonLabelSk, "Ukončenie prehliadača nie je potvrdené");

    const recovered = deriveAutomationNotice(statusWith(
      { mode: "dry_run", dry_run: true, warm_pool: { state: "off", reason: "mode_dry_run", browsers: {} } },
      baseReady,
    ));
    assert.equal(recovered.code, "ready");
    assert.equal(recovered.tone, "ok");
  });

  it("cpu_psi_guard a mem_guard blokujú ready a po obnove prejdú", () => {
    const baseReady = {
      state: "ready", reason: null, ready: true,
      dispatcher_running: true, search_running: true, exec_available: true, broker_halted: false,
    };
    for (const [guard, pattern] of [["cpu_psi_guard", /CPU/i], ["mem_guard", /RAM/i]]) {
      const fromAuto = deriveAutomationNotice(statusWith(
        { mode: "dry_run", dry_run: true },
        { ...baseReady, state: "saved_not_running", ready: false, reason: guard },
      ));
      const fromPool = deriveAutomationNotice(statusWith(
        { mode: "dry_run", dry_run: true, warm_pool: { state: "degraded", reason: guard, browsers: {} } },
        baseReady,
      ));
      for (const n of [fromAuto, fromPool]) {
        assert.equal(n.code, "saved_not_running");
        assert.equal(n.tone, "warn");
        assert.match(n.textSk, pattern);
        assert.doesNotMatch(n.textSk, /pripravený/);
      }
    }
    const recovered = deriveAutomationNotice(statusWith(
      { mode: "dry_run", dry_run: true, warm_pool: { state: "ready", reason: "mode_dry_run", browsers: {} } },
      baseReady,
    ));
    assert.equal(recovered.code, "ready");
    assert.equal(recovered.tone, "ok");
  });

  it("skutočný pilot HALT má prednosť pred broker connecting", () => {
    const n = deriveAutomationNotice(statusWith(
      { mode: "dry_run", dry_run: true, halted: true },
      { state: "connecting", dispatcher_running: true, search_running: true, exec_available: true, broker_halted: true },
    ));
    assert.equal(n.code, "halted");
    assert.equal(n.tone, "bad");
  });

  it("pripravený DRY-RUN iba pri plnej zhode; klamný backend sa neprejaví ako úspech", () => {
    const readyAutomation = {
      state: "ready", reason: null, ready: true,
      dispatcher_running: true, search_running: true, exec_available: true, broker_halted: false,
    };
    const n = deriveAutomationNotice(statusWith({ mode: "dry_run", dry_run: true }, readyAutomation));
    assert.equal(n.code, "ready");
    assert.equal(n.tone, "ok");
    assert.equal(n.textSk, "DRY-RUN pripravený — automatika beží.");
    for (const lie of [
      { ...readyAutomation, dispatcher_running: false },
      { ...readyAutomation, search_running: false },
      { ...readyAutomation, exec_available: false },
      { ...readyAutomation, ready: false },
      { ...readyAutomation, state: "saved_not_running" },
      { ...readyAutomation, broker_halted: true }, // broker čaká na sync → connecting, nie ready
    ]) {
      const lying = deriveAutomationNotice(statusWith({ mode: "dry_run", dry_run: true }, lie));
      assert.notEqual(lying.code, "ready");
      assert.doesNotMatch(lying.textSk, /pripravený — automatika beží/);
    }
    const inconsistent = deriveAutomationNotice(statusWith({ mode: "off", dry_run: true }, readyAutomation));
    assert.notEqual(inconsistent.code, "ready");
  });

  it("LIVE sa nikdy neukáže ako úspešný beh pri blokádach", () => {
    const saved = deriveAutomationNotice(statusWith(
      { mode: "live", live_enabled: true },
      { state: "saved_not_running", reason: "live_blocked", dispatcher_running: true, search_running: true, exec_available: true },
    ));
    assert.equal(saved.code, "saved_not_running");
    assert.equal(saved.textSk, "LIVE je iba uložený — automatika nebeží.");
    const ready = deriveAutomationNotice(statusWith(
      { mode: "live", live_enabled: true },
      { state: "ready", reason: null, ready: true, dispatcher_running: true, search_running: true, exec_available: true },
    ));
    assert.equal(ready.code, "ready");
    assert.equal(ready.textSk, "LIVE pripravený — automatika beží.");
  });

  it("výstup neechuje ľubovoľné reťazce zo statusu (žiadne logy/citlivé dáta)", () => {
    const n = deriveAutomationNotice(statusWith(
      { mode: "dry_run", dry_run: true, halted_reason: "SEKRET-token-123" },
      { state: "saved_not_running", reason: "dispatcher_not_running", label_sk: "SEKRET-label" },
    ));
    assert.doesNotMatch(n.textSk, /SEKRET/);
    assert.equal(n.textSk, "DRY-RUN je iba uložený — automatika nebeží.");
  });

  it("normalizePilotStatus prenáša automation notice do modelu", () => {
    const st = normalizePilotStatus(statusWith(
      { mode: "dry_run", dry_run: true },
      { state: "saved_not_running", reason: "dispatcher_not_running" },
    ));
    assert.equal(st.automation.code, "saved_not_running");
    assert.match(st.automation.textSk, /iba uložený/);
    const connecting = normalizePilotStatus(statusWith(
      { mode: "dry_run", dry_run: true },
      { state: "connecting", reason: "broker_sync_pending", dispatcher_running: true, search_running: true, exec_available: true, broker_halted: true },
    ));
    assert.equal(connecting.automation.code, "connecting");
  });

  it("deriveConfigFeedback a DOM prepínač DRY-RUN nedávajú zelené potvrdenie bez ready automatiky", withDomAndBlobMocks(async () => {
    const drySaved = (automation, warm_pool = undefined) => normalizePilotStatus(statusWith(
      { mode: "dry_run", dry_run: true, ...(warm_pool ? { warm_pool } : {}) },
      automation,
    ));
    const okMsg = "Testovací režim (DRY-RUN) zapnutý — 0 € riziko, zastaví sa 1 mm pred podaním.";
    for (const [automation, warmPool] of [
      [{ state: "saved_not_running", reason: "dispatcher_not_running", dispatcher_running: false, search_running: true, exec_available: true }, undefined],
      [{ state: "saved_not_running", reason: "search_stopped", dispatcher_running: true, search_running: false, exec_available: true }, undefined],
      [{ state: "saved_not_running", reason: "browser_close_unconfirmed", dispatcher_running: true, search_running: true, exec_available: true }, { state: "degraded", reason: "browser_close_unconfirmed", browsers: {} }],
      [{ state: "saved_not_running", reason: "cpu_psi_guard", dispatcher_running: true, search_running: true, exec_available: true }, undefined],
      [{ state: "saved_not_running", reason: "mem_guard", dispatcher_running: true, search_running: true, exec_available: true }, undefined],
      [{ state: "connecting", reason: "broker_sync_pending", dispatcher_running: true, search_running: true, exec_available: true, broker_halted: true }, undefined],
      [null, undefined],
    ]) {
      const st = automation === null
        ? normalizePilotStatus({ mode: "dry_run", dry_run: true, live_enabled: false, halted: false })
        : drySaved(automation, warmPool);
      const fb = deriveConfigFeedback({ dry_run: true, live_enabled: false }, okMsg, st, null);
      assert.equal(fb.tone, "warn");
      assert.doesNotMatch(fb.text, /zapnutý/i);
    }

    const readySt = drySaved(
      { state: "ready", reason: null, ready: true, dispatcher_running: true, search_running: true, exec_available: true, broker_halted: false },
      { state: "ready", reason: "mode_dry_run", browsers: {} },
    );
    const fbOk = deriveConfigFeedback({ dry_run: true, live_enabled: false }, okMsg, readySt, null);
    assert.equal(fbOk.tone, "ok");
    assert.equal(fbOk.text, okMsg);

    const fbOff = deriveConfigFeedback(
      { dry_run: false },
      "Testovací režim (DRY-RUN) bol vypnutý.",
      normalizePilotStatus(statusWith()),
      null,
    );
    assert.equal(fbOff.tone, "ok");

    const liveBlocked = normalizePilotStatus(statusWith(
      { mode: "live", live_enabled: true },
      { state: "saved_not_running", reason: "dispatcher_not_running", dispatcher_running: false, search_running: true, exec_available: true },
    ));
    const fbLive = deriveConfigFeedback({ live_enabled: true }, "Živý mikro-pilot je AKTÍVNY.", liveBlocked, null);
    assert.equal(fbLive.tone, "warn");
    assert.doesNotMatch(fbLive.text, /AKTÍVNY/);

    // DOM click: DRY-RUN saved without dispatcher must render warn banner, never green "zapnutý".
    let reply = makeStatusPayload({ mode: "off", dry_run: false, live_enabled: false, master_env_live_allowed: false });
    const pilot = createPilotController({
      getAuthKey: () => VALID_KEY,
      fetchFn: async (_url, init) => {
        if (init?.method === "POST") {
          reply = {
            ...makeStatusPayload({ mode: "dry_run", dry_run: true, live_enabled: false, master_env_live_allowed: false }),
            automation: {
              state: "saved_not_running", reason: "dispatcher_not_running", ready: false,
              dispatcher_running: false, search_running: true, exec_available: true, broker_halted: false,
            },
          };
          return jsonResponse(200, { ok: true, status: reply });
        }
        return jsonResponse(200, reply);
      },
    });
    await pilot.refreshStatus();
    pilot.renderSection().find((e) => e.attrs.id === "p-pl-dryrun-switch").dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    const sec = pilot.renderSection();
    const fbBanner = sec.find((e) => String(e.className || "").includes("p-pl-feedback"));
    assert.ok(fbBanner, "feedback banner must render");
    assert.match(fbBanner.className, /\bwarn\b/);
    assert.doesNotMatch(fbBanner.className, /\bok\b/);
    assert.match(fbBanner.textContent, /DRY-RUN je iba uložený/);
    assert.doesNotMatch(fbBanner.textContent, /zapnutý/i);
    pilot.wipe();
  }));
});

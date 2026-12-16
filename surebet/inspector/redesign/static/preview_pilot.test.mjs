// node --test surebet/inspector/redesign/static/preview_pilot.test.mjs
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  PILOT_BOOKS,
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
  derivePilotMode,
  normalizeSessionEntry,
  normalizePilotStatus,
  evaluateLiveToggleGate,
  buildLiveConfirmSummary,
  normalizeAuditSummary,
  normalizeTimelineStep,
  createPilotController,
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
    assert.equal(isSafeAttemptId("../etc"), false);
    assert.equal(isSafeAttemptId("a/b"), false);
    assert.equal(isSafeAttemptId(""), false);

    assert.equal(isSafeScreenshotFilename("0001_click_selection_marked.png"), true);
    assert.equal(isSafeScreenshotFilename("0001_dom.html"), false);
    assert.equal(isSafeScreenshotFilename("../secret.png"), false);
    assert.equal(isSafeScreenshotFilename("dir/0001.png"), false);

    assert.equal(
      validateScreenshotUrl("/api/pilot/audits/att_1/screenshot/0001_before.png"),
      "/api/pilot/audits/att_1/screenshot/0001_before.png",
    );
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
    assert.equal(resolveVncInfo(null).url, DEFAULT_VNC_URL);
  });

  it("normalizes canonical slugs, click coordinates ({x,y} & [x,y]), and odds drift", () => {
    assert.deepEqual([...PILOT_BOOKS], ["FortunaSK", "NikeSK"]);
    assert.equal(normalizeBookmakerSlug("FortunaSK"), "FortunaSK");
    assert.equal(normalizeBookmakerSlug("NikeSK"), "NikeSK");
    assert.equal(normalizeBookmakerSlug("fortuna"), "FortunaSK");
    assert.equal(normalizeBookmakerSlug("nike"), "NikeSK");
    assert.equal(normalizeBookmakerSlug("TipsportSK"), null);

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
      if (url.startsWith("/api/pilot/audits?") && method === "GET") {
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
    const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, metaFetchFn: mockMetaFetch, idleMs: 60_000 });
    await ctrl.mount(root, "tracker");
    const unlockRes = await ctrl.unlockWithKey(VALID_KEY);
    assert.equal(unlockRes.ok, true);

    const pilotSection = root.find((e) => e.attrs.id === "p-bt-pilot-section");
    assert.ok(pilotSection, "Pilot section must render when unlocked and pilot_available is true");
    assert.match(pilotSection.textContent, /Automat \(Fortuna × Niké\)/);
    assert.match(pilotSection.textContent, /VYPNUTÝ/);
    assert.match(pilotSection.textContent, /Dnes: 1 \/ 3 arbitráží/);
    assert.match(pilotSection.textContent, /Max vklad: 15 €/);
    assert.match(pilotSection.textContent, /425,00 €/);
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
    assert.match(root.textContent, /310,00 €/);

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
    assert.match(root.find((e) => e.attrs.id === "p-pl-unverified-tip").textContent, /INCOMPATIBLE/);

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
      if (url.startsWith("/api/pilot/audits?")) {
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
    const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, pilotAvailable: true, idleMs: 60_000 });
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

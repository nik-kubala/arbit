// node --test surebet/inspector/redesign/static/preview_bt.test.mjs
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  STATEMENT_MAX_BYTES,
  formatMinor,
  fmtPct,
  normalizeUnlockKey,
  deriveBackupStatus,
  deriveReadinessSummary,
  deriveDailySummary,
  formatAttributionPnl,
  validateStatementFile,
  buildStatementConfirmPayload,
  createBetTrackerV2Controller,
} from "./preview_bt.js";

const VALID_KEY = "a1b2c3d4".repeat(8); // 64 hex chars
const VALID_KEY_UPPER = VALID_KEY.toUpperCase();
const SAMPLE_UUID = "11111111-2222-4333-8444-555555555555";

function jsonResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() { return body; },
  };
}

describe("formatMinor", () => {
  it("formats positive, negative, zero, and grouped EUR minor units exactly", () => {
    assert.equal(formatMinor(1234), "12,34 €");
    assert.equal(formatMinor(-550), "-5,50 €");
    assert.equal(formatMinor(0), "0,00 €");
    assert.equal(formatMinor(-0), "0,00 €");
    assert.equal(formatMinor(5), "0,05 €");
    assert.equal(formatMinor(123456), "1 234,56 €");
    assert.equal(formatMinor(-1234567), "-12 345,67 €");
    assert.equal(formatMinor(1234, 2, "EUR", { sign: true }), "+12,34 €");
    assert.equal(formatMinor(0, 2, "EUR", { sign: true }), "0,00 €");
  });

  it("handles custom scales, currencies, and invalid/missing values", () => {
    assert.equal(formatMinor(1000, 0, "CZK"), "1 000 Kč");
    assert.equal(formatMinor(12345, 3, "USD"), "12,345 $");
    assert.equal(formatMinor(500, 2, "PLN"), "5,00 PLN");
    assert.equal(formatMinor(null), "–");
    assert.equal(formatMinor(undefined), "–");
    assert.equal(formatMinor(NaN), "–");
    assert.equal(formatMinor(12.34), "–");
    assert.equal(formatMinor(true), "–");
  });
});

describe("normalizeUnlockKey", () => {
  it("trims whitespace and lowercases valid 64-hex keys", () => {
    const res = normalizeUnlockKey(`  ${VALID_KEY_UPPER}\n\t `);
    assert.deepEqual(res, { ok: true, key: VALID_KEY, error: null });
  });

  it("rejects empty, short, long, non-hex, and non-string keys", () => {
    for (const bad of ["", "   ", "abc", VALID_KEY.slice(0, 63), VALID_KEY + "0", "g".repeat(64), null, undefined, 123]) {
      const res = normalizeUnlockKey(bad);
      assert.equal(res.ok, false);
      assert.equal(res.key, null);
      assert.equal(typeof res.error, "string");
      assert.ok(res.error.length > 0);
    }
  });
});

describe("deriveBackupStatus", () => {
  it("covers MANUAL_BACKUP_VERIFIED, MANUAL_FACTS_ONLY, STOPPED, and RESTORE_PENDING", () => {
    const verified = deriveBackupStatus(
      {
        mode_label: "MANUAL_BACKUP_VERIFIED",
        stopped: false,
        restore_pending: false,
        new_exposure_allowed: true,
        backup: { verified: true, latest_filename: "book-20261215.db", last_seq: 42, age_seconds: 120, sha256_prefix: "abcdef12" },
      },
      { backup_verified: true, stopped: false },
      null,
    );
    assert.equal(verified.modeLabel, "MANUAL_BACKUP_VERIFIED");
    assert.equal(verified.tone, "ok");
    assert.equal(verified.labelSk, "Záloha overená");
    assert.equal(verified.newExposureAllowed, true);
    assert.match(verified.detail, /book-20261215\.db/);

    const factsOnly = deriveBackupStatus(
      { mode_label: "MANUAL_FACTS_ONLY", stopped: false, restore_pending: false, new_exposure_allowed: false, backup: { verified: false } },
      null,
      null,
    );
    assert.equal(factsOnly.modeLabel, "MANUAL_FACTS_ONLY");
    assert.equal(factsOnly.tone, "warn");
    assert.equal(factsOnly.labelSk, "Iba evidencia");
    assert.equal(factsOnly.newExposureAllowed, false);

    const stopped = deriveBackupStatus(
      { mode_label: "STOPPED", stopped: true, restore_pending: false, new_exposure_allowed: false },
      { stopped: true },
      null,
    );
    assert.equal(stopped.modeLabel, "STOPPED");
    assert.equal(stopped.tone, "bad");
    assert.equal(stopped.labelSk, "Pozastavené");
    assert.equal(stopped.newExposureAllowed, false);

    const restore = deriveBackupStatus(
      { mode_label: "RESTORE_PENDING", stopped: false, restore_pending: true, new_exposure_allowed: false },
      null,
      null,
    );
    assert.equal(restore.modeLabel, "RESTORE_PENDING");
    assert.equal(restore.tone, "bad");
    assert.equal(restore.labelSk, "Čaká na obnovu");
    assert.equal(restore.newExposureAllowed, false);
  });

  it("falls back cleanly to overview/daily flags when readiness is absent", () => {
    const okFallback = deriveBackupStatus(null, { backup_verified: true, stopped: false, restore_pending: false }, null);
    assert.equal(okFallback.modeLabel, "MANUAL_BACKUP_VERIFIED");
    assert.equal(okFallback.tone, "ok");
    assert.equal(okFallback.newExposureAllowed, true);

    const warnFallback = deriveBackupStatus(null, null, { backup_verified: false, stopped: false });
    assert.equal(warnFallback.modeLabel, "MANUAL_FACTS_ONLY");
    assert.equal(warnFallback.tone, "warn");
    assert.equal(warnFallback.newExposureAllowed, false);
  });
});

describe("deriveReadinessSummary", () => {
  it("reports ready when exposure is allowed and all checks pass", () => {
    const rd = deriveReadinessSummary({
      stopped: false,
      restore_pending: false,
      new_exposure_allowed: true,
      checks: [{ id: "backup", ok: true, severity: "ok", title: "Záloha", detail: "OK" }],
      remediation_steps: [],
    });
    assert.equal(rd.ok, true);
    assert.equal(rd.tone, "ok");
    assert.equal(rd.blockersCount, 0);
    assert.equal(rd.checks.length, 1);
    assert.equal(rd.remediationSteps.length, 0);
  });

  it("reports warnings and critical blockers accurately with remediation steps", () => {
    const warnRd = deriveReadinessSummary({
      stopped: false,
      restore_pending: false,
      new_exposure_allowed: true,
      checks: [
        { id: "backup", ok: true, severity: "ok", title: "Záloha" },
        { id: "fresh", ok: false, severity: "warn", title: "Výpis starý", remediation: "Nahraj výpis" },
      ],
      remediation_steps: [{ priority: 1, code: "reconcile", title: "Zosúladiť výpis", action_text: "Nahraj CSV" }],
    });
    assert.equal(warnRd.ok, false);
    assert.equal(warnRd.tone, "warn");
    assert.equal(warnRd.blockersCount, 1);
    assert.equal(warnRd.remediationSteps.length, 1);

    const critRd = deriveReadinessSummary({
      stopped: false,
      restore_pending: false,
      new_exposure_allowed: false,
      checks: [{ id: "backup", ok: false, severity: "critical", title: "Záloha chýba" }],
      remediation_steps: [],
    });
    assert.equal(critRd.ok, false);
    assert.equal(critRd.tone, "bad");
    assert.equal(critRd.blockersCount, 1);
  });
});

describe("deriveDailySummary", () => {
  it("extracts EUR metrics and daily limit X / limit + exceeded state", () => {
    const d1 = deriveDailySummary({
      date: "2026-12-16",
      placed_vs_limit: { count: 2, limit: 4, remaining: 2, exceeded: false },
      totals_by_currency: [{
        currency: "EUR",
        scale: 2,
        pnl_minor: 1840,
        turnover_minor: 63000,
        roi_pct: "3.83",
        open_count: 2,
        active_exposure_minor: 35000,
      }],
    });
    assert.equal(d1.date, "2026-12-16");
    assert.equal(d1.pnlMinor, 1840);
    assert.equal(d1.turnoverMinor, 63000);
    assert.equal(d1.roiPct, 3.83);
    assert.equal(d1.openCount, 2);
    assert.equal(d1.activeExposureMinor, 35000);
    assert.equal(d1.placedCount, 2);
    assert.equal(d1.dailyLimit, 4);
    assert.equal(d1.limitRemaining, 2);
    assert.equal(d1.limitExceeded, false);
    assert.equal(d1.limitText, "2 / 4");

    const dExceeded = deriveDailySummary({
      date: "2026-12-16",
      placed_vs_limit: { count: 4, limit: 4, remaining: 0, exceeded: true },
      totals_by_currency: [],
    });
    assert.equal(dExceeded.limitText, "4 / 4");
    assert.equal(dExceeded.limitExceeded, true);
    assert.equal(dExceeded.limitRemaining, 0);

    const dUnset = deriveDailySummary({
      date: "2026-12-16",
      placed_vs_limit: { count: 2, limit: null, remaining: null, exceeded: false },
      totals_by_currency: [],
    });
    assert.equal(dUnset.limitText, "2 / –");
    assert.equal(dUnset.dailyLimit, null);
    assert.equal(dUnset.limitExceeded, false);
  });
});

describe("formatAttributionPnl", () => {
  it("strictly returns Nevyhodnotené for unsettled or null final_pnl_minor (never 0,00 €)", () => {
    assert.equal(formatAttributionPnl({ status: "unsettled", final_pnl_minor: null, scale: 2, currency: "EUR" }), "Nevyhodnotené");
    assert.equal(formatAttributionPnl({ status: "unsettled", final_pnl_minor: 0, scale: 2, currency: "EUR" }), "Nevyhodnotené");
    assert.equal(formatAttributionPnl({ status: "settled", final_pnl_minor: null, scale: 2, currency: "EUR" }), "Nevyhodnotené");
    assert.equal(formatAttributionPnl(null), "Nevyhodnotené");
  });

  it("formats settled final_pnl_minor accurately including zero and negative values", () => {
    assert.equal(formatAttributionPnl({ status: "settled", final_pnl_minor: 310, scale: 2, currency: "EUR" }), "3,10 €");
    assert.equal(formatAttributionPnl({ status: "settled", final_pnl_minor: 0, scale: 2, currency: "EUR" }), "0,00 €");
    assert.equal(formatAttributionPnl({ status: "settled", final_pnl_minor: -166, scale: 2, currency: "EUR" }), "-1,66 €");
  });
});

describe("validateStatementFile", () => {
  it("accepts .csv and .xlsx (case-insensitive) up to exactly 3.5 MiB", () => {
    assert.equal(STATEMENT_MAX_BYTES, 3_670_016);
    assert.equal(validateStatementFile({ name: "fortuna.csv", size: 1024 }).ok, true);
    assert.equal(validateStatementFile({ name: "TIPOS_EXPORT.XLSX", size: STATEMENT_MAX_BYTES }).ok, true);
  });

  it("rejects unsupported extensions, oversized files, and empty files", () => {
    const pdf = validateStatementFile({ name: "vypis.pdf", size: 1024 });
    assert.equal(pdf.ok, false);
    assert.match(pdf.error, /\.csv.*\.xlsx/i);

    const big = validateStatementFile({ name: "vypis.csv", size: STATEMENT_MAX_BYTES + 1 });
    assert.equal(big.ok, false);
    assert.match(big.error, /3,5 MiB/);

    const empty = validateStatementFile({ name: "empty.csv", size: 0 });
    assert.equal(empty.ok, false);

    assert.equal(validateStatementFile(null).ok, false);
  });
});

describe("buildStatementConfirmPayload", () => {
  it("builds exact /api/bettracker/v2/statements/confirm envelope with confirmed: true", () => {
    const payload = buildStatementConfirmPayload({
      requestId: SAMPLE_UUID,
      previewId: "a".repeat(64),
      bookmaker: "Fortuna",
      filename: "fortuna.csv",
      contentBase64: "YQ==",
      account: "acc-fortuna-1",
      currency: "eur",
      sheet: "Sheet1",
      selections: [
        { row_id: "r-1", action: "attach_external_id", ticket_id: "tk-1", note: "  ok  " },
        { row_id: "r-2", action: "flag_review", ticket_id: "tk-2" },
        { row_id: "r-3", action: "acknowledge_match", ticket_id: "tk-3" },
        { row_id: "r-4", action: "ignore", ticket_id: "tk-ignored" },
      ],
    });
    assert.deepEqual(payload, {
      request_id: SAMPLE_UUID,
      confirmed: true,
      preview_id: "a".repeat(64),
      bookmaker: "fortuna",
      filename: "fortuna.csv",
      content_base64: "YQ==",
      account: "acc-fortuna-1",
      currency: "EUR",
      sheet: "Sheet1",
      selections: [
        { row_id: "r-1", action: "attach_external_id", ticket_id: "tk-1", note: "ok" },
        { row_id: "r-2", action: "flag_review", ticket_id: "tk-2" },
        { row_id: "r-3", action: "acknowledge_match", ticket_id: "tk-3" },
        { row_id: "r-4", action: "ignore" },
      ],
    });
  });

  it("rejects invalid actions and malformed requestId", () => {
    assert.throws(() => buildStatementConfirmPayload({
      requestId: SAMPLE_UUID,
      previewId: "prev-1",
      bookmaker: "fortuna",
      filename: "f.csv",
      contentBase64: "YQ==",
      selections: [{ row_id: "r-1", action: "auto_place_bet" }],
    }), /Nepovolená akcia/);

    assert.throws(() => buildStatementConfirmPayload({
      requestId: "not-a-uuid",
      previewId: "prev-1",
      bookmaker: "fortuna",
      filename: "f.csv",
      contentBase64: "YQ==",
      selections: [],
    }), /request_id/);
  });
});

describe("createBetTrackerV2Controller security, unlock, 403/lock wipe & privacy", () => {
  it("stays locked on mount, unlocks with Bearer header, and wipes completely on lock()", async () => {
    const walletEvents = [];
    const requests = [];
    const mockFetch = async (url, init) => {
      requests.push({ url, init });
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, {
          stopped: false,
          backup_verified: true,
          totals_by_currency: [{ currency: "EUR", scale: 2, cash: 209000, held: 5000, available: 204000, capital: 239000 }],
          accounts: [],
        });
      }
      if (url === "/api/bettracker/v2/daily") {
        return jsonResponse(200, {
          date: "2026-12-16",
          placed_vs_limit: { count: 2, limit: 4, remaining: 2, exceeded: false },
          totals_by_currency: [{ currency: "EUR", scale: 2, pnl_minor: 500, turnover_minor: 10000, roi_pct: "5.00", open_count: 1, active_exposure_minor: 5000 }],
        });
      }
      if (url === "/api/bettracker/v2/readiness") {
        return jsonResponse(200, { mode_label: "MANUAL_BACKUP_VERIFIED", new_exposure_allowed: true, checks: [], remediation_steps: [] });
      }
      if (url.startsWith("/api/bettracker/v2/operations")) {
        return jsonResponse(200, { items: [] });
      }
      return jsonResponse(404, { error: "not_found" });
    };

    const ctrl = createBetTrackerV2Controller({
      fetchFn: mockFetch,
      onWalletChange: (w) => walletEvents.push(w),
    });

    await ctrl.mount(null, "tracker");
    assert.equal(ctrl.isUnlocked(), false);
    assert.equal(requests.length, 0);
    assert.deepEqual(walletEvents.at(-1), { locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });

    // Reject invalid key with zero network requests
    const badRes = await ctrl.unlockWithKey("short-key");
    assert.equal(badRes.ok, false);
    assert.equal(ctrl.isUnlocked(), false);
    assert.equal(requests.length, 0);

    // Valid unlock sends exact Bearer header + strict fetch security flags
    const okRes = await ctrl.unlockWithKey(`  ${VALID_KEY_UPPER}  `);
    assert.equal(okRes.ok, true);
    assert.equal(ctrl.isUnlocked(), true);
    assert.ok(requests.length >= 1);
    for (const req of requests) {
      assert.equal(req.init.headers.Authorization, `Bearer ${VALID_KEY}`);
      assert.equal(req.init.cache, "no-store");
      assert.equal(req.init.credentials, "omit");
      assert.equal(req.init.redirect, "error");
    }
    assert.deepEqual(walletEvents.at(-1), {
      locked: false,
      availableMinor: 204000,
      currency: "EUR",
      scale: 2,
      label: "2 040,00 €",
    });

    // Lock wipes state, increments generation, and notifies locked wallet
    const genBeforeLock = ctrl.getGeneration();
    ctrl.lock();
    assert.equal(ctrl.isUnlocked(), false);
    assert.ok(ctrl.getGeneration() > genBeforeLock);
    assert.deepEqual(walletEvents.at(-1), { locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });

    // Re-mounting after lock does NOT restore cached balances or call network
    const reqCountAfterLock = requests.length;
    await ctrl.mount(null, "bt-bankroll");
    assert.equal(ctrl.isUnlocked(), false);
    assert.equal(requests.length, reqCountAfterLock);
    assert.deepEqual(walletEvents.at(-1), { locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });

    ctrl.unmount();
  });

  it("wipes state immediately on HTTP 403 from any v2 endpoint", async () => {
    const walletEvents = [];
    let denyBankroll = false;
    const mockFetch = async (url) => {
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, {
          stopped: false,
          backup_verified: true,
          totals_by_currency: [{ currency: "EUR", scale: 2, available: 50000 }],
          accounts: [],
        });
      }
      if (url === "/api/bettracker/v2/bankroll" && denyBankroll) {
        return jsonResponse(403, { error: "forbidden" });
      }
      return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
    };

    const ctrl = createBetTrackerV2Controller({
      fetchFn: mockFetch,
      onWalletChange: (w) => walletEvents.push(w),
    });

    const unlockRes = await ctrl.unlockWithKey(VALID_KEY);
    assert.equal(unlockRes.ok, true);
    assert.equal(ctrl.isUnlocked(), true);
    const genBefore403 = ctrl.getGeneration();

    denyBankroll = true;
    await ctrl.mount(null, "bt-bankroll");

    assert.equal(ctrl.isUnlocked(), false);
    assert.ok(ctrl.getGeneration() > genBefore403);
    assert.deepEqual(walletEvents.at(-1), { locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });
    ctrl.unmount();
  });

  it("drops stale in-flight responses if locked mid-request", async () => {
    const walletEvents = [];
    let resolveOverview;
    const mockFetch = (url) => {
      if (url === "/api/bettracker/v2/overview") {
        return new Promise((resolve) => { resolveOverview = resolve; });
      }
      return Promise.resolve(jsonResponse(200, {}));
    };

    const ctrl = createBetTrackerV2Controller({
      fetchFn: mockFetch,
      onWalletChange: (w) => walletEvents.push(w),
    });

    const pendingUnlock = ctrl.unlockWithKey(VALID_KEY);
    const genDuringFetch = ctrl.getGeneration();
    ctrl.lock();
    assert.equal(ctrl.isUnlocked(), false);
    assert.ok(ctrl.getGeneration() > genDuringFetch);

    // Resolve stale overview AFTER lock
    resolveOverview(jsonResponse(200, {
      totals_by_currency: [{ currency: "EUR", scale: 2, available: 999900 }],
    }));
    const res = await pendingUnlock;
    assert.equal(res.ok, false);
    assert.equal(ctrl.isUnlocked(), false);
    assert.ok(walletEvents.every((w) => w.locked === true && w.availableMinor === null));
    ctrl.unmount();
  });

  it("auto-locks after idleMs inactivity", async () => {
    const walletEvents = [];
    const mockFetch = async (url) => {
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, { totals_by_currency: [{ currency: "EUR", scale: 2, available: 12000 }] });
      }
      return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
    };

    const ctrl = createBetTrackerV2Controller({
      fetchFn: mockFetch,
      onWalletChange: (w) => walletEvents.push(w),
      idleMs: 25,
    });

    const res = await ctrl.unlockWithKey(VALID_KEY);
    assert.equal(res.ok, true);
    assert.equal(ctrl.isUnlocked(), true);
    const genBeforeIdle = ctrl.getGeneration();

    await new Promise((r) => setTimeout(r, 60));
    assert.equal(ctrl.isUnlocked(), false);
    assert.ok(ctrl.getGeneration() > genBeforeIdle);
    assert.deepEqual(walletEvents.at(-1), { locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });
    ctrl.unmount();
  });

  it("keeps idle auto-lock active after unmount() when switching away from Tab 4", async () => {
    const walletEvents = [];
    const mockFetch = async (url) => {
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, { totals_by_currency: [{ currency: "EUR", scale: 2, available: 45000 }] });
      }
      return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
    };

    const ctrl = createBetTrackerV2Controller({
      fetchFn: mockFetch,
      onWalletChange: (w) => walletEvents.push(w),
      idleMs: 30,
    });

    const res = await ctrl.unlockWithKey(VALID_KEY);
    assert.equal(res.ok, true);
    assert.equal(ctrl.isUnlocked(), true);
    assert.equal(walletEvents.at(-1).locked, false);

    // Simulate switching to Tab 1 (unmounts Tab 4 DOM while unlocked)
    ctrl.unmount();
    assert.equal(ctrl.isUnlocked(), true);

    // Idle timer MUST still fire off-tab and immediately lock RAM + flip #wallet to Zamknuté
    await new Promise((r) => setTimeout(r, 70));
    assert.equal(ctrl.isUnlocked(), false);
    assert.deepEqual(walletEvents.at(-1), { locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });
  });

  it("contains zero browser storage or console logging of secrets", () => {
    const src = readFileSync(new URL("./preview_bt.js", import.meta.url), "utf8");
    assert.doesNotMatch(src, /\blocalStorage\b/);
    assert.doesNotMatch(src, /\bsessionStorage\b/);
    assert.doesNotMatch(src, /\bdocument\.cookie\b/);
    assert.doesNotMatch(src, /\bconsole\./);
  });
});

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
      this.clientWidth = 720;
      this._value = "";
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
  const document = {
    createElement: (tag) => new MiniElement(tag),
    createElementNS: (_ns, tag) => new MiniElement(tag),
    createTextNode: (t) => new MiniText(t),
    addEventListener: (t, fn) => { if (!docListeners.has(t)) docListeners.set(t, new Set()); docListeners.get(t).add(fn); },
    removeEventListener: (t, fn) => docListeners.get(t)?.delete(fn),
  };
  const window = {
    location: { pathname: "/static/preview.html" },
    history: { replaceState() {} },
    addEventListener: (t, fn) => { if (!winListeners.has(t)) winListeners.set(t, new Set()); winListeners.get(t).add(fn); },
    removeEventListener: (t, fn) => winListeners.get(t)?.delete(fn),
    firePageHide: () => { for (const fn of [...(winListeners.get("pagehide") || [])]) fn({}); },
  };
  return { MiniNode, MiniElement, document, window };
}

describe("DOM rendering across all 5 Pro views, statement confirm & privacy wipe", () => {
  it("renders locked screen, unlocks via form clearing password input, renders all 5 views, and wipes DOM on pagehide/lock", async () => {
    const dom = createMiniDom();
    const prevNode = globalThis.Node;
    const prevDoc = globalThis.document;
    const prevWin = globalThis.window;
    globalThis.Node = dom.MiniNode;
    globalThis.document = dom.document;
    globalThis.window = dom.window;

    try {
      const posted = [];
      const walletEvents = [];
      const nowUs = 1_765_800_000_000_000;
      const mockFetch = async (url, init) => {
        if (init.method === "POST") posted.push({ url, body: JSON.parse(init.body) });
        if (url === "/api/bettracker/v2/overview") {
          return jsonResponse(200, {
            stopped: posted.some((p) => p.url.endsWith("/statements/confirm")),
            restore_pending: false,
            backup_verified: true,
            backup_meta: { verified: true, latest_filename: "book-20261216.db", last_seq: 42, age_seconds: 120, sha256_prefix: "abcdef12" },
            accounts: [{ id: "acc-fortuna-1", book: "fortuna", alias: "hlavny", currency: "EUR", scale: 2 }],
            totals_by_currency: [{ currency: "EUR", scale: 2, cash: 209000, held: 5000, available: 204000, capital: 239000 }],
          });
        }
        if (url === "/api/bettracker/v2/daily") {
          return jsonResponse(200, {
            stopped: false, backup_verified: true,
            date: "2026-12-16",
            placed_vs_limit: { count: 4, limit: 4, remaining: 0, exceeded: true },
            totals_by_currency: [{ currency: "EUR", scale: 2, pnl_minor: 1840, turnover_minor: 63000, roi_pct: "3.83", open_count: 2, active_exposure_minor: 35000 }],
          });
        }
        if (url === "/api/bettracker/v2/readiness") {
          return jsonResponse(200, {
            mode_label: "MANUAL_BACKUP_VERIFIED",
            stopped: false,
            restore_pending: false,
            new_exposure_allowed: true,
            backup: { verified: true, latest_filename: "book-20261216.db", last_seq: 42, age_seconds: 120, sha256_prefix: "abcdef12" },
            checks: [{ id: "backup", ok: true, severity: "ok", title: "Overená záloha", detail: "SHA-256 OK" }],
            remediation_steps: [{ priority: 1, code: "reconcile", title: "Zosúladiť výpis", action_text: "Nahraj CSV" }],
          });
        }
        if (url.startsWith("/api/bettracker/v2/operations")) {
          return jsonResponse(200, {
            items: [
              { id: "op-1", state: "closed", snapshot: { home: "Arsenal", away: "Chelsea", sport: "football", canonical_market: "h2h" }, actual_stake_minor: 9200, final_pnl_minor: 310, created_us: nowUs },
              { id: "op-2", state: "all_accepted", snapshot: { home: "Slovan", away: "Sparta", sport: "football", canonical_market: "h2h" }, actual_stake_minor: 5000, created_us: nowUs },
            ],
          });
        }
        if (url === "/api/bettracker/v2/bankroll") {
          return jsonResponse(200, {
            by_currency: [{
              currency: "EUR", scale: 2,
              cash_minor: 209000, held_minor: 5000, available_minor: 204000,
              locked_open_bets_minor: 30000, capital_minor: 239000,
              worst_case_open_exposure_minor: 17000, exposure_bounded: true,
              betting_equity_minor: 39000, peak_betting_equity_minor: 43500,
              current_drawdown_minor: 4500, current_drawdown_pct: "10.34",
              max_drawdown_minor: 6200, max_drawdown_pct: "14.25",
              remaining_loss_budget_day_minor: 22000, remaining_loss_budget_week_minor: 74000,
              equity_curve: [
                { at_us: nowUs - 86400_000_000, seq: 15, betting_equity_minor: 43500, drawdown_minor: 0 },
                { at_us: nowUs, seq: 42, betting_equity_minor: 39000, drawdown_minor: 4500 },
              ],
            }],
            bookmaker_concentration: [
              { book: "fortuna", currency: "EUR", scale: 2, capital_minor: 143000, locked_minor: 18000, available_minor: 120000, share_bps: 5983 },
            ],
          });
        }
        if (url === "/api/bettracker/v2/actions") {
          return jsonResponse(200, {
            counts: { total: 1, critical: 1, high: 0, medium: 0 },
            items: [{
              id: "act-1", category: "unknown_submission", severity: "critical",
              title: "Neisté podanie tiketu", book: "fortuna", op_id: "op-2", ticket_id: "tk-1",
              currency: "EUR", scale: 2, amount_at_risk_minor: 5000, elapsed_wait_seconds: 900, overdue: true,
              exact_next_manual_check: "Over históriu účtu Fortuna ručne.", auto_retry_allowed: false,
            }],
          });
        }
        if (url === "/api/bettracker/v2/attribution") {
          return jsonResponse(200, {
            summary_by_currency: [{
              currency: "EUR", scale: 2, settled_ops_count: 1, unsettled_ops_count: 1,
              detection_expected_profit_minor: 520, plan_expected_profit_minor: 476,
              actual_realized_pnl_minor: 310, total_delta_vs_plan_minor: -166, total_delta_vs_detection_minor: -210,
              buckets: { odds_drift: -60, rounding: -16, fees_deductions: -50, capped_reduced_stake: -40, partial_execution: 0, refund_void: 0, settlement_variance: 0, unexplained_variance: 0 },
            }],
            items: [
              { op_id: "op-1", status: "settled", event_label: "Arsenal – Chelsea", sport: "football", market: "h2h", currency: "EUR", scale: 2, detection_expected_profit_minor: 520, plan_expected_profit_minor: 476, final_pnl_minor: 310, delta_plan_to_actual_minor: -166 },
              { op_id: "op-2", status: "unsettled", event_label: "Slovan – Sparta", sport: "football", market: "h2h", currency: "EUR", scale: 2, detection_expected_profit_minor: 410, plan_expected_profit_minor: 395, final_pnl_minor: null, delta_plan_to_actual_minor: null },
            ],
          });
        }
        if (url === "/api/bettracker/v2/statements/preview") {
          return jsonResponse(200, {
            preview_id: "b".repeat(64),
            bookmaker: "fortuna",
            currency: "EUR",
            scale: 2,
            filename: "fortuna.csv",
            row_count: 2,
            summary: { exact_match: 1, discrepancy: 0, ambiguous: 0, unmatched_statement: 0, balance_only_row: 1 },
            rows: [
              {
                row_id: "r-1", row_number: 1, classification: "exact_match",
                statement: { ticket_id: "FT-1001", stake_minor: 4600 },
                ledger_match: { ticket_id: "tk-1", accepted_minor: 4600, submission: "accepted" },
                allowed_actions: ["attach_external_id", "acknowledge_match", "ignore"],
              },
              {
                row_id: "r-2", row_number: 2, classification: "balance_only_row",
                statement: { balance_minor: 125000 },
                ledger_match: null,
                allowed_actions: ["ignore"],
              },
            ],
          });
        }
        if (url === "/api/bettracker/v2/statements/confirm") {
          return jsonResponse(200, {
            request_id: "ok", duplicate: false, preview_id: "b".repeat(64), last_seq: 43,
            applied: { attached_external_ids: 1, reviews_opened: 0, acknowledged: 0, ignored: 1 },
          });
        }
        return jsonResponse(404, { error: "not_found" });
      };

      const root = dom.document.createElement("section");
      const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, onWalletChange: (w) => walletEvents.push(w) });

      // 1. Locked render exposes zero balances or account names
      await ctrl.mount(root, "tracker");
      assert.match(root.textContent, /BetTracker je zamknutý/);
      assert.doesNotMatch(root.textContent, /2 040,00|2040|hlavny|Arsenal/);

      // 2. Submit unlock form clears password input immediately before network settles
      const keyInput = root.find((e) => e.attrs.id === "p-bt-key-input");
      const form = root.find((e) => e.tagName === "FORM");
      keyInput.value = VALID_KEY;
      form.dispatch("submit");
      assert.equal(keyInput.value, "");
      await new Promise((r) => setTimeout(r, 15));

      assert.equal(ctrl.isUnlocked(), true);
      assert.match(root.textContent, /Záloha overená/);
      assert.match(root.textContent, /4 \/ 4/);
      assert.match(root.textContent, /zostatky skryté|Zostatky účtov sú skryté/i);
      assert.match(root.textContent, /Arsenal – Chelsea/);
      assert.match(root.textContent, /Otvorené/);
      assert.doesNotMatch(root.textContent, new RegExp(VALID_KEY, "i"));

      // Toggle readiness drawer
      const rdBtn = root.find((e) => String(e.className || "").includes("p-bt-rd-toggle"));
      rdBtn.dispatch("click");
      assert.match(root.textContent, /Overená záloha/);
      assert.match(root.textContent, /Zosúladiť výpis/);

      // 3. Bankroll view renders SVG lineChart & concentration
      await ctrl.mount(root, "bt-bankroll");
      assert.ok(root.find((e) => e.tagName === "SVG" && String(e.attrs.class || "").includes("chart")));
      assert.match(root.textContent, /zostatky skryté|Zostatky účtov sú skryté/i);
      assert.match(root.textContent, /10,34 %/);

      // 4. Actions view renders manual guidance & zero auto-retry
      await ctrl.mount(root, "bt-actions");
      assert.match(root.textContent, /Neisté podanie tiketu/);
      assert.match(root.textContent, /Over históriu účtu Fortuna ručne/);

      // 5. Attribution view strictly renders Nevyhodnotené for unsettled row
      await ctrl.mount(root, "bt-attribution");
      assert.match(root.textContent, /Slovan – Sparta/);
      assert.match(root.textContent, /Nevyhodnotené/);
      assert.match(root.textContent, /Posun kurzu/);

      // 6. Statements view validates, previews, and confirms with confirmed: true + UUID4 request_id
      await ctrl.mount(root, "bt-statements");
      const fileInput = root.find((e) => e.attrs.id === "p-bt-stmt-file");
      const stmtForm = root.find((e) => String(e.className || "").includes("p-bt-stmt-form"));
      fileInput.files = [{ name: "fortuna.csv", size: 12, async arrayBuffer() { return new TextEncoder().encode("id,stake\n1,5").buffer; } }];
      stmtForm.dispatch("submit");
      await new Promise((r) => setTimeout(r, 15));
      assert.match(root.textContent, /Náhľad výpisu: fortuna\.csv/);
      assert.equal(posted[0].url, "/api/bettracker/v2/statements/preview");

      const confirmBtn = root.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Potvrdiť import"));
      confirmBtn.dispatch("click");
      await new Promise((r) => setTimeout(r, 15));
      assert.equal(posted[1].url, "/api/bettracker/v2/statements/confirm");
      assert.equal(posted[1].body.confirmed, true);
      assert.match(posted[1].body.request_id, /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
      assert.equal(posted[1].body.selections[0].action, "attach_external_id");
      assert.equal(posted[1].body.selections[1].action, "ignore");
      assert.match(root.textContent, /Import výpisu bol potvrdený/);
      assert.match(root.textContent, /Pozastavené/);
      assert.match(root.textContent, /Zastavené \(STOP\)/);
      assert.doesNotMatch(root.textContent, /Pripravené|Nová expozícia povolená/);

      // 7. pagehide immediately wipes state & DOM back to clean lock screen
      dom.window.firePageHide();
      assert.equal(ctrl.isUnlocked(), false);
      assert.match(root.textContent, /BetTracker je zamknutý/);
      assert.doesNotMatch(root.textContent, /2 040,00|Arsenal|fortuna\.csv/);
      assert.deepEqual(walletEvents.at(-1), { locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });

      ctrl.unmount();
    } finally {
      globalThis.Node = prevNode;
      globalThis.document = prevDoc;
      globalThis.window = prevWin;
    }
  });

  it("preserves sequential edits across action, candidate ticket_id, and note on ambiguous statement rows", async () => {
    const dom = createMiniDom();
    const prevNode = globalThis.Node;
    const prevDoc = globalThis.document;
    const prevWin = globalThis.window;
    globalThis.Node = dom.MiniNode;
    globalThis.document = dom.document;
    globalThis.window = dom.window;

    try {
      const posted = [];
      const mockFetch = async (url, init) => {
        if (init.method === "POST") posted.push({ url, body: JSON.parse(init.body) });
        if (url === "/api/bettracker/v2/overview") {
          return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], statement_books: [{book:"fortuna", label:"Fortuna"}], totals_by_currency: [] });
        }
        if (url === "/api/bettracker/v2/statements/preview") {
          return jsonResponse(200, {
            preview_id: "b".repeat(64),
            bookmaker: "fortuna",
            currency: "EUR",
            scale: 2,
            filename: "ambig.csv",
            row_count: 1,
            summary: { ambiguous: 1 },
            rows: [{
              row_id: "r-amb-1",
              row_number: 2,
              classification: "ambiguous",
              statement: { external_ticket_id: "EXT-99", stake_minor: 1500 },
              candidates: [
                { ticket_id: "tk-cand-1", stake_minor: 1500 },
                { ticket_id: "tk-cand-2", stake_minor: 1500 },
              ],
            }],
          });
        }
        if (url === "/api/bettracker/v2/statements/confirm") {
          return jsonResponse(200, { preview_id: "b".repeat(64), applied: { attached_external_ids: 1 }, last_seq: 9 });
        }
        return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
      };

      const root = dom.document.createElement("div");
      const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, idleMs: 60_000 });
      await ctrl.mount(root, "bt-statements");
      await ctrl.unlockWithKey(VALID_KEY);

      const fileInput = root.find((e) => e.attrs.id === "p-bt-stmt-file");
      const stmtForm = root.find((e) => String(e.className || "").includes("p-bt-stmt-form"));
      fileInput.files = [{ name: "ambig.csv", size: 12, async arrayBuffer() { return new TextEncoder().encode("id,stake\n9,15").buffer; } }];
      stmtForm.dispatch("submit");
      await new Promise((r) => setTimeout(r, 15));

      const rowEl = root.find((e) => e.attrs["data-stmt-row"] === "r-amb-1");
      assert.ok(rowEl);
      const selects = rowEl.findAll((e) => e.tagName === "SELECT");
      const noteInput = rowEl.find((e) => e.tagName === "INPUT");
      assert.equal(selects.length, 2);

      // Edit action, then candidate ticket_id, then note without intermediate re-render
      selects[0].value = "attach_external_id";
      selects[0].dispatch("change");
      selects[1].value = "tk-cand-2";
      selects[1].dispatch("change");
      noteInput.value = "overené ručne";
      noteInput.dispatch("input");

      const confirmBtn = root.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Potvrdiť import"));
      confirmBtn.dispatch("click");
      await new Promise((r) => setTimeout(r, 15));

      const confirmCall = posted.find((p) => p.url === "/api/bettracker/v2/statements/confirm");
      assert.ok(confirmCall);
      assert.deepEqual(confirmCall.body.selections, [{
        row_id: "r-amb-1",
        action: "attach_external_id",
        ticket_id: "tk-cand-2",
        note: "overené ručne",
      }]);
      ctrl.lock();
      ctrl.unmount();
    } finally {
      globalThis.Node = prevNode;
      globalThis.document = prevDoc;
      globalThis.window = prevWin;
    }
  });

  it("enriches Prehľad operations with stake and realized P/L from /attribution?limit=20", async () => {
    const dom = createMiniDom();
    const prevNode = globalThis.Node;
    const prevDoc = globalThis.document;
    const prevWin = globalThis.window;
    globalThis.Node = dom.MiniNode;
    globalThis.document = dom.document;
    globalThis.window = dom.window;

    try {
      const seenUrls = [];
      const nowUs = 1_765_800_000_000_000;
      const mockFetch = async (url) => {
        seenUrls.push(url);
        if (url === "/api/bettracker/v2/overview") {
          return jsonResponse(200, {
            stopped: false,
            backup_verified: true,
            accounts: [],
            totals_by_currency: [{ currency: "EUR", scale: 2, cash: 200000, held: 0, available: 200000 }],
          });
        }
        if (url === "/api/bettracker/v2/daily") {
          return jsonResponse(200, {
            date: "2026-12-16",
            placed_vs_limit: { count: 2, limit: 4, remaining: 2, exceeded: false },
            totals_by_currency: [{ currency: "EUR", scale: 2, pnl_minor: 600, turnover_minor: 1600, roi_pct: "37.50", open_count: 1, active_exposure_minor: 1200 }],
          });
        }
        if (url === "/api/bettracker/v2/readiness") {
          return jsonResponse(200, { mode_label: "MANUAL_BACKUP_VERIFIED", new_exposure_allowed: true, checks: [], remediation_steps: [] });
        }
        if (url.startsWith("/api/bettracker/v2/operations")) {
          // Raw operations rows from v2 API without aggregated stake/PnL fields
          return jsonResponse(200, {
            items: [
              { id: "op-win", state: "closed", snapshot: { home: "Liverpool", away: "Everton", sport: "soccer", canonical_market: "btts" }, created_us: nowUs },
              { id: "op-loss", state: "closed", snapshot: { home: "HC Slovan", away: "HC Košice", sport: "hockey", canonical_market: "h2h" }, created_us: nowUs - 1000 },
              { id: "op-open", state: "all_accepted", snapshot: { home: "Slavia", away: "Sparta", sport: "soccer", canonical_market: "h2h" }, created_us: nowUs - 2000 },
              { id: "op-unpaid", state: "fully_settled", snapshot: { home: "Arsenal", away: "Chelsea", sport: "soccer", canonical_market: "h2h" }, created_us: nowUs - 3000 },
              { id: "op-empty", state: "abandoned", snapshot: { home: "Real", away: "Barca", sport: "soccer", canonical_market: "h2h" }, created_us: nowUs - 4000 },
            ],
          });
        }
        if (url === "/api/bettracker/v2/attribution?limit=20") {
          return jsonResponse(200, {
            items: [
              { op_id: "op-win", status: "settled", currency: "EUR", scale: 2, actual_stake_minor: 1000, plan_stake_minor: null, final_pnl_minor: 1200 },
              { op_id: "op-loss", status: "settled", currency: "EUR", scale: 2, actual_stake_minor: 600, plan_stake_minor: null, final_pnl_minor: -600 },
              { op_id: "op-open", status: "unsettled", currency: "EUR", scale: 2, actual_stake_minor: 0, plan_stake_minor: 2500, final_pnl_minor: null },
              { op_id: "op-unpaid", status: "unsettled", currency: "EUR", scale: 2, actual_stake_minor: 1200, plan_stake_minor: null, final_pnl_minor: null },
            ],
          });
        }
        return jsonResponse(404, { error: "not_found" });
      };

      const root = dom.document.createElement("div");
      const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, idleMs: 60_000 });
      await ctrl.mount(root, "tracker");
      const res = await ctrl.unlockWithKey(VALID_KEY);
      assert.equal(res.ok, true);
      assert.ok(seenUrls.includes("/api/bettracker/v2/attribution?limit=20"));

      const rowById = (id) => root.find((e) => e.attrs["data-op-id"] === id);

      const winRow = rowById("op-win");
      assert.ok(winRow);
      assert.match(winRow.textContent, /Vklad 10,00 €/);
      assert.match(winRow.textContent, /\+12,00 €/);

      const lossRow = rowById("op-loss");
      assert.ok(lossRow);
      assert.match(lossRow.textContent, /Vklad 6,00 €/);
      assert.match(lossRow.textContent, /-6,00 €/);

      const openRow = rowById("op-open");
      assert.ok(openRow);
      assert.match(openRow.textContent, /Vklad 25,00 €/);
      assert.match(openRow.textContent, /Otvorené/);
      assert.doesNotMatch(openRow.textContent, /0,00 €/);

      const unpaidRow = rowById("op-unpaid");
      assert.ok(unpaidRow);
      assert.match(unpaidRow.textContent, /Vklad 12,00 €/);
      assert.match(unpaidRow.textContent, /Nevyhodnotené/);
      assert.doesNotMatch(unpaidRow.textContent, /0,00 €/);

      const emptyRow = rowById("op-empty");
      assert.ok(emptyRow);
      assert.doesNotMatch(emptyRow.textContent, /Vklad –/);
      assert.equal(emptyRow.find((e) => String(e.className || "").includes("p-bt-op-stake")), null);

      ctrl.lock();
      ctrl.unmount();
    } finally {
      globalThis.Node = prevNode;
      globalThis.document = prevDoc;
      globalThis.window = prevWin;
    }
  });
});

function withMiniDom(fn) {
  return async () => {
    const dom = createMiniDom();
    const prevNode = globalThis.Node;
    const prevDoc = globalThis.document;
    const prevWin = globalThis.window;
    globalThis.Node = dom.MiniNode;
    globalThis.document = dom.document;
    globalThis.window = dom.window;
    try {
      await fn(dom);
    } finally {
      globalThis.Node = prevNode;
      globalThis.document = prevDoc;
      globalThis.window = prevWin;
    }
  };
}

describe("BetTracker header across refreshes", () => {
  const overview = { stopped: false, restore_pending: false, backup_verified: true, accounts: [] };
  const ready = {
    stopped: false, restore_pending: false, mode_label: "MANUAL_BACKUP_VERIFIED",
    new_exposure_allowed: true, backup: { verified: true }, checks: [],
  };

  function withHeader(run) {
    return withMiniDom(async (dom) => {
      const responses = {
        overview: jsonResponse(200, overview),
        readiness: jsonResponse(200, ready),
        daily: jsonResponse(200, { stopped: false, backup_verified: true }),
      };
      const fetchFn = async (url) => responses[url.split("/").at(-1)] ?? jsonResponse(200, { items: [] });
      const root = dom.document.createElement("section");
      const ctrl = createBetTrackerV2Controller({ fetchFn, pilotAvailable: false });
      const refresh = () => ctrl.mount(root, "tracker");
      try {
        await refresh();
        await ctrl.unlockWithKey(VALID_KEY);
        assert.match(root.textContent, /Pripravenosť: Pripravené/);
        root.find((e) => e.attrs["aria-controls"] === "p-bt-readiness-drawer").dispatch("click");
        assert.match(root.textContent, /Nová expozícia povolená/);
        await run({ root, responses, refresh, ctrl });
      } finally {
        ctrl.lock();
        ctrl.unmount();
      }
    });
  }

  function assertStopped(root) {
    assert.match(root.textContent, /Pozastavené/);
    assert.match(root.textContent, /Zastavené \(STOP\)/);
    assert.match(root.textContent, /Nová expozícia blokovaná/);
    assert.doesNotMatch(root.textContent, /Záloha overená|Pripravené|Nová expozícia povolená/);
  }

  it("replaces cached readiness with overview STOP even when readiness fails", withHeader(async ({ responses, refresh, root }) => {
    responses.overview = jsonResponse(200, { ...overview, stopped: true });
    responses.readiness = jsonResponse(503, {});
    await refresh();
    assertStopped(root);
    responses.overview = jsonResponse(200, overview);
    await refresh();
    assert.doesNotMatch(root.textContent, /Pripravené|Nová expozícia povolená/);
    responses.readiness = jsonResponse(200, ready);
    await refresh();
    assert.match(root.textContent, /Pripravenosť: Pripravené/);
  }));

  it("shows restore pending on both badges and prioritizes daily STOP over it", withHeader(async ({ responses, refresh, root }) => {
    responses.overview = jsonResponse(200, { ...overview, restore_pending: true });
    await refresh();
    assert.equal(root.textContent.match(/Čaká na obnovu/g)?.length, 2);
    assert.doesNotMatch(root.textContent, /Záloha overená|Pripravené|Nová expozícia povolená/);
    responses.daily = jsonResponse(200, { stopped: true });
    await refresh();
    assertStopped(root);
  }));

  it("keeps a readiness STOP visible when overview fails", withHeader(async ({ responses, refresh, root }) => {
    responses.overview = jsonResponse(503, {});
    responses.readiness = jsonResponse(200, { ...ready, mode_label: "STOPPED", stopped: true, new_exposure_allowed: false });
    await refresh();
    assertStopped(root);
    responses.readiness = jsonResponse(200, ready);
    await refresh();
    assert.doesNotMatch(root.textContent, /Pripravené|Nová expozícia povolená/);
  }));

  it("does not grant exposure from partial or contradictory status data", withHeader(async ({ responses, refresh, root }) => {
    for (const partial of [{}, { ...overview, backup_verified: false }]) {
      responses.overview = jsonResponse(200, partial);
      await refresh();
      assert.doesNotMatch(root.textContent, /Záloha overená|Pripravené|Nová expozícia povolená/);
    }
    responses.overview = jsonResponse(200, overview);
    responses.readiness = jsonResponse(200, { new_exposure_allowed: true });
    await refresh();
    assert.doesNotMatch(root.textContent, /Záloha overená|Pripravené|Nová expozícia povolená/);
  }));

  it("shows STOP while readiness is pending and ignores older successes arriving last", withHeader(async ({ responses, refresh, root }) => {
    const older = Promise.withResolvers();
    responses.readiness = older.promise;
    const oldRefresh = refresh();
    const current = Promise.withResolvers();
    responses.overview = jsonResponse(200, { ...overview, stopped: true });
    responses.readiness = current.promise;
    const newRefresh = refresh();
    await new Promise(setImmediate);
    assertStopped(root);
    current.resolve(jsonResponse(200, ready));
    await newRefresh;
    older.resolve(jsonResponse(200, ready));
    await oldRefresh;
    assertStopped(root);
  }));

  it("clears the private header on a rejected readiness read", withHeader(async ({ responses, refresh, root, ctrl }) => {
    responses.readiness = jsonResponse(401, {});
    await refresh();
    assert.equal(ctrl.isUnlocked(), false);
    assert.match(root.textContent, /BetTracker je zamknutý/);
    assert.doesNotMatch(root.textContent, /Pripravenosť|Nová expozícia|Záloha overená/);
  }));
});

describe("AG-REVIEW Round 1 regressions (P1-6, P1-8, P2-4..P2-7)", () => {
  it("[P2-4] fmtPct guards null, empty string, whitespace, and booleans on both pct and bps", () => {
    assert.equal(fmtPct(null), "–");
    assert.equal(fmtPct(undefined), "–");
    assert.equal(fmtPct(""), "–");
    assert.equal(fmtPct("   "), "–");
    assert.equal(fmtPct(false), "–");
    assert.equal(fmtPct(true), "–");
    assert.equal(fmtPct(null, null), "–");
    assert.equal(fmtPct(null, ""), "–");
    assert.equal(fmtPct(null, false), "–");
    assert.equal(fmtPct(null, true), "–");
    assert.equal(fmtPct(NaN, NaN), "–");
    assert.equal(fmtPct(Infinity), "–");

    assert.equal(fmtPct("10.34"), "10,34 %");
    assert.equal(fmtPct(0), "0,00 %");
    assert.equal(fmtPct(null, 5983), "59,83 %");
    assert.equal(fmtPct(null, 0), "0,00 %");
  });

  it("[P1-6] keeps locked state & fires 0 extra fetches while /overview is pending; handles 403 and 200 cleanly", withMiniDom(async (dom) => {
    // 1. Pending /overview + mid-flight mount() -> stays locked, 0 extra fetches; then 403 keeps locked
    {
      const urls = [];
      const walletEvents = [];
      let resolveOverview;
      const mockFetch = (url) => {
        urls.push(url);
        if (url === "/api/bettracker/v2/overview") {
          return new Promise((resolve) => { resolveOverview = resolve; });
        }
        return Promise.resolve(jsonResponse(200, {}));
      };

      const root = dom.document.createElement("section");
      const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, onWalletChange: (w) => walletEvents.push(w) });
      await ctrl.mount(root, "tracker");

      const pendingUnlock = ctrl.unlockWithKey(VALID_KEY);
      assert.equal(ctrl.isUnlocked(), false);
      assert.deepEqual(urls, ["/api/bettracker/v2/overview"]);

      // Mid-flight mount() to bt-bankroll MUST render locked screen and fire 0 extra fetches
      await ctrl.mount(root, "bt-bankroll");
      assert.equal(ctrl.isUnlocked(), false);
      assert.ok(root.find((e) => e.attrs["data-bt-state"] === "locked"));
      assert.equal(root.find((e) => e.attrs["data-bt-state"] === "unlocked"), null);
      assert.deepEqual(urls, ["/api/bettracker/v2/overview"]);

      // /overview responds 403 -> stays locked, unlockBusy cleared, lock error displayed, wallet locked
      resolveOverview(jsonResponse(403, { error: "forbidden" }));
      const res403 = await pendingUnlock;
      assert.equal(res403.ok, false);
      assert.equal(res403.status, 403);
      assert.equal(ctrl.isUnlocked(), false);
      assert.ok(root.find((e) => e.attrs["data-bt-state"] === "locked"));
      assert.match(root.textContent, /Kľúč bol odmietnutý/);
      const submitBtn = root.find((e) => e.tagName === "BUTTON" && e.attrs.type === "submit");
      assert.equal(submitBtn.getAttribute("disabled"), null);
      assert.deepEqual(walletEvents.at(-1), { locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });
      assert.deepEqual(urls, ["/api/bettracker/v2/overview"]);
      ctrl.unmount();
    }

    // 1b. /overview returns HTTP 500 -> stays locked, unlockBusy cleared, lock error displayed, wallet locked
    {
      const walletEvents = [];
      const mockFetch = async () => jsonResponse(500, { error: "db_locked" });
      const root = dom.document.createElement("section");
      const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, onWalletChange: (w) => walletEvents.push(w) });
      await ctrl.mount(root, "tracker");
      const res500 = await ctrl.unlockWithKey(VALID_KEY);
      assert.equal(res500.ok, false);
      assert.equal(res500.status, 500);
      assert.equal(ctrl.isUnlocked(), false);
      assert.ok(root.find((e) => e.attrs["data-bt-state"] === "locked"));
      assert.match(root.textContent, /HTTP 500/);
      assert.doesNotMatch(root.textContent, /db_locked/);
      const submitBtn = root.find((e) => e.tagName === "BUTTON" && e.attrs.type === "submit");
      assert.equal(submitBtn.getAttribute("disabled"), null);
      assert.deepEqual(walletEvents.at(-1), { locked: true, availableMinor: null, currency: "EUR", label: "Zamknuté" });
      ctrl.unmount();
    }

    // 2. Pending /overview + mid-flight mount() -> resolves 200 -> cleanly unlocks & loads mounted view
    {
      const urls = [];
      const walletEvents = [];
      let resolveOverview;
      const mockFetch = (url) => {
        urls.push(url);
        if (url === "/api/bettracker/v2/overview") {
          return new Promise((resolve) => { resolveOverview = resolve; });
        }
        if (url === "/api/bettracker/v2/bankroll") {
          return Promise.resolve(jsonResponse(200, { by_currency: [], bookmaker_concentration: [] }));
        }
        return Promise.resolve(jsonResponse(200, { mode_label: "MANUAL_BACKUP_VERIFIED", new_exposure_allowed: true, checks: [], remediation_steps: [] }));
      };

      const root = dom.document.createElement("section");
      const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, onWalletChange: (w) => walletEvents.push(w) });
      await ctrl.mount(root, "tracker");

      const pendingUnlock = ctrl.unlockWithKey(VALID_KEY);
      assert.equal(ctrl.isUnlocked(), false);
      await ctrl.mount(root, "bt-bankroll");
      assert.equal(ctrl.isUnlocked(), false);
      assert.ok(root.find((e) => e.attrs["data-bt-state"] === "locked"));
      assert.deepEqual(urls, ["/api/bettracker/v2/overview"]);

      resolveOverview(jsonResponse(200, {
        stopped: false,
        backup_verified: true,
        totals_by_currency: [{ currency: "EUR", scale: 2, available: 88000 }],
        accounts: [],
      }));
      const res200 = await pendingUnlock;
      assert.equal(res200.ok, true);
      assert.equal(ctrl.isUnlocked(), true);
      assert.ok(root.find((e) => e.attrs["data-bt-state"] === "unlocked"));
      assert.equal(walletEvents.at(-1).locked, false);
      assert.equal(walletEvents.at(-1).label, "880,00 €");
      assert.ok(urls.includes("/api/bettracker/v2/bankroll"));
      ctrl.lock();
      ctrl.unmount();
    }
  }));

  it("[P1-8] ignores stale slow bankroll 500 after fast switch to actions, but still locks on same-gen 403", withMiniDom(async (dom) => {
    let resolveSlowBankroll;
    let bankrollCalls = 0;
    const mockFetch = (url) => {
      if (url === "/api/bettracker/v2/overview") {
        return Promise.resolve(jsonResponse(200, {
          stopped: false,
          backup_verified: true,
          totals_by_currency: [{ currency: "EUR", scale: 2, available: 50000 }],
          accounts: [],
        }));
      }
      if (url === "/api/bettracker/v2/bankroll") {
        bankrollCalls += 1;
        if (bankrollCalls === 1) return Promise.resolve(jsonResponse(200, { by_currency: [] }));
        return new Promise((resolve) => { resolveSlowBankroll = resolve; });
      }
      if (url === "/api/bettracker/v2/actions") {
        return Promise.resolve(jsonResponse(200, {
          counts: { total: 1, critical: 0, high: 1, medium: 0 },
          items: [{
            id: "act-fast", category: "stale_balance", severity: "high",
            title: "Zastaraný zostatok Niké", book: "nike",
            currency: "EUR", scale: 2, amount_at_risk_minor: 0, elapsed_wait_seconds: 60,
            exact_next_manual_check: "Skontroluj zostatok ručne.",
          }],
        }));
      }
      return Promise.resolve(jsonResponse(200, { mode_label: "MANUAL_BACKUP_VERIFIED", new_exposure_allowed: true, checks: [], remediation_steps: [], items: [], totals_by_currency: [] }));
    };

    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, idleMs: 60_000 });
    await ctrl.mount(root, "tracker");
    const unlockRes = await ctrl.unlockWithKey(VALID_KEY);
    assert.equal(unlockRes.ok, true);

    // Trigger slow bankroll load
    const slowBankrollPromise = ctrl.mount(root, "bt-bankroll");
    assert.equal(bankrollCalls, 2);

    // Switch immediately to Nedokončené (actions) via nav tab click -> fast 200
    const actionsTab = root.find((e) => e.attrs["data-bt-view"] === "bt-actions");
    assert.ok(actionsTab);
    actionsTab.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.match(root.textContent, /Zastaraný zostatok Niké/);
    assert.equal(root.find((e) => e.attrs.role === "alert"), null);

    // Now stale slow bankroll fails with HTTP 500 -> MUST NOT clobber actions or show viewError!
    resolveSlowBankroll(jsonResponse(500, { error: "bankroll_timeout" }));
    await slowBankrollPromise;
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(ctrl.isUnlocked(), true);
    assert.match(root.textContent, /Zastaraný zostatok Niké/);
    assert.equal(root.find((e) => e.attrs.role === "alert"), null);
    assert.doesNotMatch(root.textContent, /bankroll_timeout/);

    // Same-generation stale 403 MUST STILL lock immediately
    const slowBankrollPromise2 = ctrl.mount(root, "bt-bankroll");
    const actionsTab2 = root.find((e) => e.attrs["data-bt-view"] === "bt-actions");
    actionsTab2.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(ctrl.isUnlocked(), true);

    resolveSlowBankroll(jsonResponse(403, { error: "revoked" }));
    await slowBankrollPromise2;
    assert.equal(ctrl.isUnlocked(), false);
    assert.ok(root.find((e) => e.attrs["data-bt-state"] === "locked"));
    ctrl.unmount();
  }));

  it("[P2-4 + P2-5] formats 1-point equity curve X-axis as Slovak date (not #epoch) and renders missing drawdown as –", withMiniDom(async (dom) => {
    const singleUs = 1_765_800_000_000_000; // 2025-12-15 13:00 CET
    const mockFetch = async (url) => {
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], totals_by_currency: [{ currency: "EUR", scale: 2, available: 10000 }] });
      }
      if (url === "/api/bettracker/v2/bankroll") {
        return jsonResponse(200, {
          by_currency: [{
            currency: "EUR", scale: 2,
            cash_minor: 10000, held_minor: 0, available_minor: 10000,
            locked_open_bets_minor: 0, capital_minor: 10000,
            worst_case_open_exposure_minor: 0, exposure_bounded: true,
            betting_equity_minor: 1500, peak_betting_equity_minor: 1500,
            current_drawdown_minor: null, current_drawdown_pct: null, current_drawdown_bps: null,
            max_drawdown_minor: null, max_drawdown_pct: "", max_drawdown_bps: false,
            remaining_loss_budget_day_minor: 5000, remaining_loss_budget_week_minor: 15000,
            equity_curve: [
              { at_us: singleUs, seq: 1, betting_equity_minor: 1500, drawdown_minor: 0 },
            ],
          }],
          bookmaker_concentration: [],
        });
      }
      return jsonResponse(200, { mode_label: "MANUAL_BACKUP_VERIFIED", new_exposure_allowed: true, checks: [], remediation_steps: [], items: [], totals_by_currency: [] });
    };

    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, idleMs: 60_000 });
    await ctrl.mount(root, "bt-bankroll");
    const res = await ctrl.unlockWithKey(VALID_KEY);
    assert.equal(res.ok, true);

    const svg = root.find((e) => e.tagName === "SVG" && String(e.attrs.class || "").includes("chart"));
    assert.ok(svg);
    const tickTexts = svg.findAll((e) => e.tagName === "TEXT" && String(e.attrs.class || "").includes("ch-tick")).map((t) => t.textContent);
    assert.ok(!tickTexts.some((t) => t.includes("#1765800000000")), `unexpected raw epoch tick: ${tickTexts.join(", ")}`);
    assert.ok(tickTexts.some((t) => /\b15\.\s*12\./.test(t)), `expected formatted Slovak date tick in: ${tickTexts.join(", ")}`);

    // Missing drawdowns must render "– · –", never "0,00 %"
    assert.doesNotMatch(root.textContent, /0,00 %/);
    assert.match(root.textContent, /– · –/);

    ctrl.lock();
    ctrl.unmount();
  }));

  it("[P2-6] clicking Obnoviť on Bankroll and Výpisy forces /readiness, /overview, and /daily refresh", withMiniDom(async (dom) => {
    const calls = [];
    let readinessVersion = 1;
    const mockFetch = async (url) => {
      calls.push(url);
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, { stopped: false, restore_pending: false, backup_verified: true, accounts: [], totals_by_currency: [] });
      }
      if (url === "/api/bettracker/v2/daily") return jsonResponse(200, { stopped: false, backup_verified: true });
      if (url === "/api/bettracker/v2/readiness") {
        if (readinessVersion === 1) {
          return jsonResponse(200, {
            stopped: false, restore_pending: false, backup: { verified: true },
            mode_label: "MANUAL_BACKUP_VERIFIED", new_exposure_allowed: true, checks: [], remediation_steps: [],
          });
        }
        return jsonResponse(200, {
          stopped: false, restore_pending: false, backup: { verified: false },
          mode_label: "MANUAL_FACTS_ONLY",
          new_exposure_allowed: false,
          checks: [{ id: "backup", ok: false, severity: "critical", title: "Záloha vypršala" }],
          remediation_steps: [],
        });
      }
      if (url === "/api/bettracker/v2/bankroll") {
        return jsonResponse(200, { by_currency: [], bookmaker_concentration: [] });
      }
      return jsonResponse(200, { date: "2026-12-16", placed_vs_limit: { count: 1, limit: 4 }, items: [], totals_by_currency: [] });
    };

    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, idleMs: 60_000 });
    await ctrl.mount(root, "tracker");
    await ctrl.unlockWithKey(VALID_KEY);
    assert.match(root.textContent, /Záloha overená/);

    // Switch to Bankroll (uses cached readiness on ordinary switch)
    await ctrl.mount(root, "bt-bankroll");
    const beforeRefresh = calls.length;
    readinessVersion = 2;

    // Click "Obnoviť" while on Bankroll -> MUST force /readiness, /overview, /daily refresh
    const refreshBtn = root.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Obnoviť"));
    assert.ok(refreshBtn);
    refreshBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));

    const bankrollRefreshCalls = calls.slice(beforeRefresh);
    assert.ok(bankrollRefreshCalls.includes("/api/bettracker/v2/bankroll"));
    assert.ok(bankrollRefreshCalls.includes("/api/bettracker/v2/readiness"));
    assert.ok(bankrollRefreshCalls.includes("/api/bettracker/v2/overview"));
    assert.ok(bankrollRefreshCalls.includes("/api/bettracker/v2/daily"));
    assert.match(root.textContent, /Iba evidencia/);

    // Also verify clicking "Obnoviť" while on Výpisy refreshes /readiness
    await ctrl.mount(root, "bt-statements");
    const beforeStmtRefresh = calls.length;
    const stmtRefreshBtn = root.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Obnoviť"));
    assert.ok(stmtRefreshBtn);
    stmtRefreshBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));

    const stmtRefreshCalls = calls.slice(beforeStmtRefresh);
    assert.ok(stmtRefreshCalls.includes("/api/bettracker/v2/readiness"));
    assert.ok(stmtRefreshCalls.includes("/api/bettracker/v2/overview"));
    assert.ok(stmtRefreshCalls.includes("/api/bettracker/v2/daily"));

    ctrl.lock();
    ctrl.unmount();
  }));

  it("[P2-7] enforces submission === accepted guard for attach_external_id and renders unmatched_ledger_tickets", withMiniDom(async (dom) => {
    const posted = [];
    const nowUs = 1_765_800_000_000_000;
    const mockFetch = async (url, init) => {
      if (init.method === "POST") posted.push({ url, body: JSON.parse(init.body) });
      if (url === "/api/bettracker/v2/overview") {
        return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], statement_books: [{book:"fortuna", label:"Fortuna"}], totals_by_currency: [] });
      }
      if (url === "/api/bettracker/v2/statements/preview") {
        return jsonResponse(200, {
          preview_id: "c".repeat(64),
          bookmaker: "fortuna",
          currency: "EUR",
          scale: 2,
          filename: "guard.csv",
          row_count: 3,
          summary: { exact_match: 1, discrepancy: 0, ambiguous: 1, unmatched_statement: 0, unmatched_ledger: 2, balance_only_row: 1 },
          rows: [
            {
              row_id: "r-unacc",
              row_number: 1,
              classification: "exact_match",
              statement: { external_ticket_id: "FT-UNACC-1", stake_minor: 2000 },
              ledger_match: { ticket_id: "tk-unacc", accepted_minor: 2000, submission: "unknown" },
              // Even if payload erroneously includes attach_external_id, client guard must block it!
              allowed_actions: ["attach_external_id", "acknowledge_match", "ignore"],
              can_infer_acceptance: false,
            },
            {
              row_id: "r-amb-mix",
              row_number: 2,
              classification: "ambiguous",
              statement: { external_ticket_id: "FT-AMB-2", stake_minor: 1500 },
              candidates: [
                { ticket_id: "tk-acc", stake_minor: 1500, submission: "accepted" },
                { ticket_id: "tk-sub", stake_minor: 1500, submission: "submitted" },
              ],
              can_infer_acceptance: false,
            },
            {
              row_id: "r-bal",
              row_number: 3,
              classification: "balance_only_row",
              statement: { balance_minor: 95000 },
              ledger_match: null,
              can_infer_acceptance: false,
            },
          ],
          unmatched_ledger_tickets: [
            {
              row_id: "ledger:tk-only-1",
              ticket_id: "tk-only-1",
              external_ticket_id: "FT-LED-777",
              stake_minor: 3500,
              currency: "EUR",
              scale: 2,
              submission: "accepted",
              result: "open",
              event_label: "Slovan – Trnava",
              timestamp_us: nowUs,
            },
            {
              row_id: "ledger:tk-only-2",
              ticket_id: "tk-only-2",
              external_ticket_id: null,
              accepted_minor: 1250,
              submission: "unknown",
              canonical_status: "open",
              timestamp_us: nowUs,
            },
          ],
        });
      }
      if (url === "/api/bettracker/v2/statements/confirm") {
        return jsonResponse(200, { preview_id: "c".repeat(64), last_seq: 55, applied: { attached_external_ids: 1, acknowledged: 1, ignored: 1 } });
      }
      return jsonResponse(200, { items: [], checks: [], remediation_steps: [], totals_by_currency: [] });
    };

    const root = dom.document.createElement("section");
    const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, idleMs: 60_000 });
    await ctrl.mount(root, "bt-statements");
    await ctrl.unlockWithKey(VALID_KEY);

    const fileInput = root.find((e) => e.attrs.id === "p-bt-stmt-file");
    const stmtForm = root.find((e) => String(e.className || "").includes("p-bt-stmt-form"));
    fileInput.files = [{ name: "guard.csv", size: 18, async arrayBuffer() { return new TextEncoder().encode("id,stake\n1,20").buffer; } }];
    stmtForm.dispatch("submit");
    await new Promise((r) => setTimeout(r, 15));

    // 1. exact_match with submission === "unknown" disables attach_external_id & explains guard
    const unaccRow = root.find((e) => e.attrs["data-stmt-row"] === "r-unacc");
    assert.ok(unaccRow);
    const unaccSelect = unaccRow.find((e) => e.tagName === "SELECT");
    const disabledAttachOpt = unaccSelect.find((e) => e.tagName === "OPTION" && e.attrs.value === "attach_external_id");
    assert.ok(disabledAttachOpt);
    assert.notEqual(disabledAttachOpt.getAttribute("disabled"), null);
    assert.match(unaccRow.textContent, /neprijatému tiketu \(stav unknown\)/);

    // Balance-only row explicitly explains can_infer_acceptance = false
    const balRow = root.find((e) => e.attrs["data-stmt-row"] === "r-bal");
    assert.ok(balRow);
    assert.match(balRow.textContent, /can_infer_acceptance = false/);

    // 2. unmatched_ledger_tickets section renders cleanly inside #p-bt-stmt-preview
    const previewEl = root.find((e) => e.attrs.id === "p-bt-stmt-preview");
    const unmatchedEl = previewEl.find((e) => e.attrs.id === "p-bt-stmt-unmatched-ledger");
    assert.ok(unmatchedEl);
    assert.equal(unmatchedEl.attrs["data-stmt-unmatched-ledger"], "2");
    assert.match(unmatchedEl.textContent, /Tikety v knihe mimo výpisu \(2\)/);
    assert.match(unmatchedEl.textContent, /tk-only-1/);
    assert.match(unmatchedEl.textContent, /FT-LED-777/);
    assert.match(unmatchedEl.textContent, /Slovan – Trnava/);
    assert.match(unmatchedEl.textContent, /35,00 €/);
    assert.match(unmatchedEl.textContent, /tk-only-2/);
    assert.match(unmatchedEl.textContent, /12,50 €/);

    // 2b. Attempting to force attach_external_id on exact_match with submission === "unknown" blocks confirm POST!
    unaccSelect.value = "attach_external_id";
    unaccSelect.dispatch("change");
    const confirmBtnUnacc = root.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Potvrdiť import"));
    confirmBtnUnacc.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(posted.filter((p) => p.url === "/api/bettracker/v2/statements/confirm").length, 0);
    assert.match(root.find((e) => e.attrs.role === "alert").textContent, /len k prijatému tiketu \(stav unknown\)/);
    // Reset r-unacc back to valid acknowledge_match
    const unaccRowReset = root.find((e) => e.attrs["data-stmt-row"] === "r-unacc");
    const unaccSelectReset = unaccRowReset.find((e) => e.tagName === "SELECT");
    unaccSelectReset.value = "acknowledge_match";
    unaccSelectReset.dispatch("change");

    // 3. Ambiguous row: selecting attach_external_id + unaccepted candidate ("submitted") blocks confirm POST!
    const ambRow = root.find((e) => e.attrs["data-stmt-row"] === "r-amb-mix");
    const ambSelects = ambRow.findAll((e) => e.tagName === "SELECT");
    ambSelects[0].value = "attach_external_id";
    ambSelects[0].dispatch("change");
    ambSelects[1].value = "tk-sub";
    ambSelects[1].dispatch("change");
    assert.match(ambRow.textContent, /stav submitted/);

    const confirmBtn1 = root.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Potvrdiť import"));
    confirmBtn1.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(posted.filter((p) => p.url === "/api/bettracker/v2/statements/confirm").length, 0);
    const alertBanner = root.find((e) => e.attrs.role === "alert");
    assert.ok(alertBanner);
    assert.match(alertBanner.textContent, /len k prijatému tiketu \(stav submitted\)/);

    // 4. Switching ambiguous candidate to accepted ("tk-acc") allows confirm POST cleanly
    const ambRow2 = root.find((e) => e.attrs["data-stmt-row"] === "r-amb-mix");
    const ambSelects2 = ambRow2.findAll((e) => e.tagName === "SELECT");
    ambSelects2[1].value = "tk-acc";
    ambSelects2[1].dispatch("change");

    const confirmBtn2 = root.findAll((e) => e.tagName === "BUTTON").find((b) => b.textContent.includes("Potvrdiť import"));
    confirmBtn2.dispatch("click");
    await new Promise((r) => setTimeout(r, 15));

    const confirmCalls = posted.filter((p) => p.url === "/api/bettracker/v2/statements/confirm");
    assert.equal(confirmCalls.length, 1);
    assert.deepEqual(confirmCalls[0].body.selections, [
      { row_id: "r-unacc", action: "acknowledge_match", ticket_id: "tk-unacc" },
      { row_id: "r-amb-mix", action: "attach_external_id", ticket_id: "tk-acc" },
      { row_id: "r-bal", action: "ignore" },
    ]);

    ctrl.lock();
    ctrl.unmount();
  }));
});

it("sub-view links and replaceState stay on current pathname (/ and /operator/redesign/)", async () => {
  const dom = createMiniDom();
  const prevNode = globalThis.Node;
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  globalThis.Node = dom.MiniNode;
  globalThis.document = dom.document;
  globalThis.window = dom.window;

  try {
    for (const pathname of ["/", "/operator/redesign/"]) {
      const replaced = [];
      dom.window.location = { pathname };
      dom.window.history = { replaceState: (_s, _t, url) => replaced.push(url) };
      const mockFetch = async (url) => {
        if (url === "/api/bettracker/v2/overview") {
          return jsonResponse(200, { stopped: false, backup_verified: true, accounts: [], totals_by_currency: [] });
        }
        if (url === "/api/bettracker/v2/daily") {
          return jsonResponse(200, { date: "2026-12-25", totals_by_currency: [] });
        }
        if (url === "/api/bettracker/v2/readiness") {
          return jsonResponse(200, { mode_label: "MANUAL_BACKUP_VERIFIED", checks: [], remediation_steps: [] });
        }
        if (url.startsWith("/api/bettracker/v2/")) {
          return jsonResponse(200, { items: [], counts: { total: 0, critical: 0 }, by_currency: [] });
        }
        return jsonResponse(200, { ok: false, pilot_available: false });
      };
      const root = dom.document.createElement("section");
      const ctrl = createBetTrackerV2Controller({ fetchFn: mockFetch, onWalletChange() {} });
      await ctrl.mount(root, "tracker");
      const keyInput = root.find((e) => e.attrs.id === "p-bt-key-input");
      keyInput.value = VALID_KEY;
      root.find((e) => e.tagName === "FORM").dispatch("submit");
      await new Promise((r) => setTimeout(r, 15));

      const tabs = root.findAll((e) => e.attrs.role === "tab");
      assert.ok(tabs.length >= 2);
      for (const tab of tabs) {
        assert.ok(tab.attrs.href.startsWith(pathname + "#"), `${tab.attrs.href} should start with ${pathname}#`);
      }
      tabs[1].dispatch("click");
      await new Promise((r) => setTimeout(r, 15));
      assert.ok(replaced.length >= 1);
      assert.ok(replaced.every((url) => url.startsWith(pathname + "#")), JSON.stringify(replaced));
      ctrl.lock();
      ctrl.unmount();
    }
  } finally {
    globalThis.Node = prevNode;
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
  }
});


import { SourceCapture } from "./capture.js";

// Flat CDP relácie patria iba vlastnej karte a jednej generácii navigácie.
// Worker nemení našu source identitu, ale má oddelené requestId aj fyzické sockety.
export const WORKER_ATTACH = {
  autoAttach: true, waitForDebuggerOnStart: true, flatten: true,
  filter: [{ type: "worker", exclude: false }, { exclude: true }],
};
const NETWORK_BUFFERS = { maxTotalBufferSize: 64000000, maxResourceBufferSize: 8000000 };

export async function resumeWorker(sendCommand, detachDebugger, parent, sessionId) {
  try {
    await sendCommand({ tabId: parent.tabId, sessionId }, "Runtime.runIfWaitingForDebugger", {});
    return true;
  } catch (_) {
    try {
      await sendCommand(parent, "Target.detachFromTarget", { sessionId });
    } catch (_) {
      // Posledná poistka: nesmie zostať pozastavený natívny worker vlastnej karty.
      try { await detachDebugger({ tabId: parent.tabId }); } catch (_) {}
    }
    return false;
  }
}

export class TargetCapture {
  constructor(options) {
    this.options = options;
    this.stale = false;
    this.children = new Map();
    this.workerSequence = 0;
    this.retiredHttp = 0;
    this.main = this.createCapture(null, "");
  }

  createCapture(sessionId, captureId) {
    const options = this.options;
    const target = sessionId ? { tabId: options.tabId, sessionId } : { tabId: options.tabId };
    return new SourceCapture({
      ...options, captureId,
      documentLoaded: sessionId ? null : options.documentLoaded,
      mainRedirect: sessionId ? null : options.mainRedirect,
      emit: (message) => {
        if (captureId && typeof message.request_id === "string") message.request_id = `${captureId}.${message.request_id}`;
        options.emit(message);
      },
      readBody: async (requestId) => {
        const result = await options.sendCommand(target, "Network.getResponseBody", { requestId });
        if (!result || typeof result.body !== "string") throw new Error("empty");
        if (!result.base64Encoded) return result.body;
        const binary = atob(result.body);
        return new TextDecoder().decode(Uint8Array.from(binary, (char) => char.charCodeAt(0)));
      },
    });
  }

  get httpRequests() {
    let count = this.main.httpRequests + this.retiredHttp;
    for (const child of this.children.values()) count += child.capture.httpRequests;
    return count;
  }

  pending() {
    const result = { ...this.main.pending(), workers: this.children.size };
    for (const child of this.children.values()) {
      const pending = child.capture.pending();
      for (const key of ["inFlight", "requests", "sockets", "connected"]) result[key] += pending[key];
      if (!pending.sockets && this.options.clock() - child.attachedAt >= 5 && !child.warned) {
        child.warned = true;
        this.options.notice("worker_without_socket", {});
      }
    }
    return result;
  }

  retire() {
    this.stale = true;
    this.main.retire();
    for (const child of this.children.values()) child.capture.retire();
    this.children.clear();
  }

  handleEvent(debuggee, method, params) {
    if (method === "Target.attachedToTarget") return this.attachWorker(debuggee, params);
    if (this.stale || !params) return;
    if (method === "Target.detachedFromTarget") {
      this.detachWorker(params.sessionId);
      return;
    }
    const child = debuggee.sessionId ? this.children.get(debuggee.sessionId) : null;
    const capture = debuggee.sessionId ? child && child.capture : this.main;
    if (capture) capture.handleEvent(method, params);
  }

  async attachWorker(parent, params) {
    if (!params || typeof params.sessionId !== "string") return;
    const target = { tabId: this.options.tabId, sessionId: params.sessionId };
    const parentKnown = !parent.sessionId || this.children.has(parent.sessionId);
    let child = null;
    let captureFailed = false;
    try {
      if (this.stale || !parentKnown || !params.targetInfo || params.targetInfo.type !== "worker") return;
      child = {
        parent: parent.sessionId || null,
        capture: this.createCapture(params.sessionId, `w${++this.workerSequence}`),
        attachedAt: this.options.clock(), warned: false,
      };
      this.children.set(params.sessionId, child);
      await this.options.sendCommand(target, "Network.enable", NETWORK_BUFFERS);
      if (this.stale || this.children.get(params.sessionId) !== child) return;
      // Rovnaké pravidlo aj pre prípadný dedicated worker vytvorený workerom.
      await this.options.sendCommand(target, "Target.setAutoAttach", WORKER_ATTACH);
    } catch (_) {
      if (!this.stale && this.children.get(params.sessionId) === child) {
        this.options.emit({ type: "capture_error", at: this.options.clock(), code: "worker_capture_failed" });
        captureFailed = true;
        child.capture.disconnect();
      }
    } finally {
      // Vždy uvoľni natívny worker, aj pri zániku generácie alebo zlyhaní Network.enable.
      if (params.waitingForDebugger) {
        const resumed = await resumeWorker(this.options.sendCommand, (target) => {
          // Navigácia už mohla zničiť túto reláciu a použiť root debugger pre novú generáciu.
          if (!this.stale && this.children.get(params.sessionId) === child) {
            return this.options.detachDebugger(target);
          }
        }, parent, params.sessionId);
        if (!resumed && !this.stale && this.children.has(params.sessionId)) {
          this.options.emit({ type: "capture_error", at: this.options.clock(), code: "worker_resume_failed" });
          this.detachWorker(params.sessionId);
        }
      }
      if (captureFailed && this.children.get(params.sessionId) === child) this.detachWorker(params.sessionId);
    }
  }

  detachWorker(sessionId) {
    const child = this.children.get(sessionId);
    if (!child) return;
    for (const [id, descendant] of this.children) if (descendant.parent === sessionId) this.detachWorker(id);
    this.retiredHttp += child.capture.httpRequests;
    child.capture.disconnect();
    this.children.delete(sessionId);
  }
}

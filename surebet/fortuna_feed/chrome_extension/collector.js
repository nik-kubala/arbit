// Samostatné telo: chrome.scripting.executeScript neprenáša modulovú closure.
export function collectorStep(command) {
  const now = Date.now();
  const state = globalThis.__fortunaCollector || (globalThis.__fortunaCollector = {
    ws: null, wsState: "idle", lastSendAt: 0, nextConnectAt: 0, failures: 0,
    subs: new Map(), nextSub: 1, desired: [], topicsSig: null,
    inflight: new Map(), outcomes: [], connects: 0, closes: 0,
  });
  if (command.stop) {
    state.stopped = true;
    const ws = state.ws;
    state.ws = null;
    if (ws) ws.close();
    for (const request of state.inflight.values()) request.controller.abort();
    state.inflight.clear();
    state.subs.clear();
    state.desired = [];
    state.wsState = "stopped";
  }
  if (state.stopped) return { ws: "stopped", inflight: 0 };
  for (const request of state.inflight.values()) {
    if (now - request.startedAt > 30000) { request.timedOut = true; request.controller.abort(); }
  }
  if (Array.isArray(command.topics)) {
    state.desired = command.topics.slice();
    state.topicsSig = command.topicsSig;
  }
  if (!state.ws && !command.hold && state.desired.length && now >= state.nextConnectAt) {
    const server = Math.floor(Math.random() * 900) + 100;
    const chars = "abcdefghijklmnopqrstuvwxyz0123456789";
    let session = "";
    for (let i = 0; i < 8; i++) session += chars[Math.floor(Math.random() * chars.length)];
    const ws = new WebSocket(`${command.wsUrlBase}${server}/${session}/websocket`);
    state.ws = ws;
    state.wsState = "connecting";
    state.connects++;
    ws.onmessage = event => {
      if (state.ws !== ws || typeof event.data !== "string") return;
      if (event.data === "o") {
        ws.send(JSON.stringify(["CONNECT\naccept-version:1.2\nheart-beat:10000,10000\n\n\u0000"]));
        state.lastSendAt = Date.now();
        state.wsState = "open";
      } else if (event.data.startsWith("a[")) {
        let frames;
        try { frames = JSON.parse(event.data.slice(1)); } catch (error) { return; }
        if (!Array.isArray(frames)) return;
        for (const frame of frames) {
          if (typeof frame !== "string") continue;
          if (frame.startsWith("CONNECTED")) {
            state.wsState = "connected";
            state.failures = 0;
            state.subs.clear();
          } else if (frame.startsWith("ERROR")) state.wsState = "error";
        }
      }
    };
    ws.onclose = () => {
      if (state.ws !== ws) return;
      const wasConnected = state.wsState === "connected";
      state.ws = null;
      state.wsState = "closed";
      state.subs.clear();
      state.closes++;
      state.failures = wasConnected ? 1 : state.failures + 1;
      state.nextConnectAt = Date.now() + Math.min(60000, 5000 * 2 ** (state.failures - 1));
    };
  }
  if (state.wsState === "connected" && state.ws.readyState === 1) {
    let sent = 0;
    const send = frame => {
      state.ws.send(JSON.stringify([frame]));
      state.lastSendAt = now;
      sent++;
    };
    const wanted = new Set(state.desired);
    for (const [dest, id] of state.subs) {
      if (sent >= 200) break;
      if (!wanted.has(dest)) {
        send(`UNSUBSCRIBE\nid:${id}\n\n\u0000`);
        state.subs.delete(dest);
      }
    }
    const esc = text => text.replace(/\\/g, "\\\\").replace(/:/g, "\\c").replace(/\n/g, "\\n").replace(/\r/g, "\\r");
    for (const dest of state.desired) {
      if (sent >= 200) break;
      if (state.subs.has(dest)) continue;
      const id = `sb-${state.nextSub++}`;
      send(`SUBSCRIBE\nid:${id}\ndestination:${esc(dest)}\n\n\u0000`);
      state.subs.set(dest, id);
    }
    if (sent < 200 && now - state.lastSendAt >= 8000) send("\n");
  }
  if (!command.hold) {
    for (const fid of command.fetch) {
      if (state.inflight.size >= 16) break;
      if (state.inflight.has(fid)) continue;
      const request = { startedAt: now, controller: new AbortController(), timedOut: false };
      state.inflight.set(fid, request);
      const record = outcome => {
        state.outcomes.push(outcome);
        if (state.outcomes.length > 1000) state.outcomes.splice(0, state.outcomes.length - 1000);
      };
      fetch(`${command.apiBase}/offer/markets/api/v1_0/fixture/${fid}/markets`, {
        headers: { Accept: "application/json" }, credentials: "omit", cache: "no-store", signal: request.controller.signal,
      }).then(async response => {
        const ms = Date.now() - request.startedAt;
        await response.arrayBuffer();
        record({ fid, status: response.status, ms, error: null });
      }).catch(() => record({ fid, status: null, ms: null, error: request.timedOut ? "timeout" : "network" }))
        .finally(() => state.inflight.delete(fid));
    }
  }
  return { ws: state.wsState, subscriptions: state.subs.size, desired: state.desired.length,
    inflight: state.inflight.size, topicsSig: state.topicsSig, connects: state.connects,
    closes: state.closes, outcomes: state.outcomes.splice(0) };
}

// CDP Network → protokolové správy jedného zdroja (karta + generácia navigácie).
// Bez chrome API: getResponseBody je injektované ako readBody a emit/notice/denial sú callbacky,
// takže celý stavový automat je testovateľný offline (selftest.mjs).
import {
  buildSockjsPayload,
  classifyFrameError,
  classifyTransportError,
  pagePath,
  parseSockjs,
  parsePublicJson,
  publicDestination,
  readStompFrame,
  restPathOf,
  retryAfterSeconds,
  sanitizeStompMessage,
  splitStompFrames,
} from "./protocol.js";

// HTTP 403 odmietne stránku/dáta; 429 iba brzdí, nie bežný blokovaný obrázok.
const DATA_TYPES = new Set(["Document", "XHR", "Fetch", "WebSocket", "Other", "Preflight", "Ping", "EventSource"]);
const CAPTURE_FAMILIES = new Set(["structure", "detail", "overview"]);
const MAX_SOCKETS = 24;
const MAX_SUBSCRIPTIONS = 2100;

function denialInfo(status, path, local) {
  return {
    code: "forbidden",
    status: typeof status === "number" ? status : null,
    path: path || null,
    local,
  };
}

export class SourceCapture {
  constructor({ tabId, generation, captureId = "", path = "/", config, emit, notice, denial, readBody, throttle = null, documentLoaded = null, mainRedirect = null, clock = () => Date.now() / 1000 }) {
    this.tabId = tabId;
    this.generation = generation;
    this.captureId = captureId;
    this.path = path || "/";
    this.config = config;
    this.emit = emit;
    this.notice = notice;
    this.denial = denial;
    this.throttle = throttle;
    this.readBody = readBody;
    this.documentLoaded = documentLoaded;
    this.mainRedirect = mainRedirect;
    this.clock = clock;
    this.requests = new Map();
    this.sockets = new Map();
    this.notices = new Set();
    this.stale = false;
    this.httpRequests = 0;
    this.inFlight = 0;
    this.exceptionSent = false;
  }

  retire() {
    this.stale = true;
    this.requests.clear();
    this.sockets.clear();
  }

  disconnect() {
    // Zánik cieľa nie je odmietnutý handshake; uzavrieme len jeho fyzické sockety.
    for (const socket of this.sockets.values()) {
      if (!socket.closed) {
        socket.closed = true;
        socket.connected = false;
        this.emit({ type: "ws_closed", at: this.clock(), socket: socket.id, code: null });
      }
    }
    this.retire();
  }

  pending() {
    let connected = 0;
    for (const socket of this.sockets.values()) if (socket.connected && !socket.closed) connected += 1;
    return { inFlight: this.inFlight, requests: this.requests.size, sockets: this.sockets.size, connected };
  }

  note(code, fields = {}) {
    if (this.stale || this.notices.has(code)) return;
    this.notices.add(code);
    this.notice(code, fields);
  }

  requestDenial(info) {
    if (this.stale) return;
    this.denial(info);
  }

  requestThrottle(info) {
    if (this.stale || !this.throttle) return;
    this.throttle(info);
  }

  socketId(requestId) {
    return `s${this.generation}.${this.captureId ? this.captureId + "." : ""}${requestId}`;
  }

  handleEvent(method, params) {
    if (this.stale || !params) return;
    try {
      if (method === "Network.requestWillBeSent") this.onRequestWillBeSent(params);
      else if (method === "Network.responseReceived") this.onResponseReceived(params);
      else if (method === "Network.loadingFinished") this.onLoadingFinished(params);
      else if (method === "Network.loadingFailed") this.onLoadingFailed(params);
      else if (method === "Network.webSocketCreated") this.onSocketCreated(params);
      else if (method === "Network.webSocketFrameReceived") this.onFrameReceived(params);
      else if (method === "Network.webSocketFrameSent") this.onFrameSent(params);
      else if (method === "Network.webSocketFrameError") this.onFrameError(params);
      else if (method === "Network.webSocketClosed") this.onSocketClosed(params);
    } catch (error) {
      // Nikdy neposielame obsah výnimky; jedna správa na zdroj, aby bola strata viditeľná v receiveri.
      if (!this.exceptionSent) {
        this.exceptionSent = true;
        this.emit({ type: "capture_error", at: this.clock(), code: "capture_exception" });
      }
    }
  }

  // ------------------------------------------------------------------ REST
  onRequestWillBeSent(params) {
    const { requestId, request, type, wallTime, timestamp, redirectResponse } = params;
    const url = request && typeof request.url === "string" ? request.url : "";
    const offset = typeof wallTime === "number" && typeof timestamp === "number" ? wallTime - timestamp : 0;
    const entry = this.requests.get(requestId);
    if (entry) {
      if (entry.bodyWanted && redirectResponse) {
        if (redirectResponse.status === 429) {
          this.requestThrottle({ status: 429, path: entry.path, local: "rest_redirect",
            retry_after: retryAfterSeconds(redirectResponse.headers) });
        } else if (redirectResponse.status === 403) {
          this.requestDenial(denialInfo(403, entry.path, "rest_redirect"));
        }
      }
      if (entry.bodyWanted) {
        const hop = restPathOf(url, this.config.apiOrigins);
        if (!hop || !CAPTURE_FAMILIES.has(hop.family)) {
          // Presmerovanie mimo povolených REST rodín: telo sa nečíta a chýbajúci capture sa vykáže
          // ako rest_error (nie ako strata kontinuity zdroja).
          this.requests.delete(requestId);
          this.inFlight = Math.max(0, this.inFlight - 1);
          this.emit({ type: "rest_error", at: this.clock(), url_path: entry.path, request_id: requestId,
                      status: redirectResponse && typeof redirectResponse.status === "number" ? redirectResponse.status : null,
                      code: "redirected" });
          return;
        }
        entry.path = hop.path;
        entry.family = hop.family;
        entry.fixtureIds = hop.fixture_ids;
      } else if (type === "XHR" || type === "Fetch" || type === "Other") {
        // Pôvodná požiadavka nebola zachytávaná, ale presmerovanie mieri do povolenej REST rodiny.
        const hop = restPathOf(url, this.config.apiOrigins);
        if (hop && CAPTURE_FAMILIES.has(hop.family)) {
          entry.kind = "rest";
          entry.path = hop.path;
          entry.family = hop.family;
          entry.fixtureIds = hop.fixture_ids;
          entry.bodyWanted = true;
          entry.reading = false;
          this.httpRequests += 1;
          this.inFlight += 1;
        }
      }
      if (entry.type === "Document" && redirectResponse && typeof this.mainRedirect === "function") {
        this.mainRedirect(url);
      }
      entry.wallOffset = offset;
      entry.url = url;
      return;
    }
    if (typeof requestId !== "string" || !url) return;
    const hop = restPathOf(url, this.config.apiOrigins);
    if (hop && CAPTURE_FAMILIES.has(hop.family)) {
      this.requests.set(requestId, { kind: "rest", requestId, type, url, path: hop.path, family: hop.family,
                                     fixtureIds: hop.fixture_ids, startedWall: typeof wallTime === "number" ? wallTime : this.clock(),
                                     wallOffset: offset, status: null, finishedAt: null, reading: false, bodyWanted: true });
      if (!redirectResponse) this.httpRequests += 1;
      this.inFlight += 1;
      return;
    }
    if (!DATA_TYPES.has(type)) return;
    const monitored = this.config.apiOrigins.includes(this.originOf(url)) || this.config.pageOrigins.includes(this.originOf(url))
      || this.config.wsPrefixes.some((prefix) => url.startsWith(prefix));
    if (!monitored) return;
    this.requests.set(requestId, { kind: type === "WebSocket" ? "ws" : "light", requestId, type, url,
                                   path: pagePath(url), startedWall: typeof wallTime === "number" ? wallTime : this.clock(),
                                   wallOffset: offset, status: null, finishedAt: null });
  }

  originOf(url) {
    try {
      return new URL(url).origin;
    } catch (error) {
      return "";
    }
  }

  onResponseReceived(params) {
    const { requestId, response } = params;
    const entry = this.requests.get(requestId);
    if (!entry || !response) return;
    const status = typeof response.status === "number" ? response.status : 0;
    const stamp = typeof params.timestamp === "number" ? params.timestamp + entry.wallOffset : this.clock();
    entry.status = status;
    if (entry.finishedAt === null) entry.finishedAt = stamp;
    if (DATA_TYPES.has(entry.type)) {
      if (status === 429) {
        this.requestThrottle({ status: 429, path: entry.path, local: "http_status",
          retry_after: retryAfterSeconds(response.headers) });
      } else if (status === 403) this.requestDenial(denialInfo(status, entry.path, "http_status"));
    }
    if (!entry.bodyWanted) return;
    const finalPath = restPathOf(typeof response.url === "string" ? response.url : entry.url, this.config.apiOrigins);
    if (status !== 200 || !finalPath || !CAPTURE_FAMILIES.has(finalPath.family)) {
      this.requests.delete(requestId);
      this.inFlight = Math.max(0, this.inFlight - 1);
      this.emit({ type: "rest_error", at: this.clock(), url_path: entry.path, request_id: requestId,
                  status: status || null, code: status === 200 ? "redirected" : "http_error" });
      return;
    }
    entry.path = finalPath.path;
    entry.family = finalPath.family;
    entry.fixtureIds = finalPath.fixture_ids;
  }

  onLoadingFinished(params) {
    const { requestId, timestamp } = params;
    const entry = this.requests.get(requestId);
    if (!entry) return;
    const finishedAt = typeof timestamp === "number" ? timestamp + entry.wallOffset : this.clock();
    entry.finishedAt = finishedAt;
    if (!entry.bodyWanted) {
      this.requests.delete(requestId);
      if (entry.type === "Document") this.noteDocument(entry, entry.status);
      return;
    }
    if (entry.reading) return;
    entry.reading = true;
    this.inFlight = Math.max(0, this.inFlight - 1);
    const startedWall = entry.startedWall;
    const settled = entry;
    // Telo sa žiada priamo pri loadingFinished (nie v odloženom mikrotasku), aby čítanie sedelo
    // na kontrakt „telo až po loadingFinished + getResponseBody“. Neúspešné stavy (non-200)
    // už vyradil onResponseReceived, preto tu netreba ďalšiu bránu na status.
    this.readBody(requestId)
      .then((body) => {
        if (this.stale || this.requests.get(requestId) !== settled) return;
        this.requests.delete(requestId);
        let parsed;
        try {
          parsed = parsePublicJson(body, { allowCount: settled.path === "/offer/structure/api/v1_0/fixtures/count" });
        } catch (error) {
          // Nečíta sa surové telo: iba ohraničený kód a identita požiadavky.
          this.emit({ type: "rest_error", at: this.clock(), url_path: settled.path, request_id: requestId,
                      status: 200, code: "body_invalid" });
          return;
        }
        const message = { type: "rest", at: this.clock(), url_path: settled.path, request_id: requestId,
                          request_started_at: startedWall, request_finished_at: finishedAt, status: 200, body: parsed };
        if (settled.family === "overview" && settled.fixtureIds.length) message.fixture_ids = settled.fixtureIds;
        this.emit(message);
      })
      .catch(() => {
        if (this.stale || this.requests.get(requestId) !== settled) return;
        this.requests.delete(requestId);
        this.emit({ type: "rest_error", at: this.clock(), url_path: settled.path, request_id: requestId,
                    status: 200, code: "body_unavailable" });
      });
  }

  onLoadingFailed(params) {
    const { requestId, errorText, canceled } = params;
    const entry = this.requests.get(requestId);
    if (!entry) return;
    this.requests.delete(requestId);
    const info = classifyTransportError(errorText);
    const stamp = typeof params.timestamp === "number" ? params.timestamp + entry.wallOffset : this.clock();
    entry.finishedAt = stamp;
    if (info.denied && DATA_TYPES.has(entry.type)) {
      this.requestDenial({ code: info.code, status: null, path: entry.path || null, local: `blocked_${info.code}` });
    }
    if (entry.bodyWanted) {
      this.inFlight = Math.max(0, this.inFlight - 1);
      this.emit({ type: "rest_error", at: this.clock(), url_path: entry.path, request_id: requestId, status: null,
                  code: canceled ? "aborted" : info.code });
      return;
    }
    if (entry.type === "Document") this.noteDocument(entry, null, info.code);
  }

  noteDocument(entry, status, code = null) {
    if (this.stale || typeof this.documentLoaded !== "function") return;
    this.documentLoaded({ at: this.clock(), status, code, url_path: entry.path || null });
  }

  // ------------------------------------------------------------------ WebSocket
  onSocketCreated(params) {
    const { requestId, url } = params;
    if (typeof requestId !== "string" || typeof url !== "string") return;
    if (!this.config.wsPrefixes.some((prefix) => url.startsWith(prefix))) return;
    for (const [key, socket] of this.sockets) if (socket.closed) this.sockets.delete(key);
    if (this.sockets.size >= MAX_SOCKETS) return;
    const id = this.socketId(requestId);
    this.sockets.set(requestId, { id, connected: false, closed: false, subs: new Map(), frames: 0 });
    this.emit({ type: "ws_open", at: this.clock(), socket: id });
  }

  onFrameReceived(params) {
    const { requestId, response } = params;
    const socket = this.sockets.get(requestId);
    if (!socket || socket.failed || !response || response.opcode !== 1 || typeof response.payloadData !== "string") return;
    const parsed = parseSockjs(response.payloadData);
    const at = this.clock();
    socket.frames += 1;
    if (parsed.kind === "h") {
      this.emit({ type: "ws_heartbeat", at, socket: socket.id });
      return;
    }
    if (parsed.kind === "o") return;
    if (parsed.kind === "?") {
      this.failSocket(socket, "sockjs_unknown");
      return;
    }
    if (parsed.kind === "c") {
      this.closeSocket(socket, parsed.closeCode ?? null, at);
      return;
    }
    const forwarded = [];
    let heartbeat = false;
    let connected = false;
    let failure = null;
    for (const item of parsed.items) {
      for (const frame of splitStompFrames(item)) {
        const info = readStompFrame(frame);
        if (!info) continue;
        if (info.heartbeat) {
          heartbeat = true;
          continue;
        }
        if (info.malformed || !info.command) {
          failure = "stomp_malformed";
          break;
        }
        if (info.command === "MESSAGE") {
          const destination = info.headers.destination;
          if (publicDestination(destination)) {
            // Rekonštrukcia z allowlistu hlavičiek + JSON telo: cez lokálne HTTP nesmie prejsť
            // session/autorizácia ani voľný text, iba verejné dáta pre existujúci parser.
            const sanitized = sanitizeStompMessage(frame);
            if (sanitized) forwarded.push(sanitized);
            else this.note("stomp_body_denied", {});
          } else {
            this.note("stomp_destination_denied", {});
          }
          continue;
        }
        if (info.command === "CONNECTED") {
          // Hlavičky CONNECTED (session, heart-beat) sa NIKDY neposielajú ďalej.
          connected = true;
          continue;
        }
        if (info.command === "ERROR") {
          this.requestDenial({ code: "denied", status: null, path: null, local: "stomp_error" });
          continue;
        }
        if (info.command === "RECEIPT") {
          this.note("receipt_ignored", {});
          continue;
        }
        failure = "stomp_unknown";
        break;
      }
      if (failure) break;
    }
    if (connected && !socket.connected) {
      socket.connected = true;
      this.emit({ type: "ws_connected", at, socket: socket.id });
    }
    if (forwarded.length) {
      this.emit({ type: "ws_frame", at, socket: socket.id, direction: "received", data: buildSockjsPayload(forwarded) });
    }
    if (heartbeat) this.emit({ type: "ws_heartbeat", at, socket: socket.id });
    if (failure) this.failSocket(socket, failure);
  }

  onFrameSent(params) {
    const { requestId, response } = params;
    const socket = this.sockets.get(requestId);
    if (!socket || socket.failed || !response || response.opcode !== 1 || typeof response.payloadData !== "string") return;
    if (response.payloadData[0] !== "[") return;
    let items;
    try {
      items = JSON.parse(response.payloadData);
    } catch (error) {
      this.note("sockjs_unknown", {});
      return;
    }
    if (!Array.isArray(items)) {
      this.note("sockjs_unknown", {});
      return;
    }
    const at = this.clock();
    for (const item of items) {
      if (typeof item !== "string") continue;
      for (const frame of splitStompFrames(item)) {
        const info = readStompFrame(frame);
        if (!info || info.heartbeat || info.malformed || !info.command) continue;
        if (info.command === "SUBSCRIBE") {
          const destination = info.headers.destination;
          const subscriptionId = info.headers.id;
          if (!publicDestination(destination) || typeof subscriptionId !== "string" || !subscriptionId) {
            this.note("subscribe_denied", {});
            continue;
          }
          if (socket.subs.size >= MAX_SUBSCRIPTIONS && !socket.subs.has(subscriptionId)) continue;
          socket.subs.set(subscriptionId, destination);
          this.emit({ type: "ws_subscribe", at, socket: socket.id, subscription_id: subscriptionId, destination });
          continue;
        }
        if (info.command === "UNSUBSCRIBE") {
          const subscriptionId = info.headers.id;
          if (typeof subscriptionId !== "string" || !socket.subs.has(subscriptionId)) {
            this.note("unsubscribe_unknown", {});
            continue;
          }
          socket.subs.delete(subscriptionId);
          this.emit({ type: "ws_unsubscribe", at, socket: socket.id, subscription_id: subscriptionId });
          continue;
        }
        if (info.command === "CONNECT" || info.command === "STOMP" || info.command === "DISCONNECT") continue;
        // SEND/ACK/NACK nikdy neopúšťajú rozšírenie (môžu niesť aplikačné dáta používateľa).
        this.note("sent_frame_dropped", {});
      }
    }
  }

  onFrameError(params) {
    const { requestId, errorMessage } = params;
    const socket = this.sockets.get(requestId);
    if (!socket) return;
    const info = classifyFrameError(errorMessage);
    const at = this.clock();
    if (info.status === 429) {
      socket.throttled = true;
      this.emit({ type: "ws_error", at, socket: socket.id, code: "throttled", status: 429 });
      this.requestThrottle({ status: 429, path: null, local: "ws_handshake", retry_after: null });
      if (!socket.connected) this.closeSocket(socket, info.status, at);
      return;
    }
    if (info.denied) {
      this.emit({ type: "ws_error", at, socket: socket.id, code: "forbidden", status: info.status });
      this.requestDenial({ code: "forbidden", status: info.status, path: null, local: "ws_handshake" });
      if (!socket.connected) this.closeSocket(socket, info.status, at);
      return;
    }
    // Neodmietnutá chyba rámu na spojenom sockete = strata kontinuity: receiver dostane
    // capture_error s jeho identitou a musí začať nový baseline, inak by sa pomiešali staré
    // a nové dáta na tom istom spojení. (Pred CONNECTED sa len zavrie bez latchovania behu.)
    if (socket.connected) {
      this.failSocket(socket, "ws_frame_error");
      return;
    }
    this.note("ws_frame_error", {});
    this.closeSocket(socket, info.status, at);
  }

  onSocketClosed(params) {
    const { requestId } = params;
    const socket = this.sockets.get(requestId);
    if (!socket) return;
    this.closeSocket(socket, null, this.clock());
  }

  // Neznámy/nerozpoznaný protokol = strata kontinuity tohto socketu: receiver dostane capture_error
  // s identitou socketu (ukončí len jeho session), lokálne sa z neho už nič neposiela a socket sa
  // uzavrie, takže stránka otvorí nový a jeho dáta sa nedajú pomiešať so starými.
  failSocket(socket, code) {
    if (this.stale || !socket || socket.failed) return;
    socket.failed = true;
    const at = this.clock();
    this.emit({ type: "capture_error", at, code, socket: socket.id });
    if (!socket.closed) {
      socket.closed = true;
      this.emit({ type: "ws_closed", at, socket: socket.id, code: null });
    }
  }

  closeSocket(socket, code, at) {
    if (socket.closed) return;
    socket.closed = true;
    this.emit({ type: "ws_closed", at, socket: socket.id, code: typeof code === "number" ? code : null });
    if (!socket.connected && !socket.throttled) {
      // Fyzický socket sa zavrel pred STOMP CONNECTED = odmietnutý handshake/odber, nie bežný koniec.
      this.requestDenial({ code: "denied", status: null, path: null, local: "ws_refused" });
    }
  }
}

// Čistá logika aktuálnej snímky Scanner (bez DOM): overí obal, expiruje riadky
// nezávisle a prispôsobí surový Scanner riadok pohľadu arbitrage.js.
// Test: current_model.test.mjs. Hranice: hlavný agent zapája UI a časovače;
// tento modul nič nefetchuje, neplánuje ani nemení vstupný objekt.

export const CURRENT_SOURCE = "scanner.prematch";
export const MAX_STATE_AGE_SEC = 30;
export const CLOCK_AHEAD_SEC = 5;

const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const isStr = (v) => typeof v === "string" && v.length > 0;

const BOOK_ALIASES = {
  fortunask: "fortuna", fortuna: "fortuna", nikesk: "nike", nike: "nike",
  tipos: "tipos", etipos: "tipos", synottip: "synottip", stake: "stake",
  tipsportsk: "tipsport", tipsportcz: "tipsport", tipsport: "tipsport",
  monacobet: "monacobet", monacobetsk: "monacobet",
};
const bookKey = (name) => BOOK_ALIASES[String(name ?? "").toLowerCase().replace(/[^a-z]/g, "")] || null;
const TEAM_MARKET = /^(?:.*_)?(?:h2h|btts|dnb|dc|eh)(?:_.+)?$/;
const OUTCOME_FALLBACK = "Pôvodný výber neuvedený";
export const selectionLabel = (outcome, canonicalMarket) => {
  if (!isStr(outcome)) return null;
  if (canonicalMarket === "btts") return outcome === "yes" ? "Áno" : outcome === "no" ? "Nie" : outcome;
  if (outcome === "home") return "Domáci";
  if (outcome === "away") return "Hostia";
  if (outcome === "draw") return "Remíza";
  if (outcome === "over" || outcome === "under") {
    const line = String(canonicalMarket ?? "").match(/^(?:.*_)?(?:totals|ah)_(-?[\d.]+)$/)?.[1];
    return line ? `${outcome === "over" ? "Viac ako" : "Menej ako"} ${line}` : outcome;
  }
  return outcome;
};

// Match the event URL restrictions in ingestion/deeplink.py; never navigate to raw Scanner URLs.
const DOMAINS = {
  fortuna: ["ifortuna.sk"],
  nike: ["nike.sk"],
  tipos: ["etipos.sk"],
  synottip: ["synottip.sk"],
  stake: ["stake.com"],
  tipsport: ["tipsport.sk"],
  monacobet: ["kurzy.monacobet.sk", "monacobet.sk", "ibet-monaco.dualsoft.bet"],
};
const SECRET_PARAMS = new Set("token access_token auth authorization sid session sessionid session_id jsessionid phpsessid cookie jwt apikey api_key password passwd pwd secret csrf xsrf".split(" "));
export const validEventUrl = (v, book) => {
  const domains = DOMAINS[book];
  if (!domains || !isStr(v) || /[\s\\\x00-\x1f]/.test(v)) return false;
  try {
    const u = new URL(v);
    if (u.protocol !== "https:" || u.username || u.password || u.port || u.pathname === "/") return false;
    if (!domains.some((domain) => u.hostname === domain || u.hostname.endsWith(`.${domain}`))) return false;
    return [...u.searchParams.keys(), ...new URLSearchParams(u.hash.slice(1)).keys()]
      .every((key) => !SECRET_PARAMS.has(key.toLowerCase()));
  } catch { return false; }
};

const deepLink = (leg) => {
  const dl = leg && typeof leg === "object" ? leg.deep_link : null;
  const book = bookKey(leg.bookmaker);
  if (!dl || dl.schema !== "surebet-deeplink/1" || !book || bookKey(dl.bookmaker) !== book
      || (dl.capabilities != null && dl.capabilities.event_link !== true)
      || !validEventUrl(dl.event_url, book)
      || (Array.isArray(dl.limitations) && dl.limitations.includes("unverified_or_not_actionable"))) return null;
  if (dl.native_event_id !== leg.fixture || dl.native_market_id !== leg.market_id
      || dl.native_selection_id !== leg.selection_id) return null;
  return {
    schema: dl.schema, bookmaker: dl.bookmaker,
    native_event_id: dl.native_event_id, native_market_id: dl.native_market_id,
    native_selection_id: dl.native_selection_id, event_url: dl.event_url,
    market_url: null, betslip_url: null, prefill_params: {},
    best_navigation_url: null, capabilities: null,
    limitations: Array.isArray(dl.limitations) ? dl.limitations.filter((x) => typeof x === "string") : [],
  };
};

function adaptLeg(leg, row) {
  const book = bookKey(leg.bookmaker);
  const canonicalMarket = isStr(row.canonical_market) ? row.canonical_market : null;
  const selection = isStr(leg.selection_name) ? leg.selection_name
    : selectionLabel(leg.outcome, canonicalMarket) ?? OUTCOME_FALLBACK;
  const link = deepLink(leg);
  const nativeEvent = leg.native_event && typeof leg.native_event === "object" && !Array.isArray(leg.native_event)
    ? leg.native_event : null;
  const nativeStart = isNum(nativeEvent?.start_at) ? nativeEvent.start_at
    : isNum(leg.start_at) ? leg.start_at : null;
  const home = isStr(nativeEvent?.home) ? nativeEvent.home : isStr(leg.home) ? leg.home : null;
  const away = isStr(nativeEvent?.away) ? nativeEvent.away : isStr(leg.away) ? leg.away : null;
  const eventName = isStr(leg.event_name) ? leg.event_name
    : (home && away ? `${home} – ${away}` : null);
  return {
    ...leg,
    book, family: book,
    quote_age_sec: null,
    quote_updated_at: isNum(leg.updated) ? leg.updated : null,
    event_name: eventName,
    market_name: isStr(leg.market_name) ? leg.market_name : null,
    selection_name: selection,
    native_selection_name: isStr(leg.selection_name) ? leg.selection_name : null,
    deep_link: link,
    native_event: {
      home, away,
      competition: isStr(nativeEvent?.competition) ? nativeEvent.competition
        : isStr(leg.competition) ? leg.competition : null,
      start_at: nativeStart,
    },
    path: [leg.market_name, leg.selection_name].filter(Boolean),
  };
}

export function readOperatorCurrent(payload, now, received = now) {
  const unavailable = { state: "unavailable", rows: [], expires_at: now };
  if (!isNum(payload?.now) || !Array.isArray(payload.opportunities)) return unavailable;
  const expires_at = now + MAX_STATE_AGE_SEC;
  if (expires_at <= received) return unavailable;
  // Odpočítaj aj cestu odpovede: zostávajúca platnosť plynie od začiatku požiadavky.
  const deadline = (ts) => isNum(ts) ? now + (ts - payload.now) : null;
  const preliminary = [];
  const rows = payload.opportunities.flatMap((r) => {
    if (r?.state !== "active" || r.lane !== "A" || !isStr(r.key) || !isStr(r.event?.sport)
        || !Array.isArray(r.legs) || r.legs.length < 2
        || r.legs.some((l) => !isStr(l?.bookmaker) || !isNum(l?.price) || l.price <= 1)) return [];
    const identity_valid_until = deadline(r.identity_valid_until);
    const identity_verified = r.identity_verified === true && identity_valid_until > received;
    const actionable_until = deadline(r.actionable_until);
    if (payload.running !== true || r.actionable !== true || !identity_verified || r.settlement_status !== "compatible"
        || actionable_until <= received
        || r.legs.some((l) => !bookKey(l.bookmaker))
        || !isNum(r.first_seen) || !isNum(r.profit)) {
      preliminary.push({ key: r.key, event: r.event, live: r.live, profit: r.profit, market: r.market,
        label: r.label, active_since: r.active_since, match_confidence: r.match_confidence,
        identity_verified, identity_valid_until,
        warning: r.settlement_warning_reason || r.settlement_warning,
        legs: r.legs.map((l) => ({ book: bookKey(l.bookmaker) || l.bookmaker,
          selection_name: l.selection_name || selectionLabel(l.outcome, r.market),
          price: l.price, quote_age_sec: l.quote_age_sec })),
      });
      return [];
    }
    return [{ ...r, identity_valid_until, actionable_until,
      expires_at: Math.min(expires_at, actionable_until, identity_valid_until),
      legs: r.legs.map((l) => ({ ...adaptLeg(l, { canonical_market: r.market }),
        quote_age_sec: l.quote_age_sec, quote_updated_at: l.quote_updated_at })) }];
  });
  return { state: rows.length ? "available" : "empty", rows, expires_at, preliminary };
}

function adaptRow(raw, startTs) {
  return {
    ...raw,
    market: isStr(raw.canonical_market) ? raw.canonical_market : raw.market,
    label: raw.label || raw.market,
    settlement_status: raw.settlement_status ?? (raw.settlement === "verified" ? "compatible"
      : raw.settlement === "incompatible" ? "incompatible" : "unknown"),
    actionable: true,
    event: {
      sport: raw.sport, league: raw.league, home: raw.home, away: raw.away,
      start: startTs, live: false, score: raw.score ?? null, clock: raw.clock ?? null,
    },
    legs: raw.legs.map((leg) => adaptLeg(leg, raw)),
    first_seen: raw.first_seen,
    active_since: raw.first_seen,
    last_check: null,
    checks: null,
    scannerRow: raw,
  };
}

function rowUsable(row, now) {
  if (!row || typeof row !== "object" || Array.isArray(row)) return false;
  if (row.live !== false || row.klass !== "confirmed" || row.settlement !== "verified" || row.identity_verified !== true) return false;
  if (!isNum(row.profit) || row.profit <= 0 || !isNum(row.expires_at) || row.expires_at <= now) return false;
  if (!isStr(row.key) || !isStr(row.sport) || !isStr(row.league) || !isStr(row.home) || !isStr(row.away) || !isStr(row.start)) return false;
  if (!isNum(row.first_seen) || row.first_seen <= 0) return false;
  if (!Array.isArray(row.legs) || row.legs.length < 2) return false;
  const seen = new Set();
  for (const leg of row.legs) {
    if (!leg || typeof leg !== "object" || Array.isArray(leg)) return false;
    if (!isStr(leg.bookmaker) || !bookKey(leg.bookmaker)) return false;
    if (!isNum(leg.price) || leg.price <= 1 || !isNum(leg.stake) || leg.stake <= 0 || !isNum(leg.updated)) return false;
    if (!isNum(leg.expires) || leg.expires <= now || leg.updated > now + CLOCK_AHEAD_SEC) return false;
    if (!isStr(leg.outcome) || !isStr(leg.source) || !isStr(leg.fixture) || !isStr(leg.market_id) || !isStr(leg.selection_id)) return false;
    if (leg.trace !== `${leg.source}|${leg.market_id}|${leg.selection_id}`) return false;
    const native = `${leg.source}|${leg.fixture}|${leg.market_id}|${leg.selection_id}`;
    if (seen.has(native)) return false;
    seen.add(native);
  }
  return true;
}

export function readCurrent(envelope, now) {
  const unavailable = { state: "unavailable", rows: [] };
  if (!isNum(now) || !envelope || typeof envelope !== "object" || Array.isArray(envelope)) return unavailable;
  if (envelope.source !== CURRENT_SOURCE || !isNum(envelope.as_of) || !isNum(envelope.expires_at)) return unavailable;
  if (envelope.as_of > now + CLOCK_AHEAD_SEC) return unavailable;
  if (envelope.expires_at !== envelope.as_of + MAX_STATE_AGE_SEC) return unavailable;
  if (now >= envelope.expires_at) return unavailable;
  if (envelope.state === "empty") {
    return Array.isArray(envelope.opportunities) && envelope.opportunities.length === 0
      ? { state: "empty", rows: [] } : unavailable;
  }
  if (envelope.state !== "available" || !Array.isArray(envelope.opportunities) || !envelope.opportunities.length) return unavailable;
  if (!Number.isInteger(envelope.count) || envelope.count !== envelope.opportunities.length) return unavailable;
  const rows = [];
  for (const row of envelope.opportunities) {
    if (!rowUsable(row, now)) continue;
    const startTs = Date.parse(row.start) / 1000;
    if (!isNum(startTs) || startTs <= now) continue;  // jeden zlý riadok neskryje platných peerov
    rows.push(adaptRow(row, startTs));
  }
  return rows.length ? { state: "available", rows } : unavailable;
}

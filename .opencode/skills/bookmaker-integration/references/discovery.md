# Discovery: finding everything a bookmaker offers

Goal: a written, evidence-backed answer to "how do I enumerate every sport → competition → event → market
→ selection for each authorized mode, and how do I keep it current?" — before writing the adapter.
Here `live` means in-play data, never execution.

## Rules that are not negotiable

- Read-only, public offer data only. No login, no betting, no account endpoints.
- Check that the task authorizes requests against a real bookmaker, including via Chrome Relay.
  Stay inside the agreed scope and rate. Do not probe blocking thresholds or retry access denials.
- Never commit cookies, tokens, session ids, account data, or raw HAR files. Run
  `python .opencode/skills/bookmaker-integration/scripts/capture_summary.py <file> --strict` before a capture
  becomes a fixture, and extract only response bodies.
- Never state that you inspected the site when you only read a capture or code. Say which one.

## Native acquisition investigation — before architecture selection

HAR, Chrome Relay, DevTools and browser recordings are **browser-assisted research**. They reveal routes,
payloads and protocols; they do not establish a **browser-dependent production** requirement.
Research may use a browser while the chosen collector remains entirely native.

Using documentation, existing captures/code and direct requests, record evidence for each:

- Public or authorized REST APIs: catalogue, batch, full event detail, snapshot and incremental endpoints;
  pagination/caps, PREMATCH/LIVE scope and how new events are discovered without opening their pages.
- Native WebSocket clients and the supported protocol/version (SignalR, STOMP/SockJS, SSE, Socket.IO,
  or another evidenced protocol); initialization, subscriptions, limits and recovery, not just handshake.
- Legitimate API authentication and collector-owned session creation/renewal requirements. An anonymous
  protocol token is not proof of a browser requirement. Do not copy browser cookies or replay sessions;
  login/account endpoints remain outside this discovery scope. Record an unavailable authorization as
  a prerequisite, not a route to probe.
- Native polling or hybrid snapshot/push alternatives: can they cover the full catalogue at an acceptable
  measured freshness? Record tradeoffs rather than assuming push is mandatory.

For each approach use *supported by evidence*, *confirmed unavailable/blocked*, *not applicable*, or
*unverified*, with the source and reason. An untested route is not a confirmed blocker. Do not invent
endpoints, exhaust every protocol, pursue unavailable/unauthorized routes indefinitely or retry a
rejected route. Use the transport criteria in `architecture.md` before implementation.

## Step 0 — what the repository already knows

Before touching the network, search for prior work; much of it is not on the current branch:

```
python -m surebet.ingestion list
git branch -a --list '*<name>*'            # research branches (read with `git show <branch>:<path>`, never merge)
git log --all --oneline -i --grep '<name>' | head -20
```

Also look in `docs/` (`*<name>*`), `surebet/providers/` (legacy sources: parsers and market mappings are
evidence of field meaning, not of completeness), `surebet/<name>*/`, `extension/`, `tools/`, and root-level plan
files. Legacy code tells you what someone managed to parse; it is usually
restricted to a handful of sports and markets — never copy its sport or market allowlist as the scope.

## Mode A — autonomous within the explicitly approved traffic scope

1. Start from documentation, prior captures and the native investigation above. Open the site with network
   recording: home, sport, competition, prematch
   detail, live overview and live detail; scroll/expand "all markets" once. This is research, not a
   prescription for production acquisition.
2. Export/inspect requests. For each JSON/WS endpoint record: URL template, parameters, who triggers it
   (navigation, scroll, timer, socket), response size, cache headers.
3. Find the catalogue root (sports list/tree). Enumeration must start there, not from the home page.
4. Follow one branch to the leaves and confirm counts at each level against numbers the site itself
   shows (event counters, "+123 markets", badges).
5. Leave the live detail open for a few minutes to capture updates, a suspension and, if possible, an
   event ending.
6. Save sanitized captures; summarize them with `capture_summary.py`.

## Mode B — user-assisted (captures or notes provided)

1. `python .opencode/skills/bookmaker-integration/scripts/capture_summary.py <files…>` — endpoint inventory,
   WebSocket protocol classification, pagination hints, credential check.
2. Read the actual bodies of each endpoint family once. The summary classifies; it does not understand.
3. List what the capture cannot show and ask the user for exactly that (one batch, concrete):
   e.g. "HAR of opening the sports menu", "10 minutes of the live detail WebSocket frames",
   "the response when scrolling to the end of a competition". Ask only for what the repository and the
   given files cannot answer.
4. Without the missing pieces: implement what the evidence supports, mark the rest in `Coverage.gaps`,
   COVERAGE.md and VERIFICATION.md. Do not invent endpoints or parameters by analogy with another site.

## Investigation checklist

Answer each item with evidence (file/frame reference) or mark it unknown. Unknown ≠ absent.

**Enumeration**
- [ ] Catalogue root: sports (incl. e-sports, virtuals, specials, outrights/long-term bets).
- [ ] Sport → categories/countries → competitions → events. Does any level lazy-load or paginate
      (`page`, `offset`, `limit`, `cursor`, "load more", infinite scroll)? What is the page size and the
      stop condition? Is there a hard cap per response?
- [ ] Does the bookmaker declare totals (event count per competition, market count per event)? Those are
      your `Coverage.declared` and `Fixture.declared_markets`.
- [ ] Event detail: is there an endpoint returning ALL markets of one event? Are markets split by tab/group
      requiring several requests? Is the list in overview responses a subset (→ `complete=False`)?
- [ ] LIVE: separate catalogue? Separate ids? Same ids as prematch for the same event?
- [ ] Time horizon: how far ahead does the catalogue go; are far events listed without markets?

**Identity**
- [ ] Stable ids for event, market, selection, market type. Do ids change when a market is re-created,
      when an event goes live, or between REST and WS?
- [ ] Participants in home/away order? Any neutral-venue or swapped-order flag? Full names vs short.
- [ ] Start time field, timezone, units (ms vs s).

**Market structure**
- [ ] Native market-type code vs. display name (localized names are not identities).
- [ ] How lines are represented (parameter, specifier, part of the name, per-selection).
- [ ] Status fields: suspended/locked/hidden/closed at event, market and selection level; price `1.0`,
      `0`, `null`, missing.
- [ ] Variants: cash-out flags, boosted odds, "bet builder", combined markets, player props, ranges.

**Updates**
- [ ] Transport: polling REST, SSE, raw WebSocket JSON, SockJS, STOMP, Socket.IO/Engine.IO, SignalR, MQTT…
      Identify from frames, not from the URL.
- [ ] Handshake and subscription model: global topic vs per-event topic/room; limits on concurrent
      subscriptions per connection.
- [ ] Message types: create / update / delete for events, markets, selections; is an update a full
      replacement of the market or a field patch?
- [ ] Ordering: sequence numbers or versions? How is a missed message detectable? If it is not
      detectable, periodic snapshot reconciliation is mandatory.
- [ ] Snapshot + delta race: how the site itself initializes (snapshot then subscribe, or subscribe then
      snapshot) and which wins on conflict.
- [ ] Heartbeats/pings and their interval → basis for `max_age` / stale detection.
- [ ] Reconnect: does the server resend state, or is a fresh snapshot required? Session expiry.
- [ ] Lifecycle: event created, postponed, started (prematch → live), finished, removed.

**Limits**
- [ ] Observed rate limits, `Retry-After`, block pages, required pacing for one full pass.
- [ ] Cost of a full pass: requests × size × interval → achievable refresh interval per fixture tier.
- [ ] Claimed browser-only dependency: what native approaches and confirmed limitations support it?
      Record unknowns separately; apply `architecture.md`'s transport criteria, never infer browser necessity.

## Protocol recipes

| Seen in capture | Meaning | Reuse |
|---|---|---|
| Frames `o`, `h`, `a["…"]`, `c[…]` | SockJS | `ingestion.transport.stomp.decode_sockjs` |
| Text starting `CONNECT`/`SUBSCRIBE`/`MESSAGE` + headers + `\0` | STOMP | `ingestion.transport.stomp.parse_stomp/encode_frame`; state machine example `surebet/fortuna/live.py` (`LiveSync`) |
| `0{…}`, `40`, `42["event",…]`, `42/ns,[…]`, `2`/`3` pings | Engine.IO / Socket.IO | `ingestion.transport.socketio.parse_event`; versioned JSON-patch stream example `surebet/tipsport_feed/stream.py` |
| JSON ending with `\x1e` | SignalR | no shared codec yet — write it inside the bookmaker package; extract when a second user appears |
| `[{"op":"replace","path":…}]` | RFC 6902 JSON Patch | `ingestion.transport.jsonpatch.apply_patch` |
| Plain REST with `ETag`/`Last-Modified` | conditional polling | `ingestion.transport.http.PoliteHTTP` |

Put a codec into `ingestion/transport/` only when two bookmakers actually share it. Synchronization state
machines (snapshot-vs-delta rules, version continuity) stay inside the bookmaker package: their rules differ
per site and copying one site's assumptions onto another loses data silently.

## Output of discovery

Write findings into INTEGRATION.md ("Objavovanie zápasov a trhov", "Transport a protokoly",
"Úvodný stav a priebežné aktualizácie"), each tagged *fact (source)* or *hypothesis*. Include the native
investigation and architecture decision record under "Prečo táto stratégia", with browser research
separate from runtime dependencies. Unknowns go to COVERAGE.md "Neznáme, medzery a nepodporované".

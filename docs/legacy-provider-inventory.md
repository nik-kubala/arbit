# Legacy provider inventory (WP0.5, plan D4 / §8.10)

Status: inventory built from code and defaults on branch `feat/arbitrage-resolver` (2026-11-22).
Every untagged statement is **[C]** = verified by reading the cited code. **[I]** = inference from the
code, not directly read. **[U]** = unknown; the production `.env` is not in the repository, so
production enablement and live behaviour cannot be confirmed from the repo (plan §8.10).

Per decision D4: **Option B.** Migration only for providers still needed in production; retirement is
recommended only after replacement coverage is verified; nothing is removed automatically. **This
document recommends removing nothing.** Retirement is a separate owner-approved task (WP3.6) with a
parallel-run period.

## 1. Exact owner request (no secrets)

To classify the paths below, the owner is asked to provide the non-secret enablement settings from the
production `.env` and one non-secret block of a production `state.json` (`STATE_FILE`, `state.json`,
written at `main.py:2308`; `sources` is `[{"name": <provider name>, "events": <count>}, …]`,
`main.py:2315-2316`):

- Lists: `PROVIDERS` (default `fortuna,oddspapi,pulsescore`, `config.py:42`), `BOOKMAKERS`
  (default empty, `config.py:45`), `EXTENSION_BOOKS` (default `fortuna,nike,doxxbet`, `config.py:120`),
  `PULSESCORE_BOOKS` (default empty, `config.py:368`), `LIVE_BOOKS` (default empty, `config.py:372`),
  `CRYPTO_BOOKS` (default empty, `config.py:249`), `OFF_SPORTS` (default empty, `config.py:34`).
- Feed flags: `PULSESCORE_OFF` (default 0, `config.py:131`), `TIPSPORT_EVENTS_API` (default 1,
  `config.py:381`), `TIPSPORT_WEB_FEED` (default 1, `config.py:136`), `TIPOS_FEED` (default 1,
  `config.py:138`), `SYNOTTIP_FEED` (default 1, `config.py:140`), `STAKE_FEED` (default 1,
  `config.py:143`), `TIPSPORT_SK_LIVE` (default 0, `config.py:375`), `LIVE_ENABLED` (default 1,
  `config.py:353`), `HYBRID_ENABLED` (default 0, `config.py:312`), `HYBRID_SHADOW` (default 0,
  `config.py:317`), `BET365_CHROME_HYBRID` (default 0, `config.py:390`), `FORTUNA_LIVE` (default 0,
  `config.py:87`).
- From production `state.json`: the whole `sources` array (provider names and event counts,
  `main.py:2315-2316`) and, if convenient, the `effective` block (`main.py:2324-2328`).

No keys (`PULSESCORE_KEY`, `ODDSPAPI_KEY`, `ODDS_API_KEY`, `TELEGRAM_*` tokens, chat ids) are needed or
wanted.

## 2. Classification summary

Classes: **migrate** (unique value, keep and route through `engine_market` in WP3.1), **retirement
candidate** (a declared replacement exists; retire only after owner data confirms enablement and a
parallel run confirms coverage), **unknown** (no declared replacement on this branch, or the
authoritative source is undecided). No row recommends removal now.

| Legacy path | Enable condition (default) | Declared replacement | Classification |
|---|---|---|---|
| `provider:fortuna` (`providers/fortuna.py`) | `"fortuna" in PROVIDERS`, PS hybrid Fortuna off (default **on**) | `fortuna` adapter | retirement candidate (pending owner data, parallel run) |
| `ext:fortuna` | `"extension" in PROVIDERS` + `EXTENSION_BOOKS` (default **on**) | `fortuna` adapter | retirement candidate (pending owner data; hybrid interplay [U]) |
| `pulsescore:fortuna-sk` (`fortuna_pulsescore.py`) | `HYBRID_ENABLED`/`HYBRID_SHADOW` or `fortuna-sk` in `PULSESCORE_BOOKS`/`CRYPTO_BOOKS`/`MARKET_FETCH` (default **off**) | `fortuna` adapter | retirement candidate (pending owner data) |
| `pulsescore:bet365` (`Bet365Main`/`Bet365Detail`/`Bet365HockeyDetail`) | `PULSESCORE_OFF=0` + `bet365`/`bet365detail` in PROVIDERS (default **off**) | `bet365` adapter | retirement candidate (pending owner data; `_verify_bet365` role must survive) |
| `ext:bet365` (Chrome hybrid) | `BET365_CHROME_HYBRID=1` (default **off**) | `bet365` adapter | retirement candidate (pending owner data) |
| `pulsescore:tipsport` (events or leagues+details) | `PULSESCORE_OFF=0` + `pulsescore` in PROVIDERS (default **on**) | none declared | **migrate** (sole arbitrage-usable prematch TipsportCZ source on this branch) |
| `TipsportLiveWS` / `TipsportLive` (PulseScore LIVE) | `LIVE_ENABLED=1` + `PULSESCORE_KEY` (key presence [U]) | tipsport adapter covers SK live identity only | **unknown** (CZ vs SK authority undecided; adapter does not declare it) |
| `provider:tipsport-sk-live` (`providers/tipsport_sk_live.py`) | `TIPSPORT_SK_LIVE=1` (default **off**) | `tipsport` adapter | retirement candidate (pending owner data, parallel run) |
| `ext:tipsport` (tipsport.sk lists + details) | `TIPSPORT_WEB_FEED=1` + `"extension" in PROVIDERS` (default **on**) | none declared (tipsport adapter PREMATCH is unusable by design) | **unknown** |
| `providers/tipsport.py` (tipsport.sk public prematch) | `"tipsport" in PROVIDERS` (default **off**) | none declared | **unknown** |
| `ext:tipos` (`providers/tipos.py`) | `TIPOS_FEED=1` + `"extension" in PROVIDERS` (default **on**) | `tipos` adapter | retirement candidate (pending owner data, parallel run) |
| `ext:synottip` (`providers/tipos.py`, Synottip identity) | `SYNOTTIP_FEED=1` + `"extension" in PROVIDERS` (default **on**) | none on this branch (`feat/synottip-ingestion` [I]) | **unknown** |
| `ext:doxxbet`, `pulsescore:doxxbet-sk` | defaults **on** (ext) / **off** (ps) | none on this branch (`feat/doxxbet-ingestion` [I]) | **unknown** |
| `ext:nike`, `pulsescore:nike-sk` | defaults **on** (ext) / **off** (ps) | none on this branch (`feat/nike-ingestion` [I]) | **unknown** |
| `ext:stake` + `providers/stake.py` | `STAKE_FEED=1` + `"extension" in PROVIDERS` (default **on**) | none | **migrate** (private alerts, fair-price reference, target selection) |
| `oddspapi` (`providers/oddspapi.py`) | `"oddspapi" in PROVIDERS` + `ODDSPAPI_KEY` (default **on**) | none | **migrate** |
| `polymarket` | `"polymarket" in PROVIDERS` (default **off**) | none | **migrate** (unique venue, fee-aware) |
| `theoddsapi` | `"theoddsapi" in PROVIDERS` + `ODDS_API_KEY` (default **off**) | none | **migrate** (costs credits; no SK books) |
| PulseScore extra books (`PULSESCORE_BOOKS`, `CRYPTO_BOOKS`, `MARKET_FETCH` regional) | opt-in (default **off**) | none | **migrate** (incl. tap/replay backtest capability) |
| `LIVE_BOOKS` → `BookLiveWS` (e.g. `ps3838`) | `LIVE_BOOKS` opt-in (default **off**) | none | **migrate** (~0 s live freshness) |
| demo (`providers/demo.py`) | `--demo` only, never production | none | not a production path; keep for offline runs |

## 3. Cross-cutting facts that apply to every legacy path

- **Freshness on the legacy path never expires.** No legacy parser sets `Quote.expires`; on the
  ingestion path `expires = confirmed_at + max_age` (`models.py:19`, bridge per plan §8.9/K2). The
  engine's `_fresh` keeps a quote with `updated is None` (`arbitrage.py:117-120`, plan finding K2),
  so a legacy quote with no timestamp counts as fresh. Per provider, "Freshness" below says whether
  `updated` is populated and from what.
- **Meaning lives in the key string** (plan finding K1): each parser composes its own keys
  (`h2h`, `h2h_regtime`, `rt_totals_…`, `1h_h2h`, `dc`, `dnb`, `btts`, `ah_±X.5`, `totals_X.5`,
  `home_/away_totals_X.5`, `set1_h2h`, `sets_…`, points totals) instead of going through
  `ingestion/semantics.engine_market`.
- **Bookmaker identity and families.** Legacy quotes are matched to adapters of the same identity by
  the scanner (`registry.replaced`, `main.py:79,116,122,183`): an enabled adapter in `BOOKMAKERS`
  silently disables the legacy source of the same bookmaker. TipsportCZ and TipsportSK are one family
  (`arbitrage.py:101-105`, `BOOK_FAMILY`), so no cross-Tipsport surebet is possible regardless.
- **Live sources fabricate `start = now`** (`live.py:103,178`, `live_ws.py` `Bet365LiveWS._parse`,
  `tipsport_sk_live.py:84`), which is why the matcher has no live time gate (plan M5).

## 4. Inventory per path

### 4.1 Fortuna (3 legacy paths)

Common: identity `FortunaSK`, family `Fortuna`. Sports and market keys are identical in all three
paths because two of them share the parser.

**Enable conditions [C]:**
- `provider:fortuna`: `"fortuna" in PROVIDERS` and not (PulseScore hybrid Fortuna active with a key)
  (`main.py:125-131`). `PROVIDERS` default contains `fortuna` (`config.py:42`), so **on by default**.
- `ext:fortuna`: `"extension" in PROVIDERS` and `fortuna` in `EXTENSION_BOOKS` (default includes it,
  `main.py:100-124`, `config.py:120`) — **on by default** provided `extension` is in `PROVIDERS` [U].
- `pulsescore:fortuna-sk`: in `PULSESCORE_BOOKS`/`CRYPTO_BOOKS`/`MARKET_FETCH`, or added automatically
  under `HYBRID_ENABLED`/`HYBRID_SHADOW` (`main.py:87-96`); default **off**.

**Phases, sports, market keys [C]:** prematch only in all three Fortuna legacy paths (`kind !=
"PREMATCH"` skipped, `fortuna.py:105`; live `isLive`/`LiveBetting` skipped in the extension parsers,
`extension.py:446,527,677`). Sports: soccer, tennis, ice hockey, volleyball (`fortuna.py:38-39`;
extension DOXX/Niké differ, see §4.6). Market keys (legacy parser `fortuna.py:188-291`):
soccer `h2h`, `1h_h2h`, `dnb`, `dc`, `totals_X.5`, `1h_totals_X.5`, `home_/away_totals_X.5`, `ah_±X.5`,
`btts`; ice hockey `h2h_regtime` (regulation 1X2, `fortuna.py:205-207`), `h2h` only when the market name
says incl. overtime (`fortuna.py:208-212`), `rt_totals_X.5` vs `totals_X.5` and `rt_ah_` vs `ah_`
(`fortuna.py:213-242`); tennis/volleyball `h2h`, `set1_h2h`, points totals (`points_key`), `sets_totals_`,
`sets_ah_` (`fortuna.py:220-259`). The PulseScore SK parser reuses `PulseScoreTipsport._parse` with
renamed canonical markets and period mapping so the same keys come out (`fortuna_pulsescore.py:51-136`).

**Freshness [C]:** `provider:fortuna` builds quotes with no timestamp at all
(`Quote(BOOK, float(price), link)` at `fortuna.py:163-164`), i.e. `updated=None` → unknown age is fresh
(K2). `ext:fortuna` and `pulsescore:fortuna-sk` do carry timestamps: the extension stamps each quote with
the capture time of its response (`extension.py:488-491`), PulseScore stamps from `updatedAt`
(`pulsescore.py:157`). None set `expires`. The extension feed also drops captures older than
`INGEST_MAX_AGE_MIN` (default 10 min, `main.py:123`, `config.py:150`).

**Unique capabilities [C]:** `provider:fortuna` is the only legacy path that polls the bookmaker's REST
API from the scanner process (rate-limited to 1 req/s, `fortuna.py:68-69`); the extension path is passive
(no requests of its own, `extension.py:1-3`); the PulseScore path is a third-party feed. No verification
role, no private alerts. Under `HYBRID_ENABLED` the scanner deliberately runs PulseScore and Chrome
sources for the same fixture and separates them by `Quote.origin` (`main.py:104-122`, `extension.py:397-402`).

**Declared replacement [C]:** the `fortuna` adapter declares
`replaces=("provider:fortuna", "ext:fortuna", "pulsescore:fortuna-sk")` (`bookmakers/fortuna/__init__.py:9`).
With `BOOKMAKERS=fortuna` all three legacy paths are skipped at build time (`main.py:79,116-118,125-126,183-185`).

**Replacement capabilities [C],** from `bookmakers/fortuna/COVERAGE.md` + `INTEGRATION.md`:
dynamic discovery of all sports and tournaments (not the legacy's fixed four) with every market parsed
and kept, classified or with a `note`; PREMATCH freshness is bounded (`FORTUNA_MAX_AGE_FACTOR` × expected
refresh, `confirmed_at` + `max_age` → real `expires`); live replay of the WS recorded; LIVE optional and
**off by default** (`FORTUNA_LIVE=0`, `config.py:87`); verified on recordings and a browser session per
`docs/fortuna-spustenie.md` §13, long-run production behaviour not measured (COVERAGE summary). The
Chrome-hub variant (`hub_source.py`) exposes the same contract from the user's browser via
`INGEST_REMOTE` (INTEGRATION).

**Side-by-side and lost coverage:** the adapter collects strictly more prematch markets (it keeps even
unclassified markets with a note, COVERAGE; the legacy parser keeps only mapped rule-table names,
`fortuna.py:188-291`) on the same bookmaker identity, with strictly better freshness semantics
(`expires`, `INTEGRATION.md`). Lost if the legacy paths were switched off today: nothing known — but
the comparison was made on recordings, **not** on simultaneous production data [U], and production may
still run the legacy path without the adapter [U]. Hence: retirement candidate, pending owner data and
a parallel run (no removal now).

### 4.2 Bet365 (2 prematch live-data paths + 2 live paths + verification role)

**Enable conditions [C]:** `pulsescore:bet365` family — `PULSESCORE_OFF=0` and `bet365` or `bet365detail`
in `PROVIDERS` plus a key (`main.py:140-179`); `PROVIDERS` default does **not** include them → off by
default, [U] in production. `Bet365HockeyDetail` additionally needs `BET365_HOCKEY_DETAIL=1` (default 0)
and ice-hockey in `BET365_SPORTS` (default `soccer,tennis`, `config.py:156,158`); `Bet365Detail` needs
non-empty `BET365_DETAIL_LEAGUES` (default empty, `config.py:160`). `ext:bet365` — the Chrome hybrid,
`BET365_CHROME_HYBRID=1` (default 0, `config.py:390`) with `extension` in `PROVIDERS` and a PulseScore
key (`main.py:81-84`); it feeds `bet365_chrome.apply`, not the `ExtensionFeed` list
(`main.py:85,1679,2028-2030`, `extension.py:54-58`).

**Phases, sports, market keys [C]:** prematch only from these classes (live is § `Bet365LiveWS`).
Sports: soccer, tennis, table-tennis, volleyball, esports, ice hockey (`bet365_pulsescore.py:32-36`).
`Bet365Main` emits `h2h` everywhere and hockey `totals_X.5` incl. overtime (`bet365_pulsescore.py:252-263`);
`Bet365Detail` (soccer) emits `h2h`, `dc`, `btts`, `totals_X.5` ("Goals Over/Under", "Alternative Total
Goals") and `ah_±X.5` ("Asian Handicap", couple lines must be opposite, split quarter lines skipped;
`bet365_pulsescore.py:392-448`); `Bet365HockeyDetail` adds hockey `h2h_regtime` ("3-Way" regulation
1/X/2), `dc`, `h2h` (Money Line incl. OT) and `totals_X.5` (`bet365_pulsescore.py:569-601`).

**Freshness [C]:** every quote carries `updatedAtUTC` — per event or, in detail parsing, per tab
(newest tab wins, `bet365_pulsescore.py:383-389,251,372`); `expires` never set. The bookmaker leg is
additionally re-verified before sending:

**Unique capabilities [C]** — the verification role is the load-bearing difference:
- `_verify_bet365` (`main.py:372-448`): before a prematch tip, if the Bet365 quote is older than
  `BET365_VERIFY_AGE_SEC` (60 s) or above fair price, it pulls a fresh single-event detail
  (`/events/{fi}`) in background workers, replaces the quotes and recomputes; price staleness of the
  league listing was 20–45 min per the docstring (`main.py:372-374`). Disabled only when the bookmaker
  is ingestion-owned or `BET365_VERIFY=0`/`PULSESCORE_OFF=1` (`main.py:379-384`) — the PulseScore Bet365
  path is therefore also the freshness source for the verification role [plan §8.10].
- Affiliate deep links and one-tap slip links (`bet365_pulsescore.py:47-81`), wired into tips.
- Budget logic (off-market %, fair-price skip, near prefetch) all key off this path's `updated` and
  `ref` (`main.py:397-420, main.py:480-540` group `bet365`).

**Declared replacement [C]:** the `bet365` adapter declares
`replaces=("pulsescore:bet365", "ext:bet365")` (`bookmakers/bet365/__init__.py:8`); the legacy sources
and the old verifier/overlay stop for Bet365 when the adapter runs (`main.py:379,162-163,237-244`,
INTEGRATION "Znovupoužité spoločné komponenty").

**Replacement capabilities [C]** (COVERAGE/INTEGRATION/VERIFICATION): passive browser capture only —
no requests to Bet365; every HTTP price has `Health.usable=False`; a usable prematch price needs a
native WS confirmation `PM<FI>-<selection>` in the same tab/generation; "Príjem prirodzenej PREMATCH
cenovej `U` správy v skutočnom behu zostáva **NEOVERENÝ**" (INTEGRATION) — prices expire after 30 s
without new confirmation; live recorded coverage spans 14 sports. Production operation **unverified**
(COVERAGE/VERIFICATION headers).

**Side-by-side and lost coverage:** PulseScore gives complete prematch listings (~220 soccer leagues,
`bet365_pulsescore.py:5` docstring), per-tab timestamps, league-level detail refresh for verification
and slip links; the adapter gives protocol-correct price confirmation but no crawler over the whole
catalogue (`Coverage.complete=None`) and its prematch price flow is unverified in a real run [C per the
adapter docs; U in production]. Coverage that would be lost if the legacy path were dropped today:
**fresh single-event refresh for verification (`_verify_bet365`), full league-listing prematch, hockey
regulation-time detail, slip links**. Classification: retirement candidate pending owner data
(adapter production status is [U]) — the verification role must be preserved or re-implemented before
any retirement; no removal now.

### 4.3 Bet365 and Tipsport LIVE via PulseScore (`Bet365LiveWS`, `TipsportLiveWS`, `BookLiveWS`, REST fallbacks)

**Enable conditions [C]:** `LIVE_ENABLED=1` (default 1, `config.py:353`) + `PULSESCORE_KEY`
(presence [U]); if `websocket-client` is installed, the WS classes are used, otherwise the REST
fallback (`main.py:227-245`). `TipsportLiveWS` is always added; `Bet365LiveWS` unless
`pulsescore:bet365` is owned; `BookLiveWS` per `LIVE_BOOKS` entry unless `pulsescore:<book>` is owned
(`main.py:232-239`); `LIVE_BOOKS` default is empty (`config.py:372`) → **off by default**.

**Phases, sports, market keys [C]:** LIVE only; sports limited by `LIVE_SPORTS` (default
`soccer,esports`, `config.py:355`). `TipsportLiveWS`/`TipsportLive`: soccer `h2h` + `dc`, other sports
two-way `h2h` only, period must be `FULL_TIME` (`live.py:96-128` — reused by the WS wrapper,
`live_ws.py:93-109`). `Bet365LiveWS`: soccer `h2h` (1X2 via N2 codes or name matching) + `dc`; other
sports two-way `h2h` from the first `WINNER_MG`/`RESULT_MG` group (`live_ws.py:185-268`). REST
`Bet365Live`: `h2h` main market only (`live.py:131-182`, docstring `live.py:9`). `BookLiveWS`: any
PulseScore book slugs in the Tipsport format, exchange commission/liquidity folded in for
`orbitxch`/`bfb247` (`live_ws.py:111-135`, `pulsescore.py:311-327`); measured quote age ~0 s
(`live_ws.py:111` docstring).

**Freshness [C]:** `updatedAtUTC` or capture time (`live.py:107,144,176`; `live_ws.py`
`Bet365LiveWS._parse`); the WS rotator discards snapshots older than `STALE_SEC=30`
(`live_ws.py:34,90`). `start = now` is fabricated (`live.py:103,178`) → all-against-all live matching
(plan M5). `expires` never set.

**Unique capabilities [C]:** second-scale live freshness for the two live identities plus
`LIVE_BOOKS` (e.g. Pinnacle live); score/clock are carried for soccer and esports (`SCORE_SPORTS`,
`live.py:37,105,175`).

**Declared replacement:** TipsportCZ live has **no** adapter on this branch (the tipsport adapter is
the SK identity, §4.4). Bet365 live is covered by the bet365 adapter only if that adapter runs [U].

**Side-by-side and lost coverage:** for Tipsport CZ live there is nothing to compare on this branch —
**migrate/unknown pending the CZ-vs-SK authority decision**; for Bet365 live, the adapter's recorded
live WS coverage is 14 sports (`bet365/COVERAGE.md`) vs the legacy `LIVE_SPORTS` default, but the
adapter's production run is [U]. No removal.

### 4.4 Tipsport SK — receiver LIVE (`provider:tipsport-sk-live`) and the tipsport adapter

**Enable condition [C]:** `TIPSPORT_SK_LIVE=1` (default 0, `config.py:375`) + a local receiver at
`TIPSPORT_SK_LIVE_URL` (default `http://127.0.0.1:8765`, `config.py:376`) — **off by default**.

**Phases, sports, market keys [C]:** LIVE only; scanner-side sports filter is `LIVE_SPORTS`; provider
maps soccer, tennis, basketball, table-tennis, ice hockey, esports (`tipsport_sk_live.py:27`). Markets,
deliberately minimal until verified: soccer `h2h` (90 min 1X2), ice hockey and basketball `h2h_regtime`
(draw only exists in regulation), tennis/table-tennis/esports two-way `h2h`
(`tipsport_sk_live.py:7-10,36-54`).

**Freshness [C]:** the provider returns **nothing** unless the receiver reports `usable`+`confirmed_at`
(a live connection plus subsequent versions, `tipsport_sk_live.py:74-75,91`); `Quote.updated` is the
frame timestamp that confirmed the state (`tipsport_sk_live.py:5,91`). `expires` never set.

**Unique capabilities [C]:** the only source that gets Tipsport SK odds straight from the user's
browser with a freshness confirmation gate.

**Declared replacement [C]:** the tipsport adapter declares
`replaces=("provider:tipsport-sk-live",)` (`bookmakers/tipsport/__init__.py:13`); the legacy provider is
skipped when `BOOKMAKERS` contains `tipsport` (`main.py:222-226`, `registry.replaced`).

**Replacement capabilities [C]** (tipsport COVERAGE/INTEGRATION): LIVE collects every match, market
and selection from the LE/LMEG snapshots with versioned patches (RFC 6902), confirmed at max 30 s
(`max_age` = `LIVE_MAX_AGE_SEC`), 8 mapped sports; but a **measured gap** remains: the snapshot carries
only 2–6 of dozens of markets the site offers per match (`countEventTables`), PREMATCH is collected but
always `usable=false`, and nothing was verified against the live site with a second source
(`tipsport/COVERAGE.md`, "Dostupné verzus zbierané", "Neznáme"). Live production behaviour [U].

**Side-by-side and lost coverage:** the adapter is a strict superset of the legacy path's market set
(more mapped markets, dc, confirms continuity) and supersedes its private `/snapshot` transport with
the standard `/odds/v1` contract. Legacy-only value: the receiver's CONNECTED gate is simpler than the
adapter's snapshot/patch machinery, and the adapter's live session is unmeasured in production [U].
Classification: retirement candidate pending owner data (is `TIPSPORT_SK_LIVE` on in production?) and a
parallel run against `docs/tipsport-live-feed.md` behaviour. No removal now.

### 4.5 Tipsport prematch — three competing sources, none replaced

Three legacy paths produce Tipsport prices with no adapter on the production scan declaring
arbitrage-usable PREMATCH for the Tipsport identity (family `Tipsport` groups CZ+SK, `arbitrage.py:101-105`):

1. **PulseScore TipsportCZ prematch** (identity `TipsportCZ`): `PULSESCORE_OFF=0` +
   `pulsescore` in `PROVIDERS` (default **on**, `main.py:146-161`). With `TIPSPORT_EVENTS_API=1`
   (default) it is `PulseScoreBook("tipsport")` over `/events` (all matches, all markets,
   `pulsescore.py:148-156`); otherwise `PulseScoreTipsport` leagues + configured detail leagues
   (`PULSESCORE_DETAIL_LEAGUES`, `config.py:115-116`). Sports per `PULSESCORE_SPORTS` default
   `soccer,tennis,basketball,table-tennis` (`config.py:112`). Market keys: soccer `h2h`, `1h_h2h`,
   `1h_totals_`, `dc`, `btts`, `totals_`, `ah_` (with Cloudbet home-view and exchange-ladder handling);
   hockey `rt_totals_` for TipsportCZ, `h2h_regtime` for 1X2 with draw, explicit "do rozhodnutí" for OT
   `h2h`/`totals_`; other sports two-way `h2h` (`pulsescore.py:176-271`). Freshness: `updatedAt`
   (`pulsescore.py:157`); live events excluded (`pulsescore.py:152`). `expires` never set.
   Unique roles: `_verify_books` refreshes TipsportCZ legs pre-send via `PulseScoreEventDetail`
   (`main.py:666+`, `pulsescore.py:517-554`), and the tap/replay recording attaches to PulseScore books
   (`pulsescore.py:421-422,495-496`, `tap.py:22`).
2. **`ext:tipsport`** (identity `TipsportCZ`, origin Chrome): `TIPSPORT_WEB_FEED=1` (default) +
   `extension` in `PROVIDERS` (`main.py:107-108`) — **on by default** [U in production]. Prematch only;
   sports soccer, tennis, ice hockey, volleyball (`extension.py:841`). Market keys: list `h2h`
   (or `h2h_regtime` when a non-soccer draw exists in the listing), `dc`; detail adds `totals_`,
   `1h_totals_`, `ah_`, `btts`, `dnb`, `1h_h2h`, `home_/away_totals_` (`extension.py:845-912`).
   Freshness: per-capture `ts` stamps (`extension.py:909`); capture older than `INGEST_MAX_AGE_MIN`
   is dropped (`main.py:123`). Unique roles: on-demand tip verification (`request_verify`,
   `verify_online`, `tipsport_fresh`, `extension.py:794-833,915-923`) used by
   `TIPSPORT_WEB_VERIFY` overlays (`main.py:2026-2060,2178+`) — web-verified tips are private-channel
   alerts (`ALERT_CHAT_IDS`, `config.py:133`).
   **Note [C]:** the tipsport adapter declares only `replaces=("provider:tipsport-sk-live",)` — it does
   **not** claim `ext:tipsport`, and its own prematch is always unusable
   (`tipsport/INTEGRATION.md` "PREMATCH … do arbitráže nevstupujú").
3. **`providers/tipsport.py`** (direct tipsport.sk POST, identity `Tipsport`): `"tipsport" in PROVIDERS`
   — **off by default** (`main.py:97-99`). Prematch; soccer, tennis, basketball, table-tennis
   (`tipsport.py:27`); markets `h2h`/`h2h_regtime` only (`tipsport.py:77`). Freshness: no timestamp
   (`tipsport.py:81`). No declared replacement.

**Side-by-side and lost coverage / classification:** which Tipsport source is authoritative for CZ and
SK, prematch and live, is the open question from plan §8.10. Today the paid scan compares **all** of
them (same family guard prevents CZ×SK self-arbitrage). If any one is switched off today it is a live
coverage loss [U]: PulseScore adds detail leagues and freshness timestamps; `ext:tipsport` adds
on-demand verification; the direct provider adds nothing unique beyond a third transport. Enabling the
tipsport adapter switches off only the SK live path, not any prematch path. Classification: PulseScore
TipsportCZ prematch → **migrate** (it is the default-on, arbitrage-usable prematch source);
`ext:tipsport` and `providers/tipsport.py` → **unknown** pending the authority decision and owner
enablement data. No removal now.

### 4.6 Niké, DOXXbet, Synottip (Chrome + PulseScore SK paths, no replacement on this branch)

**Enable conditions [C]:**
- `ext:nike`, `ext:doxxbet`, `ext:synottip`: `"extension" in PROVIDERS` + defaults of
  `EXTENSION_BOOKS` (nike, doxxbet) and the feed flags `SYNOTTIP_FEED=1` (`main.py:100-124`,
  `config.py:120,140`) — **on by default** [U in production]. `BOOKMAKERS` adapters for these books
  do not exist on this branch, so `owned` never claims them (`main.py:116-118`).
- `pulsescore:doxxbet-sk`, `pulsescore:nike-sk`: only under hybrid/`PULSESCORE_BOOKS`/`CRYPTO_BOOKS`/
  `MARKET_FETCH` (`main.py:87-96`, `pulsescore.py:301-304`) — **off by default**.

**Phases, sports, market keys [C]:** prematch only (`isLive`/`LiveBetting`/"PREMATCH" filters,
`extension.py:446,527,677`). Niké (`extension.py:508-654`): soccer (`Zápas` → `h2h`+`dc`, `1. polčas` →
`1h_h2h`, totals/`1h_totals_`, dnb, `btts`, `home_/away_totals_`, `ah_`), ice hockey (`h2h_regtime`, `dc`,
`h2h` incl. OT via "do rozhodnutia", `rt_totals_`, `totals_`, `rt_ah_`), tennis/volleyball (`h2h`,
`set1_h2h`, `sets_totals_`, points totals, `sets_ah_`). DOXXbet (`extension.py:648-783`): soccer, ice
hockey, tennis, volleyball (`extension.py:648`); soccer `h2h`,`dc`,`btts`,`dnb`,`totals_`,`1h_totals_`,
`home_/away_totals_`,`ah_`,`1h_h2h`; hockey regulation-time everything with `rt_` keys incl.
`h2h_regtime`; volleyball `h2h`, `set1_h2h`, points totals. Synottip: identical to Tipos
(`providers/tipos.py` shared parser, `extension.py:430-432`): soccer, ice hockey, tennis, volleyball
(`tipos.py:28`) with the full Tipos market set (§4.7). The PulseScore SK variants reuse the Fortuna SK
parser (`pulsescore.py:304-309`, `fortuna_pulsescore.py:16-26`).

**Freshness [C]:** per-capture `ts` on every quote (`extension.py:418,488-491,666-783`);
PulseScore `updatedAt` (`pulsescore.py:157`); captures expire by `INGEST_MAX_AGE_MIN` (`main.py:123`).
`expires` never set. Note: SK path freshness was measured per book (Cloudbet ~56 min old etc.,
`pulsescore.py:277-278`).

**Unique capabilities [C]:** each is currently the *only* source of that bookmaker's odds on this
branch (Slovak-market books; `SILENT_BOOKS` default makes them silent-history books,
`config.py:244`). No verification role, no private alerts beyond `ALERT_CHAT_IDS` for Stake only.

**Declared replacement:** none on this branch — `DOXXbet`, `NikeSK` and `Synottip` adapters exist only
on sibling branches (`feat/doxxbet-ingestion`, `feat/nike-ingestion`, `feat/synottip-ingestion`;
`plan §8.10`). Bookmakers on branch: only bet365, fortuna, tipos, tipsport (§`registry`).

**Side-by-side and lost coverage / classification:** no comparison is possible on this branch; these
paths would be the *only* thing lost if removed, and nothing declared replaces them. Classification:
**unknown** — migrate-when-needed after the sibling branches land; owner data needed for enablement.
No removal now.

### 4.7 Tipos (Chrome path `ext:tipos` and the Tipos adapter)

**Enable condition [C]:** `TIPOS_FEED=1` (default 1) + `extension` in `PROVIDERS` adds `tipos` to the
extension books (`main.py:109-110`) — **on by default** [U in production]. Skipped when the Tipos
adapter is enabled (`main.py:116-118`).

**Phases, sports, market keys [C]:** prematch only (`e.get("live")` skipped, `tipos.py:377`). Sports:
soccer, ice hockey, tennis, volleyball (`tipos.py:28`, categories 28/31/2/41, `tipos.py:9`). Market
keys (`tipos.py:284-343`): soccer `h2h`, `dc`, `dnb`, `totals_`, `1h_totals_`, `btts`, `ah_`, `1h_h2h`,
`home_/away_totals_`; ice hockey `h2h_regtime` ("Zápas"), `dc`, `h2h` (incl. OT named market),
`rt_totals_`, `totals_`, `rt_ah_`, `ah_`; tennis/volleyball `h2h`, `set1_h2h`, plus volleyball points
totals and `sets_ah_`. Only `.5` lines; unknown market names are skipped wholesale
(`tipos.py:32-40,105-106`).

**Freshness [C]:** quotes carry the capture timestamp of the newest list/detail response
(`tipos.py:404-407`) and a list/detail precedence rule for the main market (`tipos.py:357-399`);
`expires` never set.

**Unique capabilities [C]:** none beyond being the Tipos source; links per match (`tipos.py:27`).

**Declared replacement [C]:** the `tipos` adapter declares `replaces=("ext:tipos",)`
(`bookmakers/tipos/__init__.py:9`); the extension fallback is skipped when `BOOKMAKERS=tipos`
(`main.py:116-118`).

**Replacement capabilities [C]** (tipos COVERAGE/INTEGRATION): live run measured 31/31 sports,
1 801/1 801 fixtures, 132 975/132 978 prematch markets, 28 classification rules in 7 scanner sports,
21 934 markets with semantics; every market collected even unclassified; LIVE collects all 59 live
matches but only 58/1 639 markets (main markets; full live detail `livehub` unimplemented, declared
gap); `refresh` re-verifies a fixture pre-send; session/token protocol fully described. Long-run
behaviour and scanner alerts unverified (COVERAGE summary).

**Side-by-side and lost coverage:** the adapter is a measured superset in prematch (all sports vs 4;
all markets with notes vs the whitelist `WANTED`, `tipos.py:32-40`), better freshness semantics
(confirmed per batch) and it owns the LIVE phase the legacy path does not have. Legacy-only value: it
runs passively in the user's browser (zero direct requests) while the adapter polls the bookmaker
(`tipos/INTEGRATION.md` transport) — the owner may prefer the passive footprint [U]. Classification:
retirement candidate pending owner data (is `BOOKMAKERS=tipos` on in production?) and a parallel run.
No removal now.

### 4.8 Stake (`ext:stake` + `providers/stake.py`) — migrate

**Enable condition [C]:** `STAKE_FEED=1` (default 1) + `extension` in `PROVIDERS` (`main.py:113-114`)
— **on by default** [U in production].

**Phases, sports, market keys [C]:** prematch only — the collector reads upcoming tournament pages and the
parser emits no `live` events (`stake.py:174-225`; the prematch scan drops already-started events
and the scanner never runs Stake in LIVE, `main.py:2003-2005`).
Sports: soccer, ice hockey, tennis, volleyball (`stake.py:25`). Market keys
(`stake.py:70-117`): soccer `h2h`, `dc`, `dnb`, `btts`, `totals_`, `1h_totals_`, `home_/away_totals_`,
`ah_`; ice hockey `h2h` (incl. OT), `h2h_regtime` (1X2), `totals_` (incl. OT), `ah_`; tennis/volleyball
`h2h`, `set1_h2h`; volleyball `sets_totals_`, `sets_ah_`, points totals. Markets read by Betradar
template ids, not names (`stake.py:10-11`); only `.5` lines.

**Freshness [C]:** `updated = ts` of the newest full capture per tournament (`stake.py:222`);
`expires` never set.

**Unique capabilities [C]** — this is why Stake is `migrate`:
- **Private alerts only**: `PRIVATE_BOOKS` default `stake` (`config.py:144`) routes tips with Stake to
  `ALERT_CHAT_IDS` only (`main.py:1773,1803-1831`, `config.py:245`), with `STAKE_MIN_PROFIT` (2.0 %) and
  `STAKE_MAX_AGE_SEC` (120 s) gates (`config.py:145-146`).
- **Fair-price reference**: `FAIR_BOOKS` default contains `Stake`
  (`config.py:199`); off-market Bet365 checks compare against it
  (`BET365_OFFMARKET_*`, `main.py` fair logic).
- **Crypto mode**: `CRYPTO_BOOKS` typically includes `stake` (`config.py:247` docstring) with its own
  pacing (`main.py:192-195`); `crypto_collect.run` runs a standalone collector/backtest
  (`crypto_collect.py:54-110`).
- **Targeted discovery**: `stake.targets` picks tournaments whose fixtures match any SK bookmaker
  (`stake.py:228-249`), keeping request volume down.
- Stub collector runs in the user's browser (`tools/bet365-cdp/stake.mjs`, `stake.py:1-13`).

**Declared replacement:** none. **Side-by-side:** nothing to compare — the only Stake source.
Classification: **migrate** (WP3.1 should route it through `engine_market`). No removal now.

### 4.9 OddsPapi (`providers/oddspapi.py`) — migrate

**Enable condition [C]:** `"oddspapi" in PROVIDERS` (in the default!) + `ODDSPAPI_KEY`
(`main.py:133-139`); without the key the scanner refuses to start, so default enablement is [U]
(key presence). Interval default 3600 s (`config.py:118`).

**Phases, sports, market keys [C]:** prematch; tournaments per `ODDSPAPI_TOURNAMENTS` (default empty →
provider logs a warning and returns nothing, `oddspapi.py:98-100`). Sports: soccer, tennis, basketball,
table-tennis (`oddspapi.py:34-35`). Market keys (`oddspapi.py:125-144`): `h2h` (period `result` incl. OT,
tennis etc. without draw), `h2h_regtime` (soccer-like three-way at fulltime), soccer-only `totals_X.5`
and `ah_±X.5` (90 min). Bookmaker display identity: `bet365 → Bet365` (`oddspapi.py:37`).

**Freshness [C]:** `Quote(..., link)` with **no timestamp** (`oddspapi.py:171`) — unknown age counts as
fresh (K2); tournament odds are fetched at most hourly; `expires` never set. Meta (sports, markets,
participants) is cached to `oddspapi_cache.json` (`oddspapi.py:31-32,59-90`); outcomes are gated by
`active`/`price` before quoting (`oddspapi.py:162-171`).

**Unique capabilities [C]:** alternative Bet365 feed through a documented public API (league/tournament
scoped), independent of PulseScore; sample response saved for format checks
(`oddspapi.py:108-109`). Crossover identity is `Bet365`, so it shares the family with the other Bet365
paths (`arbitrage.py:104-105`).

**Declared replacement:** none. Classification: **migrate** (default-on path with unique transport),
pending owner data on whether `ODDSPAPI_TOURNAMENTS` is actually set in production [U]. No removal now.

### 4.10 Polymarket (`providers/polymarket.py`) — migrate

**Enable condition [C]:** `"polymarket" in PROVIDERS` (default **off**) — [U] in production.

**Phases, sports, market keys [C]:** prematch; soccer only (tag 100350, `polymarket.py:40`). Market
keys (`polymarket.py:85-120`): `h2h` home/draw-inverse sides paired with derived double-chance
(`dc` `X2`/`1X`/`12`), `totals_X.5`, `btts`, `ah_±X.5` from spreads; liquidity and spread gates
(`min_usd` default 20, `max_spread` 6 %, `config.py:365,55-66`).

**Freshness [C]:** `upd` = CLOB book timestamp (`polymarket.py:191`); fees (taker 0.05·p·(1−p)) are
folded into the decimal price before the engine (`polymarket.py:17-18,93-96`, plan §3.4);
`expires` never set.

**Unique capabilities [C]:** the only prediction-market venue in the system; account-less read-only;
close-only for SK noted in the docstring (`polymarket.py:20-21`). **Declared replacement:** none.
Classification: **migrate**. No removal now.

### 4.11 The Odds API (`providers/the_odds_api.py`) — migrate

**Enable condition [C]:** `"theoddsapi" in PROVIDERS` + `ODDS_API_KEY` (`main.py:203-207`) — default
**off**, [U] in production.

**Phases, sports, market keys [C]:** prematch; sports per `SPORTS` default
`soccer_epl, soccer_germany_bundesliga, basketball_euroleague, tennis_atp_paris` (`config.py:218-220`);
regions `eu,uk`; markets `h2h` default (`totals` costs double credits, `config.py:222`). Keys:
`h2h` (per bookmaker title identity!) and `totals_<point>` written directly (`the_odds_api.py:73-81`);
splits every bookmaker in the response into its own quotes.

**Freshness [C]:** no timestamp on quotes (`the_odds_api.py:72`) — unknown age is fresh (K2).

**Unique capabilities [C]:** free API covering many bookmakers (Pinnacle, Betfair etc.), explicitly
documented as *not* covering SK books (`the_odds_api.py:4-5`); per-request credit logging
(`the_odds_api.py:54`). **Declared replacement:** none. Classification: **migrate** (cheap
reference/fair-price source). No removal now.

### 4.12 PulseScore extra books: `PULSESCORE_BOOKS`, `CRYPTO_BOOKS`, regional `MARKET_FETCH`, tap/replay

**Enable condition [C]:** each slug listed in `PULSESCORE_BOOKS`/`CRYPTO_BOOKS`/`MARKET_<ID>_BOOKS`
(defaults empty; builds `ps_books` and pacing, `main.py:87-98,180-198`); requires `PULSESCORE_OFF=0` and
a key. **Off by default; production lists unknown [U]** — this is exactly what the owner request
(§1) covers.

**Phases, sports, market keys [C]:** prematch; sports per `PULSESCORE_BOOKS_SPORTS` default
`soccer,tennis,ice-hockey,esports` (`config.py:369`) or `MARKET_SPORTS` (regional, default
`soccer,tennis`, `config.py:295`). The parser is the shared `PulseScoreTipsport._parse`
(`pulsescore.py:458`) — market keys as in §4.5 item 1, with per-book exceptions in code (Cloudbet
home-view handicap `pulsescore.py:39,258-262`; hockey regulation/OT rules for TipsportCZ
`pulsescore.py:206-221`; draw-inconsistent double chance dropped, `pulsescore.py:330-354`; exchange
commission for `orbitxch`/`bfb247`, `pulsescore.py:311-327`).

**Freshness [C]:** `updatedAt` per book; measured ages per book recorded in code: ps3838 ~0.5 min,
melbet ~0.5, thunderpick ~0.4, bcgame ~1.5, stake ~7, cloudbet ~56 min (`pulsescore.py:277-278`);
crypto legs are age-gated by `CRYPTO_MAX_AGE_MIN`/`MARKET_MAX_AGE_MIN` at the send stage
(`main.py:1862+`). `expires` never set.

**Unique capabilities [C]:** exchange books (Betfair/Orbit) fold commission and minimum liquidity;
crypto mode compares offshore books only among themselves with its own Telegram
(`main.py:1862+`, `config.py:246-272`); regional markets compare books of one market region only
(`regional.py:1-44`); these books are the subject of the tap recording + replay backtest
(`tap.py:1-2,22`, `replay.py:1-4`, `config.py:257-262`). **Declared replacement:** none.
Classification: **migrate** (sharp/fair books, crypto and regional modes are unique value).
No removal now.

### 4.13 Demo (`providers/demo.py`)

`--demo` only (`main.py:75-77`); two synthetic sources for offline runs; never in production. Kept.

## 5. Recommendation

- **Remove nothing now.** Every retirement candidate requires (1) the owner data from §1, (2) a
  simultaneous-data parallel run comparing prematch/live availability, sports, event counts,
  comparable market keys, price freshness and unique capabilities (plan §8.10 procedure), and (3) the
  owner's explicit approval with a non-empty-accepted lost-coverage list.
- **Migrate (WP3.1):** PulseScore TipsportCZ prematch, Stake, OddsPapi, Polymarket, The Odds API,
  PulseScore extra/crypto/regional books, `LIVE_BOOKS` WS live — these carry unique value that no
  adapter replaces.
- **Preserve before any Bet365 retirement:** the `_verify_bet365` freshness role
  (`main.py:372-448`) and the slip/deep links (`bet365_pulsescore.py:47-81`) currently depend on the
  PulseScore path; the adapter does not provide an equivalent verified flow yet
  (`bet365/INTEGRATION.md`, `VERIFICATION.md`).
- **Decide Tipsport authority first:** which of PulseScore CZ / `ext:tipsport` / the SK feed /
  `providers/tipsport.py` is authoritative for prematch and live, CZ and SK, before any of the §4.5
  paths is touched.

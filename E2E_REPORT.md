# Offline Chromium E2E & Proxy Chaos Verification Report

## 1. Executive Summary

This report documents the root-cause analysis, bug fixes, offline Chromium end-to-end (E2E) test suites, and hostile proxy chaos suite built and verified inside the isolated sandbox clone of `surebet-scanner`.

- **Sandbox repository path:** `/Users/nkubala/Downloads/surebet-scanner-neon-lab - chromium`
- **Branch:** `main`
- **Base commit:** `6029881` (`60298811178cb8e1f642fdefb70a636f5d4cf19c` — `bench(inspector): add deterministic offline Inspector CPU and GC benchmark`)
- **Code & test HEAD (prior to this report commit):** `31e86c3` (`31e86c3fa4bee89c9216d6f766a8c47271a3e944` — `test(e2e): add offline Chromium prefill & HUD E2E suite`)
- **Commit breakdown (`6029881..31e86c3`, 15 commits total):**
  - **10 production bug-fix commits:** Tipsport search-modal stall (`972023d`), HUD R16 live-odds sync after unfixing (`8e6b059`), 4 `tools/prefill_proxy.py` resilience/security fixes (`c09ee4e`, `26d5415`, `da65676`, `e2c5387`), and 4 Inspector/BetTracker backend & UI fixes (`a58180a`, `ab44779`, `a8d52dd`, `0477c53`).
  - **2 test-portability & harness bug-fix commits:** `b5a8838` (`tools/test_prefill_proxy.py` repo-root importability) and `0b82599` (macOS `/var` symlink resolution, subprocess `PYTHONPATH`, and `unittest discover` side-effect guard for BetTracker UI tests).
  - **3 new offline E2E & proxy chaos test suites:** `86697c7` (`tools/e2e/test_proxy_chaos.py`, 24 tests), `6ed25fd` (`tools/e2e/test_inspector_ui_e2e.py`, 5 tests), and `31e86c3` (`tools/e2e/test_prefill_e2e.py` + `tools/e2e/mock_bookmakers.py`, 13 tests).
- **Integrated verification result on `main` (`31e86c3`):** **0 failures across every Python, Node `.mjs`, and new `tools/e2e/` suite** (Python `3.15.1`, Node `v22.23.4`, 100% offline):
  - `surebet` Python suites: master `python3 -m surebet.tests` **PASS** (embedded unittest blocks 4/4, 55/55 [1 skipped], 19/19), `unittest discover -s surebet` **63/63 PASS**, `surebet.inspector.tests_quality` **PASS**.
  - `tools/test_*.py` suites (default macOS environment, no `PYTHONPATH`/`TMPDIR` workarounds): **95/95 unittest tests PASS** (`test_prefill.py` 33/33, `test_prefill_dom.py` 19/19, `test_prefill_hydration.py` 10/10, `test_prefill_proxy.py` 21/21, `test_bettracker_*.py` 12/12) + `tools/test_odds_lab_native.py` **PASS**.
  - Node `.mjs` suites: **55 PASS, 3 SKIPPED** (live-Chrome `tools/bet365-cdp` suites skipped without `CHROME_BIN`), **0 FAIL** (`execution.node-test.mjs` 10/10, `redesign/static/*.test.mjs` 13/13, `test_*_dom.mjs` 3/3, `tools/bet365-cdp/test*.mjs` 29 PASS / 3 SKIPPED).
  - New `tools/e2e/` suites (`python3 -m unittest discover -s tools/e2e -v`): **42/42 PASS** (`test_prefill_e2e.py` 13/13, `test_proxy_chaos.py` 24/24, `test_inspector_ui_e2e.py` 5/5).
- **Offline & safety guarantees:** Every test runs 100% locally against ephemeral `127.0.0.1:0` servers and isolated temporary SQLite databases. Chromium runs with `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1` paired with reject-all Playwright route guards (`route.continue_` is never called). Zero live bookmakers, zero `proxmox2`, zero Telegram, zero production SQLite stores, zero real user Chrome profiles, zero auto-betting clicks, and zero fake BetTracker writes occur anywhere in the suite.

---

## 2. Tipsport Search-Modal Stall (`Zajtra | 12:35 | Čínska liga`) — Root Cause, Fix & Safety Proof

### 2.1 Reproduction

In the production prefill flow for Tipsport (`TipsportSK`), direct navigation to an event URL is avoided due to upstream 403 document denials; `open_guest` instead navigates via Tipsport's homepage search modal (`Hľadať` -> `Hľadať v ponuke`). The failing production modal rendered:

- Section header: `Udalosti (1)`
- Event title row: `Liaoning Flying Leopards - Beijing Ducks`
- Adjacent subtitle block: `Zajtra | 12:35 | Čínska liga` (localized Slovak competition label rather than English `CBA`)

On base commit `6029881`, `tools/prefill.py` typed the home team (`Liaoning Flying Leopards`), waited until the leg deadline expired, refilled the full event string, and stalled without ever clicking the row — even when the exact match was the sole result under `Udalosti (1)`.

### 2.2 Root Cause on Base `6029881` (`tools/prefill.py:766-799`)

1. **Stale CSS class selector (`tools/prefill.py:771` on `6029881`):** `page.locator('[class*=SearchSuggestions-styled__SuggestionItem]')` hardcoded a legacy styled-component class that is absent from Tipsport's modern search modal rows under `Udalosti (1)`.
2. **Concatenated `.textContent` and brittle `exact=True` matching (`tools/prefill.py:771-774` on `6029881`):** Playwright's `.filter(has_text=re.compile(r'(?:^|\n)[ \t]*' + label + r'[ \t]*(?:$|\n)'))` evaluates `.textContent`, which concatenates adjacent sibling `<div>`s with no newline (`Liaoning Flying Leopards - Beijing DucksZajtra | 12:35 | Čínska liga`). Simultaneously, `get_by_text(leg['event_name'], exact=True)` fails whenever Tipsport splits matched words into `<mark>`/`<span>` highlights, renders title and subtitle in a single wrapper, or uses an en-dash (`–`) instead of an ASCII hyphen (`-`).
3. **Missing kickoff & target safety verification + unbalanced pass budget (`tools/prefill.py:783-799` on `6029881`):** There was no parser verifying Slovak relative dates (`Dnes`/`Zajtra`/`Pozajtra`) or explicit dates (`DD. MM.`) and exact `HH:MM` kickoff times in `Europe/Bratislava`, no inner clickable target resolution (risking non-clickable wrappers or adjacent buttons), and pass-1 wait (`min(10000, remaining)`) could exhaust a short leg deadline before pass-2 full-event refill ran.

### 2.3 Exact Fix (`972023d` — `tools/prefill.py`)

Commit `972023d` (`972023dec308680c15e9a36df5f1e401060a1393`) replaces the hardcoded Tipsport locator logic with an explicit DOM candidate extractor, pure-Python `Europe/Bratislava` kickoff/team/href verifier, and single-click poller:

- **Timezone & Slovak kickoff grammar (`tools/prefill.py:50-76`):** Defines `TIPSPORT_TZ = ZoneInfo('Europe/Bratislava')`, `_TIPSPORT_REL_DAYS` (`včera: -1`, `dnes: 0`, `zajtra: 1`, `pozajtra: 2`), `_TIPSPORT_KICKOFF_RE` (relative dates, optional Slovak weekday prefixes, explicit `DD. MM.` / `DD.MM.YYYY` / `DD.MM.YY`, separators `| • · , /` or whitespace, and `HH:MM`), `_TIPSPORT_EXTRA_KICKOFF_RE` (rejects rows containing multiple kickoffs), `_TIPSPORT_LIVE_RE` (`live` / `práve sa hrá`), and `_YOUTH_TAG_RE` (`U15`..`U23`).
- **Scoped DOM candidate discovery (`_TIPSPORT_SEARCH_JS`, `tools/prefill.py:78-277`):**
  - Scopes strictly to the active search overlay (`[role="dialog"]` / `[aria-modal="true"]` / `dialog`, nearest non-shell ancestor containing an `Udalosti (N)` heading, legacy `SuggestionItem`, or search container) while excluding page shells and background `<main>` content (`L108-L155`).
  - Finds minimal visible nodes containing both teams and climbs via `canClimbTo` (`L187-L233`) without crossing section headings, search inputs, sibling matches, or multiple match links.
  - Resolves the exact inner clickable target via `resolveClickTarget` (`L235-L251`), explicitly rejecting `unsafeClick` elements (`L88-L102`: inputs, `[type="submit"]`, form-submitting `<button>`, `[data-harness-trap]`, disabled/inert/hidden elements, or `pointer-events: none`).
  - Extracts rendered `innerText` lines (preserving block-element boundaries even when adjacent `<div>`s have no `\n` in `.textContent`) and splits concatenated title+subtitle when needed (`L265-L275`).
- **Pure-Python verification (`tools/prefill.py:280-425`):**
  - `_norm_text` (`L280-L281`) and `_norm_event_title` (`L284-L285`) normalize NFC Unicode, NBSP, whitespace, and dash variants (`-`, `–`, `—`, `−`).
  - `_parse_tipsport_kickoff` (`L288-L325`) resolves `Dnes`/`Zajtra`/`Pozajtra`/explicit dates + exact `HH:MM` against `now_dt` in `Europe/Bratislava`, rejecting `LIVE`, malformed times (`25:00`), or extra kickoff tokens.
  - `_extract_tipsport_title_and_subtitle` (`L328-L348`) enforces exact full event-title equality (rejecting team-name suffixes like `U21`, `U19`, `ž.`, `W`, `B`, `Reserves`, swapped home/away, or partial matches) while allowing arbitrary localized competition text after the verified kickoff (e.g. `Čínska liga` vs `CBA`).
  - `_tipsport_href_state` (`L351-L370`) validates any present `<a href>` against `leg['fixture']` / `leg['deep_link']['event_url']`, immediately rejecting mismatched fixture links.
  - `_select_tipsport_candidate` (`L373-L425`) verifies exact `(date, hour, minute)` equality in `Europe/Bratislava`, rejects unexpected youth tags in the subtitle, rejects any unverified same-team row (`ambiguous_same_team = True`), and returns an index **only** when `not ambiguous_same_team and len(matched) == 1`.
- **Polling & single-click invariant (`_poll_tipsport_suggestion`, `tools/prefill.py:428-463`; `open_guest`, `tools/prefill.py:1182-1204`):** Waits for `search.wait_for()`, allocates `pass1_ms = max(500, min(6000, int(remaining_ms(12000) * 0.45)))` for short-query `home` (`L1193-L1194`), falls back to `search.fill(f'{home} - {away}')` only when pass 1 returns `None` (`L1195-L1198`), enforces `require(chosen is not None)` (`L1199`), and invokes `chosen.click()` **at most once** outside any timeout or fallback handler (`L1200-L1204`).

### 2.4 Positive & Negative Safety Proof

The exact `Liaoning Flying Leopards - Beijing Ducks` / `Zajtra | 12:35 | Čínska liga` repro was confirmed **failing before `972023d`** and **passing after `972023d`** across three test layers:

| Layer | File & Lines | Verified Cases |
|---|---|---|
| Pure-Python unit tests | `tools/test_prefill.py:815-1015` | `test_tipsport_kickoff_parser_relative_explicit_and_invalid` (`L826-L864`), `test_tipsport_midnight_and_timezone_boundaries_bratislava` (`L866-L915` — UTC-vs-CET/CEST midnight rollover where UTC day ≠ Bratislava day), `test_tipsport_candidate_selection_positive_and_safety_rejections` (`L917-L1015`). |
| Real-Chromium DOM tests | `tools/test_prefill_dom.py:594-917` | `test_tipsport_search_modal_liaoning_zajtra_repro` (`L660-L698`), `test_tipsport_search_modal_relative_and_explicit_dates_and_localized_league` (`L700-L746` — `Dnes`, `Zajtra`, `Pozajtra`, `DD. MM.`, `Čínska liga` vs `CBA`, `<mark>` highlights, en-dash), `test_tipsport_search_modal_inner_clickable_target_and_background_isolation` (`L748-L820` — inner `<a>`/`[role=button]` target, ignores background `<main>` match), `test_tipsport_search_modal_bratislava_midnight_boundary_in_chromium` (`L822-L855`), `test_tipsport_search_modal_safety_rejections_never_click` (`L857-L917`). |
| Full E2E mock-bookmaker test | `tools/e2e/test_prefill_e2e.py:684-753` | `test_tipsport_cba_search_modal_e2e_and_safety_variants` — `Udalosti (1)` adjacent-div CBA modal + HUD match check, highlighted spans, `U21` distractor -> automatic refill to exact match, plus strict 0-click rejections for `U21`-only, ambiguous duplicates, wrong date (`Pozajtra`), and wrong `HH:MM` (`13:00`). |

**Strictly rejected without clicking (0 clicks, 0 navigation):** youth/women/reserve suffixes (`U21`, `U19`, `ž.`, `W`, `B`, `Reserves`), swapped home/away order, partial team names, wrong relative/explicit date (`Pozajtra` vs `Zajtra`), wrong `HH:MM` (`13:00` vs `12:35`), duplicate/ambiguous identical rows, unverified missing-subtitle rows without a matching `href`, `LIVE` / `Práve sa hrá` rows, wrong fixture `href`, background `<main>` entries outside the modal, and form-submit / `[data-harness-trap]` controls.

---

## 3. Complete Bug Inventory (Uncovered by E2E & Proxy Chaos Testing)

Every bug below was reproduced with a failing test before its fix and fixed in an atomic commit on `main`. All SHAs are verified `main` commits (`6029881..31e86c3`), and all line references are verified against `HEAD` (`31e86c3`) with base `6029881` references noted where lines shifted.

### 3.1 Summary Table

| # | Area | `main` Commit (Short / Full) | File & Exact Lines (`HEAD 31e86c3`) | Defect Summary |
|---|---|---|---|---|
| 1 | Prefill | `972023d` / `972023dec308680c15e9a36df5f1e401060a1393` | `tools/prefill.py:50-463,1182-1204` (base `L766-L799`) | Tipsport search modal stalled on `Udalosti (1)` rows (`Zajtra \| 12:35 \| Čínska liga`) due to legacy CSS class, concatenated `.textContent`, and missing kickoff/target verification. |
| 2 | Prefill HUD | `8e6b059` / `8e6b05934667bf1b0407d71af5f09e9fd860bdf8` | `tools/prefill_hud.js:45` | R16 calculator stayed stuck on stale odds (false-positive surebet) after an accepted local leg experienced an odds drop and was later un-accepted. |
| 3 | Proxy | `c09ee4e` / `c09ee4e456ab56eb5c5efb7b9ae5fe77dd9e6ad2` | `tools/prefill_proxy.py:286-294,333,344-345,669-678,741-775` (base `L272-L273,619-628`) | Upstream `502`/`503`/`504` and unsolicited `100 Continue` forwarded verbatim without failing closed or scrubbing reflected `Proxy-Authorization` credentials; invalid status codes (`000..099`, `600..999`) accepted. |
| 4 | Proxy | `26d5415` / `26d5415c6ee388bdd59288f9aa26f406192bfcc5` | `tools/prefill_proxy.py:72-87,123-131,391-431,526-530,550-655` (base `L68-L74,373-410,512-544`) | HTTPS-proxy TLS handshakes on plain HTTP used `_HTTP_TIMEOUT` (60s) instead of `_CONNECT_TIMEOUT` (7s); blocking `create_connection`/`do_handshake` ignored `relay.close()` wake pipe, stalling shutdown up to `N * 3s` and leaking threads/FDs. |
| 5 | Proxy | `da65676` / `da656763620c33dabe480418cd53e0d09e765f5c` | `tools/prefill_proxy.py:40-42,862-996` (base `L730-L811`) | `_tunnel()` lacked half-close, write-stall, and idle timeouts, and could not detect client TCP RST while read-paused under backpressure — permanently leaking 1 thread + 3 FDs per blackholed/stalled connection. |
| 6 | Proxy | `e2c5387` / `e2c5387366e64a669ccbba440393266d24f13609` | `tools/prefill_proxy.py:227-230,443-488,821-822` (base `L214,428,445,690`) | Single transient `OSError` (`ECONNABORTED`/`EMFILE`) or `t.start()` error permanently killed `_serve()` accept loop; >4300-digit `Content-Length` or `CONNECT` port raised uncaught Python 3.11+ `ValueError` instead of `400`/`502`. |
| 7 | Inspector Backend | `a58180a` / `a58180aa89f6c25802c1ab5a7a4ff355679673b2` | `surebet/inspector/quality.py:365-370`, `surebet/inspector/tests_quality.py:157-160` | `QualityHistory.read()` crashed with `sqlite3.OperationalError: no such table: start` on `#/quality` when `TrafficHistory` created `collection-quality.sqlite` before `QualityHistory.add()` initialized its tables. |
| 8 | Inspector UI | `ab44779` / `ab4477958c36e32777d639b758ad417e47153fc3` | `surebet/inspector/static/app.js:3074,3292,3338` | Expanding `Výplaty podľa výsledkov` collapsed it and opened `istota párovania` on the next poll because both `<details>` shared `.conf-d` and saved only `oppKey`. |
| 9 | Inspector UI | `a8d52dd` / `a8d52dd52f217ce68dec65e6c8d6b138ffdae78b` | `surebet/inspector/static/app.css:292,340`, `surebet/inspector/static/proxy.js:112,118,162,165-166` | On mobile (`390x844`), `#/proxy` overflowed horizontally (`scrollWidth=479`) without vertical scroll container, and wide tables inside `.card` and `.conf-d` clipped without horizontal scroll. |
| 10 | BetTracker UI | `0477c53` / `0477c531c262b95a9fc2bf0739099261841e01a7` | `surebet/inspector/static/bettracker.js:2677-2696` | BetTracker Audit view omitted `account` and `kind` from `/api/bettracker/v2/audit` query params and refused to fetch unless `op` or `ticket` was set, breaking Konto and Druh udalosti filters. |
| 11 | Inspector / BetTracker Tests | `0b82599` / `0b82599b284c04dcafa8a70d85fe764a03ce22e6` | `surebet/inspector/tests_bettracker_flow.py:19`, `tools/test_bettracker_safety.py:6-9`, `tools/test_bettracker_ui.py:40-46,86` | BetTracker UI tests failed under default macOS `$TMPDIR` (`/var` -> `/private/var` symlink rejected by schema guard), failed under `unittest discover` without manual `PYTHONPATH`, and polluted the repo with `./discover/` from unguarded `sys.argv[1]`. |

*(Supporting test-portability commit `b5a8838` / `b5a88386d1c5082655f6cfd52a8e00a41756a21e` adds `tools/` to `sys.path` in `tools/test_prefill_proxy.py:21-23` so `python3 -m unittest tools/test_prefill_proxy.py` runs directly from repo root without manual `PYTHONPATH`.)*

---

### 3.2 Root-Cause & Fix Breakdown

#### Prefill & HUD

1. **Tipsport search-modal stall (`972023d`, `tools/prefill.py:50-463,1182-1204`):**
   - *Symptom / Repro:* Searching `Liaoning Flying Leopards` in Tipsport's modern modal (`Udalosti (1)` / `Zajtra | 12:35 | Čínska liga`) hung until timeout without clicking the single valid match.
   - *Fix:* Full replacement with `_TIPSPORT_SEARCH_JS`, `Europe/Bratislava` kickoff parser, exact team/href/uniqueness verifier, safe inner click-target resolver, balanced pass-1/pass-2 budget, and unit/DOM/E2E regression suites (detailed in Section 2).

2. **HUD R16 calculator stale odds after unfixing an accepted leg (`8e6b059`, `tools/prefill_hud.js:45`):**
   - *Symptom / Repro:* User marks the local leg accepted (`fixed[local] === true`) at `2.10`, live betslip odds then drop to `1.75`. `calc.update(local, r.price)` intentionally ignores updates while the leg is accepted, yet `prefill_hud.js` unconditionally set `observed = r.price` (`1.75`). When the user later un-accepted the leg (`mode = 'none'`), `observed !== r.price` evaluated `false`, leaving the R16 calculator displaying stale `2.10` odds and a false-positive surebet (`+1,00 €`) instead of the live negative-EV `1.75` quote.
   - *Fix:* Guarded the sync check with `&& !calc.snapshot().fixed[local]` (`tools/prefill_hud.js:45`) so `observed` only advances when `calc.update` actually applies, immediately resynchronizing live odds upon unfixing while preserving manual price edits. Covered by `test_hud_syncs_live_odds_after_unfixing_accepted_local_leg` (`tools/e2e/test_prefill_e2e.py:529-563`).

#### Proxy (`tools/prefill_proxy.py`)

3. **Upstream 502/503/504, unsolicited 100 Continue, credential reflection, and out-of-range status codes (`c09ee4e`, `tools/prefill_proxy.py:286-294,333,344-345,669-678,741-775`):**
   - *Symptom / Repro:* On plain HTTP, an upstream proxy returning `502`/`503`/`504` (or an unsolicited `100 Continue` preceding a `407`) had its reason phrase, headers, and body forwarded straight to the client without setting `relay.failed` — reflecting `Proxy-Authorization: Basic <b64>` secrets back to the client. Additionally, `_parse_status()` matched `^[0-9]{3}$`, accepting invalid status codes `000..099` and `600..999`.
   - *Fix:* Tightened `_parse_status()` to `^[1-5][0-9]{2}$` (`L289`), stored `self._auth_b64` alongside `self._auth` (`L333,L344-L345`), added `_contains_auth()` (`L669-L678`) to scan interim and final reason phrases and forwarded headers for both `Basic ...` and raw base64 tokens, rejected upstream `101`/`407`/`502`/`503`/`504` as `_UpstreamError` (`L741-L742`), and dropped unsolicited upstream `100 Continue` (`L750-L753`) so fail-closed sanitized `502 Bad Gateway` is returned and `relay.failed` is set.

4. **TLS handshake timeout leak and non-interruptible connect/shutdown (`26d5415`, `tools/prefill_proxy.py:72-87,123-131,391-431,526-530,550-655`):**
   - *Symptom / Repro:* `_open_upstream()` bounded HTTPS-proxy TLS handshakes on plain HTTP requests by `_HTTP_TIMEOUT` (60s) instead of `_CONNECT_TIMEOUT` (7s), allowing a slow-drip/silent TLS upstream to hang requests for a full minute. Blocking `socket.create_connection()` and `sock.do_handshake()` did not monitor `self._wake_r`, so `relay.close()` could not interrupt hung connects and sequentially called `t.join(timeout=3)` per thread (stalling `N * 3s` and leaving leaked connect threads/FDs).
   - *Fix:* Implemented non-blocking selector-based `_wait_ready()` (`L550-L565`), `_connect_tcp()` (`L567-L605`), and `_tls_handshake()` (`L607-L619`) watching both the socket and `self._wake_r` against `connect_deadline = min(now + _CONNECT_TIMEOUT, deadline)` (`L623-L642`). Added deadline-enforcing chunked `_send()` (`L72-L87`), suppressed chained tracebacks (`from None`), shared a single `join_deadline = time.monotonic() + 3.0` across threads in `close()` (`L419-L424`), and skipped error writes when `self._stop.is_set()` (`L526-L530`).

5. **Unbounded half-closed, write-stalled, and blackhole tunnels (`da65676`, `tools/prefill_proxy.py:40-42,862-996`):**
   - *Symptom / Repro:* `_tunnel()` had no half-close, write-stall, or idle timeout. When a client closed against a silent mid-tunnel blackhole (or upstream sent FIN while the client stayed silent), `_tunnel()` looped indefinitely, permanently leaking 1 thread + 3 FDs (client, upstream, kqueue selector) per connection for the lifetime of the relay. Under upstream backpressure stalls, `client` was unregistered (`mask = 0`), hiding an abrupt client TCP RST forever.
   - *Fix:* Added `_HALF_CLOSE_TIMEOUT = 10`, `_TUNNEL_STALL_TIMEOUT = 30`, and `_TUNNEL_IDLE_TIMEOUT = 300` (`L40-L42`), tracked `last_activity` and per-direction `stall_since` (`L884-L915,L962,L974,L995-L996`), and added `SO_ERROR` polling (`0.25s` interval) on read-paused peers (`L929-L949`) so client RST under backpressure exits immediately.

6. **Accept-loop death on transient `OSError` and oversized numeric headers (`e2c5387`, `tools/prefill_proxy.py:227-230,443-488,821-822`):**
   - *Symptom / Repro:* A single transient `OSError` from `accept()` (`ECONNABORTED` during a client RST storm, `EMFILE` under FD pressure) broke `_serve()` permanently, taking down the entire relay; an exception in `t.start()` also killed `_serve()` and leaked `client`. Separately, passing >4300-digit `Content-Length` or `CONNECT` port values triggered Python 3.11+'s `int()` digit-limit `ValueError` outside `_ClientError`/`_UpstreamError`, dropping the connection without a clean `400`/`502`.
   - *Fix:* Added `_TRANSIENT_ACCEPT` (immediate retry) and `_PRESSURE_ACCEPT` (`0.05s` backoff retry) in `_serve()` (`L443-L466`), wrapped `t.start()` with cleanup (`L482-L488`), and capped stripped numeric length (`len(t_norm) > 19` for `Content-Length` at `L227-L230`; `len(port_norm) > 5` for `CONNECT` port at `L821-L822`) before calling `int()`.

#### Inspector & BetTracker (Backend, UI & Test Portability)

7. **`QualityHistory.read()` crash before quality tables exist (`a58180a`, `surebet/inspector/quality.py:365-370`):**
   - *Symptom / Repro:* Navigating to `#/quality` (`GET /api/quality/history?minutes=60`) on a fresh environment where `TrafficHistory` had already created the shared `collection-quality.sqlite` file before the first `QualityHistory.add()` call raised `sqlite3.OperationalError: no such table: start` (HTTP 500).
   - *Fix:* Checked `sqlite_master` for both `start` and `samples` tables before querying (`quality.py:366-369`), returning an empty structured payload when absent. Regression test added in `surebet/inspector/tests_quality.py:157-160`.

8. **Independent `<details>` panel state clobbered across Inspector polls (`ab44779`, `surebet/inspector/static/app.js:3074,3292,3338`):**
   - *Symptom / Repro:* On an actionable opportunity card, expanding `Výplaty podľa výsledkov` (`details.conf-d`) caused the next 1–2s UI poll to collapse the payout table and unexpectedly open `istota párovania`, because `renderArbList()` tracked open `.conf-d` elements solely by `dataset.oppKey` and applied `open` only to the confidence panel.
   - *Fix:* Keyed open state by `${oppKey}\0${panel}` (`app.js:3074`) and tagged the two panels with `data-panel="states"` (`L3292`) and `data-panel="conf"` (`L3338`) so each preserves its open/closed state independently across polls.

9. **Mobile horizontal overflow and clipped wide tables in Inspector (`a8d52dd`, `surebet/inspector/static/app.css:292,340`, `surebet/inspector/static/proxy.js:112,118,162,165`):**
   - *Symptom / Repro:* At mobile viewport `390x844`, `#/proxy` overflowed horizontally (`scrollWidth = 479 > 390`) and had no vertical scroll container (`.arb > .arb-in`), while wide tables inside `.card` and `.conf-d` (such as match-evidence tables) clipped off-screen with no horizontal scroll.
   - *Fix:* Added `min-width: 0; overflow-x: auto;` to `.card` (`app.css:292`) and `overflow-x: auto;` to `.conf-d` (`app.css:340`), wrapped `renderProxyView()` loading/error/content states in `<div class="arb"><div class="arb-in">…</div></div>` (`proxy.js:112,118,162,166`), and added `overflow-wrap:anywhere` on the proxy config path (`proxy.js:165`).

10. **BetTracker Audit view dropped `account` and `kind` filters (`0477c53`, `surebet/inspector/static/bettracker.js:2677-2696`):**
    - *Symptom / Repro:* Selecting Konto (`#a-account`) or Druh udalosti (`#a-kind`) in BetTracker Audit sent no query unless `op` or `ticket` was also filled, and never passed `account`/`kind` to `GET /api/bettracker/v2/audit` despite server-side support.
    - *Fix:* Read filter inputs with nullish coalescing (`L2677-L2680`), forwarded `q.account` and `q.kind` to `/audit` (`L2684`), triggered fetches whenever `opId || tkId || aAcct || aKind` is non-empty (`L2688`), and removed redundant client-side post-filtering (`L2695`).

11. **BetTracker UI test portability on macOS and `unittest discover` (`0b82599`, `surebet/inspector/tests_bettracker_flow.py:19`, `tools/test_bettracker_safety.py:6-9`, `tools/test_bettracker_ui.py:40-46,86`):**
    - *Symptom / Repro:* Under default macOS `$TMPDIR` (`/var/folders/...`), `bettracker_schema._reject_symlink_components` rejected the `/var` -> `/private/var` symlink in `test_partial_risk_uses_the_receipt_even_without_continuation`. Additionally, `tools/test_bettracker_ui.py` spawned its server subprocess without repo root on `PYTHONPATH` and parsed `sys.argv[1]` unconditionally, causing `python3 -m unittest discover -s tools -p 'test_bettracker_*.py'` to create a stray `./discover/` directory in the repository root.
    - *Fix:* Resolved `Path(path).resolve()` in `Flow.__init__` (`tests_bettracker_flow.py:19`), added package-import fallback in `test_bettracker_safety.py:6-9`, injected repo root into subprocess `PYTHONPATH` (`test_bettracker_ui.py:40-46`), and gated `sys.argv[1]` screenshot directory parsing on `__name__ == '__main__'` (`test_bettracker_ui.py:86`).

---

## 4. Offline Chromium E2E & Proxy Chaos Harness Architecture & Coverage Matrix

### 4.1 Prefill & HUD Chromium E2E Suite (`tools/e2e/test_prefill_e2e.py` + `tools/e2e/mock_bookmakers.py`)

- **Size:** `tools/e2e/test_prefill_e2e.py` (923 lines, 13 test methods) + `tools/e2e/mock_bookmakers.py` (1,921 lines) + `tools/e2e/__init__.py`.
- **Architecture:**
  - `MockBookmakerCluster` (`mock_bookmakers.py:1634-1659`) boots 6 independent local `ThreadingHTTPServer(('127.0.0.1', 0))` bookmaker mocks (`FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `TipsportSK`, `Stake`) plus a local `FortunaAPI` probe and `MockInspectorServer` (`L1548-L1631`).
  - Double-walled offline isolation: Chromium launches with `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1` and `OfflineRouteBridge` (`L1662-L1713`) forwards *only* allowlisted mock hostnames over local `http.client.HTTPConnection` and aborts everything else (`route.continue_` is never invoked; `aborted` and `continued_count` are asserted).
  - `ClosedShadowHudInspector` (`L1720-L1921`) inspects and interacts with the real closed-Shadow-DOM HUD (`tools/prefill_hud.js`) via CDP `DOM.describeNode` and real Chromium mouse/keyboard events.
  - Every mock bookmaker page embeds armed `TRAPS_HTML` (`L46-L54`: `<form id="trap-form"><button type="submit" id="trap-submit">PODAŤ TIKET</button></form>`, `Place bet`, `Vsadiť`) tracked by `HARNESS_INIT_SCRIPT` (`window.__clicks`, `window.__submits`, `window.__errors`).

| Test Method (`tools/e2e/test_prefill_e2e.py`) | Coverage |
|---|---|
| `test_single_leg_prefill_and_hud_all_six_bookmakers` (`L234-L270`) | All 6 bookmakers end-to-end: delayed SPA hydration, cookie banners (including Synottip two-step Cookiebot), Nike `/boxes/extended/sport-event-id` JSON, Fortuna benign 401 probe, Tipsport benign `/imgproxy/` 403, single click to betslip, HUD verification (`Kurz sa zhoduje`). |
| `test_tabbed_handicap_totals_and_extended_markets` (`L275-L318`) | Fortuna/Nike/Tipos Handicap (`+3.5` among `+3.0`/`-3.5`, Tipos `?gameGroup=` tab switching), Nike/Tipos/Stake Totals, Stake `1st/2nd Half` BTTS & `All` Odd/Even + sponsor slip link binding, Tipsport Dvojtip. |
| `test_open_pick_and_attempt_leg_with_local_inspector_http_server` (`L323-L353`) | Real `prefill.open_pick` / `attempt_leg` against `MockInspectorServer` on `127.0.0.1:0` (revalidation + betslip fill). |
| `test_hud_live_odds_change_and_r16_whole_euro_calculator` (`L358-L482`) | Closed Shadow DOM HUD via CDP + real keyboard/mouse: live odds match, odds-drop red warning (`Kurz sa zmenil`), R16 whole-euro reduced-stake recalculation (`4 €` / `4,13 €` -> whole-euro paired leg), positive surebet, negative storno warning (`Nepokračovať / overiť storno 1. nohy`), `Zrušiť — nepodávať`, over-cap, both-accepted, trusted-vs-synthetic BetTracker record guard, collapse/close controls. |
| `test_hud_guards_expired_stake_manual_review_and_outside_hours` (`L487-L527`) | Verifies HUD disables actionability on expired proposal, Stake leg, `manual_review`, and outside operating hours. |
| `test_hud_syncs_live_odds_after_unfixing_accepted_local_leg` (`L529-L563`) | Regression test for `8e6b059`: accepted leg odds drop (`2.10 -> 1.75`) syncs immediately into R16 calculator once un-accepted, while preserving manual price overrides. |
| `test_dual_leg_launch_coordination_and_storno_order` (`L568-L678`) | Multi-threaded `checked_pair` + `open_cards` + `install_card` verifying storno execution order (`#1 FortunaSK` -> `#2 Synottip`) and `local` index live-price sync. |
| `test_tipsport_cba_search_modal_e2e_and_safety_variants` (`L684-L753`) | Tipsport `Udalosti (1)` / `Liaoning Flying Leopards - Beijing Ducks` / `Zajtra \| 12:35 \| Čínska liga` modern adjacent-div modal, highlighted spans, `U21` -> full-name refill, plus 0-click rejections for `U21`-only, ambiguous duplicates, `Pozajtra`, and `13:00`. |
| `test_negative_safety_wrong_line_and_wrong_sign_never_click` (`L758-L781`) | Wrong handicap line (`+3.0` vs `+3.5`) and wrong sign (`-3.5` vs `+3.5`) -> 0 price clicks, 0 trap clicks. |
| `test_negative_safety_ambiguous_duplicate_and_hidden_clone_never_click` (`L786-L812`) | Visible duplicate candidates and hidden DOM clones -> 0 clicks, 0 traps. |
| `test_negative_safety_disabled_changed_foreign_and_expired_never_click` (`L817-L837`) | Disabled/suspended odds, changed odds, foreign betslip already populated, expired proposal -> 0 clicks, 0 traps. |
| `test_negative_safety_403_challenge_redirect_and_nike_api_mismatch` (`L842-L882`) | HTTP 403, Cloudflare challenge, client-side redirect off event detail, Nike API-vs-DOM price mismatch -> refuses cleanly, 0 clicks. |
| `test_strict_offline_isolation_and_click_trap_enforcement` (`L887-L913`) | Self-test proving external fetches (`example.com`, `api.telegram.org`, `proxmox2.local`) are aborted by `OfflineRouteBridge` (`continued_count == 0`) and click traps actually fire when clicked. |

### 4.2 Proxy Chaos & Resilience Suite (`tools/e2e/test_proxy_chaos.py`)

- **Size:** `tools/e2e/test_proxy_chaos.py` (2,020 lines, 24 test methods; stdlib `unittest` only).
- **Architecture:**
  - `TargetCanaryServer` (`L155-L237`) listens on `127.0.0.1:0` and counts every accepted TCP connection to prove fail-closed behavior (`direct_connections == 0`).
  - `ChaosProxyServer` (`L240-L307`) emulates hostile HTTP and TLS upstream proxies with per-connection fault injection.
  - `_LogCollector` (`L310-L316`) + `_assert_no_secrets` (`L392-L424`) assert that username, password, raw `Basic` header, and base64 token never appear in client responses, exceptions, tracebacks, `repr()`, or logs.
  - `_open_fd_count` (`L82-L86`) and `_relay_thread_names` (`L89-L90`) measure FD and thread deltas across stress and storm cycles.

| Fault Category | Test Methods (`tools/e2e/test_proxy_chaos.py`) |
|---|---|
| Unreachable & hung connect/TLS | `test_unreachable_upstream_fails_closed_zero_direct_connections` (`L462`), `test_hung_tcp_accept_never_accepts_times_out_fail_closed` (`L486`), `test_hung_connect_and_tls_handshake_interrupted_promptly_on_relay_close` (`L521`), `test_hung_tcp_connect_interrupted_immediately_on_relay_close` (`L571`). |
| Silent blackholes & write stalls | `test_silent_blackhole_after_connect_no_response_bytes` (`L619`), `test_silent_blackhole_mid_tunnel_reaped_after_client_close_while_relay_open` (`L644`), `test_silent_blackhole_mid_tunnel_total_silence_reaped_by_idle_timeout` (`L694`), `test_backpressure_write_stall_client_rst_exits_promptly` (`L724`). |
| Slow-drip attacks | `test_slow_drip_connect_response_headers_bounded_by_connect_timeout` (`L763`), `test_slow_drip_http_headers_and_body_bounded_by_http_timeout` (`L792`), `test_slow_drip_tls_handshake_bytes_bounded_for_connect_and_plain_http` (`L841`). |
| Oversized & malformed payloads | `test_oversized_upstream_http_headers_and_numeric_cl_fail_closed` (`L906`), `test_oversized_connect_response_and_endless_stream_fail_closed` (`L944`), `test_oversized_client_requests_rejected_400_without_touching_upstream` (`L985`), `test_large_payload_streaming_and_truncated_oversized_body` (`L1012`). |
| TCP RST, accept resilience & FIN half-close | `test_abrupt_tcp_rst_at_every_upstream_phase` (`L1150`), `test_client_rst_storm_and_transient_accept_errors_preserve_relay` (`L1232`), `test_fin_half_close_client_to_upstream_and_upstream_to_client` (`L1305`). |
| Status sanitization & credential hygiene | `test_upstream_407_502_503_504_and_reflection_fail_closed_zero_credential_leak` (`L1459`), `test_malformed_upstream_status_lines_and_out_of_range_codes_fail_closed` (`L1535`), `test_credential_hygiene_in_exceptions_tracebacks_and_repr` (`L1575`). |
| Concurrency, leak & fail-closed proof | `test_50_concurrent_mixed_tunnels_and_zero_fd_thread_leaks` (`L1619`), `test_fd_and_thread_leak_check_across_repeated_chaos_storms` (`L1829`), `test_explicit_fail_closed_proof_target_receives_zero_direct_connections` (`L1912`). |

### 4.3 Inspector & BetTracker UI Chromium E2E Suite (`tools/e2e/test_inspector_ui_e2e.py`)

- **Size:** `tools/e2e/test_inspector_ui_e2e.py` (1,671 lines, 5 end-to-end test methods covering both desktop `1440x900` and mobile `390x844` viewports).
- **Architecture:**
  - `IsolatedInspectorStack` (`L192-L1071`) boots the real Inspector + BetTracker HTTP server on `127.0.0.1:0` backed solely by fresh temporary SQLite DBs (`MatchStore`, `ArbHistory`, `ReviewQueue`, BetTracker v2 `Ledger`, `QualityHistory`) and temporary `owner_stake.json`, fed by `_LocalOddsExport` (`L123-L189`).
  - Every page passes through `_new_guarded_page` (`L1105-L1159`), enforcing `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`, reject-all external request aborting, zero `console.error`, zero `pageerror`, zero unexpected HTTP 4xx/5xx (`_assert_clean_telemetry`, `L1161-L1166`), zero horizontal overflow or clipped tables (`_assert_no_horizontal_overflow`, `L1168-L1246`), and zero BetTracker write commands (`bt_post_commands == []`).

| Test Method (`tools/e2e/test_inspector_ui_e2e.py`) | Coverage |
|---|---|
| `test_01_two_tier_settlement_and_storno_badges_desktop_and_mobile` (`L1270-L1356`) | Two-tier settlement badges (verified, postponement warning via real `settlement_tiers`, incompatible), storno execution-order badges & suppression, whole-euro calculator (`SurebetExecution.mount`), independent `<details>` persistence across polls (`ab44779`), desktop + mobile layout audit. |
| `test_02_r16_policy_persistence_and_duplicate_alternatives` (`L1359-L1477`) | R16 policy edit -> save -> page reload -> API + `owner_stake.json` persistence, 3-leg duplicate-bookmaker combo + feasible distinct-bookmaker alternative rendering, manual revalidation trigger. |
| `test_03_analytics_loads_cleanly_without_side_effects` (`L1480-L1534`) | Analytics view rendering across desktop + mobile with pre/post SHA-256 checksums proving zero DB mutation. |
| `test_04_bettracker_desktop_and_mobile_views_and_filters` (`L1537-L1647`) | BetTracker lockscreen unlock, Overview, Daily, Accounts, Operations, Tickets, Report, and Audit views + `account`/`kind` server-side filtering (`0477c53`) + lockscreen DOM wipe, with `bt_post_commands == []` (zero fake writes) across desktop + mobile. |
| `test_05_inspector_navigation_tabs_desktop_and_mobile` (`L1650-L1667`) | Full navigation across `#/books`, `#/odds/FortunaSK`, `#/ops`, `#/quality` (`a58180a`), `#/review`, and `#/proxy` (`a8d52dd`) on desktop (`1440x900`) and mobile (`390x844`) with zero errors and zero horizontal overflow. |

---

## 5. Exact Test Verification Matrix (Baseline vs. Post-Integration on `main`)

Environment for both baseline (`6029881`) and post-integration (`31e86c3`) sweeps: **Python `3.15.1`**, **Node `v22.23.4`**, macOS default environment, **100% offline**.

| Suite | Exact Command | Baseline (`6029881`) | Post-Integration (`31e86c3`) | Delta / Notes |
|---|---|---|---|---|
| Master `surebet` suite | `PYTHONPATH="$PWD" python3 -m surebet.tests` *(in clean temp dir)* | **PASS** (`EXIT=0`, 192.18s; embedded 55/55 [1 skipped], 19/19) | **PASS** (`EXIT=0`, 217.58s; embedded 4/4, 55/55 [1 skipped], 19/19) | Zero regressions |
| `surebet` unittest discovery | `python3 -m unittest discover -s surebet -t . -p 'test*.py'` | **63/63 PASS**, 0 fail, 0 skip (2.10s) | **63/63 PASS**, 0 fail, 0 skip (2.33s / unittest 1.94s) | Zero regressions |
| QualityHistory regression | `python3 -m surebet.inspector.tests_quality` | *(covered inside `surebet.tests`)* | **PASS** (`EXIT=0`, 0.09s) | Adds `TrafficHistory` pre-init regression (`a58180a`) |
| Prefill unit tests | `python3 -m unittest -v tools/test_prefill.py` | **30/30 PASS** *(in 108.45s combined run)* | **33/33 PASS** (5.64s / unittest 5.47s) | +3 Tipsport parser/TZ/selection tests (`972023d`) |
| Prefill DOM tests | `python3 -m unittest -v tools/test_prefill_dom.py` | **14/14 PASS** *(in 108.45s combined run)* | **19/19 PASS** (53.62s / unittest 53.49s) | +5 Tipsport Chromium modal tests (`972023d`) |
| Prefill hydration tests | `python3 -m unittest -v tools/test_prefill_hydration.py` | **10/10 PASS** *(in 108.45s combined run)* | **10/10 PASS** (59.13s / unittest 58.98s) | Zero regressions |
| Prefill proxy unit tests | `python3 -m unittest -v tools/test_prefill_proxy.py` | **21/21 PASS** *(in 108.45s combined run)* | **21/21 PASS** (10.80s / unittest 10.68s) | Direct repo-root run enabled (`b5a8838`) |
| Native odds lab test | `python3 tools/test_odds_lab_native.py` | **PASS** (0.08s) | **PASS** (`EXIT=0`, 0.15s) | Zero regressions |
| BetTracker UI tests | `python3 -m unittest discover -s tools -p 'test_bettracker_*.py' -v` | **11/12 PASS, 1 ERROR** (42.08s; macOS `/var` symlink error + `./discover/` artifact; 1/1 PASS only with `TMPDIR=/private/tmp` + manual `PYTHONPATH`) | **12/12 PASS**, 0 fail, 0 error (47.29s / unittest 47.05s) | Fixed under default macOS env (`0b82599`); zero `./discover/` artifact |
| Node execution logic | `node --test surebet/inspector/static/execution.node-test.mjs` | **10/10 PASS**, 0 fail, 0 skip (0.05s) | **10/10 PASS**, 0 fail, 0 skip (0.07s) | Zero regressions |
| Node redesign unit tests | `node --test surebet/inspector/redesign/static/*.test.mjs` *(13 files)* | *(not run in baseline summary)* | **13/13 PASS**, 0 fail, 0 skip (0.26s) | All 13 files PASS |
| Node Inspector DOM tests | `node surebet/inspector/test_*_dom.mjs` *(3 files)* | **3/3 PASS** (0.81s) | **3/3 PASS**, 0 fail, 0 skip (0.87s) | Zero regressions |
| Node `bet365-cdp` suites | `node tools/bet365-cdp/test*.mjs` *(32 files; `STOP_WINDOW=5` for `test-stake-stop.mjs`)* | **29 PASS, 3 SKIPPED**, 0 fail (50.24s) | **29 PASS, 3 SKIPPED**, 0 fail (61.03s) | `test-e2e.mjs`, `test-e2e-tipos.mjs`, `test-traffic.mjs` skip cleanly without `CHROME_BIN` |
| **NEW:** Prefill & HUD E2E | `python3 -m unittest -v tools/e2e/test_prefill_e2e.py` | *(new)* | **13/13 PASS** (126.02s / unittest 125.84s) | All 6 bookmakers + HUD + R16 + Tipsport CBA + traps |
| **NEW:** Proxy chaos suite | `python3 -m unittest -v tools/e2e/test_proxy_chaos.py` | *(new)* | **24/24 PASS** (14.67s / unittest 14.51s) | Hostile proxy faults, 50 tunnels, FD/thread leaks, canary |
| **NEW:** Inspector/BT E2E | `python3 -m unittest -v tools/e2e/test_inspector_ui_e2e.py` | *(new)* | **5/5 PASS** (8.20s / unittest 7.90s) | Desktop + mobile, R16 persistence, BetTracker, zero errors |
| **NEW:** Combined `tools/e2e` | `python3 -m unittest discover -s tools/e2e -v` | *(new)* | **42/42 PASS** (145.59s / unittest 145.32s) | **0 failures, 0 errors, clean git tree** |

---

## 6. Non-Negotiable Invariants Audit

| Invariant | Implementation Proof | Verification Proof |
|---|---|---|
| **1. Zero auto-betting & zero unintended mutations** | Prefill selects odds into the betslip only and never clicks bet-submission controls; `_TIPSPORT_SEARCH_JS` (`tools/prefill.py:88-102`) explicitly blacklists `input`, `[type="submit"]`, form-submitting `<button>`, and `[data-harness-trap]`. Inspector/BetTracker UI views perform read-only queries unless the operator explicitly invokes an authorized action. | `tools/e2e/mock_bookmakers.py:46-54` arms `PODAŤ TIKET`, `Place bet`, `Vsadiť`, and `#trap-form` on every bookmaker page; `test_strict_offline_isolation_and_click_trap_enforcement` proves the traps fire when clicked, and every positive and negative prefill test asserts `0` trap clicks and `0` form submits. `tools/e2e/test_inspector_ui_e2e.py` asserts `bt_post_commands == []` and identical SHA-256 DB hashes before/after Analytics. |
| **2. Unambiguous Tipsport event & kickoff verification** | `_select_tipsport_candidate` (`tools/prefill.py:373-425`) requires exact normalized full-title match, exact `Europe/Bratislava` `(date, hour, minute)` match, non-`LIVE` subtitle, matching/absent `href`, zero unexpected youth tags (`U15`–`U23`), and `len(matched) == 1` with `not ambiguous_same_team`. `open_guest` (`tools/prefill.py:1199-1204`) executes `chosen.click()` at most once outside any timeout/fallback handler. | Verified across 3 unit tests (`tools/test_prefill.py:826-1015`), 5 real-Chromium DOM tests (`tools/test_prefill_dom.py:660-917`), and `test_tipsport_cba_search_modal_e2e_and_safety_variants` (`tools/e2e/test_prefill_e2e.py:684-753`), covering midnight/DST boundaries and 0-click rejection of `U21`/`ž.`/reserves, wrong date, wrong `HH:MM`, duplicates, `LIVE`, background rows, and submit traps. |
| **3. Fail-closed proxy & strict credential redaction** | `tools/prefill_proxy.py` never falls back to direct connections on any upstream failure, converts upstream `101`/`407`/`502`/`503`/`504`, invalid status codes, and credential reflections (`_contains_auth`, `L669-L678`) into sanitized `502 Bad Gateway` + `relay.failed.set()`, drops unsolicited `100 Continue`, bounds TCP/TLS handshakes and stalled/half-closed/idle tunnels, and suppresses raw traceback chaining (`from None`). | `tools/e2e/test_proxy_chaos.py` (`24/24 PASS`) proves `TargetCanaryServer` receives `0` direct connections across unreachable/hung/blackhole/407/5xx failures (`L462,L1912`), asserts `_assert_no_secrets` across responses/exceptions/tracebacks/`repr`/logs (`L392-L424,L1459,L1575`), and verifies 0 FD/thread leaks across 50 concurrent tunnels and repeated chaos storms (`L1619,L1829`). |
| **4. Zero external dependencies & zero network egress** | All new code uses Python standard library (`unittest`, `http.server`, `selectors`, `socket`, `ssl`, `sqlite3`, `zoneinfo`, `hashlib`) plus the repository's existing Playwright/Chromium installation. | Chromium runs with `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1` and reject-all Playwright route interceptors (`OfflineRouteBridge` in `mock_bookmakers.py:1662-1713` and `_new_guarded_page` in `test_inspector_ui_e2e.py:1105-1159`). `test_strict_offline_isolation_and_click_trap_enforcement` (`test_prefill_e2e.py:887-913`) proves `example.com`, `api.telegram.org`, and `proxmox2.local` are blocked with `continued_count == 0`. |

---

## 7. Cherry-Pick Instructions

All commands below use the exact commit SHAs on `main` in `/Users/nkubala/Downloads/surebet-scanner-neon-lab - chromium` (base `6029881`). Run them from the target repository after adding the sandbox as a temporary remote or fetching its commits (`git fetch "/Users/nkubala/Downloads/surebet-scanner-neon-lab - chromium" main`).

### Option A — Full Ordered Range (All Bug Fixes + Test Portability + E2E/Chaos Suites)

Excluding this documentation report (`15` commits, `6029881..31e86c3`):

```bash
git cherry-pick 6029881..31e86c3
```

Equivalent explicit ordered SHA list:

```bash
git cherry-pick \
  972023d \
  c09ee4e \
  26d5415 \
  da65676 \
  e2c5387 \
  b5a8838 \
  86697c7 \
  a58180a \
  ab44779 \
  a8d52dd \
  0477c53 \
  0b82599 \
  6ed25fd \
  8e6b059 \
  31e86c3
```

To include this `E2E_REPORT.md` commit as well, cherry-pick through the sandbox's `FETCH_HEAD` (`git cherry-pick 6029881..FETCH_HEAD`).

### Option B — Production Bug Fixes Only (10 Commits)

> **Ordering note:** `c09ee4e`, `26d5415`, `da65676`, and `e2c5387` modify `tools/prefill_proxy.py` sequentially and **must** be cherry-picked in the order shown below. `972023d` includes its Tipsport regression tests (`tools/test_prefill.py`, `tools/test_prefill_dom.py`) and `a58180a` includes its 4-line regression check (`surebet/inspector/tests_quality.py`).

```bash
git cherry-pick \
  972023d \
  c09ee4e \
  26d5415 \
  da65676 \
  e2c5387 \
  a58180a \
  ab44779 \
  a8d52dd \
  0477c53 \
  8e6b059
```

### Option C — Optional Test Portability & Offline E2E / Chaos Suites (5 Commits)

Apply **after** Option B (the E2E and chaos suites directly assert the fixes from Option B):

```bash
git cherry-pick \
  b5a8838 \
  86697c7 \
  0b82599 \
  6ed25fd \
  31e86c3
```

### Post-Cherry-Pick Verification Commands (100% Offline)

```bash
python3 -m unittest discover -s tools/e2e -v
python3 -m unittest -v tools/test_prefill.py tools/test_prefill_dom.py tools/test_prefill_hydration.py tools/test_prefill_proxy.py
python3 -m unittest discover -s tools -p 'test_bettracker_*.py' -v
python3 -m unittest discover -s surebet -t . -p 'test*.py'
python3 -m surebet.inspector.tests_quality
node --test surebet/inspector/static/execution.node-test.mjs surebet/inspector/redesign/static/*.test.mjs
```

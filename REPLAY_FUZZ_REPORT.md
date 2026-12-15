# Surebet Scanner — Adversarial Fuzzing, Chaos Hardening & R16 Shadow-Execution Replay Report

**Evaluated Branch / Revision:** `main` at `10f507f` (22 integrated commits atop baseline `6029881`; `87` files changed, `+22,634 / -570` lines)  
**Environment:** Strictly offline verification on macOS (`Python 3.15.1`, `Node v22.23.4`; zero live bookmaker, `proxmox2`, Telegram, Chrome-profile, or Git-remote access)  
**Scope:** 7-bookmaker Python parser fuzzing, Gateway/OddsStore/Ingestion adversarial hardening, Node.js `AdaptiveRate` / SYNOTtip / CDP automation chaos testing, and deterministic 30-day × 5-seed R16 Shadow-Execution Replay simulation.

---

## 1. Executive Summary

Across four parallel engineering workstreams cleanly cherry-picked onto `main` (`c6b3336..10f507f`), **53 confirmed crash, data-corruption, fail-open, concurrency, and rate-control defect groups** were identified, fixed in **17 atomic `fix(...)` commits**, and locked down with failing-before-fix regression tests plus deterministic offline fuzz/chaos harnesses (`4` `test(fuzz)` commits) and a full-pipeline R16 Shadow-Execution Replay Simulator (`1` `feat(replay)` commit).

### Integrated Verification Scorecard on `main` (`10f507f`)

| Verification Suite | Command / Mode | Result on `main` (`10f507f`) | Duration |
|:---|:---|:---|---:|
| **Unified Python Adversarial Fuzzer (Full)** | `python3 tools/fuzz/fuzz_parsers_and_gateway.py --seed 1337` | **29,400 / 29,400 PASS, 0 FAIL** (`21,000` bookmakers + `8,400` Gateway/OddsStore/Ingestion) | 28.95 s |
| **Unified Python Adversarial Fuzzer (Fast CI)** | `python3 tools/fuzz/fuzz_parsers_and_gateway.py --fast --seed 1337` | **2,870 / 2,870 PASS, 0 FAIL** (`1,750` bookmakers + `1,120` Gateway) | 4.09 s |
| **Node.js `AdaptiveRate` & CDP Chaos Suite (Full)** | `node tools/fuzz/chaos_adaptive_rate.mjs` (`seed=20261215`) | **10,000 timelines / 37,114 checks PASS, 0 FAIL** (5 chaos suites) | 32.01 s |
| **Node.js `AdaptiveRate` & CDP Chaos Suite (Fast CI)** | `node tools/fuzz/chaos_adaptive_rate.mjs --fast` | **1,500 timelines / 5,525 checks PASS, 0 FAIL** | 7.81 s |
| **R16 Shadow-Execution Replay Unit Tests** | `python3 -m unittest tools.replay.test_shadow_sim -v` | **13 / 13 PASS, 0 FAIL** (determinism, bridge parity, sweeps) | 31.43 s |
| **R16 Shadow-Execution Replay Fast Smoke** | `python3 tools/replay/shadow_sim.py --fast --out-dir /private/tmp/replay-fast-verify` | **PASS** (exit 0; committed `tools/replay/results/` sha256 verified intact) | < 10 s |
| **New Gateway & Ingestion Fuzz Regressions** | `python3 -m unittest -v surebet.cdp_gateway.tests_fuzz_regressions surebet.ingestion.tests_fuzz_regressions` | **24 / 24 PASS, 0 FAIL** | 2.03 s |
| **All Offline Python Suites (`surebet/` + `tools/`)** | 161 `surebet/` offline modules + 4 offline `tools/` modules (`TMPDIR=/private/tmp`) | **165 / 165 modules PASS, 0 FAIL** (excl. Playwright/browser & live Telegram script) | ~6.5 min |
| **All Offline Node.js Suites** | `tools/bet365-cdp/test*.mjs` (`29/29`), `execution.node-test.mjs` (`10/10`), `surebet/inspector/test_*.mjs` (`3/3`), `bet365/.../test-auto.mjs` (`14/14`), `redesign/static/*.test.mjs` (`13/13`) | **47 / 47 offline files PASS, 0 FAIL** (`3` Chrome-spawning e2e skipped offline) | 45 s |

### Top Operational Takeaways

1. **Critical fail-open & crash risks eliminated before production:** Fixed case-sensitive `CF-Mitigated` header bypasses in SYNOTtip document & resource-ledger guards (`da9ffe1`, `bb4bc82`), backward clock-jump fail-open in `createPlanGate` (`bb4bc82`), `NaN`/`Infinity` fail-open backoffs & false 5-minute pause loops on mixed payload classes in `AdaptiveRate`/`SynottipRate` (`aaeaa51`), `413` infinite split recursion & `WeakMap` leaks in `createQueue` (`bb4bc82`), non-strict generation fencing bypasses and IPv6 `urlparse` crashes in Gateway (`90cb62f`), `10**400` `OverflowError` and `NaN`/`Inf` timestamp/price poisoning across OddsStore and all 7 bookmaker parsers (`c6b3336..e589b9a`, `4975c41`), and `Runner.reports` thread-safety races (`84357d2`).
2. **Latency is the primary profitability cliff (calibrated offline simulation):** Under the 30-day × 5-seed R16 Shadow-Execution Replay Simulator, expected net ROI crosses `0%` at **`19.0 s`** reaction latency under R16 defaults (`daily_limit=4`) and **`18.74 s`** under unconstrained throughput (`daily_limit=100`). Cutting reaction latency from `10 s` to `2–5 s` roughly doubles expected P/L.
3. **Canonical `assisted.js` storno leg ordering is non-negotiable for SYNOTtip and Stake pairings:** Placing online-storno legs (`FortunaSK` / `NikeSK` / `Tipos`) first eliminates phone-only storno incidents on `Synottip × {FortunaSK,NikeSK,Tipos}` (`0.00/run` vs `17.20`–`34.20/run`) and no-storno traps on `Stake × {FortunaSK,NikeSK,Tipos}` (`0.00/run` vs `6.60`–`9.60/run`), cutting unhedged exposure by more than half.
4. **Account stake caps reshape pair economics:** Despite `FortunaSK × Tipos` leading nominal detections (`314.8/30d`), **`FortunaSK × NikeSK`** ranks #1 in realizable expected net P/L (`+4.12 €` R16 / `+29.75 €` unconstrained vs `+3.17 €` / `+13.25 €` for `FortunaSK × Tipos`) once Tipos's `20 € -> 4.13 €` (`4 €` whole-euro) cap kicks in.

---

## 2. Consolidated Confirmed Bug Table (All Landed `main` SHAs)

Every commit SHA below is the **exact landed commit on `main`** (`git log 6029881..10f507f`), and every file/line reference and regression test name has been verified on `10f507f`.

### 2A. Bookmaker Parsers & Mappers (7 Bookmakers — 12 Defect Groups, 7 Commits)

| # | Area / Bookmaker | File:Line (`main`) | Crash / Corruption Trigger & Root Cause | Reproducing Regression Test | Landed `main` Commit |
|---:|:---|:---|:---|:---|:---|
| 1 | Fortuna (core parser) | `surebet/fortuna/parse.py:85-123,184-195`; `surebet/fortuna/normalize.py:202-211` | `ValuePool._key/_freeze` raised `RecursionError` on deeply nested `specifiers`/`extra`; `parse_odds(10**400)` & `build_event(start_ms=10**400)` raised `OverflowError`; `number("9"*400+".5")` returned `inf` | `surebet/fortuna/tests.py::test_fuzz_regressions` | `c6b3336` |
| 2 | Fortuna (mapping) | `surebet/bookmakers/fortuna/mapping.py:125-146,682-689,754-783,833-848,981-1079` | Reversed intervals (`"5-2"`) emitted invalid roles; >4300-digit ints raised `ValueError`; `_combo`/`_over_under` accepted `inf`/negative lines; duplicate outcome/market IDs & `start_ms=10**400` overflow; `sportradarIds=[None]` emitted `"None"` | `surebet/bookmakers/fortuna/tests.py::test_fuzz_mapping_regressions` | `c6b3336` |
| 3 | Niké (mapping & CDP) | `surebet/bookmakers/nike/mapping.py:259-276,334-467,610-786`; `surebet/bookmakers/nike/cdp_source.py:396-409` | `valid_price(10**400)` & `betParams=[10**400]` raised `OverflowError`; `_line` accepted `inf`/`bool`; non-iterable `betParams`/`participants` or non-dict bets raised `TypeError`/`AttributeError`; empty/duplicate `betId`/`"/double"` collision & empty `sportEventId`/`sportId` accepted; negative `betCount` accepted | `surebet/bookmakers/nike/tests.py::test_fuzz_parser_regressions` | `dc6216e` |
| 4 | Niké (prematch ingest) | `surebet/bookmakers/nike/prematch.py:109-150` | `_ingest` raised `TypeError` on non-list `boxes`/`bets`/`sportEvents`/`betIds`/`sportEventIds` and unhashable IDs | `surebet/bookmakers/nike/tests_prematch.py::test_fuzz_ingest_non_iterable_fields` | `dc6216e` |
| 5 | Tipos (protobuf decoder) | `surebet/bookmakers/tipos/api.py:74-119,147-221` | Unbounded protobuf varint (>10 bytes), wire-type mismatch inserting `int` into message fields (downstream `AttributeError`), unchecked recursion depth, and crashes in `walk`/`available`/`game_ids` on malformed trees | `surebet/bookmakers/tipos/tests.py::test_fuzz_tipos_parser_and_pb_regressions` | `f84bf14` |
| 6 | Tipos (mapping) | `surebet/bookmakers/tipos/mapping.py:144-157,608-786,805-984` | `selection()` emitted `price=inf` on `Rate=inf`, `price=1.0` on `Rate=1.0004` via `round(...,3)`, & `OverflowError` on `10**400`; reversed intervals & >4300-digit ints; negative/`inf` totals/combo lines; non-iterable nested fields; unhashable/empty/dup IDs; `Date={"Value": True}` -> `0.001` / `10**400` overflow / non-dict `Date` `AttributeError` | `surebet/bookmakers/tipos/tests.py::test_fuzz_tipos_parser_and_pb_regressions` | `f84bf14` |
| 7 | SYNOTtip (mapping) | `surebet/bookmakers/synottip/mapping.py:264-347,371-547` | `selection()` emitted `price=inf` & `price=1.0` (`1.0004`) and `OverflowError` (`10**400`); >4300-digit EH & negative/`inf` totals/combo lines; non-iterable collections & dup/empty/unhashable IDs; `_start` accepted `bool`/`nan`/`inf`/`10**400`; non-int `DetailCount` raised `TypeError` | `surebet/bookmakers/synottip/tests.py::test_fuzz_mapping_regressions` | `fdb53fd` |
| 8 | SYNOTtip (CDP source) | `surebet/bookmakers/synottip/cdp_source.py:254-264,357-359,529-530` | `CaptureSource.accept()` accepted `captured_at=NaN` (poisoning `_last_accept` & `Fixture.confirmed_at`), accepted `bool`, and silently fell back on `0` instead of rejecting | `surebet/bookmakers/synottip/tests_wave2b_source.py::test_fuzz_rejects_nan_bool_zero_and_overflow_captured_at` | `fdb53fd` |
| 9 | Stake (mapping & CDP) | `surebet/bookmakers/stake/mapping.py:158-186,260-391,428-463`; `surebet/bookmakers/stake/cdp_source.py:59-65,191-194` | Negative `TOTALS` line `-2.5` accepted; `_selection`/`_ts`/`start` raised `OverflowError` on `10**400`; `fixture_markets` cleared `sem=None` after writing `s.role` and emitted duplicate `Selection.id`s; non-iterable `group`/`templates`/`markets`/`outcomes`/`teams`/`competitors` raised `TypeError` | `surebet/bookmakers/stake/tests.py::test_fuzz_mapping_and_cdp_regressions` | `540754e` |
| 10 | Tipsport (mapping & detail) | `surebet/bookmakers/tipsport/mapping.py:276-368,524-714`; `surebet/bookmakers/tipsport/native_detail.py:25-44,142` | `sport(inf)` raised `OverflowError` & `sport(True)` accepted bool; `_latest` poisoned `observed_at` with `NaN`/`Inf` & overflow; `selection`/`parse_detail` emitted `NaN`/`Inf` odds & overflow; empty/dup `event_id`/`opp_id`/`match_id` & non-iterable nested lists | `surebet/bookmakers/tipsport/tests.py::test_fuzz_mapping_and_native_detail_regressions` | `61bfa5e` |
| 11 | Tipsport (CDP source) | `surebet/bookmakers/tipsport/cdp_source.py:119-143,201,252-397,803-806` | `_offer_nodes` raised `RecursionError` on deep `subTabs` (rewritten iteratively); `_offer_cell`/`_detail_evidence` emitted `price=inf` & overflow; `_detail_completeness` raised `AttributeError` on non-Mapping table/box | `surebet/bookmakers/tipsport/tests_cdp_source.py::test_fuzz_cdp_deep_subtabs_inf_odds_and_malformed_completeness` | `61bfa5e` |
| 12 | MonacoBet (mapping) | `surebet/bookmakers/monacobet/mapping.py:131-280` | `kickOffTime`/`tmstmp` accepted `bool` (`0.001`), `NaN`/`Inf`, or raised `OverflowError`/`TypeError`; missing/wrong-type `raw`/`labels`/`betMap` raised `KeyError`/`TypeError`/`AttributeError`; `ov=10**400` overflow; missing/invalid `id`/`leagueId` emitted `"None"`/`""` | `surebet/bookmakers/monacobet/tests.py::test_fuzz_mapping_regressions` | `e589b9a` |

### 2B. Gateway, OddsStore & Ingestion Pipeline (22 Defect Groups, 6 Commits)

| # | Area | File:Line (`main`) | Crash / Corruption Trigger & Root Cause | Reproducing Regression Test | Landed `main` Commit |
|---:|:---|:---|:---|:---|:---|
| 13 | Gateway HTTP URL | `surebet/cdp_gateway/gateway.py:1657-1663,1686-1689` | `urlparse(self.path)` raised uncaught `ValueError` on malformed IPv6 paths (`GET http://[::1/api/status`), crashing HTTP handler | `surebet/cdp_gateway/tests_fuzz_regressions.py::test_http_malformed_ipv6_url_returns_400` | `90cb62f` |
| 14 | Gateway JSON / recursion | `surebet/cdp_gateway/gateway.py:90-106,146-167,1636,1700,1716,1735,1748,1829-1830` | Non-standard `NaN`/`Infinity` JSON accepted on POST and emitted in `/api/status`; circular ref in `_bounded_package` crashed `status()`; `RecursionError` uncaught on deeply nested POST JSON | `surebet/cdp_gateway/tests_fuzz_regressions.py::test_http_rejects_nan_infinity_and_never_emits_invalid_json`, `test_lifecycle_report_huge_int_and_bounded_nan_circular` | `90cb62f` |
| 15 | Gateway UUID / verify types | `surebet/cdp_gateway/gateway.py:85-86,1771-1784` | `$` regex matched trailing `\n` on UUID claims (`_UUID`) & automat names (`_NAME`); `/api/ingest-verify-result` coerced `"ok":"false"` -> `True` and `request_id:None`/`[]` -> 404 | `surebet/cdp_gateway/tests_fuzz_regressions.py::test_http_claim_rejects_trailing_newline_uuid_and_verify_result_strict_types` | `90cb62f` |
| 16 | Gateway generation fencing | `surebet/cdp_gateway/gateway.py:805,834,850,855` | Non-strict sites bypassed generation fencing on non-int `generation` (`"999"`, `True`, `1.5`, `[]`); `_route` accepted `captured_at <= 0` | `surebet/cdp_gateway/tests_fuzz_regressions.py::test_nonstrict_malformed_generation_rejected_and_negative_captured_at_rejected` | `90cb62f` |
| 17 | Gateway lifecycle & state | `surebet/cdp_gateway/gateway.py:288-296,544,834,915-916` | Stale stripped lifecycle accepted bogus dicts & spoofed `contact_at` (masking `SILENT`); `_lifecycle_report` hit `OverflowError` on `10**400`; `SiteStates.reload(strict=False)` could leak `StatesCorrupt` during repair | `surebet/cdp_gateway/tests_fuzz_regressions.py::test_strict_stripped_lifecycle_does_not_spoof_contact_or_accept_bogus_lifecycle`, `test_lifecycle_report_huge_int_and_bounded_nan_circular` | `90cb62f` |
| 18 | Gateway boosts | `surebet/cdp_gateway/gateway.py:1184-1198` | `accept_boost` allowed non-str IDs (crashing `active_boosts` `sorted()` with `TypeError`) and `ttl_sec=inf` (permanent boost) | `surebet/cdp_gateway/tests_fuzz_regressions.py::test_accept_boost_filters_non_str_ids_and_non_finite_ttl` | `90cb62f` |
| 19 | Gateway verify tickets | `surebet/cdp_gateway/gateway.py:1393-1428` | Duplicate in-flight verify `request_id` overwrote live ticket and timeout pop deleted the other caller's ticket | `surebet/cdp_gateway/tests_fuzz_regressions.py::test_duplicate_inflight_verify_request_id_does_not_clobber_live_ticket` | `90cb62f` |
| 20 | Gateway freshness cleaner | `surebet/cdp_gateway/gateway.py:45,981` | `_clean_fixture_for_freshness` crashed with `AttributeError` when `fixture.markets` contained non-`Market` elements | `surebet/cdp_gateway/tests_fuzz_regressions.py::test_clean_fixture_for_freshness_handles_non_market_items` | `de8199d` |
| 21 | OddsStore contract overflow | `surebet/ingestion/contract.py:313-318` | `_finite(10**400)` / `valid_price(10**400)` raised `OverflowError` on huge integers | `surebet/ingestion/tests_fuzz_regressions.py::test_finite_and_valid_price_huge_int_no_overflow` | `4975c41` |
| 22 | OddsStore batch validation | `surebet/ingestion/contract.py:92-101,332-474,516-533,630-773,845-847` | `batch_problems` lacked `confirmed`/envelope/removed validation (`("f1", inf)` poisoned `OddsStore`); unhashable IDs/roles/semantics crashed validation; `way=True` accepted; non-bool `live`/non-mapping `extra`/non-iterable `reasons`/`gaps` crashed store/bridge/from_json; deep `Semantics.parts` raised `RecursionError`; `partial_overview` + non-numeric `m.observed_at` crashed `market_confirmed_at` | `surebet/ingestion/tests_fuzz_regressions.py::test_batch_confirmed_validation_blocks_inf_nan_and_wrong_types`, `test_unhashable_and_malformed_types_never_crash_validation_or_store` | `4975c41` |
| 23 | OddsStore `apply()` | `surebet/ingestion/store.py:172,191,227-239` | Unhashable `bookmaker`/`source`/`fixture.id` crashed `apply()`; older duplicate `fx.id` in the same batch silently overwrote newer fixture | `surebet/ingestion/tests_fuzz_regressions.py::test_duplicate_fixture_id_in_single_batch_preserves_newer_observation`, `test_unhashable_and_malformed_types_never_crash_validation_or_store` | `4975c41` |
| 24 | OddsStore `BatchBuilder` | `surebet/ingestion/adapter.py:156-165` | `BatchBuilder.build()` regressed tracked `sent[mid]` on out-of-order `it.markets` timestamps and later re-emitted stale `market_confirmed` | `surebet/ingestion/tests_fuzz_regressions.py::test_batch_builder_out_of_order_market_times_do_not_regress` | `4975c41` |
| 25 | OddsStore pool merge | `surebet/ingestion/transport/pool.py:240-246` | `merge_partial_and_authoritative` with `NaN`/`Inf`/`10**400` `request_started_at` wiped all markets and poisoned `last_authoritative_started_at` | `surebet/ingestion/tests_fuzz_regressions.py::test_merge_partial_and_authoritative_ignores_non_finite_timestamps` | `4975c41` |
| 26 | OddsStore non-iterable `Batch` | `surebet/ingestion/contract.py:423-472`; `surebet/ingestion/store.py:172-173,350-360` | Non-iterable `Batch` collections (`fixtures`, `removed`, `confirmed`) and non-`Fixture`/`Market` elements crashed `batch_problems` / `OddsStore.apply` | `surebet/ingestion/tests_fuzz_regressions.py::test_batch_non_iterable_collections_and_non_object_items_never_crash` | `2406690` |
| 27 | Ingestion wire protocol | `surebet/ingestion/wire.py:107-111,277-333,387-400,493,512` | `wire.serve()` crashed on malformed IPv6 URLs; `clock_skew(NaN)` returned `0.0`; `RemoteAdapter._names` crashed with `AttributeError` on non-list/non-dict `/sources`; `_accept` missed `RecursionError` | `surebet/ingestion/tests_fuzz_regressions.py::test_wire_serve_malformed_ipv6_url_and_clock_skew_nan_and_remote_names_accept` | `84357d2` |
| 28 | Ingestion compact vectors | `surebet/ingestion/vectors.py:87-88` | Compact vector `_market` accepted `NaN`/`Inf` in `observed_at`/`confirmed_at` | `surebet/ingestion/tests_fuzz_regressions.py::test_vectors_decode_rejects_nan_inf_timestamps` | `84357d2` |
| 29 | Ingestion refresh coordinator | `surebet/ingestion/refresh.py:57-65,248-275,341,424-425,467` | `RefreshResult.from_json` crashed on non-Mapping/bad `elapsed_ms`; backward clock step locked `RefreshCoordinator` in `STATUS_COOLDOWN`; `result` unbound on `BaseException` | `surebet/ingestion/tests_fuzz_regressions.py::test_refresh_result_from_json_and_backward_clock_cooldown` | `84357d2` |
| 30 | Ingestion publish sink | `surebet/ingestion/publish.py:90-100,149-185,210-212,244-245` | `HttpSink.send` crashed on non-dict error JSON & parsed `Retry-After:"9"*400` as `inf`; `Publisher._adopt` accepted `bool` `seq` and crashed on malformed JSON | `surebet/ingestion/tests_fuzz_regressions.py::test_publish_sink_non_dict_error_infinite_retry_after_and_bool_seq` | `84357d2` |
| 31 | Ingestion Unicode `Retry-After` | `surebet/ingestion/publish.py:95-101` | Non-ASCII Unicode digits (e.g. `"²"`, `"٢"`) passed `.isdigit()` in `HttpSink` `Retry-After` parsing and raised `ValueError` or misparsed delay | `surebet/ingestion/tests_fuzz_regressions.py::test_publish_sink_non_dict_error_infinite_retry_after_and_bool_seq` | `a94ac1b` |
| 32 | Ingestion freshness policy | `surebet/ingestion/freshness.py:34-44,100-173` | `PrematchFreshnessPolicy` treated `bool` `age_sec` as fresh (`1.0s`/`0.0s`) and crashed on `str`/`10**400` | `surebet/ingestion/tests_fuzz_regressions.py::test_freshness_policy_rejects_bool_str_and_huge_int` | `84357d2` |
| 33 | Ingestion overlap & transports | `surebet/ingestion/overlap.py:72-122,207`; `surebet/ingestion/transport/{jsonpatch,rate,socketio,stomp}.py` | `jsonpatch` `deepcopy` raised `RecursionError` instead of `PatchError`; `AdaptiveRate.record_transport_timing` & `parse_overlap_snapshot` raised `OverflowError` on `10**400`; `stomp`/`socketio`/`rate`/`overlap` missed `RecursionError` | `surebet/ingestion/tests_fuzz_regressions.py::test_overlap_and_transport_deep_recursion_and_huge_int` | `84357d2` |
| 34 | Ingestion runtime threads | `surebet/ingestion/runtime.py:51,184-212,261-298,365-371` | Unsynchronized `Runner.reports` iteration/mutation across PREMATCH+LIVE threads (`RuntimeError: dictionary changed size`) and unlocked `_RUNNERS`/`_REFRESH_COORDINATOR` initialization | `surebet/ingestion/tests_fuzz_regressions.py::test_runner_reports_concurrent_status_safety` | `84357d2` |

### 2C. Node.js `AdaptiveRate`, SYNOTtip Guards & CDP Automation (19 Defect Groups, 4 Commits)

| # | Area / Module | File:Line (`main`) | Crash / Corruption Trigger & Root Cause | Reproducing Regression Test | Landed `main` Commit |
|---:|:---|:---|:---|:---|:---|
| 35 | `AdaptiveRate` (mixed classes) | `tools/bet365-cdp/adaptive-rate.mjs:176-233` | Mixed payload classes (`discovery` vs `refresh` or tagged transport classes across `5/95↔95/5`) caused false 5-minute pauses on healthy 200s & masked same-class spikes (global p95 preserved for unclassified callers) | `tools/bet365-cdp/test-adaptive-rate.mjs` | `aaeaa51` |
| 36 | `AdaptiveRate` (`retryAfter`) | `tools/bet365-cdp/adaptive-rate.mjs:41-51` | `retryAfter()` misparsed `"-5"`, `"+60"`, `"10.5"`, `"12.31"` via `Date.parse` into 31-year backoffs and allowed unbounded multi-century values (now strictly parsed & capped at `86400 s`) | `tools/bet365-cdp/test-adaptive-rate.mjs` | `aaeaa51` |
| 37 | `AdaptiveRate` (NaN/Inf/cfg) | `tools/bet365-cdp/adaptive-rate.mjs:3-22,57-105,237-369` | `NaN`/`Infinity`/negative `retry`, `cap`, `until`, `margin`, `hardLimit`, `legacyRps`, or boolean/whitespace cfg caused fail-open `NaN` backoff/window, `Infinity` deadlock, or false disable | `tools/bet365-cdp/test-adaptive-rate.mjs` | `aaeaa51` |
| 38 | `AdaptiveRate` (clock jumps) | `tools/bet365-cdp/adaptive-rate.mjs:99-142,198-205` | Backward wall-clock jumps stalled `pace()` / extended active backoff by jump size; forward jumps poisoned `baseline > 60 s` | `tools/bet365-cdp/test-adaptive-rate.mjs` | `aaeaa51` |
| 39 | `SynottipRate` (class starvation) | `tools/bet365-cdp/tipos.mjs:296-363` | `null`/unknown/`__proto__` class key crashed `recordTransportTiming`/`latencyClass`; `<20`-sample minority class starvation caused infinite 5-minute pause loops on healthy 5% football/lists traffic | `tools/bet365-cdp/test-synottip-latency.mjs` | `aaeaa51` |
| 40 | `synottip-document` | `tools/bet365-cdp/synottip-document.mjs:52-65` | `null`/malformed `Fetch.requestPaused` event or headers crashed listener; case-sensitive untrimmed `CF-Mitigated` missed `' Challenge '` (fail-open) | `tools/bet365-cdp/test-synottip-document.mjs` | `da9ffe1` |
| 41 | `SynottipAuth401` | `tools/bet365-cdp/synottip-auth401.mjs:10-68` | Array-wrapped UUID bypassed `uuid.test` & dedup; case-sensitive UUID double-counted uppercase replay; `deniedScope(ep, null)` / `record(null)` / non-object `last` threw unguarded | `tools/bet365-cdp/test-synottip-auth401.mjs` | `da9ffe1` |
| 42 | `queue` (413 split & WeakMap) | `tools/bet365-cdp/queue.mjs:12-107` | `size<=0` caused empty `splice` / infinite 413 recursion; `api()` returning `null` lost batch; non-object/circular items crashed `WeakMap` `sizes`/`receipts` & leaked `up.bytes` | `tools/bet365-cdp/test-flush.mjs` | `bb4bc82` |
| 43 | `pool` (priority & cap) | `tools/bet365-cdp/pool.mjs:14,83-90` | `priority: NaN` at queue index 0 beat priority 1 (`publish_verify`); `maxQueue: NaN` disabled queue cap | `tools/bet365-cdp/test-shared-contracts.mjs` | `bb4bc82` |
| 44 | `plan` (planGate / denial / verify) | `tools/bet365-cdp/plan.mjs:38-56,77-108,218` | `createPlanGate` stayed fail-open after backward clock jump (`plan.at > now + 2`) & rejected fresh plans with new bans; corrupt `createDenialStore` entries & `null` `createVerifyPoller` entries crashed | `tools/bet365-cdp/test-plan.mjs` | `bb4bc82` |
| 45 | `browser-budget` | `tools/bet365-cdp/browser-budget.mjs:75,107` | `centralBlocked(null, site)` threw `TypeError` instead of fail-closed `true`; negative `actualRps` unclamped | `tools/bet365-cdp/test-browser-budget.mjs` | `bb4bc82` |
| 46 | `resource-ledger` | `tools/bet365-cdp/resource-ledger.mjs:213` | `checkMainDocument` checked `cf-mitigated === 'challenge'` case-sensitively without trim (fail-open) | `tools/bet365-cdp/test-browser-budget.mjs` | `bb4bc82` |
| 47 | `overlap` | `tools/bet365-cdp/overlap.mjs:30-70` | `overlapTier(null, id)` threw `TypeError`; `priorityScore` returned `NaN` on `NaN` age/target; `fixtures` prototype lookup unguarded | `tools/bet365-cdp/test-shared-contracts.mjs` | `bb4bc82` |
| 48 | `tipos` (Node protobuf) | `tools/bet365-cdp/tipos.mjs:118-163` | `eventCount`/`fields` lacked varint length cap (`>10 bytes -> 0 * Infinity = NaN` bypassed bounds) & truncated varint/len/fixed32/fixed64/non-Buffer guards | `tools/bet365-cdp/test-tipos.mjs` | `f91c953` |
| 49 | `nike` (Node) | `tools/bet365-cdp/nike.mjs:24-30,506-564` | `trimNike` crashed on `null` elements / non-string `name` / non-array fields; mixed short/long rows in `plan.detail.nike` produced `NaN` in `rowDue`/`nextPriority` | `tools/bet365-cdp/test-nike.mjs` | `f91c953` |
| 50 | `fortuna` (Node) | `tools/bet365-cdp/fortuna.mjs:12-25,62` | Non-string `marketTypeName`/`name`, non-array overview values, or `null` fixture in `matches()` crashed | `tools/bet365-cdp/test-fortuna.mjs` | `f91c953` |
| 51 | `tipsport` / `tipsport-cells` | `tools/bet365-cdp/tipsport-cells.mjs:25-163`; `tools/bet365-cdp/tipsport.mjs:44-46` | Non-array fields / `null` elements crashed `listCells`/`detailCells`/`listMatches`/`catalogueOf`/`detailScan`/`countMatches`; `parseStart` overflowed invalid dates (`2026-99-99`, `2026-02-31`) | `tools/bet365-cdp/test-tipsport.mjs` | `f91c953` |
| 52 | `stake` (Node) | `tools/bet365-cdp/stake.mjs:85-166,312-320` | `trimFixture(null)` / malformed `rowMarkets` crashed; concurrent `403`/`429` in `gql()` shortened `blockedUntil`, double-cut `rate`, and double-uploaded `__surebet_blocked` | `tools/bet365-cdp/test-stake.mjs` | `f91c953` |
| 53 | `core` (Bet365 planner) | `tools/bet365-cdp/core.mjs:408` | `StandalonePlanner.next()` crashed when `bet365.list_hints[lid]` was `null` | `tools/bet365-cdp/test.mjs` | `f91c953` |

---

## 3. 30-Day × 5-Seed R16 Shadow-Execution Replay Simulator Analysis

> **CALIBRATED OFFLINE SIMULATION — NOT A LIVE FINANCIAL GUARANTEE.**  
> All quantitative figures in Section 3 are outputs of the deterministic offline simulator (`tools/replay/shadow_sim.py`, landed in `a79d927`, results committed in `tools/replay/results/summary.json` & `tools/replay/results/sensitivity_tables.md`). The simulator executes the **real production R16 modules** — `surebet.execution_policy`, `surebet.owner_stake`, `surebet.arbitrage`, `surebet.settlement_tiers`, `surebet.ingestion.freshness.PrematchFreshnessPolicy`, `surebet.consistency`, `surebet.inspector.allocation`, `surebet.inspector.redesign.{bettracker_policy,bettracker_schema}`, `surebet.inspector.arb_analytics`, and canonical storno rules parsed directly from `surebet/inspector/static/assisted.js` (plus `execution.js` whole-euro counterpart re-hedging) — against a synthetic calibrated 7-bookmaker stream. It proves internal R16 policy enforcement and measures sensitivity to latency, drift, rejection rates, account caps, and storno mechanics; it **cannot** predict real-world bookmaker bet acceptance, account gubbing/limiting timelines, customer-support phone storno willingness, or live financial P/L.

### Setup, Calibration & Baseline Summary

- **Ensemble:** `30` simulated calendar days × `5` deterministic seeds (`base_seed=20261215`, seeds `[20261215, 20262224, 20263233, 20264242, 20265251]`).
- **Stream calibration (seed 0 via real `arb_analytics.analytics()`):** `1,421` prematch episodes, mean nominal ROI `2.29%` (median `1.82%`), top nominal pair `FortunaSK × Tipos` (`312` episodes, `2.34%` avg ROI).
- **R16 Baseline Policy (`surebet.execution_policy.validate`):** `stake=25 €`, `leg_limit=15 €`, `daily_limit=4` tickets/day, `hours=08:00–22:00` Europe/Bratislava, `spacing=0 min`, `two_only=True`, `reaction_latency=5 s`, `leg2_reject_rate=15%`, `cap_regime=tipos_drop` (Tipos drops `20 € -> 4.13 €`, floored to `4 €` whole euro, after 6 accepted tickets; 8% surprise leg-2 cap on soft books).
- **R16 Baseline Output (mean per 30-day run):** `1,393.2` detected -> `389.0` fresh-enough + `1,004.2` network reval (`170.0` invalidated; `26.4` ROI≥10%; `5.4` ROI≥20% review; `56.4/56.4` duplicate-book alt resolved) -> `1,142.6` policy/alloc blocked (`policy_daily_limit: 933.0`, `policy_hours: 269.2`, `policy_two_only: 161.8`, `alloc_below_threshold: 18.4`, `same_direction_opposite: 3.4`) -> `80.6` eligible -> **`40.6` filled (`50.4%` fill rate)**, `755 €` turnover, `2.79%` nominal ROI -> **`+1.93%` expected net ROI** (`0.693` ROI capture), **`+14.58 €` expected net P/L (`±2.40 €` CI95)** / **`+7.90 ± 15.23 €` realized net P/L**, `35.6%` storno trigger (`81.2%` storno OK, `0.9%` phone storno), `6.67%` unhedged exposure, `14.25 €` mean / `28.95 €` max drawdown.
- **Note on Expected vs. Realized P/L:** Fully hedged arbs lock deterministic positive margins, while unhedged Leg-1 exposures carry `±100%` single-bet outcome variance. Expected Net P/L (analytical EV under latent fair odds with adverse selection) isolates systematic parameter sensitivity cleanly, whereas Realized Net P/L (`±95%` CI) and Worst Drawdown reveal single-month tail variance.

---

### 3.1 Reaction / Execution Latency Curve & Negative-ROI Threshold

- **Exact Break-Even Latency (where Expected Net ROI crosses `0%`):**
  - **R16 Default (`daily_limit=4`):** **`19.0 s`**
  - **Unconstrained Throughput (`daily_limit=100`):** **`18.74 s`**

#### Full Latency Sweep (R16 Default `daily_limit=4` vs. Unconstrained `daily_limit=100`)

| Latency (s) | R16 Filled/Run | R16 Fill (%) | R16 Exp ROI (%) | R16 ROI Capture | R16 Exp P/L (€) | R16 Real P/L (€ ± CI95) | R16 Unhedged (%) | Unlim Filled/Run | Unlim Exp ROI (%) | Unlim Exp P/L (€) | Unlim Real P/L (€ ± CI95) | Unlim Max DD (€) | Unlim Unhedged (%) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `1` | 47.0 | 66.0 | +2.58 | 0.861 | +20.54 | +22.81 ± 9.89 | 4.28 | 378.8 | +2.27 | +147.28 | +166.25 ± 18.81 | 25.00 | 5.00 |
| **`2`** | **47.4** | **63.0** | **+2.76** | **0.942** | **+22.19** | **+21.17 ± 7.01** | **2.90** | **367.0** | **+2.19** | **+138.51** | **+148.87 ± 20.05** | **22.30** | **4.95** |
| `3` | 46.0 | 61.2 | +2.59 | 0.860 | +20.31 | +14.91 ± 11.35 | 3.56 | 351.4 | +2.02 | +123.94 | +124.12 ± 31.30 | 22.54 | 6.53 |
| `4` | 42.8 | 55.3 | +2.18 | 0.744 | +16.32 | +13.02 ± 13.81 | 4.46 | 323.8 | +1.97 | +110.66 | +137.40 ± 65.39 | 35.81 | 6.18 |
| **`5`** | **40.6** | **50.4** | **+1.93** | **0.693** | **+14.58** | **+7.90 ± 15.23** | **6.67** | **314.2** | **+1.84** | **+101.86** | **+105.18 ± 33.39** | **61.21** | **7.05** |
| `6` | 41.6 | 52.3 | +2.20 | 0.758 | +16.36 | +28.55 ± 14.62 | 5.75 | 293.4 | +1.80 | +92.16 | +94.09 ± 30.23 | 38.75 | 7.11 |
| `8` | 34.0 | 38.9 | +1.53 | 0.532 | +10.00 | +10.21 ± 20.74 | 10.37 | 270.4 | +1.62 | +78.56 | +73.92 ± 38.99 | 43.49 | 8.06 |
| **`10`** | **33.2** | **35.6** | **+1.34** | **0.455** | **+8.40** | **+28.33 ± 19.65** | **8.98** | **229.6** | **+1.40** | **+59.80** | **+81.51 ± 25.60** | **51.12** | **8.99** |
| `12` | 30.4 | 32.3 | +1.08 | 0.366 | +6.59 | +10.06 ± 12.91 | 11.28 | 210.2 | +0.99 | +39.72 | +80.60 ± 26.41 | 43.19 | 11.37 |
| `14` | 29.4 | 28.8 | +0.94 | 0.302 | +5.54 | +0.50 ± 26.00 | 11.24 | 194.0 | +0.82 | +31.00 | +20.40 ± 67.82 | 107.74 | 12.33 |
| `16` | 29.0 | 26.8 | +0.67 | 0.224 | +3.97 | +7.34 ± 16.14 | 12.54 | 168.4 | +0.48 | +16.24 | +19.20 ± 26.39 | 72.16 | 13.62 |
| **`20`** | **21.4** | **18.6** | **-0.22** | **-0.077** | **-1.11** | **+10.48 ± 20.19** | **15.21** | **126.8** | **-0.22** | **-6.07** | **+7.10 ± 45.79** | **74.28** | **16.26** |
| **`25`** | **20.4** | **16.5** | **-0.40** | **-0.128** | **-2.02** | **-2.79 ± 17.92** | **16.76** | **95.8** | **-1.22** | **-28.76** | **-15.50 ± 87.61** | **172.55** | **19.14** |

**Key takeaway:** Every `+5 s` of operator/UI delay between detection and Leg-2 submission both halves fill probability and shifts the surviving distribution toward stale-quote rejections and failed stornos. At `2 s`, ROI capture is `94.2%` (`+22.19 €` R16 / `+138.51 €` unlim) with only `2.90%` unhedged exposure; by `10 s`, capture drops below `50%` (`+8.40 €` / `+59.80 €`, `8.98%` unhedged); beyond **`~19 s`**, expected EV turns strictly negative (`-1.11 €` R16 / `-6.07 €` unlim at `20 s`; `-2.02 €` / `-28.76 €` at `25 s`, max drawdown up to `172.55 €`).

---

### 3.2 Storno-Ordered Execution (`assisted.js`) vs. Naive Unordered Execution

`assisted.js` ranks bookmakers by verified online storno availability and window (`FortunaSK` 10 min rank 1 -> `NikeSK` 5 min rank 2 -> `Tipos` 60 s rank 3 -> `TipsportSK`/`MonacoBetSK` 30 s rank 4 -> `Synottip` phone-only rank 5 -> `Stake` no-storno rank 6). Placing the stronger-storno leg first ensures that if Leg 2 is rejected or drifts, Leg 1 can be cancelled online instead of falling into phone-only cancellation or unhedged single-leg risk.

#### Overall Portfolio Comparison (R16 Default & High-Throughput `daily_limit=100`)

| Mode | Filled/Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± CI95) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Phone Storno (%) | Unhedged (%) |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `r16_storno_ordered` | 40.6 | 50.4 | 2.79 | 1.05 | **1.93** | **0.693** | +7.90 ± 15.23 | **+14.58** | 14.25 / 28.95 | 35.6 | **81.2** | **0.9** | **6.67** |
| `r16_naive_outcome_order` | 41.0 | 49.2 | 3.00 | 3.84 | 1.81 | 0.604 | +29.71 ± 17.19 | +13.98 | 9.93 / 17.74 | 33.9 | 67.6 | 8.6 | 10.97 |
| `r16_naive_worst_first` | 42.0 | 52.0 | 2.96 | 3.18 | 1.71 | 0.578 | +26.03 ± 10.76 | +14.02 | 9.96 / 27.36 | 32.0 | 62.6 | 22.2 | 11.97 |
| `unlim_storno_ordered` | 314.2 | 50.4 | 2.90 | **1.90** | **1.84** | **0.635** | **+105.18 ± 33.39** | **+101.86** | **26.03 / 61.21** | 35.6 | **80.2** | **0.9** | **7.05** |
| `unlim_naive_outcome_order` | 312.4 | 50.0 | 2.95 | 1.69 | 1.69 | 0.571 | +96.33 ± 40.80 | +95.95 | 34.40 / 62.04 | 34.9 | 70.6 | 10.6 | 10.25 |
| `unlim_naive_worst_first` | 320.2 | 51.7 | 2.84 | 1.19 | 1.53 | 0.539 | +71.39 ± 32.71 | +91.96 | 34.03 / 40.24 | 31.0 | 57.9 | 24.1 | 13.02 |

*(Note: Under R16 `d=4`, 5-seed realized P/L carries `±15 €` CI noise from a handful of unhedged coin flips, whereas Expected P/L and the `d=100` ensemble (`~315` fills/run) cleanly expose the true systematic edge and variance reduction.)*

#### Critical Pair-Group Breakout (`daily_limit=100` High-Sample Ensemble & R16 `d=4` Cross-Check)

| Mode | Pair Group | Leg-1 Acc/Run | Filled/Run | Expected Net ROI (%) | Expected P/L (€) | Realized P/L (€) | Worst DD Max (€) | Storno OK (%) | Phone Storno / Run | No-Storno / Run | Unhedged (%) |
|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `unlim_storno_ordered` | `Synottip × {FortunaSK,NikeSK,Tipos}` | 117.0 | 79.0 | **1.78** | **+27.38** | **+28.64** | **24.66** | **80.0** | **0.00** | 0.00 | **6.50** |
| `unlim_naive_outcome_order` | `Synottip × {FortunaSK,NikeSK,Tipos}` | 116.2 | 75.4 | 1.37 | +21.03 | +8.31 | 34.09 | 61.3 | 17.20 | 0.00 | 13.60 |
| `unlim_naive_worst_first` | `Synottip × {FortunaSK,NikeSK,Tipos}` | 112.8 | 78.6 | 0.93 | +15.82 | -6.23 | 64.36 | 33.9 | 34.20 | 0.00 | 20.04 |
| `unlim_storno_ordered` | `Stake × {FortunaSK,NikeSK,Tipos}` | 31.4 | 20.6 | **1.66** | **+6.46** | **+4.53** | **12.00** | **72.2** | 0.00 | **0.00** | **9.55** |
| `unlim_naive_outcome_order` | `Stake × {FortunaSK,NikeSK,Tipos}` | 31.2 | 19.6 | 0.61 | +2.71 | +0.02 | 23.35 | 37.9 | 0.00 | 6.60 | 23.08 |
| `unlim_naive_worst_first` | `Stake × {FortunaSK,NikeSK,Tipos}` | 30.4 | 20.8 | 0.74 | +3.68 | +2.61 | 40.98 | 0.0 | 0.00 | 9.60 | 31.58 |
| `unlim_storno_ordered` | `OnlineStorno × OnlineStorno` | 334.2 | 211.4 | 1.93 | +67.86 | +65.43 | 62.81 | **81.8** | 0.00 | 0.00 | **6.70** |
| `unlim_naive_outcome_order` | `OnlineStorno × OnlineStorno` | 325.0 | 212.4 | 1.99 | +71.58 | +90.61 | 18.49 | 78.3 | 0.00 | 0.00 | 7.51 |

- **SYNOTtip delta (`unlim`):** Storno ordering cuts unhedged exposure from `13.60%` / `20.04%` to **`6.50%`**, eliminates all `17.20`–`34.20` monthly phone-storno calls (**`0.00/run`**), adds **`+6.35 €` to `+11.56 €`** expected P/L (`+20.33 €` to `+34.87 €` realized P/L), and cuts worst drawdown from `64.36 €` to `24.66 €`. (Under R16 `d=4`, phone stornos drop from `1.80`–`4.40/run` to `0.00/run`, unhedged from `14.49%`–`18.84%` to `8.11%`.)
- **Stake delta (`unlim`):** Storno ordering eliminates all `6.60`–`9.60` no-storno traps (**`0.00/run`**), raises storno recovery from `0.0%`–`37.9%` to **`72.2%`**, slashes unhedged exposure from `23.08%`–`31.58%` to **`9.55%`**, and nearly triples expected net ROI (`0.61%`–`0.74%` -> **`1.66%`**). (Under R16 `d=4`, Stake expected ROI swings from `-1.00%` (`-0.37 €`, `46.67%` unhedged) under `worst_first` to `+1.50%` (`+0.79 €`, `15.79%` unhedged).)

---

### 3.3 Leg-2 Rejection Rate (`5%–35%`) × Stake-Cap Severity Matrix

| Cap Regime | Leg-2 Reject (%) | Filled/Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± CI95) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Unhedged (%) |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `none` | 5% | 45.8 | 65.2 | 2.78 | 2.44 | 2.16 | 0.778 | +23.82 ± 22.81 | +21.06 | 10.23 / 34.38 | 25.6 | 78.5 | 5.52 |
| `none` | 15% | 42.2 | 52.5 | 2.69 | 2.17 | 2.19 | 0.814 | +19.34 ± 10.85 | +19.51 | 7.49 / 12.00 | 33.9 | 88.9 | 3.76 |
| `none` | 25% | 38.6 | 44.4 | 2.90 | 1.47 | 1.99 | 0.687 | +12.39 ± 18.94 | +16.79 | 12.09 / 19.99 | 40.4 | 83.2 | 6.79 |
| `none` | 35% | 31.8 | 32.2 | 2.79 | 4.09 | 1.55 | 0.558 | +29.85 ± 21.25 | +11.35 | 10.01 / 18.09 | 52.8 | 82.0 | 9.50 |
| `tipos_drop` | 5% | 44.6 | 60.0 | 3.04 | 2.33 | 2.38 | 0.784 | +18.09 ± 5.48 | +18.55 | 6.66 / 13.10 | 28.1 | 79.3 | 5.81 |
| **`tipos_drop`** | **15%** | **40.6** | **50.4** | **2.79** | **1.05** | **1.93** | **0.693** | **+7.90 ± 15.23** | **+14.58** | **14.25 / 28.95** | **35.6** | **81.2** | **6.67** |
| `tipos_drop` | 25% | 37.0 | 42.2 | 2.75 | 1.78 | 2.02 | 0.733 | +11.94 ± 10.13 | +13.48 | 8.92 / 15.00 | 42.4 | 85.3 | 6.23 |
| `tipos_drop` | 35% | 29.2 | 29.0 | 2.81 | -0.46 | 1.38 | 0.490 | -2.61 ± 12.22 | +7.82 | 17.22 / 26.36 | 57.8 | 80.5 | 11.27 |
| `severe` | 5% | 45.4 | 62.2 | 2.99 | 2.99 | 2.24 | 0.750 | +22.26 ± 9.36 | +16.69 | 6.56 / 15.00 | 27.0 | 82.1 | 4.82 |
| `severe` | 15% | 37.6 | 46.4 | 2.94 | 1.88 | 1.93 | 0.657 | +12.19 ± 19.93 | +12.56 | 10.25 / 34.75 | 41.4 | 82.7 | 7.17 |
| `severe` | 25% | 35.0 | 37.4 | 3.05 | 4.85 | 1.57 | 0.513 | +28.85 ± 10.56 | +9.31 | 10.62 / 18.12 | 47.1 | 80.8 | 9.06 |
| `severe` | 35% | 33.2 | 33.6 | 3.12 | 2.15 | 1.75 | 0.562 | +12.64 ± 7.88 | +10.30 | 12.93 / 17.64 | 51.6 | 81.4 | 9.62 |

**Insights:**
- **Stake-cap drag at baseline `15%` reject:** Moving from `none` (`+19.51 €`) to `tipos_drop` (`+14.58 €`, Tipos capped `20 € -> 4.13 €` / `4 €` whole euro after 6 tickets) cuts 30-day expected P/L by **25.3%**, and `severe` multi-book limiting (`+12.56 €`) cuts it by **35.6%**.
- **Compounding risk at `35%` reject:** Under `tipos_drop` at `35%` reject, storno triggers spike to `57.8%`, unhedged exposure reaches `11.27%`, fill rate falls to `29.0%`, expected P/L drops to `+7.82 €`, and realized P/L turns negative (`-2.61 ± 12.22 €`).

---

### 3.4 R16 Policy Levers Comparison

| Scenario | Policy Summary | Filled/Run | Fill Rate (%) | Turnover (€) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± CI95) | Expected P/L (€) | Worst DD Max (€) | Unhedged (%) | Top Policy Blocks (mean/run) |
|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|
| `baseline_25_15_d4_08_22_sp0_2leg` | `25€/15€ d=4 08:00-22:00 sp=0m 2-leg` | 40.6 | 50.4 | 755 | 1.93 | 0.693 | +7.90 ± 15.23 | +14.58 | 28.95 | 6.67 | `daily_limit:933, hours:269, two_only:162` |
| `two_plus_three_leg` | `25€/15€ d=4 08:00-22:00 sp=0m 2+3-leg` | 40.6 | 53.0 | 723 | 1.93 | 0.644 | +17.85 ± 8.28 | +13.97 | 14.00 | 6.17 | `daily_limit:940, hours:270, alloc:24` |
| `two_plus_three_leg_d8` | `25€/15€ d=8 08:00-22:00 sp=0m 2+3-leg` | 82.0 | 48.2 | 1,460 | 1.75 | 0.584 | +17.67 ± 17.28 | +25.59 | 49.48 | 8.58 | `daily_limit:807, hours:267, alloc:63` |
| `stake_15_leg_10` | `15€/10€ d=4 08:00-22:00 sp=0m 2-leg` | 41.6 | 50.0 | 495 | 2.01 | 0.673 | +16.05 ± 6.45 | +9.95 | 11.71 | 6.92 | `daily_limit:915, hours:275, two_only:164` |
| `stake_25_leg_25` | `25€/25€ d=4 08:00-22:00 sp=0m 2-leg` | 40.2 | 49.3 | 814 | 1.81 | 0.644 | +15.26 ± 22.87 | +14.73 | 31.70 | 7.21 | `daily_limit:932, hours:268, two_only:161` |
| `stake_50_leg_30` | `50€/30€ d=4 08:00-22:00 sp=0m 2-leg` | 37.6 | 45.5 | 1,277 | 1.84 | 0.634 | +41.05 ± 13.75 | +23.53 | 29.00 | 7.50 | `daily_limit:933, hours:272, two_only:168` |
| `stake_25_leg_15_dailycap_50` | `25€/15€ d=4 08:00-22:00 sp=0m 2-leg cap=50€` | 40.6 | 50.4 | 755 | 1.93 | 0.693 | +7.90 ± 15.23 | +14.58 | 28.95 | 6.67 | `daily_limit:933, hours:269, two_only:162` |
| `daily_limit_8` | `25€/15€ d=8 08:00-22:00 sp=0m 2-leg` | 83.6 | 47.5 | 1,519 | 1.77 | 0.632 | +8.77 ± 18.81 | +26.95 | 32.36 | 7.52 | `daily_limit:790, hours:267, two_only:165` |
| `daily_limit_16` | `25€/15€ d=16 08:00-22:00 sp=0m 2-leg` | 175.2 | 49.8 | 3,106 | 2.04 | 0.696 | +62.84 ± 24.40 | +63.49 | 28.97 | 5.92 | `daily_limit:521, hours:273, two_only:163` |
| `spacing_15m` | `25€/15€ d=4 08:00-22:00 sp=15m 2-leg` | 40.0 | 51.3 | 737 | 2.18 | 0.749 | +19.29 ± 17.80 | +16.07 | 13.16 | 7.28 | `daily_limit:923, hours:266, two_only:164` |
| `spacing_30m` | `25€/15€ d=4 08:00-22:00 sp=30m 2-leg` | 38.2 | 49.2 | 731 | 1.85 | 0.646 | +5.72 ± 13.17 | +13.51 | 26.60 | 9.43 | `daily_limit:911, hours:267, two_only:163` |
| `spacing_45m` | `25€/15€ d=4 08:00-22:00 sp=45m 2-leg` | 38.6 | 46.4 | 738 | 1.89 | 0.658 | +20.54 ± 5.11 | +13.93 | 14.00 | 8.20 | `daily_limit:901, hours:270, two_only:167` |
| **`spacing_45m_d8`** | **`25€/15€ d=8 08:00-22:00 sp=45m 2-leg`** | **89.2** | **52.5** | **1,517** | **2.16** | **0.745** | **+39.87 ± 23.00** | **+32.78** | **21.81** | **4.91** | **`daily_limit:639, hours:268, spacing:237`** |
| `hours_24h_d4` | `25€/15€ d=4 00:00-23:59 sp=0m 2-leg` | 41.2 | 50.2 | 712 | 2.06 | 0.716 | +24.55 ± 7.73 | +14.64 | 5.00 | 4.10 | `daily_limit:1104, two_only:165, alloc:19` |
| `hours_24h_d8` | `25€/15€ d=8 00:00-23:59 sp=0m 2-leg` | 84.0 | 49.3 | 1,530 | 1.80 | 0.606 | +37.68 ± 5.92 | +27.47 | 17.72 | 7.88 | `daily_limit:977, two_only:166, alloc:51` |

**Policy lever mechanics:**
- **Daily ticket cap (`4` vs `8` vs `16`):** By far the strongest volume lever (`933` blocks/30d at `d=4`). Scaling `4 -> 8 -> 16` scales expected P/L nearly linearly (`+14.58 € -> +26.95 € -> +63.49 €`) while keeping ROI capture near `0.63–0.70`, at the cost of higher bookmaker profiling velocity.
- **Spacing (`0` vs `15/30/45 min`):** Minimal cost at `d=4` (`+14.58 €` vs `+13.93 €` at `45 min`; `+16.07 €` at `15 min`), and **beneficial at `d=8`**: `spacing_45m_d8` (`237` spacing blocks) avoids rapid back-to-back cluster bursts, lifting expected P/L from `+26.95 €` to **`+32.78 €`**, cutting unhedged exposure from `7.52%` to **`4.91%`**, and lowering max DD (`21.81 €` vs `32.36 €`).
- **Active hours (`08:00–22:00` vs `00:00–23:59`):** Note that `surebet.execution_policy.validate()` enforces `start != end`, so `00:00–23:59` Europe/Bratislava is the widest valid window. Expected P/L lift is negligible (`+14.58 € -> +14.64 €` at `d=4`; `+26.95 € -> +27.47 €` at `d=8`) because `daily_limit` saturates during daytime anyway, so widening hours to 24h has poor stealth-to-EV trade-off.
- **`2-leg only` vs `2+3-leg`:** Enabling 3-leg arbs lowers ROI capture (`0.693 -> 0.644` at `d=4`; `0.632 -> 0.584` at `d=8`), increases unhedged risk (`7.52% -> 8.58%` at `d=8`, max DD `49.48 €`), and consumes 3 of 4 daily ticket slots on a single event. Keeping `two_only=True` is strictly superior.
- **Stake caps (`25 €/15 €` vs `25 €/25 €` / `15 €/10 €` / `50 €/30 €`):** `25 €/15 €` achieves virtually the same expected P/L as uncapped per-leg `25 €/25 €` (`+14.58 €` vs `+14.73 €`) with lower max leg tail loss (`28.95 €` vs `31.70 €`), because asymmetric long-shot legs are safely capped at `15 €`. `daily_cap=50 €` is non-binding at `d=4, stake=25 €` (2 full arbs = 4 tickets = `50 €`).

---

### 3.5 Bookmaker-Pair Realizable Net P/L Ranking

#### Top & Notable Pairs — R16 Baseline (`d=4`) vs. Unconstrained (`d=100`, isolating pair execution quality)

| Unlim Rank | Bookmaker Pair | Detected / 30d | R16 Filled | R16 Exp Net P/L (€) | R16 Real P/L (€) | R16 Unhedged (%) | Unlim Filled | Unlim Fill (%) | Unlim Exp ROI (%) | Unlim Exp Net P/L (€) | Unlim Real P/L (€) | Unlim Unhedged (%) |
|---:|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **1** | **`FortunaSK × NikeSK`** | 203.6 | 8.2 | **+4.12** (#1) | **+5.35** | 4.69 | 72.2 | 53.2 | 1.93 | **+29.75** | **+35.15** | 5.31 |
| **2** | **`FortunaSK × Synottip`** | 134.4 | 4.2 | +1.92 (#3) | +0.83 | 5.88 | 42.0 | 50.9 | 1.71 | **+15.62** | +14.72 | 6.99 |
| **3** | **`FortunaSK × Tipos`** | **314.8** (#1 vol) | **10.6** | +3.17 (#2) | +1.79 | 2.53 | 62.8 | 46.7 | 1.82 | **+13.25** | +9.11 | 7.26 |
| 4 | `FortunaSK × TipsportSK` | 65.6 | 3.6 | +1.64 (#4) | -1.24 | 3.57 | 23.2 | 55.0 | 1.98 | +9.49 | +5.88 | 5.29 |
| 5 | `NikeSK × Synottip` | 55.0 | 2.6 | +0.89 (#6) | +1.80 | 9.52 | 19.0 | 57.6 | 1.94 | +7.92 | +8.04 | 5.43 |
| 6 | `NikeSK × Tipos` | 143.6 | 2.4 | +0.81 (#7) | +0.54 | 10.00 | 27.2 | 49.1 | 2.55 | +7.23 | +6.36 | 6.57 |
| 7 | `FortunaSK × Stake` | 44.0 | 1.8 | +0.69 (#8) | +0.76 | 7.69 | 13.8 | 46.0 | 1.63 | +5.01 | +4.34 | 8.18 |
| 8 | `FortunaSK × MonacoBetSK` | 45.8 | 2.6 | +0.96 (#5) | -2.00 | 11.76 | 13.6 | 42.8 | 1.51 | +4.60 | +4.94 | 9.84 |
| 9 | `Synottip × Tipos` | 98.8 | 2.6 | +0.38 (#9) | +1.73 | 10.53 | 18.0 | 51.7 | 1.82 | +3.84 | +5.88 | 6.30 |
| 10 | `Tipos × TipsportSK` | 37.0 | 0.6 | +0.19 (#10) | +0.20 | 0.00 | 8.0 | 57.1 | 2.44 | +2.14 | -0.30 | 9.62 |
| 11 | `NikeSK × TipsportSK` | 12.2 | 0.4 | +0.16 (#11) | +0.19 | 0.00 | 3.4 | 42.5 | 1.75 | +1.37 | +3.96 | 12.00 |
| **12** | **`Stake × Tipos`** | 26.0 | 0.6 | **+0.10** (#12) | **-1.01** | **33.33** | 6.0 | 56.6 | 2.02 | +1.22 | **-0.05** | **12.20** |
| **16** | **`Stake × Synottip`** | 12.8 | 0.2 | **-0.15** (#20) | **-1.96** | **50.00** | 2.6 | 41.9 | **0.15** | **+0.11** | +4.02 | **28.57** |

*(Full 21-pair rankings for both R16 and Unconstrained are preserved in `tools/replay/results/sensitivity_tables.md`.)*

**Why the realizable ranking diverges from nominal detections:**
- **Why `FortunaSK × NikeSK` beats `FortunaSK × Tipos`:** `FortunaSK × Tipos` produces `55%` more nominal detections (`314.8` vs `203.6`), yet `FortunaSK × NikeSK` delivers **`+29.75 €` vs `+13.25 €`** unconstrained (`+4.12 €` vs `+3.17 €` R16) — more than **2.2×** the realizable EV — because both FortunaSK (`10 min`) and NikeSK (`5 min`) have long online storno windows and high base caps (`40–50 €`), whereas Tipos's `20 € -> 4.13 €` (`4 €` whole-euro) cap after 6 tickets compresses per-arb turnover and its `1.25×` reject multiplier raises storno drag (`41.5%` vs `33.9%`). Even `FortunaSK × Synottip` (`+15.62 €`, safely storno-ordered with FortunaSK first) overtakes `FortunaSK × Tipos` at scale.
- **Why `Stake × Synottip` and `Stake × Tipos` sit at the bottom:** `Stake × Synottip` has **no verified online storno on either side** (Stake has zero storno; SYNOTtip is phone-only), creating `28.57%`–`50.0%` unhedged exposure (`0.076` ROI capture unconstrained, `-0.15 €` exp / `-1.96 €` real in R16). `Stake × Tipos` combines Tipos's `4 €` post-drop cap and short 60 s storno window with Stake's zero-storno risk (`12.20%`–`33.33%` unhedged, `-1.01 €` realized in R16).

---

### 3.6 Concrete Owner Recommendations for R16 Betting Rules

*(Based on calibrated offline replay behavior; validate empirically against live BetTracker history before scaling real stakes.)*

1. **Enforce a hard `<= 10 s` execution-latency budget (target `<= 5 s` via prefill):** Never chase arbs whose revalidated quote + operator execution takes `>= 15 s` — expected EV turns negative at `~19 s` (`18.74–19.0 s`). Keep the existing `15 s` fresh-enough / `30 s` max-age PREMATCH freshness gates (`PrematchFreshnessPolicy`) strict.
2. **Mandate `assisted.js` storno-first leg ordering on every ticket (zero exceptions on SYNOTtip / Stake):** Always place the verified online-storno leg (`FortunaSK` / `NikeSK` / `Tipos`) first. Consider **explicitly disabling or requiring manual warning confirmation on `Stake × Synottip`** (zero online storno on either leg -> `28.6%`–`50%` unhedged rate, near-zero or negative expected P/L) and deprioritizing `Stake × Tipos`.
3. **Retain `two_only=True`, `08:00–22:00` active hours, and `25 €/15 €` stake/leg caps as R16 baseline:**
   - Keep `two_only=True` (3-leg arbs reduce ROI capture and consume 3/4 daily slots).
   - Keep `08:00–22:00` Europe/Bratislava (expanding to `00:00–23:59` adds `< 0.50 €/month` EV while sacrificing daytime-only stealth).
   - Keep `leg_limit=15 €` alongside `stake=25 €` (preserves 99% of EV vs `25 €/25 €` while capping single-leg unhedged drawdown).
4. **If scaling throughput beyond `daily_limit=4`, pair `daily_limit=8` with `spacing=45 min` (or `15–45 min`):** In simulation, `daily_limit=8 + spacing=45 min` outperforms unspaced `daily_limit=8` (`+32.78 €` vs `+26.95 €` expected P/L, `4.91%` vs `7.52%` unhedged, `21.81 €` vs `32.36 €` max DD) while avoiding rapid ticket-burst fingerprints on soft accounts.
5. **Prioritize `FortunaSK × NikeSK` and `FortunaSK × Synottip` (storno-ordered) over `FortunaSK × Tipos` once Tipos limits the account:** When Tipos caps drop to `4 €` whole euro, each `FortunaSK × Tipos` fill burns 2 of the `daily_limit=4` slots for minimal euro margin; reserving limited daily ticket slots for higher-cap pairs (`FortunaSK × NikeSK`, `FortunaSK × Synottip`, `FortunaSK × TipsportSK`) yields substantially higher realizable P/L per ticket slot.

---

## 4. Production Cherry-Pick Guide

All 22 commits on `main` (`6029881..10f507f`) are atomic, cleanly separated by subsystem, and verified offline. For controlled rollout onto production (`proxmox2` / main deployment branch), cherry-pick in three prioritized tiers.

### Tier 1 — Critical Production Crash, Fail-Open & Rate-Safety Fixes (Roll Out First)

| Order | Landed `main` SHA | Commit Summary | Subsystem(s) | Risk | Dependencies |
|---:|:---|:---|:---|:---|:---|
| 1 | `aaeaa51` | `fix(adaptive-rate): harden per-class latency tracking, low-sample carry-over, clock jumps, retryAfter and NaN guards` | `tools/bet365-cdp/{adaptive-rate,tipos}.mjs` | **Medium** (rate-controller hot path; verified against `adaptive_rate_vectors.json` + 10k chaos timelines) | None |
| 2 | `da9ffe1` | `fix(synottip-doc): guard malformed document/header events, case-insensitive CF-Mitigated, and strict auth401 UUID/scope dedup` | `tools/bet365-cdp/{synottip-document,synottip-auth401}.mjs` | **Low** (fail-closed header/UUID guards) | None |
| 3 | `bb4bc82` | `fix(cdp-node): harden queue 413 split, pool priority/cap, planGate clock skew, denial store, verify poller, overlap and ledger` | `tools/bet365-cdp/{queue,pool,plan,browser-budget,resource-ledger,overlap}.mjs` | **Medium** (upload queue, plan gate, challenge ledger) | None (clean alongside `aaeaa51`/`da9ffe1`) |
| 4 | `90cb62f` | `fix(gateway): harden HTTP/JSON/URL/UUID validation, fencing, boost safety, and duplicate verify isolation` | `surebet/cdp_gateway/gateway.py` | **Medium** (Gateway HTTP & fencing boundary) | None |
| 5 | `de8199d` | `fix(gateway): guard non-Market elements in _clean_fixture_for_freshness` | `surebet/cdp_gateway/gateway.py` | **Low** | Depends on `90cb62f` (test file `tests_fuzz_regressions.py`) |
| 6 | `4975c41` | `fix(odds-store): guard contract/batch validation, huge-int overflow, duplicate fixtures, and out-of-order merge/builder timestamps` | `surebet/ingestion/{contract,store,adapter,transport/pool}.py` | **Medium** (core `OddsStore` & `Batch` contract) | None |
| 7 | `2406690` | `fix(odds-store): guard non-iterable Batch collections and non-Fixture/Market elements` | `surebet/ingestion/{contract,store}.py` | **Low** | Depends on `4975c41` |
| 8 | `84357d2` | `fix(ingestion): harden wire/vectors/refresh/publish/freshness/overlap/runtime/transport against malformed payloads, clock skew, and concurrency races` | `surebet/ingestion/{wire,vectors,refresh,publish,freshness,overlap,runtime,transport/*}.py` | **Medium** (locks on `Runner.reports`, freshness/retry/wire guards) | Depends on `4975c41` (`tests_fuzz_regressions.py`) |
| 9 | `a94ac1b` | `fix(ingestion): guard non-ASCII Unicode digits in HttpSink Retry-After parsing` | `surebet/ingestion/publish.py` | **Low** | Depends on `84357d2` |

**Tier 1 Cherry-Pick & Smoke Command:**
```bash
git cherry-pick aaeaa51 da9ffe1 bb4bc82 90cb62f de8199d 4975c41 2406690 84357d2 a94ac1b
python3 -m unittest -v surebet.cdp_gateway.tests_fuzz_regressions surebet.ingestion.tests_fuzz_regressions
python3 -m surebet.cdp_gateway.tests && python3 -m surebet.ingestion.tests && python3 -m surebet.ingestion.tests_shared_contracts
for f in tools/bet365-cdp/test-{adaptive-rate,synottip-latency,synottip-document,synottip-auth401,flush,plan,browser-budget,shared-contracts}.mjs; do node "$f"; done
```

### Tier 2 — Bookmaker Parser & CDP Collector Defensive Hardening (High Priority)

| Order | Landed `main` SHA | Commit Summary | Subsystem(s) | Risk | Dependencies |
|---:|:---|:---|:---|:---|:---|
| 10 | `f91c953` | `fix(cdp-node): guard protobuf varint/bounds, Nike/Fortuna/Tipsport/Stake/Bet365 parsers and concurrent Stake restrict` | `tools/bet365-cdp/{tipos,nike,fortuna,tipsport,tipsport-cells,stake,core}.mjs` | **Low** (defensive guards + Stake restrict mutex) | After `aaeaa51` (`tipos.mjs` context) |
| 11 | `c6b3336` | `fix(fortuna): harden parser and mapping against overflow, recursion, invalid lines, and duplicate IDs` | `surebet/fortuna/*`, `surebet/bookmakers/fortuna/*` | **Low** | Independent |
| 12 | `dc6216e` | `fix(nike): harden mapping, CDP source, and prematch ingest against invalid IDs, overflow, and malformed payloads` | `surebet/bookmakers/nike/*` | **Low** | Independent (recommend after `4975c41` for `valid_price`) |
| 13 | `f84bf14` | `fix(tipos): enforce protobuf wire-type safety and harden mapping against Inf/1.0 odds, overflows, invalid lines, and malformed IDs` | `surebet/bookmakers/tipos/*` | **Low** | Independent |
| 14 | `fdb53fd` | `fix(synottip): reject NaN/bool/zero capture timestamps and harden mapping against Inf/1.0 odds, overflows, invalid lines, and malformed IDs` | `surebet/bookmakers/synottip/*` | **Low** | Independent |
| 15 | `540754e` | `fix(stake): harden mapping and CDP source against duplicate selection IDs, negative totals, overflows, and non-iterable fields` | `surebet/bookmakers/stake/*` | **Low** | Independent |
| 16 | `61bfa5e` | `fix(tipsport): prevent RecursionError on deep subTabs, block Inf/NaN odds and timestamps, and harden mapping against malformed payloads` | `surebet/bookmakers/tipsport/*` | **Low** | Independent |
| 17 | `e589b9a` | `fix(monacobet): validate payload schema, reject bool/NaN/Inf/overflow timestamps and odds, and harden betMap parsing` | `surebet/bookmakers/monacobet/*` | **Low** | Independent |

**Tier 2 Cherry-Pick & Smoke Command:**
```bash
git cherry-pick f91c953 c6b3336 dc6216e f84bf14 fdb53fd 540754e 61bfa5e e589b9a
for m in surebet.fortuna.tests surebet.bookmakers.{fortuna,nike,tipos,synottip,stake,tipsport,monacobet}.tests surebet.bookmakers.nike.tests_prematch surebet.bookmakers.synottip.tests_wave2b_source surebet.bookmakers.tipsport.tests_cdp_source; do python3 -m "$m"; done
for f in tools/bet365-cdp/test-{tipos,nike,fortuna,tipsport,stake}.mjs tools/bet365-cdp/test.mjs; do node "$f"; done
```

### Tier 3 — Offline Fuzz / Chaos Harnesses, Shadow Replay Simulator & Report (CI / Engineering Tooling)

| Order | Landed `main` SHA | Commit Summary | Subsystem(s) | Risk | Dependencies |
|---:|:---|:---|:---|:---|:---|
| 18 | `950fce4` | `test(fuzz): add 7-bookmaker adversarial parser fuzzer` | `tools/fuzz/fuzz_bookmakers.py` | **Low** (offline tool only; zero prod runtime code) | Requires Tier 2 (`c6b3336..e589b9a`) to pass 0 failures |
| 19 | `4fd1aa5` | `test(fuzz): add Gateway/OddsStore adversarial fuzzer and unified Python runner` | `tools/fuzz/{__init__,fuzz_gateway,fuzz_parsers_and_gateway}.py` | **Low** (offline tool only) | Requires Tier 1 (`90cb62f`, `4975c41`, `84357d2`) |
| 20 | `2a4da99` | `test(fuzz): cover non-iterable Batch collections, non-object elements, and Unicode Retry-After` | `tools/fuzz/fuzz_gateway.py` | **Low** (offline tool only) | Requires `4fd1aa5` + `de8199d`, `2406690`, `a94ac1b` |
| 21 | `10f507f` | `test(fuzz): add Node AdaptiveRate and CDP automation chaos suite` | `tools/fuzz/chaos_adaptive_rate.mjs` | **Low** (offline tool only) | Requires `aaeaa51`, `da9ffe1`, `bb4bc82`, `f91c953` |
| 22 | `a79d927` | `feat(replay): add deterministic 30-day R16 shadow-execution replay simulator` | `tools/replay/**` | **Low** (offline simulator + results only) | Independent of Tiers 1–2 |
| 23 | *(this commit)* | `docs(replay): add REPLAY_FUZZ_REPORT with fuzz findings, replay sweeps, and cherry-pick guide` | `REPLAY_FUZZ_REPORT.md` | **Low** (documentation only) | None |

**Recommended CI Gate (Fast Mode, `< 15 s` total):**
```bash
python3 tools/fuzz/fuzz_parsers_and_gateway.py --fast --seed 1337
node tools/fuzz/chaos_adaptive_rate.mjs --fast
```

---

## 5. Full Verification Command Log on Integrated `main` (`10f507f`)

All commands below were executed strictly offline inside `/Users/nkubala/Downloads/surebet-scanner-neon-lab - simulation` on `main` (`10f507f`, `Python 3.15.1`, `Node v22.23.4`, `TMPDIR=/private/tmp` on macOS to avoid `/var -> /private/var` symlink rejection in `tests_bettracker_{flow,v2}`).

### 5.1 Unified Python Adversarial Fuzzer

- **Command:** `python3 tools/fuzz/fuzz_parsers_and_gateway.py --seed 1337`
  - **Result:** `total=29400 passed=29400 failed=0 seed=1337 fast=False duration=28.95s`
  - `suite:bookmakers`: `21000/21000` (`16.59s`) — `fortuna: 3000`, `nike: 3000`, `tipos: 3000`, `synottip: 3000`, `stake: 3000`, `tipsport: 3000`, `monacobet: 3000` (`0` failures)
  - `suite:gateway`: `8400/8400` (`12.35s`) — `gateway_http_decode: 1200`, `gateway_ingest_and_fencing: 1500`, `contract_and_wire_decode: 1600`, `odds_store_invariants: 1600`, `gateway_store_concurrency: 1300`, `transport_decoders: 1200` (`0` failures)
- **Command:** `python3 tools/fuzz/fuzz_parsers_and_gateway.py --fast --seed 1337`
  - **Result:** `total=2870 passed=2870 failed=0 seed=1337 fast=True duration=4.09s` (`1,750` bookmakers + `1,120` gateway)

### 5.2 Node.js `AdaptiveRate` & CDP Automation Chaos Suite

- **Command:** `node tools/fuzz/chaos_adaptive_rate.mjs`
  - **Result:** `seed=20261215 timelines=10000 checks=37114 duration=32013ms failures=0`
  - `adaptive_rate_mixed_classes`: `timelines=2200 checks=20183 duration=2981ms failures=0`
  - `adaptive_rate_overload_and_edges`: `timelines=2000 checks=9014 duration=57ms failures=0`
  - `synottip_document_and_auth401`: `timelines=1800 checks=3917 duration=28599ms failures=0`
  - `queue_flush_413_and_pool`: `timelines=1500 checks=1500 duration=198ms failures=0`
  - `bookmaker_parsers_and_loops`: `timelines=2500 checks=2500 duration=165ms failures=0`
- **Command:** `node tools/fuzz/chaos_adaptive_rate.mjs --fast`
  - **Result:** `seed=20261215 timelines=1500 checks=5525 duration=7813ms failures=0`

### 5.3 R16 Shadow-Execution Replay Simulator

- **Command:** `python3 -m unittest tools.replay.test_shadow_sim -v`
  - **Result:** `Ran 13 tests in 31.433s — OK` (`0` failures)
- **Command:** `python3 tools/replay/shadow_sim.py --fast --out-dir /private/tmp/replay-fast-verify && shasum -a 256 tools/replay/results/summary.json tools/replay/results/sensitivity_tables.md`
  - **Result:** exit `0` (`Baseline (10d x 1 seeds): filled=15.0, fill_rate=60.0%, nom_roi=2.66%, exp_net_roi=2.38%, exp_pnl=+7.27 EUR, real_pnl=+6.27 EUR, unhedged=0.00%`; `Break-even latency: R16=15.6s, unconstrained=18.25s`)
  - Committed artifacts verified untouched:
    - `tools/replay/results/summary.json`: `sha256 16865a2d67d5b916d0ee4a34bf14b4fa6141c570d6aec0d0ffeadae2fb8e2d13`
    - `tools/replay/results/sensitivity_tables.md`: `sha256 e0948d9351da5c66d5f93ff5ea88e98e8294af4ac852fc2192c2c2af0eb27d25`

### 5.4 Complete Offline Python Test Suite (`165 / 165` Modules PASS, `0` FAIL)

Executed with `PYTHONPATH="$REPO" TMPDIR=/private/tmp` from an isolated temporary working directory:

- **Core, Arbitrage, Execution Policy, Fortuna, All Bookmakers, Gateway & Ingestion (`51 / 51` PASS):**
  - Core & policy (`11/11`): `surebet.tests`, `surebet.tests_execution_policy`, `surebet.tests_snapshot`, `surebet.tests_scanner_outcomes`, `surebet.tests_scanner_spool`, `surebet.tests_scanner_arb_history`, `surebet.tests_scanner_control_smoke`, `surebet.test_matcher_age`, `surebet.test_matcher_near`, `surebet.test_match_names_1211`, `surebet.test_match_pairs_1212`
  - Fortuna core (`4/4`): `surebet.fortuna.{tests,tests_live,tests_prematch}`, `surebet.fortuna_feed.tests`
  - Bookmakers (`27/27`): `fortuna.{tests,tests_hub}`, `nike.{tests,tests_prematch}`, `tipos.tests`, `synottip.{tests,tests_wave2b_mapping,tests_wave2b_source,tests_budget_replay,tests_cadence_audit,tests_revalidation_replay}`, `stake.tests`, `tipsport.{tests,tests_cdp,tests_cdp_source,tests_gateway_wave,tests_mapping_wave,tests_replay,tests_structure}`, `monacobet.tests`, `bet365.{tests,tests_cutover,tests_hub,tests_mapping,tests_receiver,tests_zap}`, `doxxbet.tests`
  - Gateway & Ingestion (`9/9`): `surebet.cdp_gateway.{tests,tests_fuzz_regressions}`, `surebet.ingestion.{tests,tests_fuzz_regressions,tests_publish,tests_rate_floor,tests_refresh_health,tests_remote_refresh_notfound,tests_shared_contracts}` (with `unittest -v surebet.cdp_gateway.tests_fuzz_regressions surebet.ingestion.tests_fuzz_regressions` confirmed **24/24 OK** in `2.03s`)
- **Core Engine `surebet/*_tests.py` (`35 / 35` PASS):** `alias_tests`, `anchor_tests`, `arbitrage_alt_tests`, `arbitrage_calc_tests`, `diag_tests`, `engine_tests`, `eval_tests`, `find_split_tests`, `fixture_proof_tests`, `identity_evaluation_tests`, `identity_resolver_tests`, `incremental_tests`, `label_tests`, `legacy_tests`, `lifecycle_tests`, `market_coverage_tests`, `market_key_tests`, `matching_tests`, `overlap_delivery_tests`, `publication_freshness_tests`, `publication_tests`, `rate_activation_tests`, `recorder_tests`, `release_tests`, `reverify_selection_tests`, `review_tests`, `scanner_funnel_tests`, `settlement_rules_tests`, `settlement_tests`, `store_tests`, `verified_identity_tests`, `verified_registry_tests`, `wave1_matching_tests`, `wave2a_integration_tests`, `wave2b_integration_tests`
- **Inspector, Redesign, Server & Tipsport Feed (`75 / 75` PASS):**
  - `surebet.inspector.*` (`45/45` + `surebet.inspector.tests_ui_replay --node` -> `NODE-REPLAY-OK` = `46/46`, including `tests_allocation`, `tests_arb_analytics`, `tests_bettracker_{flow,v2,crash,history,http,race,three}`)
  - `surebet.inspector.redesign.*` (`13/13` non-browser modules, including `tests_bettracker_daily_policy`, `tests_bettracker_schema`, `tests_bettracker_http`, `tests_bettracker_accounts`, `tests_bettracker_receipts`, `tests_bettracker_reports`)
  - `surebet.server.*` (`3/3`): `tests`, `tests_collection_ops`, `tests_memory_monitor`
  - `surebet.tipsport_feed.*` (`13/13`): `tests`, `tests_capacity`, `tests_capacity_report`, `tests_hub`, `tests_live*`, `tests_lmjpid_*`, `tests_monitor`, `tests_prematch*`
- **Tools Offline Python Suites (`4 / 4` PASS):** `tools.replay.test_shadow_sim` (`13/13`), `tools/test_odds_lab_native.py` (`OK`), `tools/test_prefill.py` (`30/30`), `tools/test_prefill_proxy.py` (`21/21`)
- **Explicitly Excluded Non-Offline / Browser-Spawning Python Scripts:**
  - Live Telegram manual test utility: `surebet/test_tip.py` (requires `TELEGRAM_TOKEN` / `TELEGRAM_CHAT_ID`)
  - Playwright / Chromium UI browser suites (`9` files): `surebet/inspector/test_operator_browser.py`, `surebet/inspector/test_outage_ack_browser.py`, `surebet/inspector/redesign/tests_arb_controls_browser.py`, `surebet/inspector/redesign/tests_operator_stream_browser.py`, `tools/test_bettracker_daily_ui.py`, `tools/test_bettracker_safety.py`, `tools/test_bettracker_ui.py`, `tools/test_prefill_dom.py`, `tools/test_prefill_hydration.py`

### 5.5 Complete Offline Node.js Test Suite (`47 / 47` Files PASS, `0` FAIL)

- `tools/bet365-cdp/test*.mjs`: **29 / 29 offline PASS, 0 FAIL**
  - **Explicitly skipped offline (3 Chrome-spawning e2e tests):** `tools/bet365-cdp/test-e2e.mjs`, `tools/bet365-cdp/test-e2e-tipos.mjs`, `tools/bet365-cdp/test-stake-stop.mjs`
- `node --test surebet/inspector/static/execution.node-test.mjs`: **10 / 10 PASS**
- `surebet/inspector/test_*.mjs`: **3 / 3 PASS** (`test_analytics_dom.mjs`, `test_arbview_dom.mjs`, `test_arbview_histfeed_dom.mjs`)
- `node surebet/bookmakers/bet365/chrome_extension/test-auto.mjs`: **14 / 14 PASS**
- `node --test surebet/inspector/redesign/static/*.test.mjs`: **13 / 13 PASS**

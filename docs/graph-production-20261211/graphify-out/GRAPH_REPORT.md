# Graph Report - surebet-scanner  (2026-12-11)

## Corpus Check
- Large corpus: 654 files · ~1,553,356 words. Semantic extraction will be expensive (many Claude tokens). Consider running on a subfolder.

## Summary
- 15375 nodes · 48824 edges · 332 communities (268 shown, 64 thin omitted)
- Extraction: 91% EXTRACTED · 9% INFERRED · 0% AMBIGUOUS · INFERRED: 4600 edges (avg confidence: 0.87)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `248b38b8`
- Run `git rev-parse HEAD` and compare to check if the graph is stale.
- Run `graphify update .` after code changes (no API cost).

## Community Hubs (Navigation)
- Community 0
- Community 1
- Community 2
- Community 3
- Community 4
- Community 5
- Community 6
- Community 7
- Community 8
- Community 9
- Community 10
- Community 11
- Community 12
- Community 13
- Community 14
- Community 15
- Community 16
- Community 17
- Community 18
- Community 19
- Community 20
- Community 21
- Community 22
- Community 23
- Community 24
- Community 25
- Community 26
- Community 27
- Community 28
- Community 29
- Community 30
- Community 31
- Community 32
- Community 33
- Community 34
- Community 35
- Community 36
- Community 37
- Community 38
- Community 39
- Community 40
- Community 41
- Community 42
- Community 43
- Community 44
- Community 45
- Community 46
- Community 47
- Community 48
- Community 49
- Community 50
- Community 51
- Community 52
- Community 53
- Community 54
- Community 55
- Community 56
- Community 57
- Community 58
- Community 59
- Community 60
- Community 61
- Community 62
- Community 63
- Community 64
- Community 65
- Community 66
- Community 67
- Community 68
- Community 69
- Community 70
- Community 71
- Community 72
- Community 73
- Community 74
- Community 75
- Community 76
- Community 77
- Community 78
- Community 79
- Community 80
- Community 81
- Community 82
- Community 83
- Community 84
- Community 85
- Community 86
- Community 87
- Community 88
- Community 89
- Community 90
- Community 91
- Community 92
- Community 93
- Community 94
- Community 95
- Community 96
- Community 97
- Community 98
- Community 99
- Community 100
- Community 101
- Community 102
- Community 103
- Community 104
- Community 105
- Community 106
- Community 107
- Community 108
- Community 109
- Community 110
- Community 111
- Community 112
- Community 113
- Community 114
- Community 115
- Community 116
- Community 117
- Community 118
- Community 119
- Community 120
- Community 121
- Community 122
- Community 123
- Community 124
- Community 125
- Community 126
- Community 127
- Community 128
- Community 129
- Community 130
- Community 131
- Community 132
- Community 133
- Community 134
- Community 135
- Community 136
- Community 137
- Community 138
- Community 139
- Community 140
- Community 141
- Community 142
- Community 143
- Community 144
- Community 145
- Community 146
- Community 147
- Community 148
- Community 149
- Community 150
- Community 151
- Community 152
- Community 153
- Community 154
- Community 155
- Community 156
- Community 157
- Community 158
- Community 159
- Community 160
- Community 161
- Community 162
- Community 163
- Community 164
- Community 165
- Community 166
- Community 167
- Community 168
- Community 169
- Community 170
- Community 171
- Community 172
- Community 173
- Community 174
- Community 175
- Community 176
- Community 177
- Community 178
- Community 179
- Community 180
- Community 181
- Community 182
- Community 183
- Community 184
- Community 185
- Community 186
- Community 187
- Community 188
- Community 189
- Community 190
- Community 191
- Community 192
- Community 193
- Community 194
- Community 195
- Community 196
- Community 197
- Community 198
- Community 199
- Community 200
- Community 201
- Community 202
- Community 203
- Community 204
- Community 205
- Community 206
- Community 207
- Community 208
- Community 209
- Community 210
- Community 211
- Community 212
- Community 213
- Community 214
- Community 215
- Community 216
- Community 217
- Community 218
- Community 219
- Community 220
- Community 221
- Community 222
- Community 223
- Community 224
- Community 225
- Community 226
- Community 227
- Community 228
- Community 229
- Community 230
- Community 231
- Community 232
- Community 233
- Community 234
- Community 235
- Community 236
- Community 237
- Community 238
- Community 239
- Community 240
- Community 241
- Community 242
- Community 243
- Community 244
- Community 245
- Community 246
- Community 247
- Community 248
- Community 249
- Community 250
- Community 251
- Community 252
- Community 253
- Community 254
- Community 255
- Community 256
- Community 257
- Community 258
- Community 259
- Community 260
- Community 261
- Community 262
- Community 263
- Community 264
- Community 265
- Community 267
- Community 268
- Community 269
- Community 270
- Community 271
- Community 272
- Community 273
- Community 274
- Community 275
- Community 276
- Community 277
- Community 278
- Community 279
- Community 280
- Community 281
- Community 282
- Community 283
- Community 284
- Community 285
- Community 286
- Community 288
- Community 289
- Community 290
- Community 291
- Community 292
- Community 293
- Community 294
- Community 295
- Community 296
- Community 297
- Community 298
- Community 299
- Community 300
- Community 301
- Community 302
- Community 303
- Community 304
- Community 305
- Community 309
- Community 310
- Community 314
- Community 315
- Community 316
- Community 317
- Community 321

## God Nodes (most connected - your core abstractions)
1. `Event` - 442 edges
2. `Fixture` - 276 edges
3. `OddsStore` - 258 edges
4. `Quote` - 249 edges
5. `ArbHistory` - 196 edges
6. `run()` - 169 edges
7. `Health` - 159 edges
8. `MatchStore` - 157 edges
9. `Semantics` - 154 edges
10. `Market` - 154 edges

## Surprising Connections (you probably didn't know these)
- `classify()` --calls--> `classify_opportunities()`  [EXTRACTED]
  tools/scale_bench.py → surebet/arbitrage.py
- `group_hyp()` --calls--> `replace()`  [INFERRED]
  tools/match_candidates.py → surebet/fortuna_validation/reference.py
- `_native_fixture()` --calls--> `replace()`  [INFERRED]
  tools/native_phase_probe.py → surebet/fortuna_validation/reference.py
- `_clear_scopes()` --indirect_call--> `_index()`  [INFERRED]
  tools/identity_coverage.py → surebet/ingestion/transport/jsonpatch.py
- `_batch()` --uses--> `DevSource`  [INFERRED]
  tools/dashboard_load.py → surebet/inspector/devsource.py

## Import Cycles
- 2-file cycle: `surebet/anchors.py -> surebet/matcher.py -> surebet/anchors.py`
- 2-file cycle: `surebet/bookmakers/fortuna/tests_hub.py -> surebet/fortuna_feed/tests.py -> surebet/bookmakers/fortuna/tests_hub.py`
- 2-file cycle: `surebet/ingestion/coverage.py -> surebet/ingestion/store.py -> surebet/ingestion/coverage.py`
- 2-file cycle: `surebet/providers/fortuna_pulsescore.py -> surebet/providers/pulsescore.py -> surebet/providers/fortuna_pulsescore.py`

## Communities (332 total, 64 thin omitted)

### Community 0 - "Community 0"
Cohesion: 0.01
Nodes (177): _download(), _finish(), _launch_detached(), _read(), results(), _run(), safe(), _save() (+169 more)

### Community 1 - "Community 1"
Cohesion: 0.02
Nodes (130): test_suspended_ancestor_never_exports_open_child(), CaptureSource, _finite(), _merged_markets(), _item(), native(), test_cdp_accepts_raw_list_and_detail_keeps_all(), test_cdp_detail_overwrites_overview_not_reverse() (+122 more)

### Community 2 - "Community 2"
Cohesion: 0.02
Nodes (130): Anchor, _decide(), alternative(), classify_opportunities(), find_surebets(), flipped_books(), list_events(), _tennis() (+122 more)

### Community 3 - "Community 3"
Cohesion: 0.02
Nodes (99): http(), Detail, _odds(), TiposAdapter, classified_game_ids(), classify(), live_key(), type_of() (+91 more)

### Community 4 - "Community 4"
Cohesion: 0.02
Nodes (114): HubExport, build(), _pumped(), build(), build(), TipsportAdapter, market_times(), active() (+106 more)

### Community 5 - "Community 5"
Cohesion: 0.02
Nodes (119): book_ok(), _book_ok(), test_native_ownership_does_not_create_verifier_or_prefetch_thread(), _Notifier, run(), _stub(), _Src, split() (+111 more)

### Community 6 - "Community 6"
Cohesion: 0.02
Nodes (109): CaptureSource, _contradicts(), _Detail, _Listing, _merge_listing(), _newer(), _pages_complete(), _query() (+101 more)

### Community 7 - "Community 7"
Cohesion: 0.03
Nodes (62): _live_fixture(), FortunaLive, _Fx, _http_info(), LiveSync, r5(), _delete_msg(), _FakeConn (+54 more)

### Community 8 - "Community 8"
Cohesion: 0.02
Nodes (117): runner_alive(), apply(), read(), write(), _api(), check(), _load_state(), message_exists() (+109 more)

### Community 9 - "Community 9"
Cohesion: 0.02
Nodes (118): overlapFactor(), overlapSnapshot(), overlapTargetFactor(), overlapTier(), priorityScore(), verifiedProvenance(), col, d (+110 more)

### Community 10 - "Community 10"
Cohesion: 0.02
Nodes (90): allocation_presentation(), _axis_best(), _axis_covers(), axis_dim(), _axis_groups(), _axis_payouts(), best_quote(), calc_stakes() (+82 more)

### Community 11 - "Community 11"
Cohesion: 0.03
Nodes (151): admitType(), BUDGET_SITES, centralBlocked(), centralRateCfg(), createBudgetPermit(), feedBackground(), networkPacedConfirmed(), closeTab() (+143 more)

### Community 12 - "Community 12"
Cohesion: 0.02
Nodes (96): _best_mixed(), leg_market(), _combo(), Sport, _sport(), native_valid(), _generic_labels_ok(), _labels_ok() (+88 more)

### Community 13 - "Community 13"
Cohesion: 0.02
Nodes (91): test_recorded_namespace_isolation(), sport_ids(), market(), b365_event(), Clock, contract_fixture(), derived_fixture(), detail_markets() (+83 more)

### Community 14 - "Community 14"
Cohesion: 0.02
Nodes (56): build(), kinds(), _scan_native(), _Sink, test_legacy_hybrid_precondition_does_not_require_pulsescore_for_native_source(), test_live_replaces_bet365_but_keeps_tipsport_in_both_transports(), test_native_bet365_keeps_off_market_send_guard(), test_prematch_replaces_all_three_legacy_sources_only_for_bet365() (+48 more)

### Community 15 - "Community 15"
Cohesion: 0.02
Nodes (83): run(), _best_per_book(), _combos(), _fam(), find_all(), load(), Observer, report() (+75 more)

### Community 16 - "Community 16"
Cohesion: 0.03
Nodes (76): _selection(), FOutcome(), _id_atom(), _path_template(), _default_ws_factory(), _game_time(), LiveView, _market_raw() (+68 more)

### Community 17 - "Community 17"
Cohesion: 0.03
Nodes (54): apply(), _date_label(), date_matches(), _detail_link(), fresh_capture(), list_age_limit(), list_fragment(), list_id() (+46 more)

### Community 18 - "Community 18"
Cohesion: 0.07
Nodes (77): PrematchConfig, _check_json(), _check_status(), Clock, _ehokej_fixture(), engine_for(), FakeFortuna, _fixture() (+69 more)

### Community 19 - "Community 19"
Cohesion: 0.05
Nodes (48): RunTransport, _TransportHTTP, ValidationSource, run(), _check_json(), Clock, _fake_sleep(), FakeLive (+40 more)

### Community 20 - "Community 20"
Cohesion: 0.03
Nodes (20): _MarketBody, check_pair(), _classes(), DoubleHeaders, Doubles, EsportsTags, ev(), Expectation (+12 more)

### Community 21 - "Community 21"
Cohesion: 0.04
Nodes (85): _body(), classify(), _column_market(), _columns(), _contexts(), decimal_price(), _event_anchor(), fixture() (+77 more)

### Community 22 - "Community 22"
Cohesion: 0.04
Nodes (42): parse_event(), SocketIOEvent, _change(), _diff(), MarketCatalog, _start(), TipsportFeed, main() (+34 more)

### Community 23 - "Community 23"
Cohesion: 0.03
Nodes (70): evaluate(), split_doubles(), strip_division(), _keys(), _age_only(), _age_rank(), _ambiguity_reason(), _assigned_target() (+62 more)

### Community 24 - "Community 24"
Cohesion: 0.05
Nodes (60): PriceAnomalyReport, ArbRevalidator, RevalidationRecord, _opp2(), test_coalescing_cutoff_and_close_bounded(), test_one_leg_nan_inf_and_silent_classification(), _keep_nan(), test_silent_vs_removed_classification() (+52 more)

### Community 25 - "Community 25"
Cohesion: 0.08
Nodes (70): _aba_rec(), _Clock, _db(), _econ_legs(), _rec(), run(), _term(), test_active_filter_excludes_shadow_only_after_restart() (+62 more)

### Community 26 - "Community 26"
Cohesion: 0.04
Nodes (10): _counts_shift(), _FixtureState, PrematchEngine, _Task, band_of(), _pct(), simulate(), note_detail() (+2 more)

### Community 27 - "Community 27"
Cohesion: 0.03
Nodes (48): _totals(), replay(), ah_key(), fmt(), half_line(), points_key(), split_prefix(), totals_key() (+40 more)

### Community 28 - "Community 28"
Cohesion: 0.04
Nodes (9): ev(), _joined(), run(), anchored(), comp_anchor(), MatchStore, configure_registry(), run() (+1 more)

### Community 29 - "Community 29"
Cohesion: 0.05
Nodes (46): Computation, _opp_fingerprint(), _fake_compare(), FakeWriter, _make_arb(), run(), test_callback_write_routes_through_writer(), test_derived_batch_enqueue_despite_ram_flip() (+38 more)

### Community 30 - "Community 30"
Cohesion: 0.04
Nodes (58): _classify(), _coded(), _declared_markets(), detail(), event_identity(), _event_status(), _fixture(), _label() (+50 more)

### Community 31 - "Community 31"
Cohesion: 0.08
Nodes (68): DevSource, _totals(), _x12(), _endpoint_for(), endpoints_from_config(), Lane, _split_remote(), run() (+60 more)

### Community 32 - "Community 32"
Cohesion: 0.04
Nodes (37): restrictedStatus(), CATALOGUE_SEC, cataloguePath(), days(), detailPath(), fetchExpression(), HORIZON_GOALS, KEEP (+29 more)

### Community 33 - "Community 33"
Cohesion: 0.03
Nodes (61): build(), test_build_from_config(), as_of(), available(), funnel(), load_inputs(), main(), parse_at() (+53 more)

### Community 34 - "Community 34"
Cohesion: 0.08
Nodes (45): _Clock, FakeHistory, _kinds(), _rec(), test_close_is_idempotent_and_write_after_close_raises(), test_corrupt_pending_payload_quarantined_never_skipped(), test_deep_recursive_payload_quarantined_not_thread_kill(), test_disk_pause_is_queued_not_claimed_applied() (+37 more)

### Community 35 - "Community 35"
Cohesion: 0.04
Nodes (58): adv, again, apiOnly(), c, cat(), catalogue, cats(), dets (+50 more)

### Community 36 - "Community 36"
Cohesion: 0.04
Nodes (6): clock_skew(), Endpoint, Hub, history_point(), passive_source(), request_rate()

### Community 37 - "Community 37"
Cohesion: 0.05
Nodes (59): run_scenarios(), auto(), begin_run(), ev(), experiment_row(), measure_rows(), start_auto(), state() (+51 more)

### Community 38 - "Community 38"
Cohesion: 0.04
Nodes (50): Connection, _add_binding_args(), _corroborated_import(), _load_import(), main(), _pinned_json(), _plan_json(), _print_verify() (+42 more)

### Community 39 - "Community 39"
Cohesion: 0.04
Nodes (35): BookmakerConfigSet, BookmakerEffectiveConfig, _build_freshness(), _check_enabled(), _compute_effective_ceiling(), ConfigError, _deep_merge(), _int() (+27 more)

### Community 40 - "Community 40"
Cohesion: 0.07
Nodes (12): FeedHub, _is_ignored_structure(), _is_offer_topic(), _json_frames(), _market_fixture(), _nonempty(), _plain(), _public_link() (+4 more)

### Community 41 - "Community 41"
Cohesion: 0.05
Nodes (39): _body(), _strip_rows(), _blob(), _books(), _canon_read(), _derived_producer(), _DiskGuardRetry, _econ_blocked() (+31 more)

### Community 42 - "Community 42"
Cohesion: 0.04
Nodes (51): compat(), event_of(), squad_strict_compatible(), SquadClass, team_suffix_marker(), _abbreviated(), _assessment(), CandidateMemo (+43 more)

### Community 43 - "Community 43"
Cohesion: 0.04
Nodes (45): classify(), _closed_reason(), _combo(), _count_interval(), _euro_handicap(), _handicap(), _interval(), _margin_interval() (+37 more)

### Community 44 - "Community 44"
Cohesion: 0.04
Nodes (48): _idt(), run(), test_bcubed(), test_false_merge_rate(), test_pairwise_prf_tiny(), test_pairwise_unsure_excluded(), test_recorder_row_is_evaluator_identity(), test_silver_generator() (+40 more)

### Community 45 - "Community 45"
Cohesion: 0.09
Nodes (66): load_experiment_json(), MatchExperimentStore, _analyze(), _capture_rows(), _detail_cells(), _detail_version(), _fixture(), _live_result() (+58 more)

### Community 46 - "Community 46"
Cohesion: 0.03
Nodes (51): box, elements, home, sent, api, blockedWake, box, changedWake (+43 more)

### Community 47 - "Community 47"
Cohesion: 0.05
Nodes (38): as_selectors(), _attr(), BrowserSelectors, capture_dom(), capture_url(), CaptureGuard, _descendants(), _Dom (+30 more)

### Community 48 - "Community 48"
Cohesion: 0.04
Nodes (61): automationSites(), BUDGETS_SCHEMA, CONFIG_SCHEMA, deepMerge(), DEFAULT_BUDGETS_PATH, HERE, isPlainObject(), loadBookmakerConfig() (+53 more)

### Community 49 - "Community 49"
Cohesion: 0.05
Nodes (32): BudgetLedger, decode_record(), default_scenario(), _Entry, load_spec(), main(), map_capture(), ReplayStore (+24 more)

### Community 50 - "Community 50"
Cohesion: 0.06
Nodes (42): parse_uo_entries(), build_experiment(), _comparison(), _entries(), _pairs(), _rows(), _snapshot(), _socket_event() (+34 more)

### Community 51 - "Community 51"
Cohesion: 0.11
Nodes (43): Clock, _export(), Flow, _golden_detail(), _live_prices(), _market(), _market_ids(), _matches_body() (+35 more)

### Community 52 - "Community 52"
Cohesion: 0.05
Nodes (40): latency_stats(), percentile(), body_bytes(), _first_prematch(), har(), http_for_step(), _inventory(), _live_fixture_ids() (+32 more)

### Community 53 - "Community 53"
Cohesion: 0.07
Nodes (45): _declare(), _event(), _event_at(), _event_bytes(), event_types(), _fields(), _filtered_page(), list_page() (+37 more)

### Community 54 - "Community 54"
Cohesion: 0.04
Nodes (42): book_family(), _ages(), run(), _sb(), _stat(), summary(), _fixture_record(), _batch_out() (+34 more)

### Community 55 - "Community 55"
Cohesion: 0.08
Nodes (46): _cgw(), _Clock, _run(), _gw(), _item(), _ngw(), _nike_item(), _nike_state() (+38 more)

### Community 56 - "Community 56"
Cohesion: 0.09
Nodes (52): catalogue(), Catalogue, detail(), Entry, _ingest(), _nodes(), _obj(), OfferError (+44 more)

### Community 57 - "Community 57"
Cohesion: 0.06
Nodes (31): createVerifyPoller(), DENIAL_CODES, DISC_LIMIT, extIdVal(), fetchExpression(), HORIZON_GOALS, isoMs(), KNOWN_SPORTS (+23 more)

### Community 58 - "Community 58"
Cohesion: 0.12
Nodes (46): _capture_receiver(), FeedReceiver, main(), _body(), _Clock, _detail(), _live(), _measure() (+38 more)

### Community 59 - "Community 59"
Cohesion: 0.05
Nodes (44): _bulk(), _bulk_event(), _cdp(), _clock(), _detail(), _fixture(), _fresh(), _fresh_list() (+36 more)

### Community 60 - "Community 60"
Cohesion: 0.07
Nodes (37): _fixture(), BrowserController, public_url(), settings_for(), run(), test_acknowledged_detach_preserves_local_stop_reason(), test_browser_compare_honors_explicit_independent_reference(), test_browser_pairing_and_explicit_start() (+29 more)

### Community 61 - "Community 61"
Cohesion: 0.09
Nodes (42): blank_member_ref_conflict_blocks(), candidate_names_are_complete_inverse(), conflicting_third_evidence_blocks(), datetime_now(), doubles_partner_identity(), football_club_orientation(), historical_lens_slash(), partial_cohort_only_evidenced_pair() (+34 more)

### Community 62 - "Community 62"
Cohesion: 0.07
Nodes (39): EvidenceRecord, EvidenceSnapshot, _registry_revision(), _ScopeBindings, _age_quotes(), _failed_exact_refresh(), missing(), _fresh_policy() (+31 more)

### Community 63 - "Community 63"
Cohesion: 0.05
Nodes (34): _absent(), _body(), _Clock, _Ext, _feed_live(), _feed_prematch(), _frame(), _fresh() (+26 more)

### Community 64 - "Community 64"
Cohesion: 0.06
Nodes (22): Ages, coverage_fields(), market_time(), MinuteCounts, native_inputs(), number(), pct(), QualityHistory (+14 more)

### Community 65 - "Community 65"
Cohesion: 0.05
Nodes (39): decoded(), _decoded(), _item(), load(), _load(), prematch_fixture(), _probs(), _raw_counts() (+31 more)

### Community 66 - "Community 66"
Cohesion: 0.05
Nodes (49): acceptOddsCapture(), bindGeneration(), createEpisodeClaimer(), cas(), claimEpisode(), forfeitEpisode(), replayRevoke(), resolveConflict() (+41 more)

### Community 67 - "Community 67"
Cohesion: 0.05
Nodes (27): _changes_fixtures(), _check_inspector(), _check_nike_episode(), generation(), site(), targets(), _check_scanner(), Fixtures (+19 more)

### Community 68 - "Community 68"
Cohesion: 0.05
Nodes (37): AdaptiveRate, addSample(), BUCKETS, clamp(), cleanHistory(), number(), quantile(), rateDisabled() (+29 more)

### Community 69 - "Community 69"
Cohesion: 0.05
Nodes (30): build(), NikeAdapter, _b(), _c(), collect_review_evidence(), event_url(), _interval_of(), is_srl_category() (+22 more)

### Community 70 - "Community 70"
Cohesion: 0.11
Nodes (41): CaptureSource, _bulk(), _clock(), _detail(), _envelope(), _evidence(), _fx(), _list() (+33 more)

### Community 71 - "Community 71"
Cohesion: 0.10
Nodes (45): _add_events(), _apply_partial(), _bind(), _build(), _build_incident(), registry(), _build_production(), _build_synthetic() (+37 more)

### Community 72 - "Community 72"
Cohesion: 0.08
Nodes (23): parse_snapshot(), _teams(), _is_int(), LiveReceiver, _Clock, _connected(), _Ext, _fixture() (+15 more)

### Community 73 - "Community 73"
Cohesion: 0.06
Nodes (14): _Aux, _bounded(), _bounded_package(), _fixture_market_expiry(), _generation_fenced(), _host_in(), _keep_traffic(), _lifecycle_report() (+6 more)

### Community 74 - "Community 74"
Cohesion: 0.15
Nodes (58): _analyze(), _cells(), _fixture(), _replace_message(), _result_with(), _row(), run(), _scenario() (+50 more)

### Community 75 - "Community 75"
Cohesion: 0.06
Nodes (27): ArchiveMutationBlocked, _assert_same(), _blocked(), _crash_driver_main(), _ReviewQueue, run(), _setup(), _snap() (+19 more)

### Community 76 - "Community 76"
Cohesion: 0.08
Nodes (47): drift_between(), namespace_class(), namespace_match_id(), parse_frame_event(), parse_lm_body(), _bottleneck_bullets(), _collect(), _collect_live() (+39 more)

### Community 77 - "Community 77"
Cohesion: 0.08
Nodes (36): aggregate_report(), Artifact, cells_of(), _classify(), _clean_path(), comp_cells(), compare_pair(), _competition_nodes() (+28 more)

### Community 78 - "Community 78"
Cohesion: 0.05
Nodes (49): actionableUntilOf(), actionLive(), allocLegFor(), allocNumbers(), arbFiltered(), arbScore(), BOOK_STATE, domQ (+41 more)

### Community 79 - "Community 79"
Cohesion: 0.05
Nodes (21): _ago(), check(), _deliver(), deliver_report(), evaluate(), _load(), _num(), status_report() (+13 more)

### Community 80 - "Community 80"
Cohesion: 0.06
Nodes (21): _event_view(), _ident(), MatchMemo, resolution_view(), _val(), _match_oracle(), _pairs(), run_matchers() (+13 more)

### Community 81 - "Community 81"
Cohesion: 0.05
Nodes (17): register_proxy_routes(), enabled_from_config(), _families(), _interrupt(), main(), _adapter_review_rows(), _num(), OpsMonitor (+9 more)

### Community 82 - "Community 82"
Cohesion: 0.07
Nodes (4): ArbSearch, _err_str(), _im_retryable(), IncorrectMatchJournalError

### Community 83 - "Community 83"
Cohesion: 0.06
Nodes (32): candidate_names(), conflicting_instances(), esport_game(), _esport_game_from_league(), fixture_evidence(), FixtureEvidence, header_instances(), trusted_anchors() (+24 more)

### Community 84 - "Community 84"
Cohesion: 0.10
Nodes (41): aggregate(), baseline_cases(), evaluate_baseline(), evaluate_case(), evaluate_holdout(), _exact(), _fmt(), _gap() (+33 more)

### Community 85 - "Community 85"
Cohesion: 0.07
Nodes (6): ArchiveLockError, ArchiveWriter, _canonical(), _connect(), _Malformed, test_pending_uncertainty_when_con_drops_after_ack()

### Community 86 - "Community 86"
Cohesion: 0.09
Nodes (33): load(), raises_value_error(), test_ambiguous_addresses_never_choose_an_occurrence(), test_control_frame_does_not_touch_rows(), test_delete_of_absent_subtree_keeps_rows_and_time(), test_deleting_column_group_removes_its_offers(), test_gap_requires_new_snapshot_of_each_scope(), test_insert_and_recursive_delete() (+25 more)

### Community 87 - "Community 87"
Cohesion: 0.08
Nodes (21): cohort(), load(), main(), quant(), Row, simulate(), groups(), hot() (+13 more)

### Community 88 - "Community 88"
Cohesion: 0.09
Nodes (24): _decode(), group_key(), begin_quiesce(), _close_instance(), decided(), detected(), drain_history(), quiesce_and_drain() (+16 more)

### Community 89 - "Community 89"
Cohesion: 0.07
Nodes (16): run(), _Automat, Gateway, _source_summary(), _traffic_view(), _collector_cycle(), _complete_verify(), test_central_enablement_owns_plan() (+8 more)

### Community 90 - "Community 90"
Cohesion: 0.06
Nodes (19): _clean_restart(), _Compare, _counting_run_once(), _make_arb(), run(), _snapshot(), test_revalidation_write_failure_claims_current_worker_before_start(), test_snapshot_exception_after_run_replacement() (+11 more)

### Community 91 - "Community 91"
Cohesion: 0.09
Nodes (40): build_report(), load_record(), load_series(), main(), ReportError, _control(), _fallback_counts(), _fixture() (+32 more)

### Community 92 - "Community 92"
Cohesion: 0.10
Nodes (31): _body_mentions(), _bounded_errors(), canonical_market(), canonical_outcome(), _captured_keys(), _clean(), clean_text(), _error() (+23 more)

### Community 93 - "Community 93"
Cohesion: 0.17
Nodes (33): _list_opps(), _number(), PrematchFeed, _deep(), _load(), _market(), _match(), _native_offer_counts() (+25 more)

### Community 94 - "Community 94"
Cohesion: 0.11
Nodes (28): _bundle_checks(), _compare_market(), _compare_outcome(), _Context, _display_only(), _fixture_checks(), _json_text(), _limit() (+20 more)

### Community 95 - "Community 95"
Cohesion: 0.07
Nodes (19): _assess_class(), BoundedSet, Comparison, explain_pair(), explain_sig(), _headers(), independent(), invalidation_kind() (+11 more)

### Community 96 - "Community 96"
Cohesion: 0.06
Nodes (21): CT_F, DETAIL_TYPES, detailReq(), DOXX_HOME, DOXX_ORIGIN, DoxxCollector, fetchExpression(), listReq() (+13 more)

### Community 97 - "Community 97"
Cohesion: 0.05
Nodes (17): store_stats(), _open_review(), _pair_ids(), _review_source(), store_close(), _store_cycle(), store_open(), _store_record() (+9 more)

### Community 98 - "Community 98"
Cohesion: 0.08
Nodes (25): classify(), classify_verdict(), fixture(), mapped(), _half_step(), _handicap_labels(), _labels(), _latest() (+17 more)

### Community 99 - "Community 99"
Cohesion: 0.08
Nodes (8): _connect(), History, _ev(), test_history(), test_history_queue_cap_with_flush_in_flight(), fail(), fill(), test_history_storage()

### Community 100 - "Community 100"
Cohesion: 0.09
Nodes (6): _body(), CaptureSource, _date_window(), _int(), _page(), _scope()

### Community 101 - "Community 101"
Cohesion: 0.07
Nodes (22): check_support(), _client_report(), _cpu_sec(), engine_kwargs(), _frac(), http_kwargs(), _mean(), _pct() (+14 more)

### Community 102 - "Community 102"
Cohesion: 0.12
Nodes (23): _fingerprint(), _sig(), _blob(), _Clock, _db(), _insert_episode(), _insert_opps(), _pre_migration_db() (+15 more)

### Community 103 - "Community 103"
Cohesion: 0.08
Nodes (16): MockData, MockHTTP, MockWS, _har_clock(), _http(), _IdleEngine, live(), main() (+8 more)

### Community 104 - "Community 104"
Cohesion: 0.08
Nodes (12): _build_index(), _duplicate_index_conflicts(), _f(), _i(), _id_key(), identity_of(), _s(), StructureManifest (+4 more)

### Community 105 - "Community 105"
Cohesion: 0.11
Nodes (26): _assert_same_fixture(), _cell(), _collect_all(), _drop_tables(), _envelope(), _feed_detail(), _half_cells(), run() (+18 more)

### Community 106 - "Community 106"
Cohesion: 0.07
Nodes (15): _OfflineGuard, replay_one(), _serve(), test_profiles_file(), test_scanner_view_and_consistency(), consistency(), default_state(), make_profile() (+7 more)

### Community 107 - "Community 107"
Cohesion: 0.12
Nodes (31): render_experiment_report(), _atomic_write(), _availability(), _display(), _esc(), _escaped_list(), _lmjpid_report_html(), render_report_html() (+23 more)

### Community 108 - "Community 108"
Cohesion: 0.08
Nodes (14): _absent_cell(), _detail_completeness(), _detail_evidence(), _evidence(), _grid(), _is_srl(), _meta(), _newer() (+6 more)

### Community 109 - "Community 109"
Cohesion: 0.07
Nodes (17): _stomp_frames(), ws_capacity(), _ErrorWS, _FakeWS, _sub_count_ok(), test_probe_ws_capacity(), factory(), factory_error() (+9 more)

### Community 110 - "Community 110"
Cohesion: 0.12
Nodes (11): age(), apply(), chrome_limit(), _chrome_tipsport(), clean_quotes(), mid(), plan(), stats() (+3 more)

### Community 111 - "Community 111"
Cohesion: 0.07
Nodes (24): _deeply_nested_payload(), _module_instance(), restore(), run(), _sb(), test_atexit_close_waits_for_producer(), produce(), test_atexit_hidden_refusal_force_close_subprocess() (+16 more)

### Community 112 - "Community 112"
Cohesion: 0.18
Nodes (36): compare_snapshot(), bundle(), fixture_dict(), fixture_record(), jsonable(), load_raw(), market_with_line(), of_type() (+28 more)

### Community 114 - "Community 114"
Cohesion: 0.07
Nodes (22): API, detailPath(), fetchExpression(), FORTUNA_HOME, FORTUNA_ORIGIN, FortunaCollector, KEEP, keep() (+14 more)

### Community 115 - "Community 115"
Cohesion: 0.08
Nodes (22): ResourceLedger, chrome, GZ, JSON_BODY, portFile, proc, profile, PW (+14 more)

### Community 116 - "Community 116"
Cohesion: 0.08
Nodes (19): _finish(), test_settlement_warning_path_not_invented(), exceeds(), enforced_scopes(), _family_by_label(), _fams_from_legs(), market_families(), market_family() (+11 more)

### Community 117 - "Community 117"
Cohesion: 0.09
Nodes (13): _publish(), ExportFeed, Publisher, SinkError, _Stream, _Dashboard, _head(), _Lossy (+5 more)

### Community 118 - "Community 118"
Cohesion: 0.13
Nodes (12): apply_proxy_to_session(), _atomic_write_json(), ProxyConfigError, ProxyConfigStore, redact_proxy_text(), resolve_proxy_for_bookmaker(), _resolve_secret(), ResolvedProxy (+4 more)

### Community 119 - "Community 119"
Cohesion: 0.09
Nodes (10): _evidence_items(), _json_compact(), register_review_routes(), _post_ingest_evidence(), ReviewQueue, _row_labels(), submit_adapter_review_evidence(), _sync_one() (+2 more)

### Community 120 - "Community 120"
Cohesion: 0.10
Nodes (14): _paced(), _Resp, _Seq, test_http_access_fails_closed_without_stop_marker(), test_http_adaptive_brake_persists_per_source_and_lane(), test_http_adaptive_default_envelope(), test_http_adaptive_growth_is_bounded_and_demand_aware(), make() (+6 more)

### Community 121 - "Community 121"
Cohesion: 0.10
Nodes (23): build_status(), _clean_events(), _clean_processes(), _clean_sizes(), collect_once(), load_history(), _num_or_none(), parse_systemctl_show() (+15 more)

### Community 122 - "Community 122"
Cohesion: 0.10
Nodes (20): _collected(), forget(), measure(), _stats(), candidate_index_keys(), SourceView, run(), Snapshot (+12 more)

### Community 123 - "Community 123"
Cohesion: 0.10
Nodes (34): goPage(), buildGroupHead(), buildMarks(), bundleSigFor(), clientDiff(), compareRows(), emptyMarks(), fillSelect() (+26 more)

### Community 124 - "Community 124"
Cohesion: 0.10
Nodes (39): api(), backToLive(), buildWorkspace(), closeStream(), evHistory(), familyText(), feedFilterChanged(), feedPass() (+31 more)

### Community 125 - "Community 125"
Cohesion: 0.08
Nodes (21): alloc(), APP_JS, arbState(), boot(), deferred(), documentMock, El, HeadEl (+13 more)

### Community 126 - "Community 126"
Cohesion: 0.07
Nodes (21): APP_JS, arbScroller, arbState(), boot(), deferred(), documentMock, El, grp() (+13 more)

### Community 127 - "Community 127"
Cohesion: 0.06
Nodes (34): ah, ahDocument(), ahFirst, ahNames, ahPrevious, altered, ambiguous, badSplit (+26 more)

### Community 128 - "Community 128"
Cohesion: 0.13
Nodes (16): HubExport, _feed(), _golden_hub(), _live_fixture(), _Reply, test_closed_export_gate_makes_source_unusable(), test_collector_restart_resnapshots_without_duplicates(), test_coverage_reports_pending_detail_and_navigation_queue() (+8 more)

### Community 129 - "Community 129"
Cohesion: 0.08
Nodes (20): _ev(), _snapshot(), test_anchor_distinct_namespaces_never_join(), test_anchor_does_not_mutate_inputs(), test_anchor_duplicate_ref_one_book(), test_anchor_foreign_namespace_pair_stays_separate(), test_anchor_join(), test_anchor_live_window_only_with_real_start() (+12 more)

### Community 130 - "Community 130"
Cohesion: 0.08
Nodes (20): _full_rows(), _page(), _page_rows(), prematch_fixture(), _scanner(), test_duplicate_market_instances_merge_across_groups(), test_fixture_identity_is_native_and_lossless(), test_mapping_is_equivalent_to_the_legacy_oracle() (+12 more)

### Community 131 - "Community 131"
Cohesion: 0.07
Nodes (4): ArbHistory, run(), scenario(), test_power_contract()

### Community 132 - "Community 132"
Cohesion: 0.07
Nodes (28): createQueue(), deliver(), flush(), ack, collector, d, detail, plan (+20 more)

### Community 133 - "Community 133"
Cohesion: 0.10
Nodes (17): _Entry, classify(), effective_max_age(), event_url(), ext_id(), fixture_header(), fixture_markets(), _inst_shape() (+9 more)

### Community 134 - "Community 134"
Cohesion: 0.11
Nodes (8): IncorrectMatchJournal, _startup_archive_replay(), test_held_drain_prioritizes_unarchived_over_review_only(), test_tick_never_waits_behind_inflight_manual_review(), test_startup_helper_ordering_real_files(), replay_if_admitted(), test_startup_marker_and_post_gate_ordinary_in_ram_before_journal(), test_startup_probe_review_only_no_redrain()

### Community 135 - "Community 135"
Cohesion: 0.10
Nodes (16): arbitrage_stats(), bench_replay(), bench_scenario(), cache_stats(), _clear_caches(), _event(), gen_workload(), latency_test() (+8 more)

### Community 136 - "Community 136"
Cohesion: 0.08
Nodes (13): build(), _info_url(), useful_overview_types(), FortunaHTTP, FixtureView, test_boost_bounded_share_of_capacity(), test_detail_validity_fixed_at_confirmation(), run() (+5 more)

### Community 137 - "Community 137"
Cohesion: 0.08
Nodes (18): curated_gold(), _disjoint(), _gated(), decide(), group_hyp(), hyp_share(), hyp(), live_gate() (+10 more)

### Community 138 - "Community 138"
Cohesion: 0.11
Nodes (20): _bounded(), _compose(), _cpu(), _int(), _label(), _loadavg(), _local(), read() (+12 more)

### Community 139 - "Community 139"
Cohesion: 0.10
Nodes (16): classify(), live(), market(), _markets(), _norm(), prematch(), _ref(), selection() (+8 more)

### Community 140 - "Community 140"
Cohesion: 0.10
Nodes (14): envelope_problems(), Fleet, work(), Instance, StreamInfo, _gunzip(), make_ingest_server(), _auth() (+6 more)

### Community 141 - "Community 141"
Cohesion: 0.11
Nodes (19): load_source_budgets(), SourceAuthorization, build(), test_build_from_config(), test_build_live_proxy_fail_closed(), _central_config(), _central_file(), _FakeResponse (+11 more)

### Community 142 - "Community 142"
Cohesion: 0.08
Nodes (14): _current(), _perform(), _refresh_req(), roundtrip(), _call(), test_nike_verify_result_fencing(), _call(), _run() (+6 more)

### Community 143 - "Community 143"
Cohesion: 0.09
Nodes (6): issue(), validate_config(), ValidationRunner, finish(), RecordedOnlineSource, run()

### Community 144 - "Community 144"
Cohesion: 0.18
Nodes (26): _assert_no_secrets(), activate(), alerts(), capture_alerts(), cell_odd(), cell_path(), click_button(), detail_snapshot_value() (+18 more)

### Community 145 - "Community 145"
Cohesion: 0.09
Nodes (14): _deep_size(), fortuna(), _fortuna_case(), _fortuna_stop(), main(), _median(), _native_fixture(), _select_checkout() (+6 more)

### Community 146 - "Community 146"
Cohesion: 0.14
Nodes (31): api(), applyBrowserResponse(), browserActive(), browserConnected(), browserInputs(), browserNote(), browserPhase(), browserSettingsFromInputs() (+23 more)

### Community 147 - "Community 147"
Cohesion: 0.11
Nodes (19): coverage_scope(), _clear_scopes(), compact(), _Everything, _groups(), _iso(), _load(), main() (+11 more)

### Community 148 - "Community 148"
Cohesion: 0.15
Nodes (32): agoEl(), counter(), esc(), evRow(), feRow(), fmtDate(), fmtFull(), fmtVal() (+24 more)

### Community 149 - "Community 149"
Cohesion: 0.11
Nodes (9): HistorySink, test_storage_errors(), test_close_nonforced_fails_closed_on_quarantine_loss_and_failed_recovery(), test_close_retained_ram_is_explicit_known_loss(), test_drain_failed_attempt_never_bequeaths_success_and_write_invalidates(), test_drain_proven_after_producers_join_and_reopen(), test_drain_unknown_history_and_forced_close_fail_closed(), test_drain_waits_for_concurrent_producer_and_rechecks() (+1 more)

### Community 150 - "Community 150"
Cohesion: 0.12
Nodes (6): run(), test_c6_adaptive_rate_vectors(), AdaptiveRate, _clamp(), test_growth_to_hard_cap_is_bounded(), test_independent_controllers_and_persisted_learning()

### Community 151 - "Community 151"
Cohesion: 0.09
Nodes (14): collect_review_evidence(), _body(), _fixture_from_detail(), test_binary_lines_only_half_step(), test_collect_review_evidence_groups_and_documents(), test_detail_pipeline_classifies_committed_match(), test_lined_rules_match_snapshot_cells(), test_mapping_carries_native_evidence_into_contract() (+6 more)

### Community 152 - "Community 152"
Cohesion: 0.11
Nodes (5): _Fx, _Resp, SimClock, SimSession, World

### Community 153 - "Community 153"
Cohesion: 0.12
Nodes (9): _DiagOverlapGroup, _end_kind_for_cause(), _exact_leg_sets(), Lane, _limit(), _leg_key(), _now_from_clock(), _num() (+1 more)

### Community 154 - "Community 154"
Cohesion: 0.09
Nodes (15): _Clock, _fx(), run(), _snap(), _start_export(), do_GET(), do_POST(), _send() (+7 more)

### Community 155 - "Community 155"
Cohesion: 0.12
Nodes (18): compact(), _key(), _map(), market_of(), _need(), _num(), parse(), safe_body() (+10 more)

### Community 156 - "Community 156"
Cohesion: 0.12
Nodes (30): asianTabExpression(), CATALOG_URL, CATALOGS, deniedNow(), detailRoute(), digits(), football(), G_MARKET (+22 more)

### Community 157 - "Community 157"
Cohesion: 0.11
Nodes (6): main(), replay(), Receiver, _scrub_frame(), _scrub_stomp(), _time()

### Community 158 - "Community 158"
Cohesion: 0.08
Nodes (4): _is_market_endpoint(), _is_structure_endpoint(), OnlineBudget, OnlineLimiter

### Community 159 - "Community 159"
Cohesion: 0.12
Nodes (14): _end_kind(), _Clock, _db(), _Flaky, _raw(), _rec(), run(), test_clear_rolls_back_on_non_sqlite() (+6 more)

### Community 160 - "Community 160"
Cohesion: 0.10
Nodes (15): counters(), _delta(), _metrics(), native(), _num(), observe(), emit(), _split() (+7 more)

### Community 161 - "Community 161"
Cohesion: 0.15
Nodes (10): pump(), _producers(), _digest(), ProducersFile, _validate(), test_producers_file(), Complement, _export() (+2 more)

### Community 162 - "Community 162"
Cohesion: 0.23
Nodes (23): _batch(), _episodes(), _pending_batches(), _quarantine_rows(), _row(), _seed(), test_current_run_recovery_closes_old_after_replay(), test_deeply_nested_pending_quarantined_and_queue_continues_across_restart() (+15 more)

### Community 163 - "Community 163"
Cohesion: 0.12
Nodes (8): Dataset, _fixtures_base(), fmt_odds(), _load_json(), load_template_bodies(), missing_templates(), _percentiles(), _pick()

### Community 164 - "Community 164"
Cohesion: 0.09
Nodes (9): _event_start_ts(), OverlapProducer, _parse_member(), register_overlap_route(), sse(), events(), test_inspector_startup_review_js_and_v28_upgrade(), test_1_end_to_end_revalidation_and_settlement_and_high_roi() (+1 more)

### Community 165 - "Community 165"
Cohesion: 0.16
Nodes (14): compact(), safe_body(), Decode, detail(), event(), ext_resp(), f32(), ld() (+6 more)

### Community 166 - "Community 166"
Cohesion: 0.07
Nodes (21): bg, Blob, blocked, blockedOne, blockedTwo, chrome, collector(), CompressionStream (+13 more)

### Community 167 - "Community 167"
Cohesion: 0.10
Nodes (16): _feed(), items(), _raw(), recorded(), test_competition_id_is_scoped_tournament_id_not_slug_path(), test_complete_pass_authoritative_removal(), test_detail_is_additive_never_removes_siblings(), test_fixturecount_mismatch_blocks_removal() (+8 more)

### Community 168 - "Community 168"
Cohesion: 0.11
Nodes (5): body_hint(), _head_bytes(), _request_bytes(), _where(), headers()

### Community 169 - "Community 169"
Cohesion: 0.10
Nodes (4): _content_hash(), IdentityRecorder, scan_for_secrets(), zip_bytes()

### Community 170 - "Community 170"
Cohesion: 0.17
Nodes (14): _diag_hub(), _guard(), _pair(), run(), _Sampler, _strip(), test_compare_api(), test_different_profiles_explained() (+6 more)

### Community 171 - "Community 171"
Cohesion: 0.12
Nodes (28): ago(), fmtT(), loadQuality(), loadQualityHistory(), memCardHtml(), memNumText(), opsNum(), qAny() (+20 more)

### Community 172 - "Community 172"
Cohesion: 0.16
Nodes (16): _keys(), _mkt(), _oddspapi(), _ps_raw(), run(), _sel(), test_book_live(), test_oddspapi() (+8 more)

### Community 173 - "Community 173"
Cohesion: 0.07
Nodes (17): bg, Blob, captures, chrome, CompressionStream, contentListeners, contentWindow, first (+9 more)

### Community 176 - "Community 176"
Cohesion: 0.13
Nodes (25): accounting(), ARCHIVE, arg(), buildIndex(), buildPlan(), bump(), countBySport(), HERE (+17 more)

### Community 178 - "Community 178"
Cohesion: 0.11
Nodes (16): _fixtures(), _item(), test_competition_id_is_none_without_tournament_id(), test_conflicting_duplicate_prices_are_not_evidence(), test_missing_native_id_row_is_dropped_and_counted(), test_native_http_date_kickoff(), test_non_numeric_ext_ids_keep_the_page(), test_outright_is_collected_but_never_eligible_for_match_arbitrage() (+8 more)

### Community 179 - "Community 179"
Cohesion: 0.14
Nodes (15): market_review_evidence(), _probe(), probe_fixture(), probe_fixtures(), run(), test_ambiguous_variants_fail_closed(), cls(), test_market_review_evidence_shape() (+7 more)

### Community 180 - "Community 180"
Cohesion: 0.15
Nodes (26): buildMarket(), changeLabel(), esc(), flatten(), fmtOdds(), issueBuckets(), kv(), marketBody() (+18 more)

### Community 182 - "Community 182"
Cohesion: 0.14
Nodes (12): bench_same_instance(), _Clock, _rec(), run(), _seed(), test_memory_isolation_unchanged(), test_page_statement_budget(), test_payload_not_decoded_under_writer_lock() (+4 more)

### Community 183 - "Community 183"
Cohesion: 0.14
Nodes (5): ApiError, decode_with_size(), TiposClient, broken(), probe_fails()

### Community 184 - "Community 184"
Cohesion: 0.08
Nodes (12): _claim_module(), _fake_module(), __init__(), status(), _nike_module(), test_denial_during_plan_build_applies_to_same_response(), test_ingest_during_plan_build_refreshes_plan(), plan_b() (+4 more)

### Community 185 - "Community 185"
Cohesion: 0.16
Nodes (25): applyPollInterval(), bindEvents(), boot(), browserKeyOfInput(), browserPairStatus(), browserPairStatusText(), copyBrowserToken(), copyText() (+17 more)

### Community 186 - "Community 186"
Cohesion: 0.13
Nodes (13): test_inspector_route_registry(), make_server(), do_GET(), do_POST(), _event(), _host_ok(), _json(), _reply_plugin() (+5 more)

### Community 187 - "Community 187"
Cohesion: 0.11
Nodes (10): stamps_for(), Check, Input, Phase, _review_proposals(), current_rss_mb(), labels(), stamp() (+2 more)

### Community 188 - "Community 188"
Cohesion: 0.13
Nodes (10): audit(), gaps(), quantiles(), run(), available(), game_ids(), _message(), _varint() (+2 more)

### Community 189 - "Community 189"
Cohesion: 0.13
Nodes (11): _check_xml_safe(), _col_index(), _col_letter(), escape_spreadsheet_cell(), export_proposals_xlsx(), _local_tag(), parse_proposals_xlsx(), _read_zip_safe() (+3 more)

### Community 190 - "Community 190"
Cohesion: 0.17
Nodes (19): state_sizes(), _cgroup(), _explicit(), _pid(), _proc(), _props(), _rows_by_pid(), run() (+11 more)

### Community 191 - "Community 191"
Cohesion: 0.18
Nodes (5): _counter(), _integer(), _Source, _test_entry(), _timestamp()

### Community 192 - "Community 192"
Cohesion: 0.19
Nodes (12): _command(), _file(), _guard(), Host, main(), _object(), _operator(), _restriction() (+4 more)

### Community 193 - "Community 193"
Cohesion: 0.13
Nodes (11): prematch_priority(), test_fallback_promotes_and_detail_only_confirmation_drives_queue_order(), sample_overlap_snapshot(), run(), _snap(), _syno_fixture(), test_book_entries_carry_multiplier_and_start(), test_consumer_epoch_absent_legacy_behaviour() (+3 more)

### Community 194 - "Community 194"
Cohesion: 0.20
Nodes (21): BW, BW_GW_STATE, BW_METRICS, BW_RANGES, BW_STATE, bwB(), bwBars(), bwBookState() (+13 more)

### Community 195 - "Community 195"
Cohesion: 0.19
Nodes (12): _Hub, _lane_with(), _reval(), _row(), run(), test_actionable_api_matrix(), test_actionable_until_contract(), test_live_expired_identity_quote_hides_all_stakes() (+4 more)

### Community 197 - "Community 197"
Cohesion: 0.12
Nodes (10): build_parser(), compare_command(), main(), _measure_templates(), model_command(), run_command(), selftest_command(), _write_json() (+2 more)

### Community 198 - "Community 198"
Cohesion: 0.16
Nodes (13): HubExport, _age(), _fmt_age(), _fmt_time(), make_server(), do_GET(), do_POST(), _experiment_get() (+5 more)

### Community 199 - "Community 199"
Cohesion: 0.16
Nodes (3): h01(), _split_sizes(), Truth

### Community 200 - "Community 200"
Cohesion: 0.15
Nodes (4): _classify_bookmaker(), OutageMonitor, test_5_outage_notifications_threshold_dedup_access_stop_and_recovery(), stream()

### Community 201 - "Community 201"
Cohesion: 0.18
Nodes (22): histAboveBoundary(), histAdoptPage(), histFiltersKey(), histKeyOf(), histQuery(), histRenderSoon(), histRestoreScroll(), histScrollAnchor() (+14 more)

### Community 202 - "Community 202"
Cohesion: 0.24
Nodes (8): parse_synottip(), parse_tipos(), parse(), _teams(), cap(), game(), Parse, prices()

### Community 203 - "Community 203"
Cohesion: 0.10
Nodes (20): base_branch, components, conflicts, current_symlink, generated_at, host, in_place_patches_2026-12-10_2006, 352fcb08d35c/scanner (+12 more)

### Community 204 - "Community 204"
Cohesion: 0.20
Nodes (3): HubSource, _merge(), _View

### Community 205 - "Community 205"
Cohesion: 0.17
Nodes (3): CaptureSource, _ts(), is_srl()

### Community 206 - "Community 206"
Cohesion: 0.24
Nodes (21): ago(), agoCell(), agoText(), browserIssueClass(), browserIssueNode(), buildMatchRow(), connInfo(), fmtTs() (+13 more)

### Community 207 - "Community 207"
Cohesion: 0.14
Nodes (11): _entry(), _lineage(), run(), _store(), test_corroboration(), bindings(), command(), resolve() (+3 more)

### Community 208 - "Community 208"
Cohesion: 0.23
Nodes (6): parse_fortuna(), PulseScoreEventDetail, DoxxbetTests, event(), FortunaTests, market()

### Community 209 - "Community 209"
Cohesion: 0.13
Nodes (10): _captured_logs(), test_close_drains_when_possible(), test_close_retry_after_dropped_queue(), test_disk_reserve_blocks_direct_write_through_spool_without_side_effects(), test_disk_reserve_existing_pending_replays_in_order_on_recovery(), test_disk_reserve_high_spool_not_created_and_batch_counted(), test_dual_failure_logs_critical_without_raising(), test_dual_failure_reserve_counts_and_no_raise() (+2 more)

### Community 210 - "Community 210"
Cohesion: 0.14
Nodes (5): Actions, Host, run(), test_cold_automat_with_other_sites(), test_scoped_restrictions()

### Community 211 - "Community 211"
Cohesion: 0.22
Nodes (14): _cg_rel(), _cgroup_dir(), _cgroup_paths(), _comm(), _contained(), _db_size(), list_units(), _pid_matches() (+6 more)

### Community 212 - "Community 212"
Cohesion: 0.19
Nodes (15): chrome_totals(), collect_procs(), parse_ps(), receiver_totals(), _procs(), run(), _status(), _test_accel() (+7 more)

### Community 213 - "Community 213"
Cohesion: 0.16
Nodes (11): make_server(), do_GET(), do_OPTIONS(), do_POST(), _host_ok(), _origin_ok(), _send(), setup() (+3 more)

### Community 214 - "Community 214"
Cohesion: 0.21
Nodes (5): _cpu_sec(), _fixture_ids(), _Handler, _market_types(), _rss_mb()

### Community 215 - "Community 215"
Cohesion: 0.26
Nodes (10): _add(), apply_patch(), _get(), _index(), _parent(), parse_pointer(), PatchError, _remove() (+2 more)

### Community 216 - "Community 216"
Cohesion: 0.12
Nodes (14): bet365Origin(), listRoute(), STANDALONE_MARKETS, asked, d, deniedV, evaluate(), first (+6 more)

### Community 217 - "Community 217"
Cohesion: 0.22
Nodes (19): keyed(), lastRunText(), latestRunFor(), loadResults(), onRunFinished(), refreshActiveRun(), renderActiveRun(), renderAll() (+11 more)

### Community 218 - "Community 218"
Cohesion: 0.15
Nodes (11): allowed(), allowed(), _publication_guard(), allowed(), anomalies(), _publish_anomaly(), _refresh_key(), _refresh_proven() (+3 more)

### Community 219 - "Community 219"
Cohesion: 0.13
Nodes (11): call_adapter_refresh(), RefreshCoordinator, _refresh_coordinator(), refresh_local(), _current(), _perform(), _get_current(), _perform() (+3 more)

### Community 220 - "Community 220"
Cohesion: 0.24
Nodes (12): adaptive(), _adjustment(), _age(), _at(), _browser(), collect(), freshness(), _int() (+4 more)

### Community 221 - "Community 221"
Cohesion: 0.28
Nodes (16): _append_once(), _collect_offer_tab(), _coverage_sort_key(), _int(), _match_meta(), _offer_absent_cell(), _offer_selection(), _opt_int() (+8 more)

### Community 222 - "Community 222"
Cohesion: 0.12
Nodes (13): awakeTabs, bet365Runner, checkSelfUpdate(), flush(), loadWanted(), OWN_FILES, queue, runnerRestored (+5 more)

### Community 224 - "Community 224"
Cohesion: 0.20
Nodes (18): asList(), catalogCounts(), catalogNodeHtml(), catalogTree(), fmtNodeCounts(), idNamePairs(), walkSport(), matches() (+10 more)

### Community 226 - "Community 226"
Cohesion: 0.16
Nodes (18): imBodyFor(), imDedupeTokens(), imLabelFor(), imOppFor(), imPending(), imPendingBanner(), imPendingLoad(), imPendingRemove() (+10 more)

### Community 228 - "Community 228"
Cohesion: 0.15
Nodes (10): _Client, make_server(), do_GET(), do_POST(), _json(), _list_page(), _page(), _websocket() (+2 more)

### Community 229 - "Community 229"
Cohesion: 0.16
Nodes (6): Window, denied(), http(), Refusal, run(), Stub

### Community 230 - "Community 230"
Cohesion: 0.15
Nodes (7): Mock, _body(), do_GET(), _websocket(), page_html(), ws_frame(), WsConn

### Community 231 - "Community 231"
Cohesion: 0.17
Nodes (14): publish(), test_synottip_refresh_via_active_queue(), fresh_go(), publish(), stale_go(), started_go(), suspended_mkt_go(), suspended_sel_go() (+6 more)

### Community 232 - "Community 232"
Cohesion: 0.12
Nodes (3): test_http_traffic_counts_socket_bytes(), handle_one_request(), setup()

### Community 233 - "Community 233"
Cohesion: 0.17
Nodes (3): test_c5_worker_pool_and_out_of_order_merge(), PacedWorkerPool, _QueuedJob

### Community 234 - "Community 234"
Cohesion: 0.19
Nodes (8): approved_state(), compute_growth(), guard_info(), parse_guard_journal(), read_guard_journal(), _rss_series(), _timestamp(), test_guard_journal_and_approval()

### Community 236 - "Community 236"
Cohesion: 0.14
Nodes (6): _Resp, _SlowFake, get(), __init__(), get(), __init__()

### Community 237 - "Community 237"
Cohesion: 0.27
Nodes (16): applyModeBadge(), browserSelected(), budgetText(), buildRunBody(), buildTestCard(), capMatches(), cfgFor(), clampInt() (+8 more)

### Community 239 - "Community 239"
Cohesion: 0.14
Nodes (6): test_drain_fails_closed_on_locked_db_and_unknown_spool(), test_health_and_module_admission(), test_health_spool_absent_vs_unknown(), test_last_error_cleared_after_drain(), test_malformed_volatile_head_preserved_without_blocking_admission(), test_volatile_bytes_measured_not_capped()

### Community 240 - "Community 240"
Cohesion: 0.16
Nodes (4): bcTime(), freshPlan(), numId(), StandalonePlanner

### Community 241 - "Community 241"
Cohesion: 0.23
Nodes (6): _book(), _both_online(), check(), Fleet, main(), _server()

### Community 242 - "Community 242"
Cohesion: 0.29
Nodes (11): make_server(), _automat(), _body(), _collector(), do_GET(), do_POST(), ok(), _send() (+3 more)

### Community 244 - "Community 244"
Cohesion: 0.14
Nodes (9): _load(), _rebase(), prematch_phase(), walk(), test_ambiguous_phase_is_not_open_but_still_collected(), test_archive_group_all_covers_tables_with_real_boxes_and_cells(), test_archive_prematch_truth_is_ambiguous_inlive_true(), walk() (+1 more)

### Community 245 - "Community 245"
Cohesion: 0.21
Nodes (9): run(), api(), collector_id(), collector_sockets_ready(), exported_batches(), tab_sockets(), wait_state(), wire_batch() (+1 more)

### Community 247 - "Community 247"
Cohesion: 0.22
Nodes (6): doxx_link(), event_link(), parse_doxxbet(), parse_ps_sk(), _team_total_sel(), PulseScore

### Community 248 - "Community 248"
Cohesion: 0.19
Nodes (5): fetch_status(), _fmt_speed(), Monitor, read_processes(), _test_write_sample_jsonl()

### Community 249 - "Community 249"
Cohesion: 0.29
Nodes (12): blockedPage(), capture(), enabled(), listId(), read(), remember(), totalsTable(), readLines() (+4 more)

### Community 250 - "Community 250"
Cohesion: 0.15
Nodes (12): action, default_popup, default_title, background, service_worker, content_scripts, description, host_permissions (+4 more)

### Community 251 - "Community 251"
Cohesion: 0.32
Nodes (7): _int(), _meta(), _opt_int(), _opt_str(), parse_detail(), _team(), _text()

### Community 252 - "Community 252"
Cohesion: 0.29
Nodes (10): _all(), _body(), _check(), _entries(), extract(), _first(), main(), _path() (+2 more)

### Community 254 - "Community 254"
Cohesion: 0.27
Nodes (5): nike_link(), parse_nike(), ev(), mk(), NikeTests

### Community 255 - "Community 255"
Cohesion: 0.29
Nodes (7): accel(), _get(), _int(), _is_number(), _num(), sample_from_status(), session_int()

### Community 256 - "Community 256"
Cohesion: 0.24
Nodes (4): ev, fakeSession(), timer(), TransportTimer

### Community 257 - "Community 257"
Cohesion: 0.18
Nodes (3): _content(), _phase(), _start_ts()

### Community 258 - "Community 258"
Cohesion: 0.27
Nodes (12): collHtml(), loadCollection(), loadOps(), opsActionLabel(), opsAllowed(), opsConfirmHtml(), opsPost(), opsStaleText() (+4 more)

### Community 259 - "Community 259"
Cohesion: 0.20
Nodes (12): evOrder(), evPass(), fillSportFilter(), loadTree(), markSelected(), norm(), qPhase(), qRateFor() (+4 more)

### Community 260 - "Community 260"
Cohesion: 0.30
Nodes (3): same_event(), ev(), PairTests

### Community 261 - "Community 261"
Cohesion: 0.24
Nodes (7): _category(), decode(), _event(), _fields(), _game(), _s(), wanted()

### Community 262 - "Community 262"
Cohesion: 0.40
Nodes (8): details(), fetchDetail(), fillLoop(), hotLoop(), pool(), roundDoxx(), roundFortuna(), roundNike()

### Community 263 - "Community 263"
Cohesion: 0.25
Nodes (11): browserRateRow(), compareRuns(), fmtBytes(), fmtFraction(), fmtMetricCardValue(), fmtMetricValue(), fmtPct(), fmtSec() (+3 more)

### Community 264 - "Community 264"
Cohesion: 0.27
Nodes (3): test_polymarket(), leg(), Polymarket

### Community 265 - "Community 265"
Cohesion: 0.27
Nodes (4): AgeTeams, ev(), OtherMarkers, rel()

### Community 269 - "Community 269"
Cohesion: 0.29
Nodes (3): _clean_history(), _number(), RateStore

### Community 270 - "Community 270"
Cohesion: 0.22
Nodes (5): make_server(), do_GET(), _send(), recorded_bet365_move(), replay()

### Community 271 - "Community 271"
Cohesion: 0.27
Nodes (3): markets_of(), _named(), Markets

### Community 272 - "Community 272"
Cohesion: 0.40
Nodes (6): LMStream, frame(), _result(), run(), _test_control_capture_keeps_earlier_measurement_receipts(), _test_native_lm_versioned_patch()

### Community 274 - "Community 274"
Cohesion: 0.39
Nodes (6): _bucket(), _end_reason(), episodes(), load(), report(), _table()

### Community 276 - "Community 276"
Cohesion: 0.46
Nodes (3): _recv_exact(), ws_read(), ws_send()

### Community 279 - "Community 279"
Cohesion: 0.57
Nodes (7): escHtml(), exportUrl(), fetchJson(), loadReviewData(), renderLearningSection(), renderPreviewBox(), renderReviewContent()

### Community 280 - "Community 280"
Cohesion: 0.43
Nodes (3): redact(), scrub(), _self_test()

### Community 281 - "Community 281"
Cohesion: 0.29
Nodes (4): family(), _replay_envelope(), test_committed_replay_details_preserve_native_fields(), test_family_normalizes_detail_case()

### Community 283 - "Community 283"
Cohesion: 0.33
Nodes (5): _quiesce_and_drain(), test_quiesce_producer_timeout_and_retry_joins_both_loops(), fake_scan(), _scan_once(), hs()

### Community 284 - "Community 284"
Cohesion: 0.48
Nodes (6): read_sample(), field(), psi(), test_collection_headroom(), sample(), unreadable()

### Community 286 - "Community 286"
Cohesion: 0.38
Nodes (4): make_server(), do_GET(), _host_ok(), _send()

### Community 289 - "Community 289"
Cohesion: 0.40
Nodes (3): test_http_transport_timing_body_transfer_and_errors(), do_GET(), _respond()

### Community 292 - "Community 292"
Cohesion: 0.67
Nodes (5): escHtml(), fmtDur(), fmtTs(), loadOutageBanner(), renderProxyView()

### Community 294 - "Community 294"
Cohesion: 0.60
Nodes (4): _start_export(), do_GET(), do_POST(), _send()

### Community 296 - "Community 296"
Cohesion: 0.60
Nodes (4): _match_diff(), groups(), joins(), label()

## Knowledge Gaps
- **64 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `Event` connect `Community 2` to `Community 0`, `Community 129`, `Community 3`, `Community 4`, `Community 5`, `Community 260`, `Community 135`, `Community 264`, `Community 265`, `Community 10`, `Community 137`, `Community 12`, `Community 13`, `Community 14`, `Community 143`, `Community 15`, `Community 17`, `Community 19`, `Community 20`, `Community 21`, `Community 149`, `Community 23`, `Community 27`, `Community 28`, `Community 155`, `Community 158`, `Community 30`, `Community 283`, `Community 33`, `Community 164`, `Community 165`, `Community 38`, `Community 39`, `Community 169`, `Community 42`, `Community 44`, `Community 172`, `Community 54`, `Community 61`, `Community 63`, `Community 72`, `Community 202`, `Community 207`, `Community 80`, `Community 208`, `Community 83`, `Community 84`, `Community 213`, `Community 88`, `Community 97`, `Community 238`, `Community 110`, `Community 111`, `Community 253`?**
  _High betweenness centrality (0.064) - this node is a cross-community bridge._
- **Are the 167 inferred relationships involving `Event` (e.g. with `_snapshot()` and `Anchor`) actually correct?**
  _`Event` has 167 INFERRED edges - model-reasoned connections that need verification._
- **Should `Community 0` be split into smaller, more focused modules?**
  _Cohesion score 0.012275264490166807 - nodes in this community are weakly interconnected._
- **Why does `Quote` connect `Community 2` to `Community 0`, `Community 129`, `Community 5`, `Community 135`, `Community 264`, `Community 10`, `Community 12`, `Community 13`, `Community 14`, `Community 15`, `Community 17`, `Community 20`, `Community 21`, `Community 27`, `Community 28`, `Community 155`, `Community 30`, `Community 33`, `Community 165`, `Community 39`, `Community 42`, `Community 44`, `Community 172`, `Community 54`, `Community 61`, `Community 63`, `Community 72`, `Community 202`, `Community 83`, `Community 84`, `Community 110`, `Community 253`?**
  _High betweenness centrality (0.022) - this node is a cross-community bridge._
- **Are the 122 inferred relationships involving `Fixture` (e.g. with `HubSource` and `_merge()`) actually correct?**
  _`Fixture` has 122 INFERRED edges - model-reasoned connections that need verification._
- **Should `Community 1` be split into smaller, more focused modules?**
  _Cohesion score 0.01601519227725906 - nodes in this community are weakly interconnected._
- **Why does `Fixture` connect `Community 1` to `Community 0`, `Community 257`, `Community 130`, `Community 3`, `Community 4`, `Community 133`, `Community 6`, `Community 139`, `Community 12`, `Community 13`, `Community 21`, `Community 151`, `Community 24`, `Community 154`, `Community 29`, `Community 30`, `Community 31`, `Community 33`, `Community 36`, `Community 167`, `Community 43`, `Community 49`, `Community 178`, `Community 179`, `Community 55`, `Community 184`, `Community 62`, `Community 63`, `Community 64`, `Community 193`, `Community 65`, `Community 69`, `Community 70`, `Community 204`, `Community 205`, `Community 83`, `Community 84`, `Community 219`, `Community 98`, `Community 100`, `Community 104`, `Community 105`, `Community 122`?**
  _High betweenness centrality (0.021) - this node is a cross-community bridge._
# Graph Report - surebet-graph-production-20261209  (2026-12-09)

## Corpus Check
- Large corpus: 612 files · ~1,426,091 words. Semantic extraction will be expensive (many Claude tokens). Consider running on a subfolder.

## Summary
- 15172 nodes · 48229 edges · 334 communities (271 shown, 63 thin omitted)
- Extraction: 91% EXTRACTED · 9% INFERRED · 0% AMBIGUOUS · INFERRED: 4544 edges (avg confidence: 0.87)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `2abee9d5`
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
- Community 262
- Community 263
- Community 264
- Community 265
- Community 266
- Community 267
- Community 268
- Community 269
- Community 270
- Community 271
- Community 272
- Community 273
- Community 275
- Community 276
- Community 277
- Community 278
- Community 280
- Community 281
- Community 282
- Community 283
- Community 284
- Community 285
- Community 286
- Community 287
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
- Community 306
- Community 307
- Community 308
- Community 309
- Community 310
- Community 311
- Community 312
- Community 315
- Community 316
- Community 323

## God Nodes (most connected - your core abstractions)
1. `Event` - 454 edges
2. `Fixture` - 276 edges
3. `OddsStore` - 259 edges
4. `Quote` - 249 edges
5. `ArbHistory` - 195 edges
6. `run()` - 163 edges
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

## Communities (334 total, 63 thin omitted)

### Community 0 - "Community 0"
Cohesion: 0.02
Nodes (97): ev(), test_anchor_unknown_orientation_never_joins_odds(), Anchor, anchor_pairs(), _decide(), _tennis(), test_native_bet365_keeps_unverified_sport_send_guard(), test_half_period_is_not_interchangeable() (+89 more)

### Community 1 - "Community 1"
Cohesion: 0.02
Nodes (137): test_native_ownership_does_not_create_verifier_or_prefetch_thread(), _Notifier, run(), _stub(), _Src, split(), capture(), _ev() (+129 more)

### Community 2 - "Community 2"
Cohesion: 0.02
Nodes (95): apply(), _date_label(), date_matches(), _detail_link(), fresh_capture(), list_age_limit(), list_events(), list_fragment() (+87 more)

### Community 3 - "Community 3"
Cohesion: 0.02
Nodes (49): test_suspended_ancestor_never_exports_open_child(), FortunaAdapter, _count(), _declared(), HubSource, test_wave1_srl_exclusion_and_defense_in_depth(), _Entry, test_new_families_pair_only_with_the_same_meaning() (+41 more)

### Community 4 - "Community 4"
Cohesion: 0.02
Nodes (109): CaptureSource, _contradicts(), _Detail, _Listing, _merge_listing(), _newer(), _pages_complete(), _query() (+101 more)

### Community 5 - "Community 5"
Cohesion: 0.02
Nodes (122): restrictedStatus(), overlapFactor(), overlapSnapshot(), overlapTargetFactor(), overlapTier(), priorityScore(), verifiedProvenance(), HERE (+114 more)

### Community 6 - "Community 6"
Cohesion: 0.02
Nodes (99): allocation_presentation(), _axis_best(), _axis_covers(), axis_dim(), _axis_groups(), _axis_payouts(), best_quote(), book_family() (+91 more)

### Community 7 - "Community 7"
Cohesion: 0.02
Nodes (77): _merged_markets(), classify(), _closed_reason(), _combo(), _count_interval(), _euro_handicap(), fixture(), _handicap() (+69 more)

### Community 8 - "Community 8"
Cohesion: 0.03
Nodes (96): _c(), _r(), Rule, ingestion_store(), market_times(), bad_markets(), batch_problems(), compatible() (+88 more)

### Community 9 - "Community 9"
Cohesion: 0.03
Nodes (38): _list(), hold_locks(), main(), serve(), stop_on_signals(), run_pump(), StatesCorrupt, main() (+30 more)

### Community 10 - "Community 10"
Cohesion: 0.02
Nodes (110): admitType(), closeTab(), listTabs(), newTab(), newWindowTab(), Session, Tab, version() (+102 more)

### Community 11 - "Community 11"
Cohesion: 0.06
Nodes (88): prematch_priority(), PrematchConfig, _check_json(), _check_partition(), _check_status(), Clock, _ehokej_fixture(), engine_for() (+80 more)

### Community 12 - "Community 12"
Cohesion: 0.03
Nodes (29): ArbSearch, stamps_for(), _err_str(), _im_retryable(), Input, Phase, _review_proposals(), Comparison (+21 more)

### Community 13 - "Community 13"
Cohesion: 0.03
Nodes (82): evaluate(), strip_division(), _keys(), _pairs(), run_matchers(), _age_rank(), _alias_evidence(), _ambiguity_reason() (+74 more)

### Community 14 - "Community 14"
Cohesion: 0.02
Nodes (94): runner_alive(), apply(), read(), write(), pin(), main(), mark_verify_poll(), pending_verify() (+86 more)

### Community 15 - "Community 15"
Cohesion: 0.06
Nodes (71): ArbHistory, _aba_rec(), _Clock, _db(), _econ_legs(), _rec(), run(), _term() (+63 more)

### Community 16 - "Community 16"
Cohesion: 0.03
Nodes (65): HubExport, Clock, confirm(), setup(), send(), test_access_denial_marks_sources_unusable_with_explicit_reason(), test_cached_http_is_never_exported_and_native_pm_replaces_prices(), test_capture_gap_rejects_delayed_pre_loss_http_and_old_snapshot() (+57 more)

### Community 17 - "Community 17"
Cohesion: 0.03
Nodes (72): summary(), run(), run(), run(), run(), run(), run(), _calc_markup() (+64 more)

### Community 18 - "Community 18"
Cohesion: 0.03
Nodes (19): FortunaHTTP, _counts_shift(), _FetchOutcome, _FixtureState, FixtureView, PrematchEngine, _SportState, _Task (+11 more)

### Community 19 - "Community 19"
Cohesion: 0.03
Nodes (73): test_recorded_namespace_isolation(), sport_ids(), market(), b365_event(), Clock, contract_fixture(), derived_fixture(), detail_markets() (+65 more)

### Community 20 - "Community 20"
Cohesion: 0.04
Nodes (60): PriceAnomalyReport, ArbRevalidator, RevalidationRecord, _Clock, test_coalescing_cutoff_and_close_bounded(), test_one_leg_nan_inf_and_silent_classification(), _keep_nan(), _run_restart_default_resets_revalidator_threshold() (+52 more)

### Community 21 - "Community 21"
Cohesion: 0.05
Nodes (48): RunTransport, _TransportHTTP, ValidationSource, run(), _check_json(), Clock, _fake_sleep(), FakeLive (+40 more)

### Community 22 - "Community 22"
Cohesion: 0.03
Nodes (19): _MarketBody, check_pair(), _classes(), DoubleHeaders, Doubles, EsportsTags, ev(), Live (+11 more)

### Community 23 - "Community 23"
Cohesion: 0.03
Nodes (76): check(), deniedScope(), initial401State(), integer(), opName(), SynottipAuth401, time(), validScope() (+68 more)

### Community 24 - "Community 24"
Cohesion: 0.04
Nodes (106): BUDGET_SITES, centralBlocked(), centralRateCfg(), createBudgetPermit(), feedBackground(), networkPacedConfirmed(), runLane(), accountingStop() (+98 more)

### Community 25 - "Community 25"
Cohesion: 0.06
Nodes (58): _close_instance(), HistorySink, test_storage_errors(), _batch(), _captured_logs(), _deeply_nested_payload(), _episodes(), _module_instance() (+50 more)

### Community 26 - "Community 26"
Cohesion: 0.04
Nodes (51): classify_opportunities(), find_split(), find_surebets(), _finish(), shadow(), _ev(), _merged2(), run() (+43 more)

### Community 27 - "Community 27"
Cohesion: 0.03
Nodes (38): build(), build(), build(), BoostItem, call_adapter_refresh(), extract_market_confirmations(), fixture_satisfies_fresh_enough(), parse_boost_payload() (+30 more)

### Community 28 - "Community 28"
Cohesion: 0.03
Nodes (40): OverlapProducer, register_overlap_route(), _canonical_bookmaker(), _evidence_items(), _json_compact(), register_review_routes(), _post_ingest_evidence(), ReviewQueue (+32 more)

### Community 29 - "Community 29"
Cohesion: 0.04
Nodes (51): classifyResponseStatus(), normalizeBlockedStatus(), reportBlocked(), RESTRICTED_HTTP, createDenialStore(), createMarkerPoster(), createPlanGate(), createVerifyPoller() (+43 more)

### Community 30 - "Community 30"
Cohesion: 0.07
Nodes (65): DevSource, pump(), _totals(), _x12(), Endpoint, _endpoint_for(), Lane, parse_ops() (+57 more)

### Community 31 - "Community 31"
Cohesion: 0.04
Nodes (36): CATALOGUE_SEC, cataloguePath(), days(), detailPath(), fetchExpression(), HORIZON_GOALS, KEEP, listMultiPath() (+28 more)

### Community 32 - "Community 32"
Cohesion: 0.04
Nodes (57): compat(), event_of(), participant_class(), squad_class_from_text(), squad_strict_compatible(), SquadClass, team_suffix_marker(), _abbreviated() (+49 more)

### Community 33 - "Community 33"
Cohesion: 0.05
Nodes (65): _bounded(), _compose(), _cpu(), _int(), _label(), _loadavg(), _local(), read() (+57 more)

### Community 34 - "Community 34"
Cohesion: 0.03
Nodes (45): main(), main(), replay(), _all(), _body(), _check(), _entries(), extract() (+37 more)

### Community 35 - "Community 35"
Cohesion: 0.04
Nodes (49): alternative(), _combo(), Sport, _sport(), _generic_labels_ok(), _labels_ok(), _league_gaps_parity(), run() (+41 more)

### Community 36 - "Community 36"
Cohesion: 0.05
Nodes (53): _add_binding_args(), _corroborated_import(), _load_import(), main(), _pinned_json(), _plan_json(), _print_verify(), _read_only() (+45 more)

### Community 37 - "Community 37"
Cohesion: 0.05
Nodes (44): FOutcome(), _id_atom(), _path_template(), _default_ws_factory(), _market_raw(), _extra_srl_flag(), _has_srl_marker(), is_srl_fixture() (+36 more)

### Community 38 - "Community 38"
Cohesion: 0.05
Nodes (36): BudgetLedger, decode_record(), default_scenario(), _Entry, load_spec(), main(), map_capture(), observe() (+28 more)

### Community 39 - "Community 39"
Cohesion: 0.07
Nodes (12): FeedHub, _is_ignored_structure(), _is_offer_topic(), _json_frames(), _market_fixture(), _nonempty(), _plain(), _public_link() (+4 more)

### Community 40 - "Community 40"
Cohesion: 0.06
Nodes (44): parse_uo_entries(), build_experiment(), _comparison(), _entries(), _pairs(), _rows(), _snapshot(), _socket_event() (+36 more)

### Community 41 - "Community 41"
Cohesion: 0.04
Nodes (4): Hub, history_point(), passive_source(), request_rate()

### Community 42 - "Community 42"
Cohesion: 0.05
Nodes (38): _strip_rows(), _blob(), _books(), _canon_read(), _derived_producer(), _DiskGuardRetry, _econ_blocked(), _econ_legs_align() (+30 more)

### Community 43 - "Community 43"
Cohesion: 0.04
Nodes (25): _Resp, _Seq, test_http_access_fails_closed_without_stop_marker(), test_http_adaptive_brake_persists_per_source_and_lane(), test_http_adaptive_default_envelope(), test_http_adaptive_growth_is_bounded_and_demand_aware(), make(), test_http_adaptive_snapshot_schema_and_workload() (+17 more)

### Community 44 - "Community 44"
Cohesion: 0.08
Nodes (39): _Clock, FakeHistory, _kinds(), _mutation_sql(), _rec(), test_close_is_idempotent_and_write_after_close_raises(), test_corrupt_pending_payload_quarantined_never_skipped(), test_deep_recursive_payload_quarantined_not_thread_kill() (+31 more)

### Community 45 - "Community 45"
Cohesion: 0.04
Nodes (43): classify(), classify_verdict(), collect_review_evidence(), family(), fixture(), mapped(), _half_step(), _handicap_labels() (+35 more)

### Community 46 - "Community 46"
Cohesion: 0.05
Nodes (46): _idt(), run(), test_bcubed(), test_false_merge_rate(), test_pairwise_prf_tiny(), test_pairwise_unsure_excluded(), test_silver_generator(), test_silver_no_cross_book_or_unverified_ns() (+38 more)

### Community 47 - "Community 47"
Cohesion: 0.11
Nodes (41): Clock, _export(), Flow, _golden_detail(), _live_prices(), _market(), _market_ids(), _matches_body() (+33 more)

### Community 48 - "Community 48"
Cohesion: 0.05
Nodes (26): _publish(), ExportFeed, HttpSink, Publisher, SinkError, _Stream, _Dashboard, _head() (+18 more)

### Community 49 - "Community 49"
Cohesion: 0.05
Nodes (31): _load(), MockData, MockHTTP, MockWS, _recv_exact(), ws_read(), ws_send(), _har_clock() (+23 more)

### Community 50 - "Community 50"
Cohesion: 0.05
Nodes (31): build(), kinds(), _scan_native(), _Sink, test_legacy_hybrid_precondition_does_not_require_pulsescore_for_native_source(), test_live_replaces_bet365_but_keeps_tipsport_in_both_transports(), test_native_bet365_keeps_off_market_send_guard(), test_prematch_replaces_all_three_legacy_sources_only_for_bet365() (+23 more)

### Community 51 - "Community 51"
Cohesion: 0.08
Nodes (46): _cgw(), _Clock, _gw(), _item(), _ngw(), _nike_item(), _nike_module(), _nike_state() (+38 more)

### Community 52 - "Community 52"
Cohesion: 0.05
Nodes (39): _content(), test_coverage_reports_declared_pending_and_gaps(), walk(), _availability(), _availability_at(), _classify(), _decide(), _event() (+31 more)

### Community 53 - "Community 53"
Cohesion: 0.06
Nodes (33): _category(), compact(), decode(), _event(), _fields(), _game(), _handicap(), _line() (+25 more)

### Community 54 - "Community 54"
Cohesion: 0.09
Nodes (52): catalogue(), Catalogue, detail(), Entry, _ingest(), _nodes(), _obj(), OfferError (+44 more)

### Community 55 - "Community 55"
Cohesion: 0.09
Nodes (42): blank_member_ref_conflict_blocks(), candidate_names_are_complete_inverse(), conflicting_third_evidence_blocks(), datetime_now(), doubles_partner_identity(), football_club_orientation(), historical_lens_slash(), partial_cohort_only_evidenced_pair() (+34 more)

### Community 56 - "Community 56"
Cohesion: 0.05
Nodes (10): _live_fixture(), _Fx, _game_time(), LiveSync, _score_pair(), test_first_sync_done(), test_replay_ws_1310(), test_snapshot_inflight_and_priority() (+2 more)

### Community 57 - "Community 57"
Cohesion: 0.10
Nodes (45): CaptureSource, _bulk(), _clock(), _detail(), _envelope(), _evidence(), _fx(), _list() (+37 more)

### Community 58 - "Community 58"
Cohesion: 0.06
Nodes (28): parse_event(), SocketIOEvent, _change(), _diff(), MarketCatalog, _start(), main(), _stream_line() (+20 more)

### Community 59 - "Community 59"
Cohesion: 0.06
Nodes (35): latency_stats(), percentile(), body_bytes(), _first_prematch(), har(), http_for_step(), _inventory(), _live_fixture_ids() (+27 more)

### Community 60 - "Community 60"
Cohesion: 0.06
Nodes (9): http(), _odds(), TiposAdapter, classified_game_ids(), set_demand(), test_unusable_states(), test_wave1_dynamic_fast_layer_and_per_market_timestamps(), test_wave1_pagination_server_capped_and_large_page() (+1 more)

### Community 61 - "Community 61"
Cohesion: 0.06
Nodes (39): walk(), rec(), _cats(), decoded(), _decoded(), decoded_categories(), decoded_cats(), detail() (+31 more)

### Community 62 - "Community 62"
Cohesion: 0.08
Nodes (37): EvidenceRecord, EvidenceSnapshot, _registry_revision(), _ScopeBindings, _age_quotes(), _failed_exact_refresh(), missing(), _fresh_policy() (+29 more)

### Community 63 - "Community 63"
Cohesion: 0.12
Nodes (60): _analyze(), _capture_rows(), _detail_cells(), _detail_version(), _fixture(), _live_result(), _lm_body(), _lm_frames() (+52 more)

### Community 64 - "Community 64"
Cohesion: 0.05
Nodes (33): Cdp, changes(), extension_id(), free_port(), http_json(), launch_chrome(), main(), Mock (+25 more)

### Community 65 - "Community 65"
Cohesion: 0.05
Nodes (38): audited_external_canonical(), candidate_names(), conflicting_instances(), _derive_fixture(), binding(), person(), side(), esport_game() (+30 more)

### Community 66 - "Community 66"
Cohesion: 0.06
Nodes (31): _absent(), _body(), _capture_receiver(), _Clock, _Ext, _feed_live(), _feed_prematch(), _frame() (+23 more)

### Community 67 - "Community 67"
Cohesion: 0.07
Nodes (34): accel(), chrome_totals(), collect_procs(), fetch_status(), _fmt_speed(), _get(), _int(), _is_number() (+26 more)

### Community 68 - "Community 68"
Cohesion: 0.07
Nodes (35): _best_mixed(), native_valid(), _ak(), _combo_guaranteed(), _combo_quotes(), _combo_won(), _ev(), _guaranteed() (+27 more)

### Community 69 - "Community 69"
Cohesion: 0.06
Nodes (28): _message(), _varint(), _changes_fixtures(), _check_inspector(), _check_nike_episode(), generation(), site(), targets() (+20 more)

### Community 70 - "Community 70"
Cohesion: 0.07
Nodes (35): _event(), _event_at(), _event_bytes(), _fields(), _filtered_page(), list_page(), _load(), page_item() (+27 more)

### Community 71 - "Community 71"
Cohesion: 0.06
Nodes (24): run(), _Automat, Gateway, _Site, _source_summary(), _traffic_view(), _fake_module(), __init__() (+16 more)

### Community 72 - "Community 72"
Cohesion: 0.07
Nodes (35): LiveView, Fixture, Market, build_event(), Diagnostics, _fixed(), normalize(), Rule (+27 more)

### Community 73 - "Community 73"
Cohesion: 0.08
Nodes (24): parse_snapshot(), _teams(), _age(), _is_int(), LiveReceiver, _Clock, _connected(), _Ext (+16 more)

### Community 74 - "Community 74"
Cohesion: 0.08
Nodes (18): TipsportFeed, StreamStatus, UpdateResult, RecordedTipsportSource, _is_version(), VersionedStream, _raises(), _replay_messages() (+10 more)

### Community 75 - "Community 75"
Cohesion: 0.05
Nodes (37): AdaptiveRate, addSample(), BUCKETS, clamp(), cleanHistory(), number(), quantile(), rateDisabled() (+29 more)

### Community 76 - "Community 76"
Cohesion: 0.06
Nodes (28): ArchiveMutationBlocked, _assert_same(), _blocked(), _crash_driver_main(), _ReviewQueue, run(), _setup(), _snap() (+20 more)

### Community 77 - "Community 77"
Cohesion: 0.06
Nodes (22): _clean_restart(), _Compare, _counting_run_once(), _make_arb(), run(), _snapshot(), test_late_old_run_callback_ignored_after_successor_redispatch_same_worker(), test_old_callback_write_failure_does_not_demote_successor() (+14 more)

### Community 78 - "Community 78"
Cohesion: 0.07
Nodes (48): drift_between(), namespace_class(), namespace_match_id(), parse_frame_event(), parse_lm_body(), _bottleneck_bullets(), _collect(), _collect_live() (+40 more)

### Community 79 - "Community 79"
Cohesion: 0.03
Nodes (35): box, elements, home, sent, api, blockedWake, box, changedWake (+27 more)

### Community 80 - "Community 80"
Cohesion: 0.06
Nodes (36): _bulk(), _bulk_event(), _clock(), _detail(), _fixture(), _fresh_list(), _list(), _load() (+28 more)

### Community 81 - "Community 81"
Cohesion: 0.15
Nodes (58): _analyze(), _cells(), _fixture(), _replace_message(), _result_with(), _row(), run(), _scenario() (+50 more)

### Community 82 - "Community 82"
Cohesion: 0.06
Nodes (35): _review_cases(), digest(), _disjoint(), _gated(), decide(), group_hyp(), hyp_share(), hyp() (+27 more)

### Community 83 - "Community 83"
Cohesion: 0.06
Nodes (20): BookmakerConfigSet, BookmakerEffectiveConfig, _build_freshness(), _check_enabled(), _compute_effective_ceiling(), ConfigError, _deep_merge(), _int() (+12 more)

### Community 84 - "Community 84"
Cohesion: 0.08
Nodes (36): aggregate_report(), Artifact, cells_of(), _classify(), _clean_path(), comp_cells(), compare_pair(), _competition_nodes() (+28 more)

### Community 85 - "Community 85"
Cohesion: 0.06
Nodes (31): test_settlement_warning_path_not_invented(), leg_key(), enforced_scopes(), _family_by_label(), _fams_from_legs(), market_families(), market_family(), compatibility_table() (+23 more)

### Community 86 - "Community 86"
Cohesion: 0.06
Nodes (21): capture_url(), CaptureGuard, host_allowed(), install_guard(), route_handler(), _load_json(), main(), _BareWebSocket (+13 more)

### Community 87 - "Community 87"
Cohesion: 0.06
Nodes (25): _api(), check(), _load_state(), message_exists(), pin_post(), _pinned(), publish(), _save_state() (+17 more)

### Community 88 - "Community 88"
Cohesion: 0.06
Nodes (27): build_parser(), check_support(), _client_report(), compare_command(), _cpu_sec(), engine_kwargs(), _frac(), http_kwargs() (+19 more)

### Community 89 - "Community 89"
Cohesion: 0.07
Nodes (11): _Aux, _bounded(), _bounded_package(), _generation_fenced(), _host_in(), _keep_traffic(), _lifecycle_report(), SiteStates (+3 more)

### Community 90 - "Community 90"
Cohesion: 0.05
Nodes (46): actionableUntilOf(), actionLive(), allocLegFor(), allocNumbers(), arbFiltered(), arbScore(), BOOK_STATE, domQ (+38 more)

### Community 91 - "Community 91"
Cohesion: 0.07
Nodes (23): _PrematchState, _fixture_market_expiry(), market_confirmation_trusted(), market_confirmed_at(), _fx(), run(), _sel(), test_c13_deep_links() (+15 more)

### Community 92 - "Community 92"
Cohesion: 0.10
Nodes (41): aggregate(), baseline_cases(), evaluate_baseline(), evaluate_case(), evaluate_holdout(), _exact(), _fmt(), _gap() (+33 more)

### Community 93 - "Community 93"
Cohesion: 0.08
Nodes (19): _fake_compare(), FakeWriter, _make_arb(), run(), test_callback_write_routes_through_writer(), test_derived_batch_enqueue_despite_ram_flip(), test_direct_false_save_run_raises(), test_direct_history_honest_failure_no_buffer() (+11 more)

### Community 94 - "Community 94"
Cohesion: 0.09
Nodes (41): build_report(), load_record(), load_series(), main(), ReportError, save_export(), _control(), _fallback_counts() (+33 more)

### Community 95 - "Community 95"
Cohesion: 0.08
Nodes (27): _declare(), event_types(), _item(), _pb(), _varint(), _ext_rv(), _fresh_src(), _full_detail_item() (+19 more)

### Community 96 - "Community 96"
Cohesion: 0.10
Nodes (27): _delete_msg(), _fx_dict(), _fx_msg(), _jsonable(), _live(), _ManualTime, _mk(), _odds() (+19 more)

### Community 97 - "Community 97"
Cohesion: 0.07
Nodes (29): _ages(), run(), _sb(), _stat(), summary(), test_inspector_route_registry(), make_server(), do_GET() (+21 more)

### Community 98 - "Community 98"
Cohesion: 0.07
Nodes (18): _absent_cell(), _detail_completeness(), _detail_evidence(), _envelope(), _evidence(), _grid(), _is_srl(), _meta() (+10 more)

### Community 99 - "Community 99"
Cohesion: 0.10
Nodes (31): _body_mentions(), _bounded_errors(), canonical_market(), canonical_outcome(), _captured_keys(), _clean(), clean_text(), _error() (+23 more)

### Community 100 - "Community 100"
Cohesion: 0.07
Nodes (6): ArchiveLockError, ArchiveWriter, _canonical(), _connect(), _Malformed, test_pending_uncertainty_when_con_drops_after_ack()

### Community 101 - "Community 101"
Cohesion: 0.06
Nodes (20): _assess_class(), BoundedSet, current_rss_mb(), explain_pair(), explain_sig(), _headers(), independent(), invalidation_kind() (+12 more)

### Community 102 - "Community 102"
Cohesion: 0.08
Nodes (8): _connect(), History, _ev(), test_history(), test_history_queue_cap_with_flush_in_flight(), fail(), fill(), test_history_storage()

### Community 103 - "Community 103"
Cohesion: 0.08
Nodes (33): acceptOddsCapture(), bindGeneration(), createEpisodeClaimer(), cas(), claimEpisode(), forfeitEpisode(), replayRevoke(), resolveConflict() (+25 more)

### Community 104 - "Community 104"
Cohesion: 0.08
Nodes (7): _body(), CaptureSource, _date_window(), _int(), _page(), _scope(), test_cdp_source_list_snapshot_schema()

### Community 105 - "Community 105"
Cohesion: 0.07
Nodes (19): adapter_for(), Clock, FakeClient, _live_now_adapter(), test_all_failed_pass_stays_stale_until_next_completes(), test_count_change_between_pages_blocks_removal(), test_missing_declared_count_pages_to_the_end(), test_native_rate_demand_and_split() (+11 more)

### Community 106 - "Community 106"
Cohesion: 0.11
Nodes (28): _bundle_checks(), _compare_market(), _compare_outcome(), _Context, _display_only(), _fixture_checks(), _json_text(), _limit() (+20 more)

### Community 107 - "Community 107"
Cohesion: 0.06
Nodes (21): CT_F, DETAIL_TYPES, detailReq(), DOXX_HOME, DOXX_ORIGIN, DoxxCollector, fetchExpression(), listReq() (+13 more)

### Community 108 - "Community 108"
Cohesion: 0.07
Nodes (20): r5(), _FakeConn, _FakeHTTP, _FakeTime, _frames_of(), _load(), _sent_topics(), _subscribed() (+12 more)

### Community 109 - "Community 109"
Cohesion: 0.09
Nodes (27): run_scenarios(), auto(), begin_run(), ev(), experiment_row(), start_auto(), state(), tab_exists() (+19 more)

### Community 110 - "Community 110"
Cohesion: 0.18
Nodes (32): _number(), PrematchFeed, _deep(), _load(), _market(), _match(), _native_offer_counts(), walk_tab() (+24 more)

### Community 111 - "Community 111"
Cohesion: 0.08
Nodes (24): build(), TipsportAdapter, test_build_from_config(), available(), load_inputs(), main(), _eval(), _evidence() (+16 more)

### Community 112 - "Community 112"
Cohesion: 0.08
Nodes (12): _build_index(), _duplicate_index_conflicts(), _f(), _i(), _id_key(), identity_of(), _s(), StructureManifest (+4 more)

### Community 113 - "Community 113"
Cohesion: 0.11
Nodes (26): _assert_same_fixture(), _cell(), _collect_all(), _drop_tables(), _envelope(), _feed_detail(), _half_cells(), run() (+18 more)

### Community 114 - "Community 114"
Cohesion: 0.13
Nodes (25): Check, Computation, _opp_fingerprint(), test_late_inflight_callback_after_pause_same_run(), test_writer_programmer_error_stops_worker_visibly(), _barrier_harness(), _run(), _check() (+17 more)

### Community 115 - "Community 115"
Cohesion: 0.08
Nodes (22): write_status(), unmapped_status(), at(), fortuna(), guard_http(), check(), guarded(), guard_ws() (+14 more)

### Community 116 - "Community 116"
Cohesion: 0.08
Nodes (24): _b(), _c(), collect_review_evidence(), event_url(), is_srl_category(), is_srl_event(), live(), live_declared() (+16 more)

### Community 117 - "Community 117"
Cohesion: 0.08
Nodes (3): FortunaLive, _http_info(), test_native_handshake_has_no_browser_identity()

### Community 118 - "Community 118"
Cohesion: 0.11
Nodes (12): age(), apply(), chrome_limit(), _chrome_tipsport(), clean_quotes(), mid(), plan(), stats() (+4 more)

### Community 119 - "Community 119"
Cohesion: 0.10
Nodes (26): Guard, main(), read_sample(), field(), psi(), Sample, build_status(), collect_once() (+18 more)

### Community 120 - "Community 120"
Cohesion: 0.08
Nodes (9): _Done, _Fx, main(), _Resp, _row(), SimClock, SimSession, _steady() (+1 more)

### Community 121 - "Community 121"
Cohesion: 0.09
Nodes (9): run(), test_c6_adaptive_rate_vectors(), AdaptiveRate, _clamp(), _clean_history(), _number(), RateStore, test_growth_to_hard_cap_is_bounded() (+1 more)

### Community 122 - "Community 122"
Cohesion: 0.16
Nodes (24): _fixture(), BrowserController, public_url(), settings_for(), run(), test_acknowledged_detach_preserves_local_stop_reason(), test_browser_compare_honors_explicit_independent_reference(), test_browser_pairing_and_explicit_start() (+16 more)

### Community 123 - "Community 123"
Cohesion: 0.10
Nodes (13): OverlapConsumer, OverlapEntry, sample_overlap_snapshot(), test_c3_overlap_consumer_and_fixtures(), run(), _snap(), _syno_fixture(), test_book_entries_carry_multiplier_and_start() (+5 more)

### Community 125 - "Community 125"
Cohesion: 0.07
Nodes (22): API, detailPath(), fetchExpression(), FORTUNA_HOME, FORTUNA_ORIGIN, FortunaCollector, KEEP, keep() (+14 more)

### Community 126 - "Community 126"
Cohesion: 0.14
Nodes (21): _blob(), _Clock, _db(), _insert_episode(), _insert_opps(), _pre_migration_db(), _rec(), run() (+13 more)

### Community 127 - "Community 127"
Cohesion: 0.08
Nodes (22): _full_rows(), _mk_rows(), _page(), _page_rows(), prematch_fixture(), _scanner(), test_duplicate_market_instances_merge_across_groups(), test_fixture_identity_is_native_and_lossless() (+14 more)

### Community 128 - "Community 128"
Cohesion: 0.09
Nodes (24): as_of(), funnel(), parse_at(), _surebet(), _match_invalid_counts(), capture(), main(), _policy() (+16 more)

### Community 129 - "Community 129"
Cohesion: 0.08
Nodes (20): envelope_problems(), Fleet, work(), Instance, StreamInfo, _gunzip(), make_ingest_server(), _auth() (+12 more)

### Community 130 - "Community 130"
Cohesion: 0.09
Nodes (4): identity_hash(), _parse_iso(), SchemaTooNew, run()

### Community 131 - "Community 131"
Cohesion: 0.13
Nodes (28): _atomic_write(), _availability(), _display(), _esc(), _escaped_list(), _lmjpid_report_html(), render_report_html(), analyze_record() (+20 more)

### Community 132 - "Community 132"
Cohesion: 0.10
Nodes (26): _assert_no_secrets(), measure_rows(), _detail_cells_present(), _fixture_detail_cells(), main(), _mock(), _odds_equal_to_mock(), _prematch() (+18 more)

### Community 133 - "Community 133"
Cohesion: 0.20
Nodes (36): compare_snapshot(), bundle(), fixture_dict(), fixture_record(), jsonable(), load_raw(), market_with_line(), of_type() (+28 more)

### Community 134 - "Community 134"
Cohesion: 0.11
Nodes (18): _download(), _finish(), _launch_detached(), _read(), results(), _run(), safe(), _save() (+10 more)

### Community 135 - "Community 135"
Cohesion: 0.13
Nodes (17): HubExport, _feed(), _golden_hub(), _live_fixture(), _Reply, test_closed_export_gate_makes_source_unusable(), test_collector_restart_resnapshots_without_duplicates(), test_coverage_reports_pending_detail_and_navigation_queue() (+9 more)

### Community 136 - "Community 136"
Cohesion: 0.08
Nodes (20): _ago(), check(), _deliver(), deliver_report(), evaluate(), _load(), _num(), status_report() (+12 more)

### Community 137 - "Community 137"
Cohesion: 0.09
Nodes (18): _book_no_vig_for_market(), _collect_ladders(), detect_cross_line_and_shift(), evaluate_price_anomalies(), exceeds(), favourite_disagreement_pp(), _price(), self_ladder_breaks() (+10 more)

### Community 138 - "Community 138"
Cohesion: 0.10
Nodes (34): goPage(), buildGroupHead(), buildMarks(), bundleSigFor(), clientDiff(), compareRows(), emptyMarks(), fillSelect() (+26 more)

### Community 139 - "Community 139"
Cohesion: 0.09
Nodes (12): _DiagOverlapGroup, _end_kind_for_cause(), _exact_leg_sets(), _fingerprint(), Lane, _limit(), _sig(), _leg_key() (+4 more)

### Community 140 - "Community 140"
Cohesion: 0.08
Nodes (21): alloc(), APP_JS, arbState(), boot(), deferred(), documentMock, El, HeadEl (+13 more)

### Community 141 - "Community 141"
Cohesion: 0.07
Nodes (21): APP_JS, arbScroller, arbState(), boot(), deferred(), documentMock, El, grp() (+13 more)

### Community 142 - "Community 142"
Cohesion: 0.11
Nodes (19): _keys(), _mkt(), _oddspapi(), _ps_raw(), run(), _sel(), test_book_live(), test_oddspapi() (+11 more)

### Community 143 - "Community 143"
Cohesion: 0.09
Nodes (12): _affiliate_parts(), _affiliate_url(), _Base, Bet365Detail, q(), Bet365Event, q(), Bet365Main (+4 more)

### Community 144 - "Community 144"
Cohesion: 0.06
Nodes (34): ah, ahDocument(), ahFirst, ahNames, ahPrevious, altered, ambiguous, badSplit (+26 more)

### Community 145 - "Community 145"
Cohesion: 0.10
Nodes (19): classify(), _column_market(), _columns(), decimal_price(), _event_anchor(), fixture(), _fixture_id(), _group_anchor() (+11 more)

### Community 146 - "Community 146"
Cohesion: 0.07
Nodes (6): Detail, connect(), HubError, _json(), messages(), test_signalr_protocol()

### Community 147 - "Community 147"
Cohesion: 0.09
Nodes (9): ApiError, decode_with_size(), game_ids(), TiposClient, test_coverage_reports_declared_pending_and_gaps(), broken(), test_failing_sport_does_not_abort_pass(), broken() (+1 more)

### Community 148 - "Community 148"
Cohesion: 0.13
Nodes (12): apply_proxy_to_session(), _atomic_write_json(), ProxyConfigError, ProxyConfigStore, redact_proxy_text(), resolve_proxy_for_bookmaker(), _resolve_secret(), ResolvedProxy (+4 more)

### Community 149 - "Community 149"
Cohesion: 0.10
Nodes (15): _record(), load(), Observer, report(), _books(), run(), snapshot(), _lines() (+7 more)

### Community 150 - "Community 150"
Cohesion: 0.08
Nodes (19): _ev(), run(), _snapshot(), test_anchor_distinct_namespaces_never_join(), test_anchor_does_not_mutate_inputs(), test_anchor_duplicate_ref_one_book(), test_anchor_foreign_namespace_pair_stays_separate(), test_anchor_join() (+11 more)

### Community 151 - "Community 151"
Cohesion: 0.07
Nodes (15): run(), finished(), run(), create_app(), browser_results(), bundle_with_changes(), compare_match(), export() (+7 more)

### Community 152 - "Community 152"
Cohesion: 0.13
Nodes (19): _decode(), group_key(), decided(), detected(), _recorder(), _row(), ScannerHistory, prices() (+11 more)

### Community 153 - "Community 153"
Cohesion: 0.08
Nodes (9): _adapter_review_rows(), _num(), OpsMonitor, read_host(), redact_url(), summarize(), fake_get(), test_ops_redaction() (+1 more)

### Community 154 - "Community 154"
Cohesion: 0.10
Nodes (17): as_selectors(), _attr(), BrowserSelectors, capture_dom(), _descendants(), _Dom, _first_text(), _matches() (+9 more)

### Community 155 - "Community 155"
Cohesion: 0.10
Nodes (12): _affiliate_parts(), _affiliate_url(), _Base, Bet365Detail, q(), Bet365Event, q(), Bet365Main (+4 more)

### Community 156 - "Community 156"
Cohesion: 0.10
Nodes (20): CaptureSource, _fixtures(), _item(), test_competition_id_is_none_without_tournament_id(), test_conflicting_duplicate_prices_are_not_evidence(), test_light_catalogue_does_not_remove_priced_fixtures(), test_missing_native_id_row_is_dropped_and_counted(), test_native_http_date_kickoff() (+12 more)

### Community 157 - "Community 157"
Cohesion: 0.07
Nodes (20): _engine(), load(), prematch_fixture(), _probs(), _raw_counts(), recorded(), test_cdp_source_accepts_detail_and_exports_batch(), test_cdp_source_plan_and_resync() (+12 more)

### Community 158 - "Community 158"
Cohesion: 0.11
Nodes (3): Connection, _conn(), MatchStore

### Community 159 - "Community 159"
Cohesion: 0.08
Nodes (18): aggregate(), capture(), main(), _OfflineGuard, _params(), replay_one(), run(), _serve() (+10 more)

### Community 160 - "Community 160"
Cohesion: 0.10
Nodes (15): _body(), _end_kind(), _Clock, _db(), _Flaky, _raw(), _rec(), run() (+7 more)

### Community 161 - "Community 161"
Cohesion: 0.13
Nodes (7): _counter(), FeedReceiver, _integer(), _Source, _test_entry(), _timestamp(), main()

### Community 162 - "Community 162"
Cohesion: 0.11
Nodes (16): arbitrage_stats(), bench_replay(), bench_scenario(), _clear_caches(), _event(), gen_workload(), latency_test(), main() (+8 more)

### Community 163 - "Community 163"
Cohesion: 0.15
Nodes (26): load(), raises_value_error(), test_ambiguous_addresses_never_choose_an_occurrence(), test_control_frame_does_not_touch_rows(), test_delete_of_absent_subtree_keeps_rows_and_time(), test_deleting_column_group_removes_its_offers(), test_gap_requires_new_snapshot_of_each_scope(), test_insert_and_recursive_delete() (+18 more)

### Community 164 - "Community 164"
Cohesion: 0.11
Nodes (19): build(), _info_url(), build(), test_build_from_config(), test_build_live_proxy_fail_closed(), _central_config(), _central_file(), _FakeResponse (+11 more)

### Community 165 - "Community 165"
Cohesion: 0.09
Nodes (15): _fixture_body(), _frames(), _messages(), _overview_delete(), test_stomp_codec(), test_stomp_fixture_frames(), test_ws_354_lifecycle(), decode_sockjs() (+7 more)

### Community 166 - "Community 166"
Cohesion: 0.09
Nodes (6): issue(), validate_config(), ValidationRunner, finish(), RecordedOnlineSource, run()

### Community 167 - "Community 167"
Cohesion: 0.11
Nodes (6): IncorrectMatchJournal, test_tick_never_waits_behind_inflight_manual_review(), test_startup_helper_ordering_real_files(), replay_if_admitted(), test_startup_marker_and_post_gate_ordinary_in_ram_before_journal(), test_startup_probe_review_only_no_redrain()

### Community 168 - "Community 168"
Cohesion: 0.14
Nodes (31): api(), applyBrowserResponse(), browserActive(), browserConnected(), browserInputs(), browserNote(), browserPhase(), browserSettingsFromInputs() (+23 more)

### Community 169 - "Community 169"
Cohesion: 0.11
Nodes (19): coverage_scope(), _clear_scopes(), compact(), _Everything, _groups(), _iso(), _load(), main() (+11 more)

### Community 170 - "Community 170"
Cohesion: 0.18
Nodes (25): activate(), alerts(), capture_alerts(), cell_odd(), cell_path(), click_button(), detail_snapshot_value(), detail_snapshots() (+17 more)

### Community 171 - "Community 171"
Cohesion: 0.12
Nodes (18): _classify(), _coded(), _declared_markets(), detail(), event_identity(), _event_status(), _fixture(), _label() (+10 more)

### Community 172 - "Community 172"
Cohesion: 0.13
Nodes (19): _export_from_source(), _hockey(), _hockey_keys(), _item(), load(), _load(), native(), test_cdp_accepts_raw_list_and_detail_keeps_all() (+11 more)

### Community 173 - "Community 173"
Cohesion: 0.10
Nodes (11): build(), NikeAdapter, _event_url(), test_wave1_deep_link_contract_and_adapter(), resolve_event_link(), DeepLinkCapabilities, DeepLinkTarget, _host_allowed() (+3 more)

### Community 174 - "Community 174"
Cohesion: 0.15
Nodes (31): agoEl(), counter(), esc(), evRow(), fmtDate(), fmtFull(), goneCard(), grp() (+23 more)

### Community 175 - "Community 175"
Cohesion: 0.12
Nodes (18): compact(), _key(), _map(), market_of(), _need(), _num(), parse(), safe_body() (+10 more)

### Community 176 - "Community 176"
Cohesion: 0.27
Nodes (22): _body(), _Clock, _detail(), _live(), run(), _selections(), _send(), _test_concurrent_sources_and_expiry() (+14 more)

### Community 177 - "Community 177"
Cohesion: 0.12
Nodes (30): asianTabExpression(), CATALOG_URL, CATALOGS, deniedNow(), detailRoute(), digits(), football(), G_MARKET (+22 more)

### Community 178 - "Community 178"
Cohesion: 0.10
Nodes (13): _deep_size(), fortuna(), _fortuna_case(), main(), _median(), _native_fixture(), _select_checkout(), _time_call() (+5 more)

### Community 179 - "Community 179"
Cohesion: 0.09
Nodes (4): _joined(), run(), anchored(), comp_anchor()

### Community 180 - "Community 180"
Cohesion: 0.08
Nodes (7): cache_stats(), _store_cycle(), store_open(), _store_warn(), open_default(), _clone_cfg(), run()

### Community 181 - "Community 181"
Cohesion: 0.12
Nodes (15): classify(), live(), market(), _markets(), _norm(), prematch(), _ref(), selection() (+7 more)

### Community 182 - "Community 182"
Cohesion: 0.08
Nodes (4): _is_market_endpoint(), _is_structure_endpoint(), OnlineBudget, OnlineLimiter

### Community 183 - "Community 183"
Cohesion: 0.10
Nodes (15): counters(), _delta(), _metrics(), native(), _num(), observe(), emit(), _split() (+7 more)

### Community 184 - "Community 184"
Cohesion: 0.27
Nodes (21): _body(), _Clock, _detail(), _live(), _measure(), run(), _send(), _source() (+13 more)

### Community 185 - "Community 185"
Cohesion: 0.13
Nodes (17): cohort(), load(), main(), quant(), Row, simulate(), groups(), hot() (+9 more)

### Community 186 - "Community 186"
Cohesion: 0.17
Nodes (21): map_snapshot(), _inplay(), _live_detail(), load(), native_price_ids(), response(), test_column_header_id_is_not_a_market_type(), test_hockey_aliases_do_not_split_one_fixture() (+13 more)

### Community 187 - "Community 187"
Cohesion: 0.12
Nodes (8): Dataset, _fixtures_base(), fmt_odds(), _load_json(), load_template_bodies(), missing_templates(), _percentiles(), _pick()

### Community 188 - "Community 188"
Cohesion: 0.11
Nodes (29): ago(), fmtT(), loadQuality(), loadQualityHistory(), norm(), qAny(), qbytes(), qChart() (+21 more)

### Community 189 - "Community 189"
Cohesion: 0.07
Nodes (21): bg, Blob, blocked, blockedOne, blockedTwo, chrome, collector(), CompressionStream (+13 more)

### Community 190 - "Community 190"
Cohesion: 0.13
Nodes (15): classify(), event_url(), ext_id(), fixture_header(), fixture_markets(), _inst_shape(), fixture_status(), is_srl() (+7 more)

### Community 191 - "Community 191"
Cohesion: 0.10
Nodes (5): _content_hash(), IdentityRecorder, scan_for_secrets(), zip_bytes(), _drain()

### Community 192 - "Community 192"
Cohesion: 0.14
Nodes (9): test_down_queues_in_order_and_flush_retries_without_new_ops(), test_happy_path_and_marker_once(), test_pending_reserve_pauses_without_filling_disk_then_resumes(), test_pending_reserve_quarantine_waits_for_room(), test_real_arbhistory_restart_replay_then_interrupted(), test_real_busy_save_run_zero_rows_until_retry(), test_real_disk_guard_keeps_pending_until_lowered(), test_real_trigger_blocks_save_run_until_removed() (+1 more)

### Community 193 - "Community 193"
Cohesion: 0.12
Nodes (28): api(), backToLive(), evOrder(), evPass(), feedPass(), feedQuery(), feRow(), fillSportFilter() (+20 more)

### Community 194 - "Community 194"
Cohesion: 0.10
Nodes (7): curated_gold(), same_event(), ev(), PairTests, AgeTeams, OtherMarkers, rel()

### Community 195 - "Community 195"
Cohesion: 0.17
Nodes (5): apply(), Bet365ChromeTests, cap(), CrawlTests, event()

### Community 197 - "Community 197"
Cohesion: 0.07
Nodes (17): bg, Blob, captures, chrome, CompressionStream, contentListeners, contentWindow, first (+9 more)

### Community 199 - "Community 199"
Cohesion: 0.13
Nodes (25): accounting(), ARCHIVE, arg(), buildIndex(), buildPlan(), bump(), countBySport(), HERE (+17 more)

### Community 200 - "Community 200"
Cohesion: 0.14
Nodes (15): market_review_evidence(), _probe(), probe_fixture(), probe_fixtures(), run(), test_ambiguous_variants_fail_closed(), cls(), test_market_review_evidence_shape() (+7 more)

### Community 201 - "Community 201"
Cohesion: 0.15
Nodes (26): buildMarket(), changeLabel(), esc(), flatten(), fmtOdds(), issueBuckets(), kv(), marketBody() (+18 more)

### Community 202 - "Community 202"
Cohesion: 0.12
Nodes (7): _event_view(), _Fallback, _ident(), MatchMemo, _replay(), resolution_view(), _val()

### Community 203 - "Community 203"
Cohesion: 0.14
Nodes (12): bench_same_instance(), _Clock, _rec(), run(), _seed(), test_memory_isolation_unchanged(), test_page_statement_budget(), test_payload_not_decoded_under_writer_lock() (+4 more)

### Community 204 - "Community 204"
Cohesion: 0.16
Nodes (14): _Hub, _lane_with(), _opp2(), _reval(), _row(), run(), test_actionable_api_matrix(), test_actionable_until_contract() (+6 more)

### Community 205 - "Community 205"
Cohesion: 0.11
Nodes (17): _current(), _perform(), _complete_verify(), _run(), test_synottip_refresh_via_active_queue(), fresh_go(), publish(), stale_go() (+9 more)

### Community 206 - "Community 206"
Cohesion: 0.16
Nodes (25): applyPollInterval(), bindEvents(), boot(), browserKeyOfInput(), browserPairStatus(), browserPairStatusText(), copyBrowserToken(), copyText() (+17 more)

### Community 207 - "Community 207"
Cohesion: 0.11
Nodes (22): automationSites(), BUDGETS_SCHEMA, CONFIG_SCHEMA, deepMerge(), DEFAULT_BUDGETS_PATH, HERE, isPlainObject(), loadBookmakerConfig() (+14 more)

### Community 208 - "Community 208"
Cohesion: 0.12
Nodes (14): _feed(), items(), _raw(), recorded(), test_competition_id_is_scoped_tournament_id_not_slug_path(), test_complete_pass_authoritative_removal(), test_detail_is_additive_never_removes_siblings(), test_fixturecount_mismatch_blocks_removal() (+6 more)

### Community 209 - "Community 209"
Cohesion: 0.12
Nodes (6): Receiver, _scrub_frame(), _scrub_stomp(), _time(), test_receiver_binds_epoch_and_ack_shape(), test_receiver_record_retains_lines_and_strips_secrets()

### Community 210 - "Community 210"
Cohesion: 0.12
Nodes (12): configure_registry(), _entry(), _lineage(), run(), _store(), test_corroboration(), bindings(), command() (+4 more)

### Community 211 - "Community 211"
Cohesion: 0.18
Nodes (12): load_experiment_json(), report_document(), LMStream, _portable_replay_uses_evidence_not_claimed_totals(), _reused_overview_gets_a_fresh_listing(), run(), scenario(), frame() (+4 more)

### Community 212 - "Community 212"
Cohesion: 0.20
Nodes (21): BW, BW_GW_STATE, BW_METRICS, BW_RANGES, BW_STATE, bwB(), bwBars(), bwBookState() (+13 more)

### Community 213 - "Community 213"
Cohesion: 0.14
Nodes (12): inspector(), books(), _get(), loopback_only(), main(), on_stop(), ports(), recorded_bet365_move() (+4 more)

### Community 214 - "Community 214"
Cohesion: 0.18
Nodes (4): _body(), HubSource, _merge(), _View

### Community 215 - "Community 215"
Cohesion: 0.11
Nodes (7): _Bucket, MockConfig, _Server, _server_main(), start_server(), _Stats, _stopper()

### Community 216 - "Community 216"
Cohesion: 0.15
Nodes (4): _classify_bookmaker(), OutageMonitor, test_5_outage_notifications_threshold_dedup_access_stop_and_recovery(), stream()

### Community 217 - "Community 217"
Cohesion: 0.18
Nodes (22): histAboveBoundary(), histAdoptPage(), histFiltersKey(), histKeyOf(), histQuery(), histRenderSoon(), histRestoreScroll(), histScrollAnchor() (+14 more)

### Community 218 - "Community 218"
Cohesion: 0.10
Nodes (5): FakeEngine, FakeSession, Participant(), test_wave1_shared_contracts_c2_c4_c5_c7_c13(), __init__()

### Community 219 - "Community 219"
Cohesion: 0.13
Nodes (5): _GateHTTP, _StepHTTP, test_runtime_reconnect_does_not_queue_behind_old_request(), get(), Result

### Community 220 - "Community 220"
Cohesion: 0.24
Nodes (21): ago(), agoCell(), agoText(), browserIssueClass(), browserIssueNode(), buildMatchRow(), connInfo(), fmtTs() (+13 more)

### Community 221 - "Community 221"
Cohesion: 0.16
Nodes (21): buildWorkspace(), closeStream(), evHistory(), familyText(), feedFilterChanged(), go(), loadBooks(), loadEvOlder() (+13 more)

### Community 222 - "Community 222"
Cohesion: 0.21
Nodes (5): _cpu_sec(), _fixture_ids(), _Handler, _market_types(), _rss_mb()

### Community 223 - "Community 223"
Cohesion: 0.26
Nodes (10): _add(), apply_patch(), _get(), _index(), _parent(), parse_pointer(), PatchError, _remove() (+2 more)

### Community 224 - "Community 224"
Cohesion: 0.19
Nodes (6): test_profiles_file(), test_scanner_view_and_consistency(), consistency(), make_profile(), normalize(), ProfileStore

### Community 225 - "Community 225"
Cohesion: 0.12
Nodes (14): bet365Origin(), listRoute(), STANDALONE_MARKETS, asked, d, deniedV, evaluate(), first (+6 more)

### Community 226 - "Community 226"
Cohesion: 0.16
Nodes (7): test_parse_records_joins_roots_and_drops_inner_frame(), test_parse_records_skips_interior_snapshot_root(), _fields(), _frame(), parse_records(), _rows(), Snapshot

### Community 227 - "Community 227"
Cohesion: 0.19
Nodes (3): h01(), _split_sizes(), Truth

### Community 228 - "Community 228"
Cohesion: 0.22
Nodes (19): keyed(), lastRunText(), latestRunFor(), loadResults(), onRunFinished(), refreshActiveRun(), renderActiveRun(), renderAll() (+11 more)

### Community 229 - "Community 229"
Cohesion: 0.24
Nodes (12): adaptive(), _adjustment(), _age(), _at(), _browser(), collect(), freshness(), _int() (+4 more)

### Community 230 - "Community 230"
Cohesion: 0.28
Nodes (16): _append_once(), _collect_offer_tab(), _coverage_sort_key(), _int(), _match_meta(), _offer_absent_cell(), _offer_selection(), _opt_int() (+8 more)

### Community 231 - "Community 231"
Cohesion: 0.14
Nodes (10): _make_fixture(), _snap(), _start_mock_export(), do_GET(), do_POST(), _send(), test_1_end_to_end_revalidation_and_settlement_and_high_roi(), handle_refresh() (+2 more)

### Community 232 - "Community 232"
Cohesion: 0.12
Nodes (13): awakeTabs, bet365Runner, checkSelfUpdate(), flush(), loadWanted(), OWN_FILES, queue, runnerRestored (+5 more)

### Community 234 - "Community 234"
Cohesion: 0.21
Nodes (13): make_server(), _automat(), _body(), _collector(), do_GET(), do_POST(), ok(), _send() (+5 more)

### Community 237 - "Community 237"
Cohesion: 0.20
Nodes (18): asList(), catalogCounts(), catalogNodeHtml(), catalogTree(), fmtNodeCounts(), idNamePairs(), walkSport(), matches() (+10 more)

### Community 238 - "Community 238"
Cohesion: 0.16
Nodes (18): imBodyFor(), imDedupeTokens(), imLabelFor(), imOppFor(), imPending(), imPendingBanner(), imPendingLoad(), imPendingRemove() (+10 more)

### Community 239 - "Community 239"
Cohesion: 0.15
Nodes (12): classify(), _interval_of(), _odds(), cls(), test_new_market_families(), cls(), key(), test_period_team_totals_and_htft() (+4 more)

### Community 240 - "Community 240"
Cohesion: 0.14
Nodes (6): _ErrorWS, _FakeWS, _sub_count_ok(), test_probe_ws_capacity(), factory(), factory_error()

### Community 242 - "Community 242"
Cohesion: 0.22
Nodes (10): make_server(), do_GET(), do_OPTIONS(), do_POST(), _host_ok(), _origin_ok(), _send(), setup() (+2 more)

### Community 243 - "Community 243"
Cohesion: 0.23
Nodes (9): _detail_item(), _future_detail(), _list_body(), _list_item(), test_cdp_late_detail_keeps_newer_list_start_and_status(), test_cdp_late_detail_removes_market_and_keeps_newer_list_prices(), test_cdp_newer_list_keeps_detail_markets(), test_cdp_open_list_cannot_reopen_unconfirmed_double() (+1 more)

### Community 245 - "Community 245"
Cohesion: 0.27
Nodes (16): applyModeBadge(), browserSelected(), budgetText(), buildRunBody(), buildTestCard(), capMatches(), cfgFor(), clampInt() (+8 more)

### Community 246 - "Community 246"
Cohesion: 0.16
Nodes (9): allowed_chat(), callback_data(), keyboard(), _load_map(), lookup_msg(), pair_key(), parse_callback(), remember() (+1 more)

### Community 247 - "Community 247"
Cohesion: 0.16
Nodes (4): bcTime(), freshPlan(), numId(), StandalonePlanner

### Community 248 - "Community 248"
Cohesion: 0.15
Nodes (13): createQueue(), deliver(), flush(), col, envelope, nw, queueWith(), rawList (+5 more)

### Community 249 - "Community 249"
Cohesion: 0.23
Nodes (6): _book(), _both_online(), check(), Fleet, main(), _server()

### Community 250 - "Community 250"
Cohesion: 0.13
Nodes (6): store_stats(), _open_review(), _pair_ids(), _review_source(), _store_record(), order_pair()

### Community 254 - "Community 254"
Cohesion: 0.24
Nodes (10): _fx(), _snap(), _start_export(), do_GET(), do_POST(), _send(), test_e2e_button_post_recalculation_actual_quote_age(), on_refresh() (+2 more)

### Community 256 - "Community 256"
Cohesion: 0.29
Nodes (12): blockedPage(), capture(), enabled(), listId(), read(), remember(), totalsTable(), readLines() (+4 more)

### Community 257 - "Community 257"
Cohesion: 0.15
Nodes (12): action, default_popup, default_title, background, service_worker, content_scripts, description, host_permissions (+4 more)

### Community 258 - "Community 258"
Cohesion: 0.22
Nodes (5): CapacityAssessment, ScheduledTask, select_capacity_aware_batch(), test_imminent_start_weighting_and_background_reserve(), test_tipos_fast_layer_reloads_and_weights_imminent()

### Community 259 - "Community 259"
Cohesion: 0.32
Nodes (7): _int(), _meta(), _opt_int(), _opt_str(), parse_detail(), _team(), _text()

### Community 260 - "Community 260"
Cohesion: 0.15
Nodes (6): load_rows(), main(), real_eval(), _score(), snapshot_rows(), _split()

### Community 263 - "Community 263"
Cohesion: 0.24
Nodes (4): ev, fakeSession(), timer(), TransportTimer

### Community 264 - "Community 264"
Cohesion: 0.20
Nodes (6): recorded(), test_basketball_overtime_result(), keys(), test_legacy_equivalence_main_markets(), test_overview_main_markets_evidence(), describe()

### Community 267 - "Community 267"
Cohesion: 0.40
Nodes (8): details(), fetchDetail(), fillLoop(), hotLoop(), pool(), roundDoxx(), roundFortuna(), roundNike()

### Community 268 - "Community 268"
Cohesion: 0.18
Nodes (5): _collector_cycle(), test_concurrent_selection_requests_exact_publication_proof(), call(), test_refresh_concurrent_callers_are_independent(), publish()

### Community 269 - "Community 269"
Cohesion: 0.25
Nodes (11): browserRateRow(), compareRuns(), fmtBytes(), fmtFraction(), fmtMetricCardValue(), fmtMetricValue(), fmtPct(), fmtSec() (+3 more)

### Community 270 - "Community 270"
Cohesion: 0.22
Nodes (5): _match_diff(), groups(), joins(), label(), NearMissPairs

### Community 272 - "Community 272"
Cohesion: 0.35
Nodes (7): make_server(), do_GET(), do_POST(), _experiment_get(), _experiment_save(), _host_ok(), _send()

### Community 273 - "Community 273"
Cohesion: 0.20
Nodes (3): FakeWS, factory(), make()

### Community 275 - "Community 275"
Cohesion: 0.24
Nodes (3): _Resp, get(), get()

### Community 277 - "Community 277"
Cohesion: 0.29
Nodes (5): Ages, coverage_fields(), native_inputs(), number(), pct()

### Community 278 - "Community 278"
Cohesion: 0.29
Nodes (5): _event(), run(), _Runner, _sb(), _two_distinct_selections_require_independent_outcomes()

### Community 281 - "Community 281"
Cohesion: 0.22
Nodes (3): _Clock, test_invalid_timestamps_no_partial_publication(), refresh_market()

### Community 282 - "Community 282"
Cohesion: 0.29
Nodes (4): test_cdp_receiver_lock_blocks_second_producer(), hold(), _path(), test_producer_lock()

### Community 285 - "Community 285"
Cohesion: 0.25
Nodes (3): _print_report(), RunArgs, _table()

### Community 286 - "Community 286"
Cohesion: 0.57
Nodes (7): escHtml(), exportUrl(), fetchJson(), loadReviewData(), renderLearningSection(), renderPreviewBox(), renderReviewContent()

### Community 288 - "Community 288"
Cohesion: 0.29
Nodes (4): useful_overview_types(), FMarket(), test_wave1_classification_expansion(), mkt()

### Community 291 - "Community 291"
Cohesion: 0.48
Nodes (7): act(), begin(), experiment(), finish(), state(), wait_experiment(), wait_for()

### Community 292 - "Community 292"
Cohesion: 0.33
Nodes (3): test_client_protocol_and_http_post(), client(), __init__()

### Community 295 - "Community 295"
Cohesion: 0.67
Nodes (5): escHtml(), fmtDur(), fmtTs(), loadOutageBanner(), renderProxyView()

### Community 298 - "Community 298"
Cohesion: 0.60
Nodes (4): _start_export(), do_GET(), do_POST(), _send()

### Community 302 - "Community 302"
Cohesion: 0.50
Nodes (3): decoded(), _decoded(), test_complete_reflects_declared_counts()

### Community 303 - "Community 303"
Cohesion: 0.50
Nodes (3): _rebase(), prematch_phase(), walk()

## Knowledge Gaps
- **63 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `Event` connect `Community 0` to `Community 128`, `Community 1`, `Community 2`, `Community 130`, `Community 6`, `Community 262`, `Community 9`, `Community 137`, `Community 265`, `Community 13`, `Community 142`, `Community 143`, `Community 16`, `Community 271`, `Community 17`, `Community 19`, `Community 21`, `Community 150`, `Community 22`, `Community 149`, `Community 278`, `Community 26`, `Community 155`, `Community 28`, `Community 152`, `Community 158`, `Community 25`, `Community 32`, `Community 162`, `Community 35`, `Community 36`, `Community 166`, `Community 46`, `Community 175`, `Community 50`, `Community 180`, `Community 52`, `Community 182`, `Community 55`, `Community 53`, `Community 60`, `Community 191`, `Community 65`, `Community 66`, `Community 194`, `Community 68`, `Community 195`, `Community 72`, `Community 73`, `Community 202`, `Community 210`, `Community 82`, `Community 85`, `Community 92`, `Community 118`, `Community 250`?**
  _High betweenness centrality (0.063) - this node is a cross-community bridge._
- **Are the 165 inferred relationships involving `Event` (e.g. with `_snapshot()` and `Anchor`) actually correct?**
  _`Event` has 165 INFERRED edges - model-reasoned connections that need verification._
- **Should `Community 0` be split into smaller, more focused modules?**
  _Cohesion score 0.01609031208459814 - nodes in this community are weakly interconnected._
- **Why does `Fixture` connect `Community 7` to `Community 128`, `Community 3`, `Community 4`, `Community 8`, `Community 264`, `Community 9`, `Community 11`, `Community 16`, `Community 145`, `Community 19`, `Community 20`, `Community 281`, `Community 27`, `Community 156`, `Community 157`, `Community 30`, `Community 35`, `Community 38`, `Community 297`, `Community 41`, `Community 171`, `Community 172`, `Community 173`, `Community 45`, `Community 51`, `Community 52`, `Community 181`, `Community 57`, `Community 186`, `Community 60`, `Community 61`, `Community 190`, `Community 62`, `Community 66`, `Community 70`, `Community 71`, `Community 200`, `Community 208`, `Community 214`, `Community 91`, `Community 92`, `Community 231`, `Community 104`, `Community 233`, `Community 111`, `Community 112`, `Community 113`, `Community 114`, `Community 116`, `Community 123`, `Community 254`, `Community 127`?**
  _High betweenness centrality (0.023) - this node is a cross-community bridge._
- **Are the 122 inferred relationships involving `Fixture` (e.g. with `HubSource` and `_merge()`) actually correct?**
  _`Fixture` has 122 INFERRED edges - model-reasoned connections that need verification._
- **Should `Community 1` be split into smaller, more focused modules?**
  _Cohesion score 0.01505158678333551 - nodes in this community are weakly interconnected._
- **Why does `run()` connect `Community 17` to `Community 0`, `Community 1`, `Community 2`, `Community 128`, `Community 130`, `Community 131`, `Community 6`, `Community 134`, `Community 7`, `Community 9`, `Community 129`, `Community 11`, `Community 13`, `Community 142`, `Community 271`, `Community 16`, `Community 14`, `Community 20`, `Community 149`, `Community 150`, `Community 278`, `Community 152`, `Community 25`, `Community 26`, `Community 27`, `Community 28`, `Community 30`, `Community 33`, `Community 35`, `Community 36`, `Community 164`, `Community 46`, `Community 48`, `Community 176`, `Community 179`, `Community 51`, `Community 55`, `Community 184`, `Community 62`, `Community 63`, `Community 67`, `Community 68`, `Community 72`, `Community 73`, `Community 74`, `Community 204`, `Community 77`, `Community 81`, `Community 210`, `Community 211`, `Community 85`, `Community 91`, `Community 92`, `Community 93`, `Community 94`, `Community 96`, `Community 110`, `Community 111`, `Community 114`, `Community 119`, `Community 121`, `Community 123`?**
  _High betweenness centrality (0.019) - this node is a cross-community bridge._
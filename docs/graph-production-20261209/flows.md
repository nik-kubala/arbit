# Flows — prematch legs, live, and the six ceilings

Wording (oracle-verified): **six authorized rate ceilings** ≠ six packages ≠
prematch site list. Registry auto-discovers **8 packages**
(`ingestion/registry.py:18-24`); prematch runtime = **5 CDP sites + 2 natives
+ chance aux**.

| Key | Package (`INFO.key`) | Bookmaker / family | Collector leg | Prematch | Ceiling (auth/tech) | Migration |
|---|---|---|---|---|---|---|
| fortuna | `fortuna` | FortunaSK / Fortuna | native process :8770 (`FortunaAdapter`) | yes | 20 / 20 | wave1 |
| nike | `nike` | NikeSK / Nike | CDP via gateway (`NikeAdapter: RemoteAdapter`, `cdp_source` in gateway) | yes (live no) | 20 / 20 | wave1 |
| tipos | `tipos` | Tipos / Tipos | native process :8772 (`TiposAdapter`) | yes | 10 / 10 | wave1_offline |
| synottip | `synottip` | Synottip / Synottip | CDP via gateway (`build()→RemoteAdapter`, `cdp_source`) | yes (live no) | 10 / 10 | deferred |
| stake | `stake` | Stake / Stake | CDP via gateway (`build()→RemoteAdapter`, `cdp_source`) | yes (live no) | 10 / 10 | wave2b_offline |
| tipsport | `tipsport` | TipsportSK / Tipsport | CDP prematch + receiver LIVE :8765 (`TipsportAdapter: RemoteAdapter`) | yes | 10 / 10 | deferred |
| doxxbet | `doxxbet` | DOXXbet / Doxxbet | CDP site (`build()→RemoteAdapter`) — 7th prematch leg | yes (live no) | 1.0 / 1.5 | deferred |
| bet365 | `bet365` | Bet365 / Bet365 | receiver/browser only; `REFERENCE_ONLY_BOOKS` default | yes (reference) | — / `reference_only` | deferred |
| chance | — (no package) | ChanceSK | aux channel `chance.sk → (chance, tipsport)` in gateway | aux | `denied_403` | deferred |

Budgets: `surebet/source_budgets.json`; ceilings pinned by
`surebet/rate_activation_tests.py:34` (20/20/10/10/10/10). Operating rates
stay at legacy levels until deployed + approved; a budget entry is never
permission to resume refused access.

## Prematch flow (per leg)

```
native:  adapter.collect() → Batch(surebet-odds/1) → serve /odds/v1 ─┐
CDP:     tools/bet365-cdp/*.mjs (page fetch) → gateway upload intake
         → bookmakers/<key>/cdp_source.py (→ surebet-odds/1) ─────────┤
                                                                      ↓
scanner: IngestProvider / RemoteAdapter → OddsStore.apply → bridge.export
         → matcher.merge_sources → arbitrage.find_surebets → guard → alert
inspector: hub.Lane (own OddsStore) → tracker/history → arb search → SSE
```

Gateway routing is by host string, not AST edges: `KNOWN_SITES`
(`cdp_gateway/gateway.py:55`), `NATIVE` ifortuna/etipos (`:72`), `AUX`
chance (`:79`), plan sites `deploy/automat/prematch.json`
(`nike,doxxbet,tipsport,synottip,stake,chance`). Denials
(401/403/407/429/login/challenge) persist in `sites.json`
(`denied/rate_limited/auth_required/challenge`) and clear only via
`surebetctl sites resume` by an operator. Stake/Nike generation claims
(`gateway.py:628/644`) gate re-enable after revocation.

## LIVE flow

Legacy providers remain for LIVE (`main.build_providers`): PulseScore
Bet365/Fortuna, Tipsport SK live WS (`surebet/tipsport_feed`, receiver
:8765), extension sources. Adapters with `live=False` (nike, synottip,
stake, doxxbet) are prematch-only; same-identity legacy sources are skipped
via `INFO.replaces` when the adapter is enabled. Scanner stays synchronous
threaded (no asyncio) for the legacy path.

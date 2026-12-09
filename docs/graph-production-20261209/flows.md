# Toky dát — prematch nohy, LIVE a šesť stropov

Formulácia (overená): **šesť autorizovaných rate stropov** ≠ šesť balíkov ≠
zoznam prematch lokalít. Register automaticky objaví **8 balíkov**
(`ingestion/registry.py:18-24`). Schopnosť kódu/plánu (šablóna) zahŕňa
5 CDP lokalít (nike, doxxbet, tipsport, synottip, stake) + 2 natívne
(fortuna, tipos) + chance aux — to je **šablóna/spôsobilosť**, nie dôkaz
aktívnej prevádzky. Zamýšľaná produkčná prevádzka je **šesť zdrojov**
(fortuna, nike, tipos, synottip, stake, tipsport; drop-in
`zzzz-six-source-release.conf`, pozri `docs/remote-server-deployment.md:697`).
Po guard STOPe 9. 12. 2026 15:24 boli **všetky zberové unity zastavené**
(automat, scanner, fortuna, tipos, gateway) — aktívny ostal len inspector
a monitor. Nikdy z toho neodvodzuj, že šablóna beží.

| Kľúč | Balík (`INFO.key`) | Stávkovka / rodina | Zberová noha | Prematch | Strop (autorizovaný/technický) | Migrácia |
|---|---|---|---|---|---|---|
| fortuna | `fortuna` | FortunaSK / Fortuna | natívny proces :8770 (`FortunaAdapter`) | áno — jeden zo zamýšľaných šiestich | 20 / 20 | wave1 |
| nike | `nike` | NikeSK / Nike | CDP cez bránu (`NikeAdapter: RemoteAdapter`, `cdp_source` v bráne) | áno (live nie) — zamýšľaný | 20 / 20 | wave1 |
| tipos | `tipos` | Tipos / Tipos | natívny proces :8772 (`TiposAdapter`) | áno — zamýšľaný | 10 / 10 | wave1_offline |
| synottip | `synottip` | Synottip / Synottip | CDP cez bránu (`build()→RemoteAdapter`, `cdp_source`) | áno (live nie) — zamýšľaný | 10 / 10 | deferred |
| stake | `stake` | Stake / Stake | CDP cez bránu (`build()→RemoteAdapter`, `cdp_source`) | áno (live nie) — zamýšľaný | 10 / 10 | wave2b_offline |
| tipsport | `tipsport` | TipsportSK / Tipsport | CDP prematch + receiver LIVE :8765 (`TipsportAdapter: RemoteAdapter`) | áno — zamýšľaný | 10 / 10 | deferred |
| doxxbet | `doxxbet` | DOXXbet / Doxxbet | CDP lokalita (`build()→RemoteAdapter`) — **len šablóna/spôsobilosť**, mimo zamýšľaných šiestich | šablóna (live nie) | 1,0 / 1,5 | deferred |
| bet365 | `bet365` | Bet365 / Bet365 | len receiver/prehliadač; `REFERENCE_ONLY_BOOKS` predvolene | referencia | — / `reference_only` | deferred |
| chance | — (žiadny balík) | ChanceSK | aux kanál `chance.sk → (chance, tipsport)` v bráne | aux | `denied_403` | deferred |

Rozpočty: `surebet/source_budgets.json`; stropy pripína
`surebet/rate_activation_tests.py:34` (20/20/10/10/10/10). Strop je maximum,
nie prevádzkové tempo, a nikdy nie je povolením obnoviť odmietnutý prístup.

## Tok prematch (po nohách)

```
natívny: adapter.collect() → Batch(surebet-odds/1) → serve /odds/v1 ─┐
CDP:     tools/bet365-cdp/*.mjs (fetch zo stránky) → príjem brány
         → bookmakers/<key>/cdp_source.py (→ surebet-odds/1) ─────────┤
                                                                      ↓
scanner: IngestProvider / RemoteAdapter → OddsStore.apply → bridge.export
         → matcher.merge_sources → arbitrage.find_surebets → guard → alert
inspector: hub.Lane (vlastný OddsStore) → tracker/history → arb search → SSE
```

Smerovanie brány je podľa reťazca hostiteľa, nie AST hrán: `KNOWN_SITES`
(`cdp_gateway/gateway.py:55`), `NATIVE` ifortuna/etipos (`:72`), `AUX`
chance (`:79`), lokality plánu `deploy/automat/prematch.json`
(`nike,doxxbet,tipsport,synottip,stake,chance` — šablóna; viď vyššie
o zamýšľaných šiestich a zastavení po guarstove).

### Odmietnutia — nie je to jedna jednotná cesta

Každá noha má vlastné pravidlo; netvrď jednotný fail/resume. Spoločné je len
to, že operátor musí obnovenie aktivovať ručne (`surebetctl sites resume` /
odstránenie STOP markera) a nič sa samo neobnovuje.

- **SYNOTtip 401** (`tools/bet365-cdp/synottip-auth401.mjs:6` `WINDOW=300,
  LIMIT=10`; `tipos.mjs:443`): kvalifikujúca je len **vlastná upstream 401**
  z fetchu stránky (UUID, scope podľa operácie/kategórie/zápasu, čas ≤ now;
  duplicity a expirované >300 s sa nepočítajú). **10 kvalifikujúcich 401
  v pohyblivom okne 300 s → terminálny `stop`**: `restrict()` s minimom
  30 min (dlhší `Retry-After` platí), tempo na 75 % a hlásenie
  `__surebet_blocked` → brána uloží trvalý `auth_required` do `sites.json`.
  Menej ako 10 = len pozorovanie (`observe`), zber pokračuje. Chyba zápisu
  stavu = fail-closed stop (`denied`).
- **SYNOTtip 429 a ostatné obmedzené stavy** (`adaptive-rate.mjs:21`
  `restrictedStatus` = 401/403/407/429/challenge; `tipos.mjs:383,448`):
  403/407/429/challenge/redirect idú rovnakou terminálnou cestou
  `restrict()` — 30 min stop (dlhší `Retry-After` platí), tempo 75 %,
  `__surebet_blocked` → brána `denied`/`rate_limited`/`challenge` v
  `sites.json`. Súbežne adaptívne tempo rieši aplikačné limity cez
  `AdaptiveRate.rateLimited()` (`adaptive-rate.mjs:154-165`): naučený strop
  90 % tempa pri limite + `brake()` backoff max(`Retry-After`, min(300 s,
  5·2^(strikes−1))). 5xx/`Retry-After` predlžujú pauzu, ale kartu počas
  STOPu znova neotvárajú.
- **Ostatné CDP lokality a natívne nohy**: vlastné cesty v
  `tools/bet365-cdp/<site>.mjs` a natívnych klientoch; výsledný trvalý stav
  v bráne je vždy jeden z `denied/rate_limited/auth_required/challenge`
  (`gateway.py:53,57`) a čistí ho len operátor cez `sites resume`.
  Generation claimy Stake/Nike (`gateway.py:628/644`) podmieňujú
  re-enable po revokácii. Natívny Tipos má navyše vlastný runtime marker
  `ACCESS-STOP` (maže len človek) — viď `surebet/bookmakers/tipos/`.

## Tok LIVE

Legacy providery ostávajú pre LIVE (`main.build_providers`): PulseScore
Bet365/Fortuna, Tipsport SK live WS (`surebet/tipsport_feed`, receiver
:8765), extension zdroje. Adaptéry s `live=False` (nike, synottip, stake,
doxxbet) sú len prematch; legacy zdroje tej istej identity sa pri zapnutom
adaptéri preskočia cez `INFO.replaces`. Scanner ostáva synchrónny
vláknový (nie asyncio) pre legacy cestu.

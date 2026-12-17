# Two-Tier Settlement Coverage Ledger & `BUG-04/05/06` + `R19-COMBO-SETTLEMENT-3` Soundness Audit

This ledger documents:
1. Full soundness compatibility with `lab-lean/main` (`55f3740`) `BUG-04`, `BUG-05`, `BUG-06`, and R19 `R19-COMBO-SETTLEMENT-3` (combo constituent family `INCOMPATIBLE` & `risk_lines` propagation) across `surebet/settlement.py`, `surebet/settlement_profiles.py`, and `surebet/settlement_tiers.py`.
2. The R19 evidence-backed expansion of Two-Tier Settlement (`surebet/settlement_tiers.py`) completed-match verified coverage strictly from official Game Plan documents, committed native fixtures, and live-verified passive native samples (zero web browsing, zero rule invention, zero title guessing).
3. The explicit Negative Ledger accounting for **100% of remaining unverified pairs** and the invariant that `postponement_status` remains explicitly honest (never falsely `'verified'`).

---

## R24 — riadne dohraný futbal, 17. 12. 2026

Oproti R19 pribudli tri pravidlá pre už klasifikované trhy. Počet párov
počíta dvojice **rôznych kancelárií na rovnakej osi**, nie počet arbitráží:
`totals` 5 → 6 kancelárií (+5 párov), `range` 2 → 3 (+2 páry, dva typy
Niké počítané raz). Celkovo 332 → 335 pravidiel, 405 → 412 párov,
106 športových trhov. Futbal 140 → 143 pravidiel, 194 → 201 párov.
Jednoduché páry 327 → 332 z 683 (futbal 133 → 138 z 210).
Historické merania R19 nižšie nemeníme.

Platí len pre **riadne ukončený zápas v pôvodnom zhodnom formáte**.
[IFAB 7](https://www.theifab.com/laws/latest/the-duration-of-the-match/)
zahŕňa nadstavenie do riadneho času; [IFAB 10](https://www.theifab.com/laws/latest/determining-the-outcome-of-a-match/)
určuje počet gólov podľa výsledku. Počíta sa aj vlastný gól vo výsledku,
nie gól pripísaný konkrétnemu strelcovi. Pri celočíselnom súčte je pod/nad
kladnou `.5` disjunktné a úplné, bez rovnosti či delenia vkladu.
Nie je to dôkaz zhody pri odklade, prerušení, zmene formátu ani miesta.
`postponement` zostáva `different` alebo `unverified`; celkové schválenie sa nemení.

- [HP Tipsport SK 000697/2025 §14.12, §15.2–4](https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf#page=28):
  „Ak pri Udalosti s vopred stanovenou hracou dobou je v názve Príležitosti uvedené
  „v zápase“, tak pri vyhodnotení stávok sa zohľadňuje iba základná hracia doba podľa pravidiel príslušného športu.“
  §15.2: „Pri Udalosti s vopred stanovenou hracou dobou, pokiaľ bola riadne odohraná
  v základnej stanovenej hracej dobe a pokiaľ bola riadne ukončená, je za Oficiálny
  výsledok považovaný ten, ktorý bol dosiahnutý na ihrisku v základnej hracej dobe
  stanovenej rozhodcom alebo časomierou, teda nie výsledok konečný, dosiahnutý po
  predĺžení alebo penaltovom rozstrele a pod.“ §15.3–4 umožňujú vopred určenú
  kratšiu dobu; zmena formátu (§13.1b), nedohranie (§14.13) sú mimo predpokladu.
  §14.17–18 obmedzujú strelca/spôsob, nie celkové skóre.
  `surebet/bookmakers/tipsport/fixtures/replay/detail_control_8485447.trim.json`:
  „Počet gólov v zápase“, `ASIAN_TOTAL-1/1`, `ttotal_2w_gp1-1`, sedem polovičných
  čiar 0.5–6.5. Obe presné bunky `Menej/Viac ako x.5` z jedného boxu bez
  podmienky a poznámky. `tipsport_total_pair` musí byť presne `true`; bez
  dokladu zo staršej brány alebo snímky sa nič neoverí. Pohľad smie obnoviť
  cenu, nie doplniť chýbajúcu stranu. Pozastavenie nie je dostupná ponuka.
- [HP Niké 000836/2026 §15.1](https://prod-static.nike.sk/nike/cms_uploads/7cf15d42_herny_plan_nike_2026.pdf):
  „v základnej hracej dobe stanovenej rozhodcom alebo časomierou, teda nie
  výsledok konečný, dosiahnutý po predĺžení alebo penaltovom rozstrele a pod.“
  Výnimka v §14.2 ods. 2 sa týka strelca. V `surebet/bookmakers/nike/fixtures/prematch.json.gz`
  má CR Flamengo RJ – Atlético PR `3727` Rozpätie gólov (`0-1`, `2-3`, `4-6`, `7+`)
  a `3728` Presný počet gólov v zápase (`0` až `5`, `6+`). Len úplné pokrytie
  spoločnej osi, nie samostatný `range`, iný úsek ani iné pásma.
  `120/121` nezaraďovať: `121` a `624` už na tom istom zápase kolidujú na
  hosťujúcich 0.5 gólu. Dva natívne trhy nemožno potichu zlúčiť.

## 1. Provenance & Programmatic Coverage Summary (R12 → R18 → R19)

- **R12 `143/316` denominator provenance:** Per `docs/DEFERRED_BACKLOG.md:87,107`, R12 (`ebda6bf`) evaluated `settlement_tiers()` against **316 historical R9 episodes** archived outside Git (`surebet-scanner-evidence/r12-1215-0750/settlement.md`, `arb_feedback.sqlite3`), yielding `143/316` completed-match verified (`128` with `postponement='different'`, `15` with `postponement='unverified'`, `0` full guarantee). Because those private historical R9 episode logs are not in this repository, we do **not** fabricate an updated `X/316` replay count against non-repo data.
- **R19 Expansion (`surebet/settlement_tiers.py`):** Expands Two-Tier `completed='verified'` beyond simple 2-way/3-way markets (`winner`, `btts`, `totals`, 2-way `.5` `handicap`) to **all** Game-Plan-proven families:
  - **3-way Soccer European Handicap** (`eh`, `1h_eh`, `2h_eh`, non-zero integer lines, regulation only): `+9` rules, `+9` pairs (`FortunaSK × Synottip × Tipos`).
  - **Standalone Regulation Combos** (`x:...`, `.5` totals only, soccer + 60m icehockey + handball): `+34` rules, `+40` pairs (`FortunaSK`, `Tipos`, `Synottip` [0 BTTS combos], `NikeSK`, `MonacoBetSK`).
  - **Cross-Market Families** (`dnb_*`, `cross_*`, `=`-axis `~`, strictly excluding `crossot_*`, plain `~` line-pairs without `=`, and `dc` self-pairing):
    - `double_chance` (`dc`, `1h_dc`, `2h_dc`, `p1..p3_dc`): `+24` rules, `+20` pairs (`Tipos`, `NikeSK`, `MonacoBetSK`; FortunaSK DC held; Synottip/Tipsport/Stake excluded).
    - `draw_no_bet` (`dnb`, `1h_dnb`, `2h_dnb`): `+8` rules, `+4` pairs (`NikeSK × MonacoBetSK` ONLY; Tipos/Synottip/FortunaSK/Tipsport/Stake excluded).
    - `margin` & `range` (`margin`, `rt_margin`, `range`, `1h_range`, `2h_range`): `+13` rules, `+5` pairs (`FortunaSK × Tipos` ONLY; Tipos team `30/31` and `55` excluded).
  - **Additional Repo-Proven Simple Markets** (`+12` rules, `+17` pairs):
    - `basketball` `pts_ah` (`FortunaSK 0i-06 × NikeSK 3127 × MonacoBetSK 146`), `1h_pts_ah` (`0i-0j × 10322`), `q1_pts_ah` (`0i-1b × 10325`): `+7` rules, `+5` pairs.
    - `icehockey` `home_rt_totals` / `away_rt_totals` (`Synottip 27/28`): `+2` rules, `+6` pairs.
    - `volleyball` `set1_h2h` / `set2_h2h` / `set3_h2h` (`MonacoBetSK 521`, sets 1–3 ONLY — immune to golden set): `+3` rules, `+6` pairs.

| Sport | Simple Universe (pairs) | Simple Verified (R18 → R19) | All-Family Verified Pairs (R18 → R19) | R19 Delta (pairs) | Promoted Rules (R18 → R19) | Distinct Markets (R18 → R19) |
|---|---:|---:|---:|---:|---:|---:|
| `soccer` | 210 | 133 → **133** (63.3%) | 133 → **194** | +61 | 77 → **140** | 18 → **40** |
| `icehockey` | 124 | 68 → **74** (59.7%) | 68 → **85** | +17 | 59 → **77** | 19 → **26** |
| `basketball` | 125 | 52 → **57** (45.6%) | 52 → **57** | +5 | 46 → **53** | 16 → **19** |
| `handball` | 65 | 34 → **34** (52.3%) | 34 → **40** | +6 | 27 → **36** | 8 → **12** |
| `tabletennis` | 30 | 11 → **11** (36.7%) | 11 → **11** | +0 | 7 → **7** | 2 → **2** |
| `volleyball` | 69 | 4 → **10** (14.5%) | 4 → **10** | +6 | 8 → **11** | 4 → **4** |
| `tennis` | 59 | 8 → **8** (13.6%) | 8 → **8** | +0 | 8 → **8** | 3 → **3** |
| `esports` | 1 | 0 → **0** (0.0%) | 0 → **0** | +0 | 0 → **0** | 0 → **0** |
| **TOTAL** | **683** | **310 → 327 (47.9%)** | **310 → 405** | **+95** | **232 → 332 (+100)** | **70 → 106 (+36)** |

Additional structural metrics:
- **Rules in `_RULES`:** `59` (R12, 4 sports) → `232` (R18, 7 sports, 70 markets) → **`332` (R19, 7 sports, 106 sport-market combinations)**; every rule carries a frozen `TierRule(title, citation)` with verified in-repo paths (`NikeSK 86`, `Tipos 81`, `FortunaSK 69`, `MonacoBetSK 53`, `Synottip 34`, `TipsportSK 8`, `Stake 1`).
- **MonacoBet (`_PERIX`) exact-label coverage:** `12` (R12) → `78` / `35` markets (R18) → **`159` outcomes across `51` markets** (`157/159` byte-verified against `surebet/bookmakers/monacobet/fixtures/labels.json`, plus `basketball bc=146` `tt=50430/50431` verified from live passive capture).
- **Real-fixture replay verification:** **`18,829` classified native selections** across all 6 fixture-bearing bookmakers (`FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `MonacoBetSK`, `TipsportSK`) + **`298` newly-mapped-in-R19 raw fixture selections** (`70` NikeSK + `184` MonacoBetSK + `44` Synottip) verified through `settlement_tiers._proof()` with **`0` mismatches** and **`0` negative-ledger leaks** (`test_settlement_tiers_promoted_real_fixtures_and_negative_ledger`, `test_settlement_tiers_r19_eh_combos_cross_and_bball_ah`).
- **Phase 2/3 overall guarantees untouched:** `settlement_profiles.APPROVALS == {}` and `settlement_profiles.SIGNOFFS == {}` remain empty; `postponement_status` is **never** `'verified'`.

---

## 2. Official Game Plan Citations (In-Repo Sources Only)

Every rule in `surebet/settlement_tiers.py` references one of the following official Game Plan citations committed in the repository:

| Citation Key | Official Game Plan & Decision | Exact Clauses | In-Repo Citation & Fixture Proof |
|---|---|---|---|
| `_C_FORT_RT` | HP FORTUNA SK (ÚRHH `000884/2025`, eff. 2026-01-03) | `§15.2` (regulation time), `§14.11` ("v zápase") | `surebet/settlement_rules.py:39-43`; `surebet/bookmakers/fortuna/mapping.py:85-91,300-407`; `detail_{1xn-014.json.gz,1xn-022.json,1xn-0bo.json}` |
| `_C_FORT_HC` | HP FORTUNA SK (ÚRHH `000884/2025`) | `§15.2`, `§14.11`, `§14.14` (handicap added to regulation/specified score) | `surebet/settlement_rules.py:39-43`; `surebet/bookmakers/fortuna/mapping.py:85-91,220-248,413-442`; `detail_1xn-014.json.gz`, `detail_1xn-022.json` |
| `_C_FORT_OT` | HP FORTUNA SK (ÚRHH `000884/2025`) | `§15.2` explicit "(vrátane predĺženia)" offer | `surebet/bookmakers/fortuna/mapping.py:401-416`; `surebet/settlement_tiers.py` (R12) |
| `_C_NIKE_RT` | HP Niké (ÚRHH `000836/2026` / HP-KS `1.7.2025`) | `§8.2.1-2`, `§15.1` (default regulation time) | `surebet/bookmakers/nike/mapping.py:34-92,95-217`; `docs/Nike/README.md:77`; `surebet/bookmakers/nike/fixtures/prematch*.json.gz` |
| `_C_NIKE_HC` | HP Niké (ÚRHH `000836/2026` / HP-KS `1.7.2025`) | `§14.3` (home handicap line), `§15.1` | `surebet/bookmakers/nike/mapping.py:71,98,129,196`; `fixtures/prematch*.json.gz` |
| `_C_NIKE_OT` | HP Niké (ÚRHH `000836/2026`) | `§15.1` explicit OT offer | `surebet/bookmakers/nike/mapping.py:173-176`; `fixtures/prematch-extra.json.gz` |
| `_C_NIKE_OT_HC` | HP Niké (ÚRHH `000836/2026`) | `§14.3`, `§15.1` explicit OT handicap offer | `surebet/bookmakers/nike/mapping.py:98,175`; `surebet/bookmakers/nike/fixtures/prematch-extra.json.gz` |
| `_C_NIKE_DNB` | HP Niké (ÚRHH `000836/2026` / HP-KS `1.7.2025`) | `§14 bod 10` (draw = `kurz 1,00`), `§15.1` | `surebet/bookmakers/nike/mapping.py:62-64,77-79,146`; `fixtures/prematch*.json.gz` |
| `_C_NIKE_SET` | HP Niké (ÚRHH `000836/2026`) | `§15.1` set/match without golden-set impact (sets 1–3) | `surebet/bookmakers/nike/mapping.py:112-116,155-157,210-216`; `fixtures/prematch-extra.json.gz` |
| `_C_TIPOS_RT` | HP TIPOS (ÚRHH `000350/2026` + dod. `000632/2026`) | `čl. 11/6`, `čl. 11/e,h`, `čl. 14/2a`, `čl. 14/7` | `surebet/settlement_rules.py:44-49`; `surebet/bookmakers/tipos/mapping.py:44-51,89-91,120-129,396-441`; `fixtures/events_*.json.gz` |
| `_C_TIPOS_EH` | HP TIPOS (ÚRHH `000350/2026` + dod. `000632/2026`) | `čl. 11 písm. c` (3-way EH — distinct from Asian `11/8/d`), `čl. 11 písm. e`, `čl. 14/2a, 14/7` | `surebet/settlement_rules.py:44-49`; `surebet/bookmakers/tipos/mapping.py:50-51,96-98,236-240`; `surebet/bookmakers/tipos/fixtures/events_28.json.gz` |
| `_C_TIPOS_INT` | HP TIPOS (ÚRHH `000350/2026` + dod. `000632/2026`) | `čl. 11/8/a` (margin), `čl. 11/8/h` (range), `čl. 11 písm. e`, `čl. 14/2a, 14/7` | `surebet/bookmakers/tipos/mapping.py:63-72,361-371`; `fixtures/events_{28,31}.json.gz` |
| `_C_TIPOS_OT` | HP TIPOS (ÚRHH `000350/2026`) | `čl. 11/14` explicit OT offer | `surebet/bookmakers/tipos/mapping.py:52,270-275`; `fixtures/events_5.json.gz` |
| `_C_TIPOS_SET` | HP TIPOS (ÚRHH `000350/2026`) | `čl. 11` (2-way / part `písm. e`), `čl. 14 písm. b` | `surebet/bookmakers/tipos/mapping.py:47,50,54`; `fixtures/events_{2,41,43}.json.gz` |
| `_C_SYNOT_RT` | HP SYNOTtip 2026 (č. `000347/2026`) | `čl. 15.2` (regulation), `čl. 8 písm. I.d` (part) | `surebet/bookmakers/synottip/mapping.py:42-59,65-69,102-153`; `fixtures/{prematch_ext_3925289,probe_ext_3906268}.json.gz` |
| `_C_SYNOT_HC` | HP SYNOTtip 2026 (č. `000347/2026`) | `čl. 14.16` (handicap), `čl. 15.2`, `čl. 8 písm. I.d` | `surebet/bookmakers/synottip/mapping.py:42-45,60-64,104,125-133,141,151`; `fixtures/*.json.gz` |
| `_C_SYNOT_2W` | HP SYNOTtip 2026 (č. `000347/2026`) | `čl. 8 písm. I.a` (2-way no draw), `čl. 15.2` | `surebet/bookmakers/synottip/mapping.py:48,154,157`; `fixtures/probe_ext_3993929.json.gz` |
| `_C_PERIX_RT` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 2.1.8 ods. 2`, `čl. 7 bod 3`, `čl. 7.1 (xii)` | `surebet/bookmakers/monacobet/INTEGRATION.md:51-56`; `mapping.py:12-113`; `fixtures/{detail,indoor,overview,labels}.json` |
| `_C_PERIX_HC` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 7 bod 3`, `čl. 7.1 (xii), (xv)` | `surebet/bookmakers/monacobet/INTEGRATION.md:54`; `mapping.py:12-13,58-59`; `fixtures/{detail,labels}.json` |
| `_C_PERIX_OT` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 7 bod 3` explicit OT offer | `surebet/bookmakers/monacobet/INTEGRATION.md:56`; `mapping.py:61,83-94`; `fixtures/{indoor,labels}.json` |
| `_C_PERIX_OT_HC` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 7 bod 3` explicit OT offer, `čl. 7.1 (xii), (xv)` | `surebet/bookmakers/monacobet/INTEGRATION.md:54,56`; `surebet/bookmakers/monacobet/mapping.py:14-15,63` |
| `_C_PERIX_VB_SET` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 2.1.8`, `čl. 7` (volleyball sets 1–3 immune to golden set) | `surebet/bookmakers/monacobet/INTEGRATION.md:57`; `fixtures/{indoor,labels}.json` |
| `_C_PERIX_TT` | HP PERIX (ÚRHH 2026 + dod. č. 2) | `čl. 2.1.8`, `čl. 7` (table tennis completed match) | `surebet/bookmakers/monacobet/INTEGRATION.md:57`; `mapping.py:120-125`; `fixtures/{overview,labels}.json` |
| `_C_TIPS_RT` | HP Tipsport SK | `§15.2` (regulation 3-way 1/0/2 whole match) | `surebet/settlement_tiers.py` (R12); `surebet/bookmakers/tipsport/mapping.py:98-100,198-199`; `cdp_source.py:867` |
| `_C_STAKE_SOCCER` | Stake Soccer 1x2 (R12 verified only) | 90-min regulation 1x2 (all other Stake markets excluded) | `surebet/settlement_tiers.py` (R12); `surebet/bookmakers/stake/mapping.py:15,68-69,91` |

---

## 3. Complete Promoted Market Ledger (106 Markets, 335 Rules, 412 Pairs)

All 2-way lined markets (`totals`, 2-way `handicap`, and `totals` parts inside `x:...` combos) strictly require **half-lines only** (`line % 1 == 0.5`; integer `.0` and quarter `.25/.75` lines remain `unverified`). 3-way European handicaps (`eh`, `1h_eh`, `2h_eh`) strictly require **non-zero integer lines** (`scope='regulation'`, `line != 0`, `line.is_integer()`).

### `soccer` (143 rules, 40 markets; 201 pairs)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h` | FortunaSK `ufo:mtyp:00-00`, MonacoBetSK `552`, NikeSK `361`, Stake `1`, Synottip `19`, Tipos `19`, TipsportSK `WINNER_3W-1/1`, TipsportSK `WINNER_WHOLE_MATCH` |
| `1h_h2h` | FortunaSK `ufo:mtyp:00-2d`, MonacoBetSK `681`, NikeSK `223`, Synottip `64`, Tipos `64` |
| `2h_h2h` | FortunaSK `ufo:mtyp:00-2w`, MonacoBetSK `287`, NikeSK `374`, Synottip `81`, Tipos `81` |
| `totals` | FortunaSK `ufo:mtyp:00-0u`, MonacoBetSK `610`, NikeSK `3675`, Synottip `25`, Tipos `25`, TipsportSK `ASIAN_TOTAL-1/1` *(R24, iba dvojica z detailu)* |
| `home_totals` / `away_totals` | FortunaSK `00-10`/`00-13`, MonacoBetSK `616`/`621`, NikeSK `623`/`624`, Synottip `27`/`28` *(no Tipos `27`/`28` — čl. 14/7a)* |
| `1h_totals` / `2h_totals` | FortunaSK `00-2i`/`00-3b`, MonacoBetSK `260`/`301`, NikeSK `507`/`508`, Synottip `69`/`89`, Tipos `69`/`89` |
| `home_1h_totals` / `away_1h_totals` | FortunaSK `00-2j`/`00-2k`, MonacoBetSK `265`/`270`, NikeSK `4393`/`4396`, Synottip `70`/`71` *(no Tipos `70`/`71`)* |
| `home_2h_totals` / `away_2h_totals` | FortunaSK `00-3c`/`00-3d`, MonacoBetSK `304`/`305`, NikeSK `4395`/`4397`, Synottip `90`/`91` *(no Tipos `90`/`91`)* |
| `btts` / `1h_btts` / `2h_btts` | FortunaSK `00-1c`/`00-2n`/`00-3g`, MonacoBetSK `636`/`279`/`309`, NikeSK `122`/`168`/`169`, Tipos `36`/`74`/`94` |
| `ah` | FortunaSK `ufo:mtyp:00-0b`, MonacoBetSK `604`, NikeSK `458`, Synottip `24` *(no Tipos `24` — čl. 11/8/d)* |
| `1h_ah` / `2h_ah` | FortunaSK `00-2h`/`00-37`, Synottip `68`/`85` *(no Tipos `68`/`85`)* |
| `eh` / `1h_eh` / `2h_eh` *(R19)* | FortunaSK `00-61`/`00-5z`/`00-60`, Synottip `22`/`169`/`487`, Tipos `22`/`169`/`487` *(non-zero int only; Tipos čl. 11 písm. c)* |
| `dc` / `1h_dc` / `2h_dc` *(R19 cross/axis)* | Tipos `20`/`66`/`82`, NikeSK `361`/`223`/`374`, MonacoBetSK `581`/`692`/`292` *(FortunaSK DC held; no Synottip/Tipsport/Stake)* |
| `dnb` / `1h_dnb` / `2h_dnb` *(R19 cross/axis)* | NikeSK `627`/`657`/`658`, MonacoBetSK `587`/`695`/`294` *(ONLY Niké §14/10 × PERIX; no Tipos/Fortuna/Synottip/Tipsport/Stake)* |
| `margin` *(R19 axis)* | FortunaSK `ufo:mtyp:00-09`, Tipos `23` |
| `range` / `1h_range` / `2h_range` | FortunaSK `00-24`/`00-29`/`00-2a`+`00-3e`, Tipos `29`+`32`/`72`/`92`, NikeSK `3727`+`3728` *(R24, iba celý zápas; no Tipos team `30`/`31` or `55`)* |
| `x:h2h&totals` *(R19 combo)* | FortunaSK `00-1l`, Tipos `44`, Synottip `44`, NikeSK `3128`, MonacoBetSK `650` |
| `x:1h_h2h&h2h&1h_totals` *(R19 combo)* | FortunaSK `00-2v`, Tipos `485`, Synottip `485`, MonacoBetSK `874` |
| `x:1h_h2h&h2h&totals` *(R19 combo)* | Tipos `484`, Synottip `484`, MonacoBetSK `873` |
| `x:1h_h2h&h2h` *(R19 combo)* | FortunaSK `00-1n`, Tipos `46`, Synottip `46`, NikeSK `115` |
| `x:2h_h2h&2h_totals` *(R19 combo)* | FortunaSK `00-20`, Tipos `248`, Synottip `248` |
| `x:h2h&btts` / `x:1h_h2h&1h_btts` *(R19 combo)* | FortunaSK `00-1j`/`00-2q`, Tipos `42`/`77`, NikeSK `810` *(match only; ZERO BTTS combos for Synottip)* |
| `x:totals&btts` / `x:1h_btts&2h_btts` *(R19 combo)* | FortunaSK `00-1k`/`00-26`, Tipos `43`/`57`, NikeSK `3731` *(match only; ZERO BTTS combos for Synottip)* |

### `icehockey` (77 rules, 26 markets; 85 pairs; 60-min regulation & periods ONLY)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h_regtime` | FortunaSK `ufo:mtyp:0w-00`, MonacoBetSK `562`, NikeSK `363`, Synottip `19`, Tipos `19`, TipsportSK `WINNER_3W-1/1`, TipsportSK `WINNER_WHOLE_MATCH` |
| `rt_totals` | FortunaSK `ufo:mtyp:0w-05`, MonacoBetSK `614`, NikeSK `4135`, Synottip `25`, Tipos `25` |
| `home_rt_totals` / `away_rt_totals` | FortunaSK `0w-06`/`0w-08`, MonacoBetSK `619`/`624`, NikeSK `621`/`622`, **Synottip `27`/`28` *(R19)*** *(no Tipos `27`/`28`)* |
| `rt_ah` | FortunaSK `ufo:mtyp:0w-04`, NikeSK `459`, Synottip `24` *(no Tipos `24`)* |
| `rt_btts` | FortunaSK `ufo:mtyp:0w-0b`, NikeSK `654`, Tipos `36` |
| `p1_h2h` / `p2_h2h` / `p3_h2h` | FortunaSK `ufo:mtyp:0w-0j`, NikeSK `383`/`384`/`385`, Tipos `105` |
| `p1_totals` / `p2_totals` / `p3_totals` | FortunaSK `ufo:mtyp:0w-0l`, NikeSK `389`/`390`/`391`, Tipos `107`/`108`/`109` |
| `home_p1_totals` / `home_p2_totals` | FortunaSK `ufo:mtyp:0w-0m`, NikeSK `10548`/`10550` *(no Tipos `430..442`; no p3 fixture)* |
| `away_p1_totals` / `away_p2_totals` | FortunaSK `ufo:mtyp:0w-0n`, NikeSK `10549`/`10551` *(no Tipos `430..442`; no p3 fixture)* |
| `p1_btts` / `p2_btts` / `p3_btts` | FortunaSK `ufo:mtyp:0w-0o`, NikeSK `3184`/`4131`/`4132`, Tipos `110` |
| `dc` / `p1_dc` / `p2_dc` / `p3_dc` *(R19 cross/axis)* | Tipos `20`/`117`, NikeSK `363`/`383`/`384`/`385`, MonacoBetSK `585` *(match only)* |
| `dnb` *(R19 cross/axis)* | NikeSK `636`, MonacoBetSK `592` *(ONLY Niké × PERIX)* |
| `rt_margin` *(R19 axis)* | FortunaSK `ufo:mtyp:0w-03`, Tipos `23` |
| `x:h2h_regtime&rt_totals` *(R19 combo)* | FortunaSK `ufo:mtyp:0w-0c`, Tipos `44`, MonacoBetSK `652` |

### `basketball` (53 rules, 19 markets; 57 pairs; regulation 1X2/1H/Q1–Q3 & explicit OT totals/AH ONLY)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h_regtime` | FortunaSK `ufo:mtyp:0i-00`, MonacoBetSK `558`, NikeSK `365`, Synottip `19`, Tipos `19`, TipsportSK `WINNER_3W-1/1`, TipsportSK `WINNER_WHOLE_MATCH` |
| `1h_h2h` | MonacoBetSK `684`, NikeSK `173`, Tipos `64` |
| `q1_h2h` / `q2_h2h` / `q3_h2h` | NikeSK `175`/`176`/`177`, Tipos `187` *(no Q4 / 2H)* |
| `pts_totals` | FortunaSK `ufo:mtyp:0i-07`, MonacoBetSK `150`, NikeSK `3126`, Tipos `183` |
| `home_pts_totals` / `away_pts_totals` | FortunaSK `0i-08`/`0i-09`, MonacoBetSK `362`/`364`, NikeSK `3124`/`3125`, Tipos `184`/`185` |
| `1h_pts_totals` | FortunaSK `ufo:mtyp:0i-0k`, MonacoBetSK `263`, NikeSK `182`, Tipos `69` |
| `home_1h_pts_totals` / `away_1h_pts_totals` | MonacoBetSK `268`/`273`, Tipos `70`/`71` *(points, not goals — čl. 14/7a own-goals N/A)* |
| `q1_pts_totals` / `q2_pts_totals` / `q3_pts_totals` | NikeSK `419`/`420`/`421`, Tipos `243`/`244`/`245` |
| `home_q1_pts_totals` / `away_q1_pts_totals` | NikeSK `10326`/`10327`, Tipos `194`/`195` |
| `pts_ah` *(R19, explicit OT)* | FortunaSK `ufo:mtyp:0i-06`, NikeSK `3127`, MonacoBetSK `146` *(no Tipos `182` — čl. 11/8/d; no Synottip `182` — missing HP OT clause)* |
| `1h_pts_ah` / `q1_pts_ah` *(R19, regulation)* | FortunaSK `0i-0j`/`0i-1b`, NikeSK `10322`/`10325` *(no 2H/Q4; no Tipos `68`/`189`)* |

### `handball` (36 rules, 12 markets; 40 pairs)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h_regtime` | MonacoBetSK `563`, NikeSK `364`, Synottip `19`, Tipos `19`, TipsportSK `WINNER_3W-1/1`, TipsportSK `WINNER_WHOLE_MATCH` |
| `1h_h2h` / `2h_h2h` | MonacoBetSK `686` (1H), NikeSK `200`/`201`, Tipos `64`/`81` |
| `rt_totals` | FortunaSK `ufo:mtyp:0y-05`, MonacoBetSK `615`, NikeSK `205`, Synottip `25`, Tipos `25` |
| `home_rt_totals` / `away_rt_totals` | FortunaSK `ufo:mtyp:0y-06`/`0y-07`, MonacoBetSK `620`/`751`, NikeSK `209`/`210` *(no Tipos `27`/`28`)* |
| `1h_totals` | NikeSK `206`, Tipos `69` |
| `rt_ah` | FortunaSK `ufo:mtyp:0y-04`, NikeSK `409`, Synottip `24` *(no Tipos `24`)* |
| `dc` / `1h_dc` / `2h_dc` *(R19 cross/axis)* | Tipos `20`/`66`/`82`, NikeSK `364`/`200`/`201`, MonacoBetSK `586` *(match only)* |
| `x:h2h_regtime&rt_totals` *(R19 combo)* | Tipos `44`, MonacoBetSK `653` |

### `tabletennis` (7 rules, 2 markets; 11 pairs; `postponement` ALWAYS `unverified`)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h` | FortunaSK `ufo:mtyp:0j-00`, MonacoBetSK `1211`, NikeSK `2782`, Synottip `2`, Tipos `2` |
| `pts_totals` | MonacoBetSK `382`, Tipos `197` |

### `tennis` (8 rules, 3 markets; 8 pairs; `postponement` ALWAYS `unverified`)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `h2h` | FortunaSK `ufo:mtyp:0x-01`, NikeSK `367`, Synottip `2`, Tipos `2` |
| `set1_h2h` / `set2_h2h` | NikeSK `235`/`236`, Tipos `6` *(match/set winner only; games/sets totals & AH excluded for tiebreak/super-tiebreak)* |

### `volleyball` (11 rules, 4 markets; 10 pairs; sets 1–3 ONLY — immune to golden set)
| Market | Promoted `(Bookmaker, type_id)` |
|---|---|
| `set1_h2h` / `set2_h2h` / `set3_h2h` | NikeSK `217`/`218`/`219`, Tipos `6`, **MonacoBetSK `521` *(R19, sets 1–3 ONLY; sets 4–5 excluded)*** |
| `set1_pts_totals` | NikeSK `230`, Tipos `266` |

---

## 4. Honest `postponement_status` Invariant

| Bookmaker | Family | Proven Calendar Postponement Window | Game Plan Clause |
|---|---|---|---|
| `FortunaSK` | `Fortuna` | `D+1` (midnight next day) | HP FORTUNA SK `§13.1.f`, `§14.1`, `§14.2` |
| `Tipos` | `Tipos` | `D+2` (two calendar days) | HP TIPOS `čl. 14/9`, `čl. 14/10` |
| `NikeSK` | `Nike` | `24h` | HP Niké `§14.1` |
| `MonacoBetSK` | `PERIX` | `12h` | HP PERIX `čl. 7.1` |
| `TipsportSK` | `Tipsport` | `12h` | HP Tipsport SK `§14.1` |
| `Stake` | `Stake` | `48h` (`soccer`/`volleyball` only) | R12 baseline (`settlement_tiers.py`) |
| `Synottip` | `Synottip` | `None` (ambiguous `§13.1.f` vs `§14.1`) | HP SYNOTtip 2026 `§13.1.f` vs `§14.1` |

- On `soccer`, `icehockey`, `basketball`, `handball`, and `volleyball`: when ≥2 distinct known windows collide, `postponement = 'different'`; otherwise `'unverified'`.
- On `tennis` and `tabletennis`: `postponement` is **always** `'unverified'` (tournament/completion postponement rules differ from standard calendar windows).
- Matching single windows (e.g. `MonacoBetSK 12h` + `TipsportSK 12h`) **still** return `postponement = 'unverified'` (matching a single window does not prove full interruption/venue-change equivalence).
- **`postponement` is NEVER `'verified'`.**

---

## 5. Explicit Negative Ledger (351 / 683 Simple Pairs + Unproven Families)

Every remaining unverified pair in the simple-market universe (`351 / 683`) AND every excluded cross/combo/new-R19 family is intentionally kept `completed='unverified'` for a documented reason:

| Count (Simple) | Category | Evidence / Reason for Keeping `unverified` |
|---:|---|---|
| 93 | `Tipsport_remaining_unproven` | Okrem výsledku riadneho času a doložených futbalových `ASIAN_TOTAL-1/1` z detailu ostávajú neoverené najmä pohľady, tímové súčty, polčasy, predĺženie, handicapy a iné športy bez konkrétneho dôkazu. |
| 75 | `Stake_rules_not_in_repo` | Stake sportsbook settlement rules are not in the repository (`stake/mapping.py:15,68-69`, `docs/Stake/README.md:30`); only R12 `soccer h2h` retained. |
| 48 | `TIPOS_team_goal_totals_14_7a_own_goals` | HP TIPOS `čl. 14/7a` excludes own goals from team goal totals (`27/28/70/71/90/91/430..442`) and team exact goals (`30/31`). |
| 40 | `TIPOS_handicap_11_8_d_contradiction` | HP TIPOS `čl. 11/8/d` literal contradiction on 2-way Asian handicap at `+0.5` (`settlement_rules.py:55-64`, `settlement_tiers.py`). *(3-way EH `22/169/487` is governed separately by `čl. 11 písm. c`.)* |
| 39 | `Fortuna_no_real_fixture_for_native_title` | Fortuna handball `0y-00/0c/0g/0i/0f`, basketball `0i-0h/0b/0c/0l/0m/0o/0p`, tabletennis `0j-02..0c`, volleyball `0m-*`, and tennis `0x-0e/3o/02..0i` lack real recorded/live-verified Fortuna titles (`0i-06`, `0i-0j`, `0i-1b` promoted after live passive verification). |
| 18 | `tennis_tiebreak_super_tiebreak_unproven` | Tennis games/sets totals & handicaps depend on tiebreak/super-tiebreak counting (`Niké §14/5` vs `Fortuna §14.15` vs `TIPOS` unproven); MonacoBet Tennis has no HP verification (`monacobet/INTEGRATION.md:59`). |
| 16 | `volleyball_golden_set_risk` | Match-level volleyball markets (`h2h`, `pts_totals`, `sets_totals`, `ah`) and sets 4–5 can be affected by golden sets (`nike/mapping.py:114-117,206-208`). |
| 10 | `basketball_2way_OT_draw_without_OT` | Two-leg basketball ties can end in a draw without overtime (`settlement_tiers.py`, `settlement_tests.py:349-353`); basketball 2H/Q4 OT inclusion unproven. |
| 7 | `icehockey_OT_shootout_divergence` | Ice hockey OT/shootout markets (`h2h`, `totals`, `ah`, `crossot_*`) diverge on shootout decisive-goal counting and draw-void rules (`nike/mapping.py:97-98,120-121`, `synottip/mapping.py:193-194`, `fortuna/mapping.py:88`). |
| 3 | `Fortuna_icehockey_period_ah_or_p3_team_unobserved_fixture` | Fortuna `0w-0r` (period AH) and `p3` team totals not observed with cross-book counterpart in recorded fixtures. |
| 2 | `Synottip_basketball_OT_points_clause_missing` | `synottip/mapping.py:197-199` explicitly notes HP SYNOTtip 2026 lacks a written clause confirming OT points count for `182/183/184/185`. |
| **351** | **TOTAL SIMPLE NEGATIVE** | `332 verified + 351 negative = 683 / 683` exact partition. |

Additional non-simple families explicitly held `completed='unverified'`:
- **Unproven DNB / DC / BTTS / Cross / Line-Pair Traps:** `Tipos` DNB (`21/67/83/112/188` — no HP definition), `FortunaSK` DNB & DC (`00-03/00-01/...`), `Synottip` DC/DNB/BTTS & ALL Synottip BTTS combos (`20/21/36/42/43/57/74/77/94/110/117/247`), `crossot_*`, plain `~` line-pairs without `=`, `dc` self-pairing (`dc=1X~dc=X2`), Tipos `55` multigoals, and `.0/.25/.75` 2-way lines.
- **New R19 Candidate Families (0 Cross-Book HP Proof):** Corners (`corners`), Cards/Bookings, Odd/Even (`oddeven` — `0:0` parity unproven outside Niké), Shots/Offsides/Fouls/Player Props, and Esports (`esports` match/maps/rounds).

---

## 6. `lab-lean/main` (`55f3740`) & R19 Soundness Checklist

| Bug / Invariant | Implementation | Parity & Tests |
|---|---|---|
| **BUG-04**: 3+ bookmaker & composite-axis `INCOMPATIBLE` propagation | `surebet/settlement.py:109-125` (`settlement_status`): checks all `k=2..len(fams)` subsets across `(fam, *mkt_fams)` for `INCOMPATIBLE` even if an exact tuple exists in `EVIDENCE`; never upgrades `UNVERIFIED` to `VERIFIED`. | `test_incompatible_propagates_to_three_bookmakers` + Suite 5A **PASS**. |
| **`R19-COMBO-SETTLEMENT-3`**: Combo constituent family `INCOMPATIBLE` & `risk_lines` propagation | `surebet/settlement.py:43-58` (`market_families`): expands `x:*` combos to `["combo", *sorted_constituent_families]` via `markets.combo_parts()`, so `settlement_status` inherits any constituent (`h2h`, `totals`, `btts`) `INCOMPATIBLE` across all `k>=2` bookmaker subsets and `risk_lines` preserves BUG-06 across constituent families. | `test_combo_settlement_incompatibility_propagation` + Suite 5A/5C **PASS**. |
| **BUG-05**: Missing bookmaker profile in `pair_status` | `surebet/settlement_profiles.py:176-195` (`pair_status`): **0-line diff** vs `lab-lean/main`; `APPROVALS == {}`, `SIGNOFFS == {}`. | `test_pair_status_missing_profile_never_verified` + Suite 5B **PASS**. |
| **BUG-06**: Multi-family axis & combo `risk_lines` | `surebet/settlement.py:67-76` (`risk_lines`): inspects `set(market_families(market))`, preserving `regulation_vs_overtime` & `postponement` for composite axis and combo markets. | `test_risk_lines_multi_family_axis_markets` + Suite 5C **PASS**. |
| **Two-Tier N-way & Cross-Market `INCOMPATIBLE` monotonicity** | `surebet/settlement_tiers.py` (`_completed`, `_completed_cross`, `settlement_tiers`): evaluates proven leg conflicts (`len({k for k, _ in proven}) > 1` on simple/combo 2..18-leg markets; mismatched `axis_dim` or wrong slot `proven_key` on cross/axis markets) **before** `if not all_known or not all(proofs)`, so a proven conflict is never masked by an unproven, unknown, or live leg; mixed reg+OT combo parts rejected; `.5`-only strictly preserved for all 2-way totals/handicaps. | `test_settlement_tiers_3way_incompatible_propagation`, `test_settlement_tiers_r19_eh_combos_cross_and_bball_ah`, Suite 5E **PASS**. |
| **Tipos AH Conservation (`settlement_rules.py`)** | `surebet/settlement_rules.py:147-163`: **0-line diff** vs `lab-lean/main`. | `settlement_rules_tests` + Suite 5D **PASS**. |

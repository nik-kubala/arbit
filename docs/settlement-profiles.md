# Profily vyhodnotenia stávok (D5 fáza 2 / WP3.3, plán 8.9)

Každý profil = (stávkovka × šport × rodina trhu) + hodnoty rizikových faktorov z taxonómie
`surebet/settlement.py::RISKS`, každá hodnota s dôkazom z repozitára (žiadny web zber).
Neznámy faktor (`None`) znamená: riziko ostáva otvorené a pár nemôže byť `verified`.

- **Dáta:** `surebet/settlement_profiles.py` (`PROFILES`, `APPROVALS`, `SIGNOFFS`).
- **Odvodenie:** `compatibility_table()` – deterministické, volané pri importe `settlement.py`
  do `settlement.EVIDENCE`; program vo fáze 3 z nej číta.
- **Testy:** `surebet/settlement_tests.py` (plán 11.8, fáza 2 aj 3), spúšťa `python -m surebet.tests`.

## Pravidlá odvodenia (deterministické)

| Podmienka | Status |
|---|---|
| menej ako 2 rodiny stávkoviek, alebo profil nejakej zúčastnenej chýba | `unverified` |
| dva rôzne **doložené** hodnoty jedného faktora medzi zúčastnenými stávkovkami | `incompatible` |
| hociktorý relevantný faktor neznámy (`None`) | `unverified` |
| zhoda na všetkých relevantných faktoroch **a** schválenie recenzenta (`APPROVALS`) | `verified` |
| zhoda bez schválenia | `unverified` |

Relevantné faktory určuje `settlement.risk_lines` (rovnaká logika ako v správe používateľovi):
tenis/stolný tenis `h2h`,`set1` → retirement, player_not_starting, min_duration;
hokej/basketbal/hádzaná/esports `h2h` (bez rt_) → regulation_vs_overtime;
`crossot`/`cross`/`dnb` → regulation_vs_overtime, postponement.

## Zoznam profilov (31)

| # | Stávkovka | Šport | Rodina | Doložené faktory | Dôkaz (revízia) |
|---|---|---|---|---|---|
| 1 | Tipos | tenis | h2h | retirement=at_odds | INTEGRATION.md:127,137,182 – herný plán čl. 11, 14 b; skreč kurz 1.00 (2026-11-18) |
| 2 | Tipos | stolný tenis | h2h | retirement=at_odds | INTEGRATION.md:127,137,182 (2026-11-18) |
| 3 | Tipos | hokej | h2h | — (rodina mieša h2h OT aj h2h_regtime) | INTEGRATION.md:127,137 – typy 19, 100–102 (2026-11-18) |
| 4 | Tipos | hokej | crossot | regulation_vs_overtime=overtime | INTEGRATION.md:137 – vrátane predĺženia a nájazdov, čl. 14 g (2026-11-18) |
| 5 | Tipos | basketbal | h2h | — (typ 19 riadny čas vs. typ 13 vrátane predĺženia) | INTEGRATION.md:127,138 (2026-11-18) |
| 6 | Tipos | hádzaná | h2h | — (riadny čas doložený, predĺženie nie) | INTEGRATION.md:127 – čl. 11 (2026-11-18) |
| 7 | Tipos | futbal | h2h | postponement=?, regulation_vs_overtime=regulation | INTEGRATION.md:127 – typ 19, čl. 11+14 a (2026-11-18) |
| 8 | Tipos | futbal | dc | regulation_vs_overtime=regulation | INTEGRATION.md:127 – typ 20, čl. 11 (2026-11-18) |
| 9 | Tipos | futbal | dnb | regulation_vs_overtime=regulation | INTEGRATION.md:129 – typ 21, legacy kód (2026-11-18) |
| 10 | Tipos | futbal | totals | regulation_vs_overtime=regulation | INTEGRATION.md:131 – typ 25, góly len v riadnom čase (2026-11-18) |
| 11 | Tipos | futbal | ah | regulation_vs_overtime=regulation | INTEGRATION.md:130 – typ 24, čl. 11 c/d (2026-11-18) |
| 12 | Tipos | futbal | btts | — (odloženie neznáme) | INTEGRATION.md:133 – typ 36, čl. 11 h (2026-11-18) |
| 13 | Fortuna | futbal | h2h | regulation_vs_overtime=regulation | INTEGRATION.md:112 – 0w-00 „riadny čas, 1/0/2“ (HAR, 2026-11-18) |
| 14 | Fortuna | futbal | dc | regulation_vs_overtime=regulation | INTEGRATION.md:114,123 – 0w-01 dvojtip riadny čas (2026-11-18) |
| 15 | Fortuna | futbal | dnb | regulation_vs_overtime=regulation | INTEGRATION.md:121 – 00-03 (z produkce, vyhodnotenie neoverené) |
| 16 | Fortuna | futbal | totals | — (00-0u z produkcie) | INTEGRATION.md:122 (2026-11-18) |
| 17 | Fortuna | futbal | btts | — | INTEGRATION.md:125 – 00-1c z produkcie (2026-11-18) |
| 18 | Fortuna | hokej | h2h | — (rodina mieša 0w-00 a 0w-0d) | INTEGRATION.md:112-113 (2026-11-18) |
| 19 | Fortuna | hokej | crossot | regulation_vs_overtime=overtime | INTEGRATION.md:113 – 0w-0d vrátane predĺženia a nájazdu (HAR) |
| 20 | Fortuna | tenis | h2h | — (0x/0j winner/2/match/na; skreč nedoložený) | INTEGRATION.md:133-137 (web 3. 11. 2026, nie HAR) |
| 21 | Bet365 | futbal | h2h | regulation_vs_overtime=regulation | COVERAGE.md:442 – natívny typ 40, pravidlá výsledku zápasu (2026-11-18) |
| 22 | Bet365 | futbal | dc | — (pravidlá dc nedoložené osobitne) | COVERAGE.md:442 (2026-11-18) |
| 23 | Bet365 | futbal | totals | — | COVERAGE.md:442 (2026-11-18) |
| 24 | Bet365 | futbal | ah | — | COVERAGE.md:442 (2026-11-18) |
| 25 | Bet365 | hokej | h2h | — (typy bez spojenia s pravidlami OT) | COVERAGE.md:444 – hokejové pravidlá nedoložené k typom (2026-11-18) |
| 26 | Bet365 | tenis | h2h | — (žiadne doložené pravidlá) | COVERAGE.md:444 (2026-11-18) |
| 27 | Tipsport | tenis | h2h | — (význam trhu doložený, skreč/odstúpenie nie) | COVERAGE.md:67 – winner/2/match/na (2026-11-17) |
| 28 | Tipsport | stolný tenis | h2h | — | COVERAGE.md:67 (2026-11-17) |
| 29 | Tipsport | esports | h2h | — | COVERAGE.md:67 (2026-11-17) |
| 30 | Tipsport | hokej | h2h | — (3-way riadny čas doložený, 2-way OT nejasný) | COVERAGE.md:67 + docs/tipsport-known-issues.md:137-138 (2026-11-18) |
| 31 | Tipsport | futbal | h2h | — (legacy prevzaté, NEOVERENÉ voči pravidlám) | COVERAGE.md:68 (2026-11-17) |

Pozn.: celkom 31 profilov (12 Tipos, 8 Fortuna, 6 Bet365, 5 Tipsport) a 29 odvodených párov.

## Odvodená tabuľka (29 párov; fáza 2)

Kým žiadny relevantný faktor nie je u **oboch** stávkoviek páru doložený a zhodný, a kým
revízor schválenie nezapíše do `APPROVALS`, je celý stĺpec `unverified`:

- žiadne `verified` (0 schválení, `APPROVALS = {}`),
- žiadne `incompatible` (žiadny pár nemá rozporné doložené hodnoty),
- 29 × `unverified`.

Príklad doloženého rozporu, ktorý zatiaľ v dátach **neexistuje**: Tipos tenis retirement=at_odds
vs. hypotetická stávkovka s retirement=loss. Keď taký dôkaz pribudne, odvodenie ho automaticky
označí `incompatible` (metóda `pair_status`, test `test_derivation_rules`).

## Tienová správa (fáza 3, čo by sa zmenilo)

```bash
python -m surebet.settlement report --history surebets_history.jsonl [--out report.json]
```

Počíta z potvrdenej histórie (`surebets_history.jsonl`, 1 riadok = 1 odoslaný tip):
per rozsah `sport:family` počty `verified/unverified/incompatible` → čo by odišlo do
PROVISIONAL (settlement_unverified) resp. INVALID (settlement_incompatible), keby sa rozsah
vynútil; mimo rozsahov sa nič nemení; neznáme trhy sa spočítajú osobitne (`unknown_market`),
nezahodia sa. Výstup: text + voliteľný JSON (atomic zápis cez `.tmp` + `os.replace`).

## Postup pre vlastníka: prechod do fázy 3 (WP3.5, plán 8.9)

1. **Profily pre každú produkčnú stávkovku v rozsahu** – doplniť chýbajúce profily (dnes chýbajú
   najmä Pinnacle/Orbit/Stake/crypto a LIVE zdroje); každá hodnota potrebuje dôkaz v repozitári.
2. **Schválenie kompatibility** – recenzent zapíše
   `APPROVALS[("tennis", "h2h", ("Bet365", "Tipos"))] = {"approved_by": …, "approved_at": …}`;  # športové ID = kľúče scanneru (tenis = tennis)
   páry so zhodnými dôkazmi sa stanú `verified` (odvodenie je deterministické, nič sa neprepíše).
3. **Tienová správa aspoň 14 dní** – `python -m surebet.settlement report --history …` denne;
   vlastník vidí počty demotácií per rozsah.
4. **Testy fázy 3** – `python -m surebet.tests` (sekcia 11.8: verified→CONFIRMED,
   unverified→PROVISIONAL, incompatible→INVALID, mimo rozsah nezmenené).
5. **Sign-off vlastníka na vynútenie** – zapísať
   `SIGNOFFS[("tennis", "h2h")] = {"approved_by": …, "approved_at": …}` do `settlement_profiles.py`
   (AUDIT záznam; obe polia sú povinné, inak sa rozsah odmietne). Do `.env` pridať
   `SETTLEMENT_ENFORCED=tennis:h2h`. Rozsah bez SIGNOFFS sa pri štarte
   **odmietne** s varovaním do logu a vynucovanie sa NEzapne (nič nespôsobí tichú demotáciu).
6. **Spätný krok** – odstránením rozsahu z `SETTLEMENT_ENFORCED` sa rozsah vráti do fázy 2
   (konfiguračná zmena; zaznamenať do `audit`).

Produkčný predvolený stav: `SETTLEMENT_ENFORCED` prázdne, `SIGNOFFS`/`APPROVALS` prázdne →
**nič sa nevynucuje**, všetky páry sú `unverified` a potvrdené tipy naďalej nesú varovanie
(„Pravidlá vyhodnotenia neboli overené“, `notifier.settlement_line`).

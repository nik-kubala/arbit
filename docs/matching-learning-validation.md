# Validácia učenia párovania na živých dátach Fortuna × Tipos (23. 11. 2026)

Vetva `feat/arbitrage-learning-validation` (z `feat/arbitrage-resolver` 7a49001). Cieľ: overiť
a opraviť vrstvy párovania (0 override, 1 kotva, 2 register, 3 dôkazy) a učenie aliasov na
reálnych PREMATCH/LIVE dátach Fortuna SK a Tipos. `MATCH_TIER3` zostáva vypnutý (§8).

Všetko bežalo izolovane v `/tmp/alv/…` (vlastné `match_registry.sqlite3`, žiadny `state.json`/
`sent.json`, prázdne `TELEGRAM_*`, žiadne PulseScore ani iné stávkovky, nič nenasadené).

## 1. Nástroje

- `python -m surebet.match_observe --keys fortuna,tipos --minutes 15 --every 60 --out DIR`
  – spustí adaptéry v procese, každý cyklus zapíše `snap-NNNN.jsonl.gz` (identita + ID z payloadu
  + trhy) a `metrics.jsonl` (počty, legacy vs tier 3 so samostatným registrom, časy, register).
  Odmietne adresár s `state.json`/`sent.json`.
- `python -m surebet.match_observe --eval snap-….jsonl.gz --out DIR` – held-out hodnotenie (§5).
- Gold: `python -m surebet.match_eval report -d gold=… --neutralize-phase --v2` (postup
  v `docs/matching-baseline.md` §1).

## 2. Menný priestor Sportradar ID (Fortuna × Tipos) – overené

Fortuna nesie `sportradar_ids` (detail zápasu), Tipos `StatisticsExternalId` (prematch) a
`ExternalID` (LIVE). Predtým bola Fortuna v oddelenom priestore `fortuna_sportradar` (neoverené).

Overenie na snímke run0 (265 Fortuna, 1 114 Tipos): 221 Fortuna zápasov má práve 1 ID,
986 Tipos má ID; **201 zhôd ID: 201/201 rovnaký šport, 201/201 rovnaký začiatok (rozdiel 0 s),
orientácia rovnaká 199, nejasná 2, prehodená/konflikt 0**. Tipos LIVE `ExternalID` = prematch
`StatisticsExternalId` pri tých istých zápasoch. Na run1 (1 123 × 1 090): 779 kotiev (758 rovnaká
orientácia, 20 konflikt mien – §4.3, 1 neznáma).

Zmena: `surebet/bookmakers/fortuna/mapping.py` dáva `refs={"sportradar": …}`. Synottip zostáva
neoverený. Bezpečnosť kotvy drží `anchors._decide` (`_hard_veto` mien/triedy/súťaže, iný šport
= `anchor_conflict`). Pozor: kotvy používa aj legacy cesta, takže zmena platí pre produkčné
párovanie (čo je zámer – odstraňuje 0 % kotiev medzi Fortunou a Tiposom).

## 3. Zber dát, pokrytie a doba behu

| Beh | Čas | Nastavenie | Výsledok |
|---|---|---|---|
| run0 | 5 min, 5 cyklov | 4 športy, `FORTUNA_LIVE=1`, `TIPOS_LIVE_SEC=10` | Tipos pre ~1 075, Tipos LIVE 37–39, Fortuna pre 0→265 |
| run1 | **16 min 7 s (967 s), 16 cyklov po 60 s** | všetky športy, `FORTUNA_LIVE=0`, Tipos predvolené (LIVE 3 s) | exit 0, 0 WARNING/ERROR |

Pokrytie run1 (posledný cyklus): **Fortuna prematch 1 123** (34 športov v katalógu, 27 so
zápasmi; nábeh 0 → 1 123 počas behu, plný prechod nestihol za 16 min), **Tipos prematch 1 090–1 099,
Tipos LIVE 35–40**. Exportovateľné do enginu: Fortuna 841, Tipos 1 083.

| Šport | Fortuna | Tipos |
|---|---|---|
| futbal | 494 | 501 |
| tenis | 239 | 177 |
| stolný tenis | 143 | 148 |
| hokej | 91 | 94 |
| basketbal | 67 | 80 |
| hádzaná | 47 | 62 |
| volejbal | 25 | 28 |
| e-šport | 17 | – |

**Blokátor – Fortuna natívny LIVE:** `Fortuna LIVE WS: WebSocketBadStatusException: HTTP 403`
→ `zastavené (ws_http_403)` (terminálne podľa návrhu, `surebet/fortuna/live.py`). Ide o už
zdokumentovaný Cloudflare 403 na Python WS handshake (`docs/fortuna-runbook.md`). Neobchádzalo sa;
LIVE Fortuna × Tipos párovanie preto nebolo možné overiť na živých dátach.

Metriky run1, posledný cyklus (prematch): legacy 645 párov (0,06 s), tier 3 632 párov
(kotva 598, dôkazy 34, alias 0; 0,08–0,41 s), 0 párov s odlišným Sportradar ID (oba matchery),
0 skupín > 2 členy, 20 provizórnych (anchor_conflict 14, ambiguous_event 6), iba-legacy 13,
iba-tier3 0. Register narástol: linky 1 143 → 2 166, aliasové riadky 56 → 618 (všetky zo zdroja
`anchor`), svedkovia 75 → 768, väzby súťaží 6 → 89, žiadna chyba perzistencie. run1 bežal s
opravami L1–L10, R-a–R-d; R-e/R-f vznikli z jeho záznamu a §5.1 je prepočítané finálnym kódom
nad tou istou snímkou (`snap-0015`), nie novým živým behom.

## 4. Nájdené chyby a opravy

### 4.1 Učenie a register

| # | Chyba | Dopad | Oprava |
|---|---|---|---|
| L1 | Kotva s neznámou orientáciou sa brala ako `same` a kurzy sa spojili | **falošná arbitráž** (strany prehodené) | `unknown` → nespojí sa, `ambiguous_orientation` (`anchor_tests.test_anchor_unknown_orientation_never_joins_odds`; na 7a49001 spojí) |
| L2 | Aliasy sa učili zo samotnej zhody tier 3 (3 svedkovia) | opakované neoverené zhody = dôveryhodný alias | učí sa len z overených dôkazov: tier 0 (operátor) hneď, tier 1 (kotva s overeným priestorom) 1× pri lexikálnej väzbe, inak 2×; tier 3 = len kandidát (`candidate_aliases()`) |
| L3 | Zhoda cez už naučený alias sa rátala ako nový svedok | samo-posilňovanie | svedkovia len z verdiktov skutočne použitých v cykle; páry rovné cez alias sa nezapisujú |
| L4 | `revoke_alias` nechal svedkov → ďalší cyklus alias obnovil | odvolanie nefungovalo | maže svedkov, linky celej entity a pridá blok `override scope=alias` (aj po reštarte) |
| L5 | In-memory aliasový riadok bez `id` → `KeyError` v `alias_ids()` v `try/except` | **po prvom naučení aliasu v procese sa ticho prestali zapisovať všetky linky cyklu** až do reštartu | `id` sa doplní; regresia v `alias_tests` (linky sondy existujú) |
| L6 | `_write_alias_row` UPDATE oživil odvolané riadky → porušenie unikátnosti | pád zápisu | UPDATE len `status='active'` |
| L7 | Tranzitívne zlúčenie A~B, B~C ⇒ A~C | spojenie nesúvisiacich tímov | `_transitive_ok`: nový člen musí mať priameho overeného svedka alebo E2+ ku každému členovi |
| L8 | Krátke meno ⊂ dlhé (Cerro ⊂ Cerro Porteño) z kotiev | R2 cez alias | `_short_subset` z kotiev nikdy nepovýši |
| L9 | Operátorský verdikt nikdy nevytvoril alias | chýbala cesta operátora | override pair same → svedok tier 0 → alias zdroja `review` |
| L10 | `alias_e4` dotazy zvyšovali počítadlo hitov | skreslená štatistika | `count=False` pri učení |

### 4.2 Rozpoznanie (tier 3 aj legacy)

| # | Chyba (živé dáta) | Prípadov | Oprava |
|---|---|---|---|
| R-a | Tipos tenis „Priezvisko, Meno“ → tím, iniciála „C.“/„B.“ = rezerva | 12 | `_looks_person` (čiarka, koncové iniciály); v tenise stačí jedna strana v tvare osoby |
| R-b | „ženy“ v lige s diakritikou sa neskúmalo → gender_ambiguous; **latentné falošné spojenie** ženského tímu (značka len v lige) s mužským | 11 | `_words` bez diakritiky; test ženy-vs-muži nikdy confirmed |
| R-c | Súťaž sa porovnávala `competition_id` (Tipos `xx437` vs Fortuna `ufo:tour:…`) → nikdy nezávislé potvrdenie medzi knihami | všetky E2 | porovnáva sa text ligy; plus naučená väzba súťaží (§6) |
| R-d | „1. Sev.Macedónsko“ vs „Severné Macedónsko“ → veto súťaže | 1 | krajiny sa porovnávajú ako množina slov |
| R-e | „Taliansko / Serie B“ → celá liga B-tím → squad veto | 5 | písmeno divízie v lige nie je B-tím (meno „Slavia B“ áno) |
| R-f | „Tu L.“ vs „Tu, Li“ = konflikt iniciál; 4-slovné priezvisko s „B.“ = B-tím | 2 | iniciála ako predpona mena nie je konflikt; „Pliskova Ka./Kr.“ zostáva konfliktom |

Regresné testy: `matching_tests.RealDataRegressions` (7 testov; prvých 5 zlyhá na 7a49001).

### 4.3 Konflikty kotiev (rovnaké Sportradar ID, veto) – ponechané

20 na run1: premenované tímy (Hradec Králové/Mountfield HK, Langnau/SCL Tigers, Perm/HK Molot,
SKA Neva/SKA-VMF, Grazer AK/GAK 1902 …) – správne skončia ako review, nie confirmed; 2 zjavne
chybné ID v zdroji (Vanraure – FC Jurong vs Albirex Niigata; Grosseto – Monterosi vs Guidonia)
– veto ich zachytilo; „Legia W.“ (W. = Warszawa čítané ako ženy) – neopravené.

## 5. Metriky pred/po

### 5.1 Reálne dáta, held-out (run1 `snap-0015`, Fortuna × Tipos prematch)

Pravda = spoločné Sportradar ID (overené §2); negatívy = oba majú ID, rôzne, zhodný šport a čas
±15 min. Delenie train/test = sha1(ID) mod 2 (zápas je celý v jednej časti). Matchery bežia
**bez ID** (meria sa rozpoznanie), „s ID“ = s kotvami. 779 pozitív (test 376), 446 negatív.

| Matcher | Recall všetko | Recall test | Abstencie | Bez kandidáta | False merge | Zlá orientácia | Precision |
|---|---|---|---|---|---|---|---|
| legacy pred (7a49001) | 0,932 | 0,907 | 20 | 33 | 0 | 0 | 1,0 |
| legacy po | 0,964 | 0,952 | 1 | 27 | 0 | 0 | 1,0 |
| tier 3 pred | 0,619 | 0,582 | 219 | 78 | 0 | 0 | 1,0 |
| tier 3 po | 0,791 | 0,769 | 110 | 53 | 0 | 0 | 1,0 |
| tier 3 po + register naučený z train | – | **0,848** | 30 | 27 | 0 | 0 | 1,0 |
| tier 3 po + register, train (memorizácia) | 0,886 (train) | – | 22 | 24 | 0 | 0 | 1,0 |
| legacy po, s ID | 0,973 | – | 21 | – | 0 | 0 | 1,0 |
| tier 3 po, s ID | 0,950 | – | 31 | 8 | 0 | 0 | 1,0 |

„Pred“ s ID je umelé (snímka už má Fortuna ID v priestore `sportradar`; v produkcii 7a49001 by
Fortuna × Tipos nemali žiadnu kotvu). Čas resolve: legacy 0,14 s, tier 3 1,26 s bez registra,
0,31 s s registrom (2 213 zápasov).

Register 7a49001 sa z train naučil 60 aliasov (zo zhody tier 3) a test recall nezmenil (0,582).

### 5.2 Gold (104 kurátorských párov, bez ligy)

Nezmenené: tier 3 33/48 (R 0,6875, fp 0, 29 provizórnych), legacy 46/48 (fp 0). Rozbor 15 miss:
13× E2 (kvalifikátor mesta/sponzora, „Slovan Bratislava“ vs „HC Slovan“) bez nezávislého
potvrdenia – gold riadky nemajú ligu, a zhoda len časom je zámerne nedostatočná (R2 Cerro);
2× ženy vs bez značky (abstencia zámerne, legacy ich tiež nespojí). Žiadna chybná orientácia
(všetky miss = nespojené). Gold teda meria hlavne chýbajúcu metadátu, nie chybu rozhodovania;
na živých dátach s ligou je ten istý rozdiel menší (§5.1). Prahy sa neznižovali; R1–R10
(`matching_tests`, 54 testov) prechádzajú pri `MATCH_TIER3=0` aj `1`.

## 6. Učenie v čase – dôkazy

- **Generalizácia (živé dáta):** test recall 0,769 → 0,848 (+30 párov) po naučení registra iba
  z train kotiev. Rozklad: **30/30 ziskov z naučených väzieb súťaží, 0 z aliasov, 0 strát**.
  Väzba súťaže = 2 overené kotvy (rôzne zápasy) medzi `t/<liga Tipos>` a `f/<liga Fortuna>`;
  potom dodá nezávislé potvrdenie aj novým zápasom tej súťaže. Príklady: „Bayern Munchen –
  Maccabi Tel Aviv [Euroliga - muži]“ ~ „Bayern Mníchov – Maccabi Tel-Aviv [Medzinárodný / Euroliga]“;
  „Wolverhampton – Derby [2. Anglicko]“ ~ „… Derby County [Anglicko / Championship]“; „Sach T. –
  Langmo C.“ ~ „Sach, Tai Leonard – Langmo, Christian“.
- **Aliasy nezovšeobecnili v 16 min:** každý premenovaný pár mien sa v okne objavil v 1 zápase
  (209/209 pri run0), alias hits 0. Krátke varianty (Derby ⊂ Derby County) blokuje L8. Train
  memorizácia (0,886) vs test (0,848) ukazuje, že zisk nie je len pamäť zápasov.
- **Deterministická postupnosť** (`surebet/alias_tests.py` §4–§9, `MATCH_TIER3=0/1`): neznámy pár
  „Shanghai Pudong Development Bank“ ~ „Shanghai Baoshan“ (E0) → sonda nespojená; 1 kotva →
  0 aliasov; ten istý zápas znova → 0 (idempotencia, žiadne duplicitné entity); 2. nezávislá kotva
  → alias `anchor`; iný zápas s aliasom sa spojí (generalizácia), linky sa zapíšu (L5); reštart
  zachová alias aj hity; odvolanie zmaže linky a kotvy ho neobnovia (ani po reštarte), operátor
  ho vie vrátiť; tier 3 ×4 → 0 aliasov (kandidát); 2 chybné kotvy → bez tranzitívneho zlúčenia;
  väzba súťaže: 1 kotva 0, 2 kotvy → E2 sonda MATCH, iná súťaž nie, reštart, odvolanie bez obnovy.
- **Negatívny prípad:** tier 3 zhody, opakované zhody bez overenia, R2 (Cerro ⊂ Cerro Porteño),
  U19/ženy (squad konflikt) nikdy nepovýšia na alias.

Kandidáti po run1 (324 nepovýšených): short_subset 192, len tier 3 106, E0 s 1 kotvou 18,
squad 8 (časť falošných blokov: „donald m w“ – w čítané ako ženy).

## 7. Zostávajúce problémy

1. **Tier 3 recall < legacy** (test 0,769 / s registrom 0,848 vs legacy 0,952). Zvyšok: E2/E2 bez
   potvrdenia súťaže, ktorej väzba ešte nemá 2 kotvy; E1 („2 de Mayo“, „Gimnasia LP“); E0 premenované
   tímy bez ID; konflikty mien pri kotvách.
2. **Aliasy nie sú viazané na stávkovku** (`participant_alias.family` je pevne `book`). Plán:
   alias `(kniha, meno) → entita` by bezpečne odomkol krátke varianty (Derby/Derby County), ktoré
   dnes blokuje L8. Vyžaduje dodať knihu do `_evidence`/`alias_e4` (`_grades`).
3. `pair_decision` sa iba zapisuje (`lookup_pair` nemá volajúceho, `distinct` sa neukladá,
   `a_hash/b_hash` prázdne); stĺpec `fixture_link.tier` sa nezapisuje; `_ambiguity_reason`
   používa fázu-1 `_decide`.
4. Review položky vznikajú len cez `main.scan_once` (nie v `match_observe`); väzby súťaží a
   kandidátov nevidno v paneli.
5. Fortuna LIVE (WS 403) – LIVE párovanie a prechod PRE→LIVE medzi knihami neoverené na živo.
6. „Legia W.“ (W. = Warszawa) → gender veto; „Pliskova K.“ vs „Pliskova Ka.“ už nie je konflikt
   iniciál (predpona).
7. Výkon: tier 3 bez registra ~1,3 s na 2 213 zápasov (legacy 0,14 s).

## 8. Odporúčanie k Tier 3

**Nezapínať `MATCH_TIER3` v produkcii.** Precision je na živých dátach 1,0 (0 false merge, 0 zlá
orientácia na 1 225 označených pároch), ale recall na nevidených zápasoch je stále pod legacy
(0,848 s naučeným registrom vs 0,952) a gold 33/48 vs 46/48. Podmienky na zapnutie: test recall
≥ legacy pri 0 false merge na viacdennom zázname, aliasy viazané na knihu (§7.2), review
väzieb súťaží v paneli a overenie LIVE. Oprava L1 a opravy identity §4.2 (okrem R-c) sa týkajú
aj legacy cesty (legacy test recall 0,907 → 0,952, 0 false merge) a sú bezpečné bez zapnutia tier 3.

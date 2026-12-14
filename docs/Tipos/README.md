# Tipos – Wave 1 offline implementácia a integračný handoff

Dátum: 5. 12. 2026 · Stav: **offline implementácia pripravená na integráciu** (neaktívne v produkcii) · Vetva: `feat/tipos-v2-offline` · Základ Wave 0: `5b377907e7624d69e6031f7f9f26220c5308bc7f` (`feat/shared-core-contracts`)

> **Tvrdé hranice a stav produkcie:**
> - Všetky zmeny a merania vznikli **výhradne offline** (zaznamenané odpovede v `surebet/bookmakers/tipos/fixtures/`, syntetické fixtures, lokálne mocky, blokované sieťové sockety). Žiadna požiadavka nebola odoslaná na `tipkurz.etipos.sk`, `etipos.sk` ani cez server kamaráta.
> - Produkčný server `proxmox2` nebol zmenený: `surebet-server-tipos.service` ostáva `inactive (dead)` a `/var/lib/surebet-server/tipos/ACCESS-STOP` (`HTTP 302 presmerovanie -> offline.etipos.sk`) ostáva **nedotknutý**.
> - Pôvodný porovnávací audit ostáva nezmenený v [`COMPARISON.md`](./COMPARISON.md). Podrobné tabuľky benchmarkov a simulácií sú v [`BENCHMARKS.md`](./BENCHMARKS.md).

---

## 1. Prehľad zmeneného správania (offline vs. produkcia)

| Oblasť | Nasadená produkcia (`6c70d5184ddc`, neaktívna v `ACCESS-STOP`) | Wave 1 implementácia (`feat/tipos-v2-offline`, offline) |
|---|---|---|
| Zber PRE-MATCH | Jednovrstvový: úplný prechod všetkých športov a všetkých `GameIds` (`TIPOS_CYCLE_SEC`, historicky 0,215 req/s) | **Dvojvrstvový:** rýchla vrstva (`fast_cycle()`, dynamické klasifikované `GameIds`) + pomalšia úplná vrstva (`cycle()`, non-SRL ponuka) s anti-starvation |
| Dynamický výber `GameIds` | Union všetkých `AvailableGames` na každú stránku | Rýchla vrstva: automaticky z `mapping.classified_game_ids(sport_id)` (158 pravidiel v 7 športoch); úplná vrstva: kompletný union |
| Časové pečiatky a čiastočné odpovede | Iba `Fixture.confirmed_at` pri celom športe | **Per-market `confirmed_at`** + `confirmed_by_fixture=False` pri rýchlej vrstve; aditívny merge cez `merge_partial_and_authoritative`, ochrana proti oneskoreným odpovediam |
| Stránkovanie | `PAGE = 100`, `skip += self.page` (riziko predčasného konca pri strope servera) | Predvolene `PAGE = 100`, bezpečne konfigurovateľné (`PAGE = 200`), posun `skip += len(rows)` a kontrola `UnpaginatedEventCount` |
| Klasifikácia trhov | 154 pravidiel v `mapping.RULES` | **158 pravidiel** (+4 overené pravidlá: futbal `57`, basketbal `755`/`756`, stolný tenis `692`); zachované prísne pravidlá vyhodnotenia a `Collect all, classify few` |
| Vylúčenie SRL | Zbierané (v `live_1..3` 3 zápasy) | Včasné vyradenie na úrovni kategórie aj zápasu (`is_srl_category`, `is_srl_event`, `exclude_srl=True`) + stiahnutie starých SRL zápasov (`removed`); liga `1. SRL` a e-športy chránené |
| Pamäťová efektivita | Duplikované surové slovníky v `_items` + `Fixture` v `OddsStore` + pole `Game.Info` | Kompaktný 16 B `blake2b` podpis v `_items`, internovanie reťazcov, vypustené `Game.Info` → **-45,7 % aktuálnej RAM** (`28,09 → 15,26 MiB` na 155 zápasoch) |
| Kompresia | Bez `Accept-Encoding` (IIS 10 historicky nekomprimoval) | Pridaná hlavička `Accept-Encoding: gzip, deflate` (pripravené; reálna podpora na IIS 10 ostáva na budúce autorizované overenie) |
| Wave 0 kontrakty | Pred Wave 0 | Spotrebované C1, C2 (`unified_300s` + `legacy`), C3 (overlap/capacity), C4 (`refresh` + okamžitý fail-closed `ACCESS-STOP`), C5, C7/C8 (proxy fail-closed), C9/C10 (status + review evidencia), C13 (validovaný Level 1 deep-link) |

---

## 2. Architektonická podsekcia pre Shared Core (návrh na začlenenie do `ARCHITECTURE.md`)

> *Shared Core vlastní centrálne súbory `ARCHITECTURE.md`, `SHARED_CONTRACTS.md` a `IMPLEMENTATION_PLAN.md`; nižšie je pripravený text na zapracovanie pri integrácii bez súbežnej úpravy centrálnych dokumentov.*

```markdown
### Tipos PRE-MATCH (dvojvrstvová akvizícia v2)
- **Rýchla vrstva (`fast_cycle`):** volá `GetWebStandardEvents` s dynamickými `GameIds` odvodenými z `mapping.classified_game_ids(sport_id)` (aktuálne 158 pravidiel v 7 športoch; nové pravidlá vstupujú automaticky). Každá odpoveď je čiastočná a aditívna: potvrdzuje výhradne vrátené trhy vlastným `Market.confirmed_at` (`extra["confirmed_by_fixture"] = False`), nikdy neobnovuje čas ostatných trhov ani neodstraňuje neprítomné trhy a cez `merge_partial_and_authoritative` zahadzuje oneskorené odpovede spustené pred posledným autoritatívnym prechodom.
- **Úplná vrstva (`cycle`):** zbiera kompletnú non-SRL ponuku všetkých športov z `GetWebStandardCategories` (`Collect all, classify few`). Len úplný a konzistentný prechod športu (stabilný `UnpaginatedEventCount`, posun `skip += len(rows)`) je autoritatívny pre `removed`. Anti-starvation strop zabezpečuje, že rýchla vrstva nevyhladuje úplný prechod.
- **Prístupová brána a bezpečnosť:** zachovaný `PoliteHTTP(redirects=False)`, fail-closed 3xx/401/403 → trvalý `ACCESS-STOP` s 0 ďalšími volaniami (vrátane `refresh()` a nepodporovanej/nepriradenej proxy). Produkčná služba ostáva vypnutá až do vyriešenia príčiny presmerovania `tipkurz.etipos.sk -> offline.etipos.sk` a explicitného schválenia operátorom.
```

---

## 3. Požiadavky na zmeny u vlastníkov zdieľaných vrstiev (Contract Change Requests)

1. **Shared Core — potvrdenia jednotlivých trhov (R3):** Pri nezmenenom obsahu posiela adaptér v `Batch.market_confirmed` identitu zápasu, trhu a čas pozorovania. Zmena obsahu alebo identity vyžaduje celý zápas. Platí aj pre neúplné stránky pri vypnutom `fast_cycle`. Ak úplný detail dorazí po novšej čiastočnej odpovedi, zlúčený zápas už nemá príznak `partial_overview`. Čas hlavičky neklesá a nepotvrdzuje ostatné trhy.
2. **Shared Core — `surebet/bookmaker_config.py` & `surebet/config.py` (konfigurácia a reálny proxy transport):**
   - Vystaviť v centrálnej schéme voliteľné parametre pre Tipos: `fast_cycle_sec` (predvolene `0` v legacy, odporúčané `45.0` po aktivácii), `page` (predvolene `100`, testovateľné `200`), `exclude_srl` (predvolene `True`), `freshness_mode` (`legacy` | `unified_300s`).
   - Napojiť `ProxySpec` priamo do `PoliteHTTP` transportu (v adaptéri je aktuálne pripravený fail-closed guard: ne-direct proxy bez transportu vráti `blocked`/0 volaní a nikdy nespadne na direct).
3. **Matching — `surebet/matching/` (sesterský feed Tipos/Synottip a spoločná Review Queue):**
   - Tipos a Synottip zdieľajú platformu a číselník `GameIds`, no spoločná platforma nedokazuje zhodné ceny ani spoločnú dostupnosť. Tipos adaptér poskytuje natívne `type_id`, per-market `confirmed_at`, prísny `OfferItemState` a zoskupené záznamy cez `TiposAdapter.market_review_evidence()` pripravené pre spoločnú Review Queue (`C10`).

---

## 4. Odporúčaná stratégia tempa (offline simulácia, bez zmeny produkcie)

| Profil | Rozpočet / strop | Fast cyklus | Full cyklus | Simulovaná čerstvosť fast trhov (p50 / p95) | Odhad prenosu (nekomprimovaný / hyp. gzip 3,81×) | Poznámka |
|---|---|---|---|---|---|---|
| Historická produkcia (`S0`) | 0,215 req/s (merané 28.–30. 11.) | – | ~180 s | 90,7 s / 172,3 s *(sim.)*; 73,0 s / 73,6 s *(hist. p0)* | 644 MB/h *(merané)* / – | Bez rýchlej vrstvy |
| **Odporúčaný štart po obnove (`S2`)** | **0,50 req/s** (konzervatívny štart) | **45 s** | **240 s** | **24,0 s / 53,0 s** | 751,5 MB/h / ~197 MB/h* | ~0,375 efekt. req/s (1 350 req/h) |
| **Odporúčaný prevádzkový strop (`S3`)** | **1,00 req/s** (strop; technický rozpočet 2,0 req/s) | **30 s** | **180 s** | **18,1 s / 54,5 s** | 1 002 MB/h / ~263 MB/h* | ~0,50 efekt. req/s (1 800 req/h) |
| Hypotéza `PAGE=200` (`S5`) | 0,50 req/s | 45 s | 240 s | 23,9 s / 52,8 s | 751,5 MB/h / ~197 MB/h* | 1 035 req/h (-23 % požiadaviek), **vyžaduje živé overenie** |

*\*Hypotetický gzip pomer 3,81× z offline merania nad fixtures; IIS 10 historicky `Accept-Encoding` ignoroval – reálny prenos pred overením treba rátať nekomprimovaný.*

---

## 5. Budúci postup nasadenia a návratu (len dokumentácia – NEVYKONÁVAŤ teraz)

> **Prerekvizity pred akýmkoľvek krokom:**
> 1. **Vyriešenie príčiny prístupovej brány (`302 -> offline.etipos.sk`):** príčina z 30. 11. 2026 ostáva hypotézou (IP/datacenter brána vs. objem dát). Bez objasnenia a potvrdenia oprávneného prístupu sa `ACCESS-STOP` nemaže a služba sa nespúšťa.
> 2. **Dokončenie integrácie Shared Core + Matching:** zlúčenie Wave 1 vetiev do spoločnej integračnej vetvy, zladenie `bookmaker_config.py` / `store.py` a zelené integračné testy.
> 3. **Explicitné schválenie operátorom** na zálohu, nasadenie a kontrolovaný živý test.

### Postup nasadenia (budúci, po schválení)
1. **Záloha:** zálohovať `/etc/surebet-server/tipos.env`, aktuálne systemd drop-iny (`/etc/systemd/system/surebet-server-tipos.service.d/`) a stavový adresár `/var/lib/surebet-server/tipos/` (vrátane histórie `ACCESS-STOP`).
2. **Stage nového release:** cez existujúci proces `surebet-release stage` nasadiť integrovaný commit do `/opt/surebet-server/releases/<sha>` (bez automatického spustenia `surebet-server-tipos`).
3. **Konfigurácia pre kontrolovaný štart:** ponechať `TIPOS_LIVE_SEC=0`, `PAGE=100`, `TIPOS_FAST_CYCLE_SEC=45`, `TIPOS_CYCLE_SEC=240`, konzervatívny strop `0,50 req/s`, `freshness_mode` podľa centrálneho rozhodnutia Shared Core, `exclude_srl=True`.
4. **Ručné zrušenie `ACCESS-STOP` a štart iba cieľovej jednotky:** až po potvrdení prístupu operátor ručne odstráni `/var/lib/surebet-server/tipos/ACCESS-STOP` a spustí výhradne `surebet-server-tipos.service`; overí, že ostatné jednotky (`fortuna`, `nike`, `gateway`, `scanner`, `inspector`) ostali bez zmeny.
5. **Živé overenie (povinné kontroly, ktoré nebolo možné overiť offline):**
   - **Kompresia a wire bajty:** skontrolovať `Content-Encoding` a pomer `bytes_wire / bytes_body` na `GetWebStandardEvents` (či IIS 10 reaguje na `Accept-Encoding: gzip, deflate`, alebo naďalej posiela nekomprimovaný payload).
   - **Stránkovanie `PAGE=100` vs. `PAGE=200`:** najprv overiť úplnosť pri `PAGE=100` (`pending == 0`, stabilný `UnpaginatedEventCount`), až potom prípadne otestovať `PAGE=200` na jednom kontrolnom behu (kontrola, či server neorezáva stránku alebo nevracia timeout/413/500).
   - **Reálna čerstvosť a priepustnosť:** overiť p50/p95 veku fast-layer trhov, dĺžku full cyklu, RAM procesu (očakávaný pokles oproti historickým 758–929 MiB), 0 výskytov 3xx/403/429 a neprítomnosť SRL zápasov v exporte.

### Okamžitý rollback
1. Zastaviť `surebet-server-tipos.service` (`systemctl stop surebet-server-tipos.service`).
2. Ak dôvodom bola prístupová brána alebo 3xx/403/429, ponechať `/var/lib/surebet-server/tipos/ACCESS-STOP` (alebo ho nechať zapísaný fail-closed logikou).
3. Odstrániť release drop-in pre novú verziu, obnoviť zálohovaný `/etc/surebet-server/tipos.env` / predchádzajúci drop-in `97-bandwidth-release.conf` (`6c70d5184ddc`), spustiť `systemctl daemon-reload` a ponechať službu v stave `inactive` až do rozhodnutia operátora.

---

## 6. Zostávajúce otvorené overenia a limity

- **Skutočná príčina incidentu 30. 11. 2026 (`302 -> offline.etipos.sk`):** naďalej hypotéza (nebolo vykonané žiadne živé testovanie).
- **Podpora HTTP kompresie na IIS 10:** historicky `Accept-Encoding` ignorované; úspora ~3,81× (gzip) / ~6,2× (Brotli) je čisto hypotetický offline výpočet nad fixtures.
- **Reálne správanie `PAGE=200` na serveri Tipos:** offline overené proti lokálnemu mocku vrátane scenára serverom orezanej stránky; reálna odozva servera neoverená.
- **End-to-end integrácia naprieč pracovnými prúdmi:** `ProxySpec` transport v `PoliteHTTP`, spoločná Review Queue UI/úložisko (Matching), sesterské porovnanie Tipos/Synottip (Matching) a centrálna schéma konfigurácie (Shared Core) čakajú na Wave 1 integráciu.
- **Vlastné súbory dokumentácie v repozitári:** `surebet/bookmakers/tipos/INTEGRATION.md`, `surebet/bookmakers/tipos/COVERAGE.md`, `surebet/bookmakers/tipos/VERIFICATION.md`.

## 7. Produkcia po schválení pôvodnej proxy (6. 12. 2026)

Tento záznam nahrádza staršie prevádzkové inštrukcie §5; historické experimenty zostávajú referenciou. Natívny **PREMATCH je zapnutý**, LIVE nie. V `ec476c298d0f` už historické statické veto neblokuje zdroj. Požaduje sa nezmenená autentifikovaná proxy Tiposu; chýbajúca konfigurácia nesmie znamenať priame spojenie. Nový runtime `ACCESS-STOP` zostáva záväzný. V predchádzajúcom pokuse transport uspel 33-krát, ale chybný volajúci `PacedWorkerPool` nedokončil ani jeden prechod. Opravu overuje aj offline porovnanie exportu rovnakých športov s 1 a 10 workermi.

Po oprave: 146 pozorovaní externých TCP spojení procesu za 170 s, všetky na nakonfigurovanú proxy (vzorkovanie, nie záznam každého paketu). Neskorší stav: 2 úplné prechody, 123 začatých požiadaviek, 122 úspešných výsledkov, 1 bez výsledku v snímke; 1 914 zápasov, 133 820 trhov, 578 817 výberov, 77 423 klasifikovaných trhov. Scanner aj Inspector prijali PREMATCH; v Inspectore p50/p95 veku trhov približne 131/151 s. Cieľ a tvrdý strop 10 req/s, naučené tempo aj adaptívny strop 1 req/s. Interval zahŕňajúci pauzu medzi dávkami: 2 štarty / 120,3 s; nie ustálená priepustnosť. V tejto snímke `fast_passes=0`: nejde o dôkaz samostatného rýchleho cyklu.

Jednotlivé pripnutia a návrat bez zásahu do Fortuny alebo guardu: `docs/remote-server-deployment.md`, časť „Overenie zberu po d92c231“ na vetve `hotfix/collector-activation-d92c231`.

## 8. Neúplná odpoveď PREMATCH (lokálna oprava 13. 12. 2026)

`NoChange` ani chýbajúca snímka nie sú pokyn na vymazanie ponuky. Katalóg musí obsahovať aspoň jeden nevirtuálny šport s ID. Stránka bez stromu potrebuje explicitný nulový počet zápasov. Pri chybe stránky zostáva šport nedokončený, ostatné pokračujú. Pri chybe katalógu po úspešnom prechode hlási `adapter.operational_state` stav `DEGRADED` s dôvodom, po uplynutí platnosti `STALE`. Staré potvrdenia sa neposúvajú. Ďalší úspešný prechod odstráni chybu.

`proxy_error` označuje chybu proxy vrstvy, HTTP 407 autentifikáciu proxy. Samotný `timeout` neurčuje vinníka. `invalid_json` ani chyba protobuf nie sú úspech zberu. Pri `ACCESS-STOP` sa nepokračuje ani nemení trasa; bežná obnova rešpektuje pôvodné tempo a pauzy.

## 9. Potvrdenia po stránkach a priority PREMATCH (lokálne, 13. 12. 2026)

Platné stránky sa uplatnia priebežne. Ak v zápase chýba predtým známy trh, rozhodnutie o jeho odobratí čaká na koniec športu. Pri chybe ďalšej stránky, opakovanom ID, zmene počtu alebo nedostatku detailov zostane šport neúplný. Spracujú sa len prijaté trhy; chýbajúcim zostane pôvodný čas aj expirácia. `partial_markets_confirmed` odlišuje takéto prírastkové potvrdenia od rýchlej vrstvy. Bez deklarovaného počtu naďalej určuje koniec krátka stránka. Pri nových typoch sa úzky prechod preruší a šport sa raz prejde so širším `GameIds`.

Plný prechod uprednostní športy so zhodnými zápasmi alebo `boost`, žiadny nevynechá. Rýchly prechod pri známych cieľoch číta len ich športy po stránku s posledným cieľom, inak prechádza klasifikované športy. Nenahrádza presné overenie výberu. Pri `fast_cycle_sec=0` sa samostatne nespúšťa. `workers` je horná hranica: pri intervale HTTP 4 s sa o rozpočet uchádzajú najviac dvaja pracovníci športov naraz. Tempo, trasa, pauzy a `ACCESS-STOP` sa nemenia.

Pri poklese `UnpaginatedEventCount` (napr. 413 → 412) sa stránkovanie zastaví na aktuálnej hranici. Rozpor zostáva dôvodom neúplnosti: žiadne odoberanie podľa neprítomnosti.

Pre `AdaptiveRate` je dopytom prekročený čas prechodu alebo zmeškaný cieľ priority pri plánovaní. Ten je polovica `max(15 s, fast_cycle_sec alebo cycle_sec)`. Rozhoduje najstaršie platné potvrdenie otvoreného klasifikovaného trhu s ponukou na budúcom prioritnom zápase, nie vek hlavičky, iného zápasu či samotné `pending`. Dopyt nie je príkaz zvýšiť tempo: zostáva vyhodnotenie využitia, latencie a chýb spoločným regulátorom.

Pri vypnutej rýchlej vrstve a platnej priorite sa ďalší **celý** prechod plánuje už na jej termín od začiatku prechodu (pri 180 s po 90 s). Ak zber trval dlhšie, ďalší začne bez dodatočného čakania, stále cez ten istý HTTP rozpočet. Po chybe alebo neúplnej stránke zostáva pôvodný interval a platia všetky pauzy. `capacity.shortest_target_sec` je cieľ pri plánovaní, nie nameraný vek ani príkaz na zrýchlenie.

R5: Ak všetky stránky sedia, ale `DetailCount` prevyšuje počet rôznych ID trhov, chýbajú **trhy**, nie zápas. `short_details` uvádza šport, zápas, `skip`, čas, očakávaný a prijatý počet. `pending.markets` bráni `discovery_complete`, nie prioritnému budeniu. Po stabilnom stránkovaní sú úplní susedia autoritatívni; krátky zápas iba pridáva skutočne prijaté trhy s vlastným časom.

Po plnom prechode bez chyby a bez medzier stránok sa striedavo preverí najviac jeden taký zápas cez `GetWebStandardEventExt` v tom istom rozpočte, bez opakovania pri expirácii session. Iba zhodný aktuálny PREMATCH detail s vlastným úplným počtom môže nahradiť ponuku a uzavrieť medzeru. Pri chybe ostáva medzera, pri chybe prenosu aj pôvodný interval. C4 overenia sú nezávislé.

`adapter.last_repair` drží posledný výsledok aj medzi prechodmi. Páruj `pass`, `fixture` a `bulk_at` s prechodom a stránkou; `reason` je prvá neúspešná kontrola alebo `applied`. Pri `detail_count` porovnaj `unique` s `declared` v Ext, počet duplicít je `rows − without_id − unique`. `repair_error=null` neznamená úspech. `capacity.priority_sports` je počet športov s použiteľnou prioritou pri plánovaní, nie počet všetkých zhôd v Inspectore.

Pri prerušení môže `pass` označovať nedokončený pokus. V `capacity` porovnaj `planned_at`, dostupnosť a vek C3 (`overlap_available`, `overlap_age_sec`, `overlap_error`), počet zhôd `overlap_matches`, kandidátov vrátane boostu `priority_candidates`, otvorených budúcich z nich `priority_open` a až potom `priority_sports` po kontrole trhu a TTL.

## 10. Revalidácia C4 pred ďalšou stránkou (PREMATCH)

`refresh()` má prednosť pred neodoslanými POSTmi katalógu vrátane stránky čakajúcej v limiteri. Rozbehnutý prenos sa neruší. Všetky požiadavky vrátane obnovy relácie používajú ten istý rozpočet, interval a proxy. Najviac dva C4 POSTy čakajú spolu; pri čakajúcom katalógu sa po dvoch prioritách ďalší C4 zaradí až po štarte jednej požiadavky pozadia, ak stihne deadline. Plný rad alebo vypršaný termín pred odoslaním nie sú potvrdením. Deadline nepreruší rozbehnutý HTTP prenos.

Expirácia pred prijatím nespotrebuje prioritu ani už získaný termín limitera. Pri predĺžení intervalu sa čaká mimo HTTP slotu. STOP, pauza a ukončenie adaptéra sa kontrolujú aj v rade; pri externom súbore ACCESS-STOP je interval kontroly najviac 250 ms počas čakania v rade.

`adapter.c4` v stave zberača: `pending`, `waiting`, `background` sú aktuálne dĺžky radov (prioritný, pred prijatím, pozadie). Zvyšok sú súčty od štartu procesu, chýbajúci kľúč = 0. `admitted` a `background_admitted` počítajú pridelené termíny pred záverečnou kontrolou STOP, nie úspechy. `deferred` je čakanie na pozadie, `preempted` odovzdaný termín, `expired` a `rejected` vypršanie a odmietnutie. Pri C4 `queue_ms` meria čas po prvé miesto s voľným slotom, `budget_ms` odtiaľ po pridelenie termínu, `http_ms` trvanie prenosu podľa transportu. Porovnávaj rozdiely za rovnaký interval; samotné `http.prematch.metrics.queue_wait_ms` už nezahŕňa rad pred transportom.

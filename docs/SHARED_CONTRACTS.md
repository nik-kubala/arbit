# Technické zdieľané kontrakty (`SHARED_CONTRACTS.md`)

## Exekúcia – potvrdenie tiketu a obnova

- `GET /api/pilot/status` odlišuje uložený režim od `automation.state`.
  `ready` vyžaduje bežiaci dispečer (`dispatcher_running`), bežiace vyhľadávanie (`search_running`
  zo skutočného `ArbSearch`) aj dostupnú službu bez blokácie (`browser_close_unconfirmed`,
  `cpu_psi_guard` pre `cpu_psi_avg10 >= 35.0`, `mem_guard` pre `MemAvailable < 9.0 GiB`).
  Dôvod `browser_close_unconfirmed` z `warm_pool` sa zachová aj pri `health.ok=true`, blokuje
  `ready` a po potvrdenom ukončení sa obnoví. `dispatcher_not_running` aj tieto blokácie majú
  prednosť pred `connecting`; `halted` má najvyššiu prednosť. Bez `automation.code === "ready"`
  UI po uložení režimu nesmie potvrdiť zelené zapnutie. Pripravenosť automatiky negarantuje
  dostupnosť konkrétnej dvojice. Obsadený prehliadač nesmie zdržať stav ostatných.

### Opakovaný pilot

- `/api/pilot/config` prijíma `{"pilot_policy":"pilot_policy/v2"}` samostatne pri vypnutom LIVE
  bez aktívneho pokusu a otvorených podaní. Výber prežije reštart, zapnutie LIVE nie.
  Stav vracia `pilot_policy`, `pilot_policy_limits` a `pilot_live_pairs`. Ide o usporiadané
  dvojice so spoločným overením brokera, účtov, relácií, politiky a prístupov. Pri zapínaní
  sa kontrola opakuje. Každý trh vyžaduje vlastné platné náklady. Čas pozorovania ani koniec
  platnosti dokladu nesmú byť skoršie ako pri rezervácii. Denné riziko zahŕňa aj zostávajúce
  náklady každej otvorenej nohy zo starších povolení, aj cez polnoc. Prijatá čiastočná platba
  zníži túto rezervu o zaúčtovaný poplatok. Po úplnom vyrovnaní rozhoduje skutočný výsledok.
- `pilot_plan/v2`: dve rôzne kancelárie, zhodný šport a trh, úplné pokrytie, natívne výbery,
  presné ceny ako `str(Fraction)` a celé eurá. Identita ≥60 %, rozdiel štartov ≤900 s.
  Každá noha nesie `native_orientation` (`same` alebo `swapped`) voči spoločnému zápasu.
  `outcome` v pláne a BetTrackeri je kanonický. V požiadavke na podanie aj v dokladoch
  kancelárie sa `outcome` musí rovnať `native_role` plánu, aj pri čítaní histórie a obnove.
  Pri otočení prelož natívnu rolu aj kľúč trhu vrátane znamienka handicapu. `crossot_` kryje
  hokejového víťaza vrátane predĺženia opačným dvojtipom v riadnom čase. Dôkaz pravidiel
  musí sedieť s pôvodnými nohami ešte pred ich zoradením podľa storna.
  Chýbajúce overenie pravidiel a rozdiel pri odklade sú varovania. Konflikt identity, trhu
  alebo protichodný dôkaz blokuje. Nečaká sa na revalidáciu, vek kurzu skenera a odstup
  15 s pred začiatkom sa neuplatnia. Platí začiatok zápasu a prípadný koniec platnosti identity.
- Od 08:00 do pohyblivého konca 23:30–01:30 v Bratislave. Stropy 25 € spolu, 24 € na nohu,
  strata vrátane nákladov 25 € na pokus a 1 000 € za deň. Čisté ROI ≥1 %. Prísnejšia politika
  ostáva účinná. Každá kancelária má najviac tri tikety za miestny deň podľa času podania.
  Neisté podanie čerpá miesto, dokázané zamietnutie ho uvoľní. Pokusy nemajú dennú kvótu.
- LIVE `start_attempt` potvrdí `preflight=pilot_authorization/v2`. V jednom okamihu je prípustná
  jedna rezervácia. Viaže pokus, plán, náklady, limity a čas do najskoršej z hraníc: 120 s,
  platnosť sadzieb, identity a oba začiatky. Ďalší pokus potrebuje nové povolenie a bezpečne
  uzavretý predchádzajúci pokus. DRY posiela plán len na prípravu a overené upratanie.
  Fortuna pri vypnutom LIVE pripúšťa v simulácii aj „ZAPLATIŤ A STAVIŤ“ s presnou sumou v eurách.
  Takto pripravený tiket sa nedá použiť v LIVE ani po zmene názvu tlačidla.
  Aj pri ručnom DRY cez `trigger_dry_run_for_opportunity` vyžaduje v2 kontrolu `is_current`
  z pôvodnej snímky. Stiahnutá príležitosť nezaloží pokus.
- Zostatky z prípravy pochádzajú zo stránky príslušného účtu (najviac 60 s). Dennú zálohu
  a 24 h kontrolu výpisu v2 nepoužíva na schválenie pokusu. Zápisy, kontrola rizika, otvorené
  spory a nezosúladené podania v BetTrackeri zostávajú záväzné.
- Obe prípravy bežia súbežne. Po každom prijatí broker v tom istom RPC nezávisle prečíta
  detail tiketu. Klient overí oba doklady; pri neistote HALT bez opakovania. Po prijatí
  prvej nohy znovu over druhú. Broker až do stisku vyžaduje presný kurz každej nepodanej
  nohy. Pri zmene kurzu druhej nohy pred zámerom podania prejdi na storno prvej.
  Ak vstup Inspectora nemá termín storna, odhad od času povolenia obmedzí iba stisky.
  Pri storne platí najskorší doložený termín zo vstupu, prípravy, potvrdenia,
  okna od prijatia a začiatku zápasu. Rezerva na storno je 5 s.
  Automatický Guard STOP uzavrie príjem; výnimku na dokončenie
  má len už prijatý pokus v2, so všetkými skoršími lehotami. Po zániku pôvodného guardu
  smie Inspector pred prvou nohou zniesť výpadok dávok alebo `producer_bye` len pri nezmenenom
  obsahu oboch výberov, zdrojoch a identite. Odvolanie ponuky aj núdzový STOP ostávajú účinné.

### Mikrorežim `legacy_micro/v1`

- `settlement_proof/v1` vyžaduje všetkých 13 stavov `exception_status`, explicitné prázdne
  `risk_codes` aj publikačné `settlement_risk_codes`. `event.pilot_plan` v PLAN a snímke uchováva
  rovnaký dôkaz, vrstvy a nezávislé natívne údaje oboch výberov v poradí podania vrátane verzií
  pravidiel, typu trhu, obdobia, jednotky, čiary a vkladov. Obe kontroly porovnajú PLAN aj čerstvé
  výbery. Natívna rola každej nohy sa musí zhodovať s výsledkom aj opätovným potvrdením.
  `Semantics` vyžaduje dvojcestný súčet gólov v riadnom čase celého zápasu, bez tímovej
  strany a častí. Iba presné číslo 2,5 sa prenáša do v1 ako `"2.5"`. Rozpor alebo varovanie
  na ktorejkoľvek nohe ruší publikáciu pre LIVE. Obnova a storno ostávajú dostupné.
- RPC `start_attempt` pri LIVE vyžaduje `pair` a `pilot_plan`, odpoveď rovnaký pokus, `dry_run=false`
  a `preflight=financial_approval/v1`. `submit_leg` opakuje plán bez poverenia. Súhlas, revíziu,
  obe účtové trasy, STOP, metriky a čas overuje broker lokálne. Bez nezávislého zdroja, schválenej
  dvojice a trhu je podanie uzavreté. DRY tieto oprávnenia nezískava.
- Interné RPC `financial_projection` vracia overený plán, ID pokusu, projekciu súhlasu s názvami
  kancelárií pilota, prípustné výsledky a zostávajúce náklady na obe nohy. Tajomstvo ostáva u brokera.
  `one_shot_reservation/v1` sa spotrebuje v tej istej transakcii ako pokus. PLAN vzniká až po
  potvrdení rezervácie a nesmie mať skorší čas. Uchová odtlačok
  `event.reservation_binding` a `event.net_terms`. Na obe nohy platí jediná rezervácia 100 + 100 centov;
  odmietnutie, polnoc, vratka, reštart ani ACK ju neobnovia. Ukončenie pokusu vždy vypne LIVE.
  Pred stiskom broker nezávisle číta aj aktuálny zámer, STOP, incidenty a generáciu pádu.
### Spoločné kontroly a obnova

- Pri zapnutí, rezervácii, oboch zámeroch a povolení stisku musí byť doložená disponibilita oboch
  účtov. Samotné `adjust`, neznámy údaj či otvorený spor nestačí. Denný limit v Bratislave zahŕňa
  realizované straty, náklady a zvyšné riziko. Odpis nahradí vlastnú rezervu iba raz. Čakajúci kredit
  zostáva otvorený. Vyššia hranica tej istej nohy pridá iba prebytok; rozpor znamená `exposure_unknown`.
- `overfill_incident/v1` uchová celé externé plnenie a vynúti HALT aj pri prekročení o cent.
  Viazaný doklad z histórie s vyšším vkladom aj horším kurzom dokladá odpis a nutnosť ručnej
  kontroly. Neprizná ochranu ani nepovolí ďalší stisk. Prijatie pred stiskom je neplatný dôkaz.
  `crash_barrier/v1` vzniká pri obnove pred uvoľnením pokusu. ACK nerieši generáciu. Výslovná
  kontrola žurnálu, oboch nôh, dokladov a uzavretej knihy s nulovou expozíciou ju môže uzavrieť
  bez zapnutia režimu. Pri páde pred PLAN vyžaduje `resolve_pre_dispatch_crash` záznam
  `admission_witnesses` z pôvodného žurnálu. Jeho UUID a poradové číslo viaže `one_shot_consumed`
  na rezerváciu; musí sedieť aj pokus, odtlačok, dvojica a udalosť knihy. Pred PLAN je
  `journal_seq` v uzavretí poradové číslo z `admission_witnesses`, čo označuje `journal_source`
  v udalosti `crash_reconciled`. Po PLAN odkazuje na posledný prechod v `journal_entries`.
  Staré rezervácie bez tohto záznamu nemožno uzavrieť iba na základe prázdneho žurnálu.
  Ak ostal len PLAN, operátor po overení absencie zámerov a pohybov
  výslovne zaznamená `ExecutionStateMachine.abort` a až potom volá `resolve_pre_dispatch_crash`.
  Pri potvrdenom storne bez zámeru druhej nohy musí `resolve_dispatch_crash` overiť aj
  zamietnutie prípravy alebo prepočtu pred podaním, nadväzujúci zámer storna, oba doklady
  a účinný kredit. Rozpor s auditom podaní, otvorená operácia alebo chýbajúci doklad blokuje uzavretie.

- Brána pilota viaže oba celoeurové vklady na výbery aj pri zmene poradia. DRY uprednostňuje čisté minimum,
  potom ROI. LIVE uchová `pilot_min_roi_bp`. Dispečer, brána, prepočet s pevnou prijatou prvou nohou
  a čerstvou cenou druhej aj kniha vyžadujú pre každý `net_outcome/v1` po odpočítaní nákladov
  `net > 0` a `net × 10000 ≥ prah v bp × súčet vkladov`. Neznámy náklad alebo výsledok blokuje.
- Pri [znovuotvorení vyrovnaného importu](redesign-bettracker-api.md#kontá-a-účtovanie) musí pôvodné vyrovnanie pokrývať celú prijatú istinu aj po `correct`. Nová časť nesmie doplniť chýbajúce krytie (`409`). Plný reverz aj následné rozdelenie zachovávajú `open_cost + settled_cost = accepted_minor`. Nesúlad v staršej knihe blokuje pilot cez `invalid_ticket_split`; čítanie ani reštart nevytvárajú účtovné položky.
- Smerová kontrola pilota: `PilotLedgerBridge.open_positions()` zachováva neisté podania, rezervácie aj každý nerozhodnutý zvyšok prijatého tiketu. `open_minor` je `open_cost_cents` po odpočítaní účinných rozhodnutí čakajúcich na kredit. Tie zostávajú vo finančnom limite. Samotné `result` nedokazuje uzavretie. Pri nejasnom párovaní sa podanie blokuje. Historická ochrana zostáva aj po uzavretí; druhá noha vyžaduje celú otvorenú prvú nohu.
- BetTracker v2 pri [novom `close`](redesign-bettracker-api.md#kontá-a-účtovanie) overuje v transakcii zápisu každý prijatý tiket zvlášť: kladná `tickets.accepted_minor` sa musí rovnať `SUM(entries.settled_cost)` vrátane záporných položiek storna. Aktívny `reopen_pending` blokuje uzavretie aj po administratívnom vyriešení kontroly. Rovnaké podmienky platia pre `allowed_actions` a atribúciu. Opakovanie úspešného príkazu vracia uložený výsledok.
- Nenulový `SUM(entries.turnover)` pri neprijatom tikete alebo rozpor s `legacy_map` znamená `submission_conflict` aj po vratke. Blokuje `close`, `resume` a `resolve_review` tiketu či celej operácie (`409`); detail označí revíziu `resolution_blocked`. Zápis na inej nohe ani výpis nesmú uvoľniť identitu operácie; `versions.submission_conflicts` pri rozpore uchová ID sporných tiketov podľa operácie pre `as_of_seq`. Opakované prijatie s rovnakými údajmi vráti `seq` jediného aktívneho dokladu vrátane prehratého `record_external`.
- Pred LIVE musia oba adaptéry preukázať `receipt_binding_verified` (predvolene `false`). Broker túto hodnotu zapisuje do metadát prípravy a pred podaním znova kontroluje adaptér, `market_id`, `selection_id`, vklad a kurz. Žiadny produkčný adaptér zatiaľ väzbu nepotvrdil.
- `submit_leg`: jediný doručený stisk a jediný `provider_receipt/v1` so zhodou `bookmaker`, `leg`, `fixture`, `market_id`, `selection_id`, `outcome` a `intent_id` aj pri čiastočnom prijatí a odmietnutí. Priamo platí `podanie ≤ stisk ≤ provider_at ≤ observed_at ≤ príjem < podanie + 15 s`. Prijatie viaže tiket, centy, presný kurz a `stisk ≤ accepted_at ≤ provider_at`. Odmietnutie nesmie obsahovať tiket, plnenie ani storno podmienky. Nejasnosť znamená `UNCERTAIN`, HALT a zachovanie expozície. Audit `leg1/leg2.submit_identity` obsahuje odtlačky.
- `press_deadline/v1`: prvý stisk ohraničujú plán, príprava, oba začiatky a identita. `D1` je minimum plánu, prípravy, aktívneho termínu tiketu, prijatia plus prípustného okna, začiatku prvej nohy a skorších záväzných hraníc storna. `D2` je minimum `D1 − rezerva`, začiatku druhej nohy a ostatných platných lehôt. Mikrorežim navyše kontroluje publikáciu, vek ceny a nové potvrdenie ceny plus 15 s. Lokálny súhlas môže lehotu len skrátiť. Bez schválenej kladnej rezervy sa prvá noha nepodá. Po SQL/RPC pred stiskom platí STOP, `maximum žurnálu ≤ teraz < termín` a neobnoviteľný monotónny limit.
- Aj prvý stisk musí predbehnúť najskorší limit plánu, prípravy a začiatku prvej nohy o viac než rezervu. Po prijatí rozhoduje nová kontrola druhej nohy, prepočet a D2. STOP dispečera platí pre obe nohy. Pred zápisom druhého pokynu ešte možno posúdiť storno. Po zápise pokynu vedie zlyhanie kontroly aj pred prvým RPC k HALT a ručnému overeniu. `pre_press_refused:<kód>` označuje miestny zákaz, nikdy odmietnutie poskytovateľom.
- Nové socketové plány označuje `event.receipt_schema=provider_receipt/v1`. Žurnál ukladá čas stisku, lehotu a `provider_proof`: pri prvej prijatej nohe `leg1_receipt/v1` s výslovnou aktiváciou a koncom ochrany, inak `submission_proof/v1`. Po HALT možno raz prečítať `query_ticket_status` pre pôvodný čakajúci tiket. Obnova znovu overí väzbu na pokyn, stisk a pôvodné podmienky. Bez uloženého dôkazu, pri rozpore alebo všeobecnej histórii zostáva ručná kontrola. Žiadne opakovanie stisku, predĺženie ochrany ani automatické zrušenie HALT.
- `begin_storno` odovzdá najskorší platný `ticket_storno_deadline_at`. LIVE RPC `cancel_leg_online` vyžaduje `accepted_at ≤ requested_at ≤ teraz < ticket_storno_deadline_at ≤ event_start_at` a [spoločné nasadenie klienta a brokera](../deploy/phase-b/README.md#6-master-kill-switch-hardcoded-off--priorita-arm-a-disarm). Adaptér kontroluje čas pred oboma klikmi a počas doručenia udalostí. Po prvom stlačení vedie neistota k HALT bez opakovania.
- Nová vratka vyžaduje `CancellationProof` a nezávislé `LedgerRefundConfirmation` (`refund_credit/v1`). `validate_refund_finality` overí kanceláriu, tiket, rozdielne referencie, celú istinu v centoch (`EUR`, `credit`, `storno_refund`) a poradie prijatie tiketu ≤ storno ≤ kredit ≤ pozorovanie ≤ príjem. Konečný stav musí byť overený pre kanceláriu a zdroj; zoznam je zatiaľ prázdny. `TicketStatusRequest.expected_stake_cents` napĺňa oba sumové aliasy RPC aj pri `None`. Historické prehratie nezakladá nový dôkaz.
- Pilotné storno, oneskorený dotaz aj čítač kontrolujú všeobecné aj stornové oznamy pred čítaním dokladov, pred opustením stránky a pred vydaním dôkazu. Strata už vybraného oznamu, zmena alebo neúplné čítanie znamená `refund_conflict` bez vydania ktorejkoľvek časti dôkazu. Zastaraný koreň pred výberom možno pri storne obnoviť v pôvodnom limite. Dotaz nekliká.
- Iba kontrola odmietnutia môže vynechať preukázateľne prázdny pasívny oznam ľubovoľnej plochy. Prázdny text, `opacity:0` ani Playwright `is_visible()` nestačia. Medzery vyžadujú dve zhodné čítania v časovom limite. Oba ovládače overujú cez CDP aj skrytého predka (`display:none`). Pri `visibility:hidden` alebo `collapse` kontrolujú potomkov a pseudo-prvky (hĺbka 16, najviac 100 prvkov); zhodu `::first-line` alebo `::first-letter` aj na predkoch odmietnu. Výnimka neplatí pre tlačidlo, tiket ani kredit.
- Podporovaný je hlavný dokument Chromium bez vložených rámcov, objektov a tieňových stromov. CDP neprechádza do iného pôvodu. Neúplný opis (hĺbka 32, najviac 4 096 uzlov), viac ako 100 kandidátov na výber alebo generovaný obsah na riadkoch dokladov či ich potomkoch blokujú dôkaz. Opakované čítania nezaručujú zachytenie každej medzizmeny.
- `SubmissionProof` pri obnove vyžaduje zhodný pokyn, kanceláriu a výber. Pri prijatí druhej nohy musí sedieť aj samostatne hlásený tiket, vklad, kurz a čas (`podanie ≤ prijatie ≤ pozorovanie ≤ vyhodnotenie`). Zamietnutie oboch nôh vyžaduje `provider_rejection_receipt` bez tiketu a údajov o prijatí. Chýbajúci záznam ani staršie zamietnutie po obnove bez väzby na pokyn neoprávňuje na storno ani na uzavretie bez ručnej kontroly.

## PREMATCH – výpočet a história R5

V druhom behu Scannera s `exclude=SILENT_BOOKS` sa využíva iba `confirmed`. Preto sa tu nepočítajú provizórne skupiny ani diagnostika `stale`. Vlastná kontrola platnosti a veku každej ceny v hľadaní zostáva aktívna, vrátane overenia po zmene ceny počas skenu. Prvý beh počíta celú diagnostiku.

Inspector pri nezmenenom otvorenom trhu počíta potvrdenia bez druhej mapy výberov. Skratka platí len po validácii jedinečných ID a zhode stavu a výberov. Zmeny, pozastavenie a návrat trhu naďalej posudzuje história osobitne.

**Kanál zmien Inspectora:** kurzor `/api/feed` a SSE `/api/stream` tvorí `(epoch, seq)` pre jednu stávkovku.
Po úspešnom zatvorení vrátane SIGTERM pokračuje pôvodná epocha. Po páde alebo zlyhaní zápisu pri zatváraní
sa epocha zmení aj vtedy, keď nové `seq` už dobehlo starý kurzor. Klient prevezme `hello.after` a novú epochu;
staršie záznamy dočíta cez `/api/feed`. Stránka obsahuje len `q ≤ seq` z okamihu pred čítaním; SSE pokračuje za týmto `seq`.
Ak zostali uložené riadky, `history.breaks` uvádza hranice za posledným známym `q`. `since` tam ukončí dávku
a pri prechode vráti `lost=true`. SSE ohlási `gap.reason=unclean_restart` aj pri susedných číslach.
`/api/feed` označí prvý viditeľný starší riadok `gap_after=true`. Počet stratených udalostí z RAM je neznámy;
do `missing` patria len známe diery.

## PREMATCH – prenos zmien R5

`ingestion.vectors` overí odkaz pred zostavením celého trhu. Časy a transport odkazu preberá z aktuálnej dávky. Pri zistenej zmene obsahu plného trhu počas kódovania bloku preruší prúd bez platného konca. Všetky formáty zachovávajú pôvodné bajty JSON aj hranice riadkov.

`GET /odds/v1/changes` zachováva JSON aj pôvodný NDJSON. Pri `Accept: application/vnd.surebet.odds-stream+ndjson` môže čítač pridať `X-Odds-Vector: scanner:-` alebo `inspector:-`. Producent podporujúci vektory odpovie typom `application/vnd.surebet.market-vector-v1+ndjson` a hlavičkou `X-Odds-Vector: základ:nový_token`. Token z poslednej úplnej odpovede nahradí v ďalšej požiadavke `-` len pre tú istú adresu, zdroj, epochu a kurzor.

Základ je posledný prenesený zápis zápasu v poradí na drôte, **nie** stav po validácii v OddsStore. Potvrdenia ho nemenia. Zoznam trhov je úplný: každý prvok je celý trh alebo `[index_v_základe, observed_at, confirmed_at, transport]`. Pri zmene iných polí vrátane vnorených `extra` ide celý trh. Vymazanie ruší základ zápasu, snímka všetky základy zdroja. Pri nezhode tokenu producent posiela celé zmenené zápasy, pri medzere kurzora zostáva autoritatívna snímka. Bez koncového `null` sa dávka neprijme. História, validácia, TTL a kontinuita sa počítajú až po rekonštrukcii. Tracker pri samotnom potvrdení otvoreného trhu bez zmeny výberov nebuduje pomocné indexy, naďalej však započíta skutočné potvrdenia.

Bet365 receiver vyjednáva stream/vector iba pri presnom `Accept: application/vnd.surebet.odds-stream+ndjson` a zdroji `prematch` alebo `*:prematch`; `live`, `observed` a plain klienti zostávajú na materializovanom JSON s `allow_nan=False`. Vector basis sa drží len pre aktuálnu inkarnáciu, kontinuitu a zdravotný stav zdroja; pri resync, neusable/záverečnej dávke alebo po `EXPORT_GRACE` a drop zdroja sa serverové sloty vymažú. Timeout, prerušenie alebo non-finite JSON ukončí dávku bez koncového `null` a bez uloženia nového basis.

**Verzia dokumentu:** 1.2 — aktualizované po dokončení **Vlny 2A (Shared Core Integration)** (2026-12-05)  
**Účel:** Záväzná technická špecifikácia zdieľaných rozhraní pre integrovaný základ (`Shared Core`, `Matching & Arbitrage`, `Fortuna`, `Nike`, `Tipos`).  
**Testovaný základ repozitára (po Vlne 2A):**
- Zjednotený základ: `integration/unified-baseline-2026-12` @ `f7d4a0a397c46cf84692ece9e0dee552eee94121`.
- Zdieľané kontrakty Vlny 0: `feat/shared-core-contracts` @ `5b377907e7624d69e6031f7f9f26220c5308bc7f`.
- **Integračná vetva Vlny 2A:** `integration/wave2a-shared-core` @ **`6c7f0aa11bffbd9064e8b395cbc32c4b1376c145`** (`/tmp/surebet-wave2a`), obsahujúca zlúčené vetvy Vlny 1 (`f9eeb6e`, `e754789`, `03d434d`, `aea91c5`).
- **Rozsah prvej migrácie adaptérov:** iba **Fortuna**, **Niké** a **Tipos (offline)**. Zvyšné zdroje (SynotTip, Tipsport, Chance, Stake, DOXXbet, Bet365) ostávajú nezmenené.

Každé rozhranie je označené štítkom:
- `[EXISTUJÚCE]` — nasadené v základe a záväzné bez zmeny,
- `[IMPLEMENTOVANÉ VO VLNE 0]` — základné kontrakty na `5b37790`,
- `[INTEGROVANÉ VO VLNE 2A]` — prepojené naprieč modulmi a otestované na `integration/wave2a-shared-core` (`6c7f0aa`), zatiaľ nenasadené v produkcii,
- `[ROZŠÍRENIE — VLNA 2B]` — zostávajúce doplnenia pre Vlnu 2B pred nasadením vo Vlne 3.
---

## PREMATCH – lokálny stav pre koordináciu

Voliteľný `python -m surebet.coop` spája lokálne exporty cez [protokol `coop/3`](COOPERATIVE_PREMATCH.md).
V základnom režime prideľuje prenájom po stávkovkách iba proxmox2. Pri voliteľnom prevzatí tak robí počas spojenia; po spárovaní
a strate spojenia prideľuje každý uzol sám sebe, iba v medziach svojho podielu. Každý štart potrebuje povolenie; verejné pozorovania a stiahnutia
majú spoločné poradie v rámci prenájmu. Mac číta prijaté zmeny cez `pull`. Každý uzol klasifikuje lokálne
a používa vlastný C4 `refresh`. Cez VPN idú len odtlačky identít, ceny, časy, zdravie a riadenie práce.

Pri `GET /odds/v1/changes?…&coop_health=1` export `OddsStore` zachová `usable`, zvyšné `ttl` aj nezávislú voľbu `mc=1`.
Pod rovnakým zámkom vráti prázdne `health.reasons` a obmedzený `health.state`: `ok`, `healthy`, `connected`,
`degraded`, `syncing`, `stale`, `silent`, `disconnected`, `gap`, `backoff` alebo `stopped`. Po vypršaní `ok` je stav `silent`.
Niké: známe `recovering`, `reconnecting`, `lost` sú `stale`, adaptívne `paused` je `backoff`.
`backoff` drží pauzu na oboch uzloch, `stopped` trvalý STOP. Pri Fortune stačí pri chýbajúcom dôvode HTTP
na `backoff` identita pauzy AdaptiveRate, ktorej termín presahuje začiatok zberu aktuálnej dávky.
Bez dôkazu o rozsahu platí spoločný `hold`. Pri chybe uloženia spoločnej pauzy platí
[dočasný `hold` pre danú stávkovku](COOPERATIVE_PREMATCH.md#kedy-zber-stojí). Skutočný zákaz má prednosť:
odvolá prenájom a pri prevzatí sa prenáša ako `stop` aj pri chybe zápisu `.stop`
alebo `.hold` inej stávkovky v tej istej výmene `hello`.
Voliteľné prevzatie pridáva `coop_pause=2`: `health.reasons` potom smie niesť `[local|pair, začiatok, koniec]`, pri Fortune
s identitou pauzy na konci, a tiež `[hold, pauza]` alebo `[clear, začiatok, koniec, pauza]`. Len pri `coop_pause=2`
a `backoff` s identitou je `Batch.at` čas pôvodnej dávky producenta. Ďalšie čítanie tej istej dávky ho neposunie.
Hodnota `1` pozná iba `local|pair`.
`local` (len Fortuna) vyradí iba svoj uzol, `pair` oba na daný čas. `clear` (len Fortuna) dokladá koniec pauzy,
ktorú producent pozná; chýbajúci alebo nečitateľný stav AdaptiveRate dôkazom nie je. Identita `<32 hex>.<poradie>` je
v stave natívneho AdaptiveRate ako `pause: [identita, termín]` a platí iba pri zhode s `backoff`. Sidecar uvoľní uloženú
pauzu len dôkazom pre ňu alebo jej neskoršie predĺženie v tom istom procese; samotný čas hlásenia nestačí.
Vypnutie a nečitateľná konfigurácia blokujú oba uzly cez `hold` až do potvrdenia platných vstupov. Chýbajúce
miestne schválenie guardu blokuje v základnom režime oba uzly, pri voliteľnom prevzatí iba daný uzol.
Explicitný zákaz má prednosť. Len prvé štyri stavy s `usable=true`
dovoľujú prijímať dáta. Starý export môže parameter ignorovať: neurčité `unusable` blokuje koordináciu až do
manuálneho vyriešenia. Bez voľby sa pôvodný kontrakt nemení. Tento lokálny export sa medzi uzlami neprenáša.

## C1. Natívny dátový a životný kontrakt (`surebet-odds/1`)

### 1. Účel
Jednotný dátový a životný kontrakt pre vstup všetkých stávkoviek do `OddsStore`, `bridge.py`, `matcher.py`, `arbitrage.py` a `publication.py` bez straty natívnych údajov.

### 2. Producent a konzument
- **Producenti:** Natívne Python adaptéry (`surebet/bookmakers/{fortuna,tipos}/adapter.py`), CDP Gateway (`surebet/cdp_gateway/gateway.py` + `surebet/bookmakers/*/cdp_source.py`), receivery (`hub_source.py`).
- **Konzumenti:** `surebet/ingestion/store.py` (`OddsStore`), `surebet/ingestion/bridge.py`, Scanner (`surebet/main.py`), Inspector (`surebet/inspector/hub.py`, `quality.py`, `arb.py`).

### 3. Rozhranie a dátová schéma
- `surebet/bookmakers/<key>` poskytuje ľahké `INFO: BookmakerInfo` a `adapter.build() -> Adapter`
  bez sieťového I/O. `registry.build(key)` kontroluje identitu, režimy, `collect()` a `resync(source)`.
  Pre HTTP slúži `ingestion.adapter.BaseHttpAdapter`, pre čítanie exportu Chrome/CDP
  `ingestion.wire.BaseChromeAdapter.from_config(INFO)`. Pri `INGEST_REMOTE` používa Runner
  `registry.build_remote()` s `RemoteAdapter` alebo s triedou `adapter.REMOTE_ADAPTER`,
  ktorá dedí jeho konštruktor. Prázdny export je chyba daného zdroja.
  Neplatný balík sa izoluje. Runner odmietne celú dávku, ak identita alebo režim
  ktoréhokoľvek zápasu nezodpovedá `adapter.info`.
- `[EXISTUJÚCE]` `surebet/ingestion/contract.py` (`SCHEMA = "surebet-odds/1"`):
  - `Batch(bookmaker, source, epoch, seq, kind, at, health, after, fixtures, removed, confirmed, coverage)`
  - `Fixture(id, name, sport_raw, confirmed_at, max_age, markets, sport, competition, competition_id, home, away, start, live, status, complete, declared_markets, observed_at, source_ts, url, score, clock, refs, squad, participant_ids, identity_extra_refs, identity_extra_headers, identity_conflict, extra)`
  - `Market(id, name, selections, type_id, status, semantics, note, observed_at, source_ts, transport, confirmed_at, max_age, extra)`
  - `Selection(id, name, price, status, role, extra)`
  - `Semantics(family, way, period, scope, unit, line, side, parts)`
- `[IMPLEMENTOVANÉ VO VLNE 0]` `CLOCK_AHEAD_SEC = 5.0` — jediná autoritatívna definícia v `surebet/ingestion/contract.py` (importovaná v `store.py`, `bridge.py` aj `wire.py` ako `MAX_CLOCK_SKEW_SEC = CLOCK_AHEAD_SEC`).
- `[IMPLEMENTOVANÉ VO VLNE 0]` Pomocné funkcie v `surebet/ingestion/contract.py`:
  - `market_confirmed_at(fx, m) -> float | None`: **nepreberá automaticky `fx.confirmed_at`**, ak `fx.extra["header_only_confirm"]` alebo `m.extra["header_only_confirm"]` je `True` (vtedy trh bez vlastného `m.confirmed_at` vracia `None` — nepotvrdený). Dedenie z `fx.confirmed_at` platí iba pri explicitnej autoritatívnej snímke bez `header_only_confirm`.
  - `market_confirmation_trusted(fx, m) -> bool`: vráti `True` len ak existuje dôveryhodný, konečný a kladný čas potvrdenia daného trhu.
  - `market_min_multiple(m) -> int`, `selection_min_multiple(m, s) -> int`, `is_srl_fixture(fx) -> bool`.
- `[IMPLEMENTOVANÉ VO VLNE 0]` Štandardizované polia v `Fixture.extra` / `Market.extra` / `Selection.extra` (bez breaking zmeny schémy `surebet-odds/1`):
  ```python
  # Fixture.extra (voliteľné, štandardizované kľúče)
  {
      "esport_game": "cs" | "lol" | "dota" | "ow" | "valorant" | ...,  # tvrdá dimenzia identity (Matching P1, Fortuna M3)
      "srl": False,                      # nesmie byť True v normálnom zbere (bridge vyradí dôvodom srl_excluded)
      "reschedule_pending": bool,        # podozrenie na zmenu výkopu (bridge vyradí dôvodom reschedule_pending)
      "header_only_confirm": bool,       # True = hlavičková/čiastočná aktualizácia, NEPOTVRDZUJE trhy bez m.confirmed_at!
      "capabilities": ["overview", "detail", "refresh"]
  }
  # Market.extra / Selection.extra (voliteľné, štandardizované kľúče)
  {
      "min_multiple": int,               # >=2 = len do AKO/kombinácie (bridge vyradí dôvodom combo_only)
      "header_only_confirm": bool,       # True = tento trh nemal dôkaz potvrdenia v poslednej dávke
      "snapshot_rev": str | int,         # natívna revízia snímky ak ju zdroj poskytuje
      "partial_source": str | None,      # napr. "side_overview" | "fast_game_ids" | "detail"
      "overview_request_id": str | None, # väzba pôvodu požiadavky (Fortuna 7187405)
      "market_url": str | None,          # voliteľný Level 2 deep link (C13)
      "betslip_url": str | None,         # voliteľný Level 3 deep link (C13)
      "betslip_params": dict | None      # zdrojové parametre pre Level 3 prefill (C13)
  }
  ```

### 4. Sémantika polí
- **Natívne ID:** `Fixture.id`, `Market.id`, `Selection.id`, `Market.type_id` sú **výlučne stabilné natívne identifikátory stávkovky** (nikdy pozícia v poli).
- **Externé kotvy identity (`Fixture.refs`):** slovník `{namespace: id}` (napr. `sportradar`, `nike-betradar`, `synottip-statistics`). Adaptéry ich posielajú vždy, keď existujú; či je namespace auditovaný pre automatické párovanie, rozhoduje výlučne `surebet/identity.py` (nikdy adaptér).
- **Kanonická klasifikácia vs. settlement:** `Market.semantics` popisuje iba matematický význam trhu (`surebet/ingestion/semantics.py` je jediné miesto, kde vznikajú kľúče scannera). Kompatibilita pravidiel vyhodnotenia (OT vs 90 min, skreč v tenise, žlté karty) žije oddelene v `surebet/settlement.py` / `settlement_rules.py` a **nesmie** byť miešaná do identity zápasu ani natívneho mapovania.
- **Tenis a stolný tenis PREMATCH:** `settlement_verified=true` a `settlement_status=compatible` potvrdzujú riadne dohranie. Inspector zachováva `settlement_warning` a `settlement_warning_reason` pre neoverený skreč, nenastúpenie a minimálne trvanie. Telegram pri varovaní použije pevný popis rizika bez označenia „plne overená“. `settlement_tiers.postponement` hodnotí odklad samostatne.
- **Orientácia účastníkov:** `Fixture.home` a `Fixture.away` zodpovedajú natívnemu poradiu zdroja; `Selection.role` (`home`/`away`/`over`/`under`/...) je viazaná na túto orientáciu. Prípadné prehodenie strán rieši výlučne `matcher.py`/`markets.py`, nikdy tichá výmena v adaptéri.
- **Kurzy a dostupnosť:** `Selection.price` je `float > 1.0` alebo `None`. `Selection.offered` platí len pri `status == "open"` a `price is not None`. Ak `min_multiple > 1` (kombinácia/AKO), `bridge.py` označí trh/výber dôvodom vyradenia `combo_only` (nekonkuruje sólo stávkam v arbitráži), ale ponechá ho v natívnom `OddsStore`.
- **Časové značky a prísna sémantika `confirmed_at` (schválená korekcia):** `observed_at` = lokálny čas prijatia odpovede; `source_ts` = čas zo zdroja; `confirmed_at` = posledný okamih, kedy zdroj potvrdil aktuálnosť daného trhu. **Automatický fallback na `fixture.confirmed_at` pre trh bez vlastného `confirmed_at` je zakázaný, pokiaľ neexistuje explicitný dôkaz, že dané pozorovanie tento trh potvrdilo** (`header_only_confirm=True` na `Fixture` alebo `Market` blokuje dedenie; `bridge.py` trh vyradí dôvodom `unconfirmed`, `store.py` mu nepridelí kontinuitu a `freshness.py` ho nepustí do `VERIFIED` publikácie). Aktualizácia hlavičky zápasu, nesúvisiaceho trhu alebo čiastočného prehľadu nikdy nesmie obnoviť čerstvosť iných trhov.
- **SRL výnimka:** Udalosti *Simulated Reality League* (SRL / virtuálne simulácie) sú **schválenou výnimkou** z `Collect all`: zberače ich filtrujú pri objavovaní (`discovery` / parser) a nezapisujú do batchov; počítadlo odfiltrovaných SRL ide do telemetrie (`filtered_srl_events`). Ak SRL napriek tomu prenikne (`extra["srl"] == True`), `bridge.py` ho vyradí dôvodom `srl_excluded`.
- **Neznáme a nepodporované trhy:** Zachovávajú sa v `Fixture.markets` s `semantics=None` a povinným `note` (`Collect all, classify few`).

### 5. Životný cyklus
- **Snapshot vs Delta (`BatchBuilder`):** Prvá dávka a dávka po `resync()` je `kind="snapshot"`. Nasledujúce sú `kind="delta"` (`fixtures` celé zmenené zápasy, `confirmed` heartbeaty, `removed` autoritatívne odstránené).
- **Kompletné vs čiastočné aktualizácie:** Autoritatívny detail (`replace=True`) nahrádza celú množinu trhov zápasu s ochranou proti oneskorenému prebehnutiu (pozri C5). Čiastočný prehľad (`side_overview`, `fast_game_ids`) je **striktne aditívny** — aktualizuje iba vrátené trhy a ich vlastné `confirmed_at`; neprítomnosť trhu v čiastočnej odpovedi neznamená jeho zmazanie.
- **Preloženie zápasu (rescheduling):** Zmena `Fixture.start` mimo tolerancie resetuje kontinuitu v `OddsStore` (zápas ide do `removed` aj `fixtures`), aby publikácia nezachovala starú väzbu. Ak adaptér zistí rozporný/neistý výkop (`reschedule_pending=True`), `bridge.py` vyradí zápas dôvodom `reschedule_pending`.
- **Začiatok a ukončenie zápasu:** Pri `now >= start` (PREMATCH) `bridge.py` vyradí zápas dôvodom `started`. Pozastavenie (`status="suspended"`) a uzavretie (`status="closed"`) sa prenášajú explicitne — adaptér nesmie „vypínať filter pri hromadnom pozastavení“.
- **Autoritatívne odstránenie:** Zápas zmizne zo `store` cez `Batch.removed` až po úplnom dokončení autoritatívneho discovery prechodu (`complete=True`), nikdy po čiastočnej chybe stránkovania.
- **Continuity tokeny (`6776d71`):** `OddsStore._confirmation_current(fx, now)` drží kontinuitu zápasu, pokiaľ je čerstvý samotný zápas ALEBO aspoň jeden jeho trh (`status == "open"`, vlastný `confirmed_at <= now + CLOCK_AHEAD_SEC`, platný podľa vlastného `max_age`, ≥ 1 `offered` výber). Zápas bez platného trhu dostane tombstone a reset kontinuity.

### 6. Správanie pri zlyhaní
- Neplatný batch (`batch_problems`) je odmietnutý celý; medzera v `seq`/`epoch` prepne zdroj v `OddsStore` na `usable=False` do ďalšieho `snapshot`.
- `identity_conflict=True` (nekonzistentné `refs`/`participant_ids`) zamietne použitie identity v `matcher.py`/`publication.py` (fail-closed).
- **R18 (`fxv1`):** Aj pri opätovnom overení pred publikáciou sa všeobecné väzby posudzujú nezávisle od tripletu z inej dávky. Kontrola zahŕňa kotvy všetkých prítomných členov dávky vrátane navrátených a sekundárne kotvy ich priamych susedov. Konkurenčná inštancia alebo dve dotknuté overené skupiny zastavia potvrdenie. Neaktívne väzby môžu iba vetovať. Členovia aj cudzie ID na ich kotvách musia mať spoločný prienik známych krajín a najviac jeden známy titul hry. Neznámy údaj prienik neobmedzí.
- Budúci `confirmed_at > now + CLOCK_AHEAD_SEC` vyradí trh dôvodom `clock_ahead`.

### 7. Požiadavky na kompatibilitu
- 100 % spätnokompatibilné so všetkými existujúcimi adaptérmi a `surebet-odds/1` serializáciou (všetky nové kľúče sú voliteľné v `extra`).
- `GET /odds/v1/changes` s `Accept: application/vnd.surebet.odds-stream+ndjson` môže pri dávke so zápasmi poslať hlavičku, jeden celý zápas na riadok a záverečné `null`. Bez ukončenia nie je dávka platná. Bežný JSON aj dávka bez zápasov zostávajú v pôvodnom tvare.
- Iba v tomto prúde sa môžu vynechať predvolené hodnoty. Pre `Selection` aj `Market` sú to `status="open"` a prázdne `extra={}`, ďalej `Selection.role=null` a `Market.type_id`, `semantics`, `note`, `source_ts`, `confirmed_at`, `max_age` s hodnotou `null`. Pre `Semantics` vrátane častí kombinácie ide o `period="match"`, `scope="regulation"` a `unit`, `line`, `side` s hodnotou `null`.
- Čitateľ doplní predvolené hodnoty kontraktu aj pri kombinácii starého a nového procesu. Chýbajúci čas alebo TTL trhu teda naďalej znamená prevzatie zo zápasu, nie nové potvrdenie. `price` sa posiela aj pri `null`; pozastavenia, uzavretia, neprázdne `extra` a vlastné časy trhu zostávajú explicitné.
- Pri čítaní môžu `Market.extra` a `Selection.extra` v jednom zápase zdieľať rovnaké krátke reťazce (do 96 znakov, pomocný slovník najviac 4 096 hodnôt). Po naplnení limitu zostávajú ďalšie údaje bez tejto optimalizácie. Slovník zaniká po načítaní zápasu; nejde o cache kurzov ani potvrdení.
- Každý proces (`Gateway`, `Scanner`, `Inspector`) musí používať tú istú verziu `OddsStore` s opravou `6776d71`.

### 8. Vlastník implementácie
- **Shared Core & Integration** (`contract.py`, `store.py`, `bridge.py`). Bookmaker workstreamy dodávajú voliteľné `extra` polia vo svojich `mapping.py`.

### 9. Očakávané moduly a súbory
- `surebet/ingestion/contract.py`
- `surebet/ingestion/store.py`
- `surebet/ingestion/bridge.py`
- `surebet/ingestion/semantics.py`

### 10. Povinné konformančné testy (offline)
- `test_per_market_continuity_no_tombstone_churn`: starý `fixture.confirmed_at` + čerstvý trh s vlastným `confirmed_at` udrží kontinuitu naprieč Gateway → Scanner → Inspector bez remove+re-add.
- `test_combo_only_min_multiple_rejected_in_bridge`: `min_multiple=3` sa zachová v `OddsStore`, ale `bridge.export` ho vyradí (`combo_only`).
- `test_srl_excluded_at_boundary`: SRL udalosť nevstúpi do exportu ani párovania.
- `test_additive_partial_update_never_renews_unreturned_market_ttl`.
- `test_clock_ahead_rejected_consistently` (jediná konštanta `CLOCK_AHEAD_SEC = 5.0`).

---

## C2. Jednotná PREMATCH Freshness politika (TTL = 300 s)

### 1. Účel
Zjednotiť nesúrodé PREMATCH TTL (dnes 120 s / 300 s / 360 s / 600 s / >2000 s) na schválený systémový štandard **300 s Candidate Freshness TTL**, pri prísnom oddelení od cieľovej kadencie zberu a prísnej čerstvosti pre verifikovanú publikáciu. **LIVE politika je mimo rozsahu tejto fázy.**

### 2. Producent a konzument
- **Producent politiky:** `surebet/bookmaker_config.py` (C7) + `surebet/ingestion/freshness.py` `[IMPLEMENTOVANÉ VO VLNE 0]`.
- **Konzumenti:** Všetky PREMATCH zberače (Fortuna, Niké, Tipos v Vlne 1), `OddsStore`, `bridge.py`, `arbitrage.py`, Scanner (`main.py`), `publication.py`, Inspector (`quality.py`, `arb.py`).

### 3. Rozhranie a dátová schéma `[IMPLEMENTOVANÉ VO VLNE 0]`
```python
# surebet/ingestion/freshness.py
@dataclass(frozen=True, slots=True)
class PrematchFreshnessPolicy:
    mode: str = "legacy"                            # "legacy" (default vo Vlne 0) | "unified_300s"
    candidate_ttl_sec: float = 300.0                # (1) Max vek pre generovanie kandidátov
    refresh_target_sec: Mapping[str, float] = ...   # (2) Kapacitne závislé ciele zberu (lt_1h:30, h1_6:60, h6_24:120, gt_24h:180, unmatched_bg:240)
    publish_fresh_without_reval_sec: float = 15.0   # (3a) Počiatočná konfigurovateľná hodnota — bez revalidácie pri normálnom kandidátovi
    publish_max_age_sec: float = 30.0               # (3b) Počiatočná konfigurovateľná hodnota — max vek pre VERIFIED publikáciu
    high_profit_publish_max_age_sec: float = 15.0   # (3c) Prísnejší strop pre vysoko ziskových kandidátov
    high_profit_threshold_pct: float = 10.0
    refresh_timeout_ms: int = 4000                  # Počiatočná konfigurovateľná hodnota — vyžaduje kalibráciu podľa zdroja
    favourite_disagreement_pp: float = 20.0         # Konfigurovateľný prah signálu anomálie (20 p. b. no-vig; NIE tvrdé zamietnutie!)
    clock_ahead_sec: float = CLOCK_AHEAD_SEC        # 5.0 s
```
- **Kľúčové metódy (`surebet/ingestion/freshness.py`):**
  - `effective_candidate_ttl(legacy_max_age)` → v `legacy` zachová starý TTL, v `unified_300s` vráti `300.0`.
  - `requires_fresh_confirmation(*, force_fresh=False, anomaly_reasons=()) -> bool` → **`True` pri `force_fresh=True` alebo ľubovoľnom signále anomálie** (napr. `favourite_disagreement_20pp`, `stale_sister`, `price_outlier`), čím **obchádza 15 s `fresh_enough` skratku** a vynúti nové potvrdenie zo zdroja.
  - `check_publish_freshness(fx, m, now, *, profit_pct=0.0, force_fresh=False, anomaly_reasons=()) -> FreshnessVerdict`: overí dôveryhodné potvrdenie (`market_confirmed_at`), hodiny, TTL a publikačné pásmo.
- **Režim prepínača pred aktiváciou:** predvolene `mode = "legacy"`. **Aktivácia `"unified_300s"` v produkcii je zakázaná počas Vlny 0 a Vlny 1** až do úspešného offline replayu a schválenia operátorom.

### 4. Sémantika polí (3 oddelené pojmy + anomálie bez maximálneho ROI)
1. **Candidate freshness TTL (`300 s`):** Každý PREMATCH trh s dôveryhodným `effective_confirmed_at = market_confirmed_at(fx, m)` expiruje v `effective_confirmed_at + 300.0`. Ak `effective_confirmed_at is None`, trh je `unconfirmed` a nemôže vstúpiť do publikácie. `Health.ttl` ostáva oddeleným limitom živosti prúdu.
2. **Refresh target (`<< 300 s`):** Kapacitne závislý cieľ plánovača (pozri C3). Nikdy nespôsobuje predčasnú expiráciu v `OddsStore`.
3. **Publication verification freshness (`15 s` / `30 s` / `15 s`, timeout `4 000 ms` — počiatočné konfigurovateľné hodnoty):**
   - Päťminútový kurz smie vyvolať kandidáta a revalidáciu (C4), ale **nikdy** nie je automaticky bezpečný pre `VERIFIED` publikáciu.
   - **PREMATCH z aktuálneho `OddsStore`:** pre vek, platnosť a potvrdenie po detekcii rozhoduje skorší čas z `market_confirmed_at(fx, m, strict=True)` a `selection_stamp` presného výberu. Ani jeden nesmie byť starší než exportovaný kurz alebo prekročiť toleranciu hodín.
   - **Výber bez `confirmed_at` aj `cdp`:** striktný čas trhu stačí iba bez oboch kľúčov v celom trhu a bez modernej deklarácie v ostatných trhoch tej istej natívnej snímky zdroja. Aj chybná deklarácia, pozastavenie či skrytá cena zachovávajú stopu formátu. Sused nikdy nepotvrdzuje inú cenu. Pri modelovanom prepnutí režimu Stake môže zmes starých a nových trhov konzervatívne zablokovať nepečiatkovaný výber.
   - **CDP:** pri modernom výbere musí byť uvedený `request_started_at` konečné číslo (bez bool) v rozsahu `0 < request_started_at <= confirmed_at`; skrátený formát môže kľúč vynechať. Explicitné legacy CDP bez kotvy smie použiť striktný čas vlastného trhu bez modernej deklarácie v tomto trhu. Prítomné legacy `confirmed_at` a `captured_at` musia byť platné a rešpektovať prísnejšiu toleranciu budúcnosti. Príjem odpovede nedokazuje začiatok požiadavky po detekcii.
   - **Kompaktná delta:** pri nezmenenom obsahu môže posunúť potvrdenie bez posunu kotvy alebo ponechať pôvodné metadáta výberu vrátane `{}` až do úplnej snímky od producenta. Starý legacy čas neobmedzuje vek trhu; staršia kotvená pečiatka naďalej blokuje novší export. Po strate všetkých stôp sa pôvodný formát zo snímky nedá dokázať.
   - **Pravidlo anomálií (vrátane nesúhlasu favorita ≥ 20 p. b. no-vig):** prah 20 p. b. je konfigurovateľný **signál anomálie**, nie dôvod na trvalé zamietnutie. Príležitosť ostáva viditeľná v Inspectore v stave *čaká na overenie* (jasne odlíšenom od `VERIFIED`), vynúti si čerstvú revalidáciu (`force_fresh=True` aj pri veku < 15 s), zaznamená dôkazy a pretrvávajúce/nevyriešené prípady odošle do **Odds Anomaly Review Queue** (C10). Ak čerstvé zdrojové pozorovania ceny potvrdia a prejdú všetky kontroly identity, settlementu a publikácie, príležitosť je **platná**. **Neexistuje žiadny maximálny povolený ROI arbitráže.**
   - **Rekalkulácia po revalidácii:** úspešný status z `POST /odds/v1/refresh` nestačí — odpoveď musí obsahovať potvrdenie žiadaných `market_ids`/`selection_ids` a Scanner musí arbitráž prepočítať z reálne aktualizovaných pozorovaní.

### 5. Životný cyklus a odstránenie konfliktných vrstiev
Prehľad bodov migrovaných vo Vlne 1 (len Fortuna, Niké, Tipos + Scanner/Inspector; ostatné zdroje ostávajú v legacy režime):
- `surebet/bookmakers/nike/mapping.py` (`PRE_MAX_AGE = 120`) a `tools/bet365-cdp/nike.mjs` (`PRE_MAX_AGE = 120`) → čítajú `candidate_ttl_sec` cez `bookmaker_config` (`legacy` zachová 120, `unified_300s` dá 300).
- `surebet/bookmakers/fortuna/adapter.py` a `surebet/bookmakers/tipos/adapter.py` → čítajú `PrematchFreshnessPolicy` z `bookmaker_config.py`.
- `surebet/publication.py` a `surebet/main.py` → napojenie na `PrematchFreshnessPolicy.check_publish_freshness()`, 20 pp anomaly flag (`force_fresh=True`), a `POST /odds/v1/refresh`.
- `surebet/inspector/quality.py` (Vlna 2) → pásma veku zarovnané na `15 / 30 / 120 / 300 s`.

### 6. Správanie pri zlyhaní
- Ak trh nemá dôveryhodné konečné `confirmed_at` (`market_confirmed_at(fx, m) is None`) → `bridge.py` ho vyradí (`unconfirmed`) a `check_publish_freshness` vráti `eligible=False, reason="unconfirmed"`.
- Ak `now - confirmed_at > publish_max_age_sec` alebo anomália nezískala čerstvé potvrdenie do `refresh_timeout_ms` → príležitosť **nie je** `VERIFIED` (ostáva `AWAITING_VERIFICATION` / `PROVISIONAL`).

### 7. Požiadavky na kompatibilitu
- Počas Vlny 0 a Vlny 1 je predvolený režim `"legacy"`, ktorý zachováva doterajšie správanie všetkých adaptérov aj testov.
- Prepnutie na `"unified_300s"` je jediný prepínač v `bookmakers.json` (`defaults.freshness.prematch_policy_mode`).

### 8. Vlastník implementácie
- **Shared Core & Integration** (definícia politiky, `freshness.py`, `store.py`, `bridge.py`). **Matching & Arbitrage** (vynútenie `publish_max_age_sec` v `publication.py` a `arbitrage.py`). Bookmaker workstreamy len odoberajú `candidate_ttl_sec` a `refresh_target_sec` z C7.

### 9. Očakávané moduly a súbory
- `surebet/ingestion/freshness.py` `[NOVÉ]`
- `surebet/ingestion/store.py`, `surebet/ingestion/bridge.py`
- `surebet/arbitrage.py`, `surebet/publication.py`, `surebet/main.py`
- `surebet/inspector/quality.py` (pásma veku zarovnané na `15 / 30 / 120 / 300 s`)

### 10. Povinné migračné a regresné testy pred aktiváciou (offline)
- `test_300s_candidate_blocked_from_verified_publish_without_reval`: kurz starý 180 s vygeneruje kandidáta, ale `publication.validate()` ho zablokuje bez čerstvej revalidácie ≤ 30 s.
- `test_unrelated_market_refresh_never_renews_peer_market_confirmed_at`: potvrdenie trhu A (napr. overview `1X2`) neobnoví `confirmed_at` trhu B (detail `totals`).
- `test_legacy_vs_unified_300s_parity_switch`: v režime `legacy` ostávajú staré hodnoty nezmenené; v `unified_300s` všetky adaptéry (Fortuna, Niké, Tipos, Synottip) reportujú rovnaký 300 s limit.
- **Offline replay pred produkčnou aktiváciou:** porovnať na 24 h historickej snímke `collection-quality` mieru falošných kandidátov, záťaž revalidácie (req/s) a mieru potvrdených vs zamietnutých príležitostí pri 300 s vs 120 s.

---

## C3. Cross-Bookmaker Overlap Priority Signal (`surebet-overlap/1`)

### 1. Účel
Jednosmerný, ohraničený, verzionovaný signál z Matching vrstvy do zberačov (Python aj JS), aby prioritizovali zápasy prítomné na viacerých stávkovkách — bez kruhovej závislosti medzi kolektormi a matchingom a bez potreby per-pair logiky.

### 2. Producent a konzument
- **Producent:** Matching & Arbitrage (v Inspectore `surebet/inspector/arb.py` alebo v Scanneri `surebet/main.py` — jedna autoritatívna rola podľa konfigurácie; v prvej fáze Inspector, ktorý už beží nepretržite a drží všetky zdroje).
- **Konzumenti:** Natívne adaptéry cez `GET <overlap_url>` alebo lokálny atomický súbor (`surebet/ingestion/overlap.py` `[NOVÉ]`); CDP Gateway (`surebet/cdp_gateway/gateway.py` číta ten istý signál a premieta priority do `/api/ingest-wanted` pre JS kolektory).
- **Dôkaz identity:** MonacoBetSK PREMATCH môže použiť spoločné ID Sportradar iba pri kladnom celočíselnom `brMatchId` a zhodnom `sourceId=BR_<id>`. Rozhodujú aj ostatné kontroly resolvera. Lokálny slug ani UUID Stake nie sú spoločné ID. Identita udalosti sama nepotvrdzuje zhodné vyhodnotenie trhu.
- **Fortuna:** Počas kola kontroluje nový signál každých 10 s. Prehľad má najviac 200 ID, PREMATCH ponúka Brotli s podporovaným dekodérom, inak gzip. Rýchle obnovy (detail od 5 s, prehľad od 7 s) vyžadujú úspešnosťou doloženú kapacitu na 2,5 kola za TTL podľa posledných 120 s. Pre pozadie ostáva kapacita na 1,5 kola za TTL. Aktívne detaily majú limit aj za 5 s. Pri zostávajúcich 35 s do termínu bežného detailu sa bonusy zastavia; pozadie a prehľad po 404 nemajú tento termín. Pokus spotrebuje rezervu aj pri chybe; potvrdí sa len prijatý trh.
- **Vzdialení čitatelia:** Pri pôvodnom prahu 700 používa Inspector s `--only-export` prah 150 000 a Scanner s `INGEST_REQUIRE_REMOTE=1` a zapnutým `GC_FULL_SEC` prah 500 000 pre mladú generáciu. Krátkodobé objekty veľkých dávok tak môžu zaniknúť pred zberom. Scanner ponecháva ručný úplný zber. Inspector má iba automatický zber, preto používa nižší prah. Sledovať RSS aj medzi úplnými zbermi: cykly sa môžu uvoľniť neskôr. Prahy ochrany hostiteľa sa nemenia.

### 3. Rozhranie a dátová schéma `[NOVÉ]`
- **Transport:** Atomicky zapisovaný JSON súbor (`/var/lib/surebet-server/identity/overlap_priority.json`, alebo loopback `GET http://127.0.0.1:8790/api/overlap/v1` s `If-None-Match` / `version`). Žiadny nový server ani broker.
- **Schéma `surebet-overlap/1`:**
  ```json
  {
    "schema": "surebet-overlap/1",
    "version": 1842,
    "generated_at": 1764883200.5,
    "ttl_sec": 180,
    "producer": "inspector",
    "books": {
      "FortunaSK": {
        "fx_12345": {
          "bookmaker_count": 3,
          "identity_confidence": 0.99,
          "identity_provenance": "verified_anchor",
          "compatible_market_families": 9,
          "active_arb_candidate": true,
          "best_profit_pct": 1.85,
          "start_ts": 1764890400.0
        }
      },
      "NikeSK": { "...": {} }
    }
  }
  ```
- **Bounded limit:** Max 50 000 položiek celkom (typicky ~3 000–6 000 spárovaných záznamov ≈ 500 KB), obnovované každých 15–30 s (nie na každý tick).

### 4. Sémantika polí
- `bookmaker_count` (`int >= 2`): počet rôznych **rodín** (`book_family`) obsahujúcich tento zápas (zabraňuje tomu, aby Tipos+Synottip bez tretej knihy pôsobili ako 2 nezávislé arbitrážne knihy).
- `identity_confidence` (`0.0–1.0`): istota párovania.
- `identity_provenance`: `"verified_anchor"` | `"verified_registry"` | `"diagnostic_high"` | `"diagnostic_candidate"`.
- `compatible_market_families` (`int >= 0`): počet zdieľaných klasifikovaných rodín trhov s aspoň jednou inou rodinou.
- `active_arb_candidate` (`bool`) a `best_profit_pct` (`float | None`): či existuje dôveryhodný kandidát arbitráže (vrátane near-arb, napr. `>= -1.0 %`).
- **Výpočet priority v zdieľanom plánovači (Python aj JS):**
  ```text
  # Kombinácia s lokálnym stavom trhu (age, remaining_ttl, start_ts):
  urgency = market_age / effective_target_sec(horizon, overlap)
  ```
  kde `effective_target_sec` sa skracuje podľa deterministického násobiteľa:
  - `active_arb_candidate == True`: ×0,35 (podlaha 15 s)
  - `bookmaker_count >= 3` a `verified_*`: ×0,55
  - `bookmaker_count == 2` a `verified_*`: ×0,70
  - `diagnostic_high` (`confidence >= 0.85`): ×0,80
  - `compatible_market_families >= 5`: dodatočne ×0,85
  - bez záznamu v `overlap`: ×1,00 (normálny background režim).
  - **Kapacitne závislé ciele a ochrana pred hladovaním (schválená úprava):** Horizontové ciele vrátane `unmatched_bg = 240 s` sú **kapacitne závislé ciele, nie nepodmienené záruky** (pri veľkej ponuke môže dopyt presiahnuť dostupný rozpočet požiadaviek). Zdieľaný výber dávky `select_capacity_aware_batch()` (`surebet/ingestion/overlap.py`) a `bookmaker-config.mjs` (konfigurovateľné `background_reserve_share` a `workers` bez fixného predpokladu pre všetky stávkovky) zabezpečujú:
    1. zachovanie priebežného background zberu (rezervovaný podiel kapacity `background_reserve_share`, konfigurovateľný per bookmaker),
    2. prevenciu trvalého hladovania (najstarší nespárovaný zápas je postupne obslúžený),
    3. explicitné hlásenie `missed_targets` (počty zmeškaných cieľov celkom aj background) a detekciu **`capacity_insufficient=True`** (`required_rps > capacity_rps`),
    4. inteligentnú prioritizáciu pri preťažení bez toho, aby plánovač **kedykoľvek porušil rate rozpočet** v snahe splniť nesplniteľný deadline.

### 5. Životný cyklus
- Producent publikuje nový snapshot len pri zmene verzie alebo každých 30 s.
- Konzument (`OverlapConsumer` v `surebet/ingestion/overlap.py` `[IMPLEMENTOVANÉ VO VLNE 0]`) drží posledný platný snapshot v pamäti. Pri `version` > predchádzajúca vymení mapu; odstránené ID (= odvolané/revoked párovanie) okamžite strácajú boost a vracajú sa na `×1,0`.

### 6. Správanie pri zlyhaní
- **Chýbajúci, nečitateľný alebo expirovaný signál (`now > generated_at + ttl_sec`):** Konzument zahodí expirovanú mapu a plynule spadne na lokálne horizontové plánovanie (`×1,0`). Zber sa nikdy nezastaví.
- Nové stávkovky sú podporované automaticky bez per-pair logiky.

### 7. Požiadavky na kompatibilitu
- `surebet/cdp_gateway/gateway.py` `[IMPLEMENTOVANÉ VO VLNE 0]` obohacuje `plan()` o voliteľné pole `overlap` pri plnom zachovaní existujúcich polí `wanted`/`hot`/`disabled`.

### 8. Vlastník implementácie
- **Producent (Vlna 1):** Matching & Arbitrage (`surebet/inspector/overlap_export.py`).
- **Konzument, kapacitný plánovač a testovacia fixture `[IMPLEMENTOVANÉ VO VLNE 0]`:** Shared Core & Integration (`surebet/ingestion/overlap.py`, `surebet/ingestion/fixtures/overlap_signal_fixture.json`, `surebet/cdp_gateway/gateway.py`, `tools/bet365-cdp/overlap.mjs`).

### 9. Očakávané moduly a súbory
- `surebet/ingestion/overlap.py` `[IMPLEMENTOVANÉ VO VLNE 0]`
- `surebet/ingestion/fixtures/overlap_signal_fixture.json` `[IMPLEMENTOVANÉ VO VLNE 0]`
- `tools/bet365-cdp/overlap.mjs` `[IMPLEMENTOVANÉ VO VLNE 0]`
- `surebet/cdp_gateway/gateway.py` `[IMPLEMENTOVANÉ VO VLNE 0]`
- `surebet/inspector/overlap_export.py` `[NOVÉ — VLNA 1 MATCHING]`

### 10. Povinné konformančné testy (offline)
- Overené vo Vlne 0 (`surebet/ingestion/tests_shared_contracts.py` `test_c3_overlap_consumer_and_fixtures` + `tools/bet365-cdp/test-shared-contracts.mjs`):
  - `overlap` prioritizácia bez hladovania backgroundu (`background_reserve_share`),
  - detekcia `capacity_insufficient` a `missed_targets` bez prekročenia kapacity,
  - expirácia signálu po `ttl_sec` a okamžité zrušenie priority po odstránení ID v `version + 1`.

---

## C4. Jednotné Refresh & Revalidation rozhranie

### 1. Účel
Jednotné rozhranie pre všetky stávkovky (natívne Python aj JS/CDP cez Gateway), ktorým Scanner:
1. priebežne uprednostňuje zaujímavé zápasy (**asynchronný boost** — rozšírený `POST /odds/v1/boost`),
2. pred verifikovanou publikáciou vyžiada cielené potvrdenie kurzov konkrétneho kandidáta (**ohraničená revalidácia** — nový `POST /odds/v1/refresh`).

### 2. Producent a konzument
- **Volajúci (klient):** Scanner (`surebet/main.py` `_verify_ingest`, `surebet/ingestion/wire.py` `RemoteAdapter`, `surebet/ingestion/runtime.py`).
- **Vykonávatelia (servery):** `surebet/ingestion/wire.py` (`serve()` pre Fortunu/Tipos), `surebet/cdp_gateway/gateway.py` (pre Niké, Synottip, DOXXbet, Stake, Tipsport — cez `/api/ingest-verify` do JS automatu).

### 3. Rozhranie a dátová schéma

#### 3a. Rozšírený `POST /odds/v1/boost` `[ROZŠÍRENIE]`
Spätnokompatibilné so súčasným `{"bookmaker": str, "fixtures": list[str]}` (`wire.py:236`):
```json
{
  "schema": "surebet-boost/2",
  "bookmaker": "FortunaSK",
  "fixtures": ["fx_12345"],
  "items": [
    {
      "fixture_id": "fx_12345",
      "market_ids": ["mkt_99"],
      "priority": "high",
      "reason": "arb_candidate",
      "ttl_sec": 120,
      "candidate_id": "cand_7f3a9c"
    }
  ]
}
```
Odpoveď `200 OK`: `{"ok": true, "accepted": 1, "deduplicated": 0, "rejected": []}`.

#### 3b. Nový `POST /odds/v1/refresh` `[IMPLEMENTOVANÉ VO VLNE 0]`
Ohraničená žiadosť o potvrdenie kurzov pred publikáciou (`surebet/ingestion/refresh.py`, `wire.py`, `runtime.py`, `cdp_gateway/gateway.py`; rovnaký `X-Surebet-Token`):
```json
// Request (surebet-refresh/1)
{
  "schema": "surebet-refresh/1",
  "request_id": "req_01J...",
  "candidate_id": "cand_7f3a9c",
  "bookmaker": "NikeSK",
  "fixture_id": "ev_554433",
  "market_ids": ["mkt_h2h"],
  "selection_ids": ["sel_1"],
  "priority": "publish_verify",
  "reason": "pre_publish_revalidation",
  "deadline_ms": 4000,
  "max_confirmed_age_sec": 15.0,
  "force_fresh": false,
  "anomaly_reasons": []
}
```
```json
// Response (surebet-refresh-result/1 — vždy 200 OK štruktúrovaná odpoveď)
{
  "schema": "surebet-refresh-result/1",
  "request_id": "req_01J...",
  "candidate_id": "cand_7f3a9c",
  "bookmaker": "NikeSK",
  "fixture_id": "ev_554433",
  "status": "refreshed" | "fresh_enough" | "timeout" | "rate_limited" | "source_unavailable" | "unsupported" | "not_found" | "error",
  "source_state": "HEALTHY" | "BACKOFF" | "ACCESS_STOP" | "...",
  "deduplicated": false,
  "fresh_confirmation_obtained": true,
  "elapsed_ms": 420,
  "fixture_confirmed_at": 1764883210.2,
  "matched_markets": ["mkt_h2h"],
  "matched_selections": ["sel_1"],
  "markets": {
    "mkt_h2h": {
      "confirmed_at": 1764883210.2,
      "status": "open",
      "prices": {"sel_1": 2.15}
    }
  },
  "error": null
}
```

#### 3c. Gateway → JS Automat mostík (`/api/ingest-verify` + `/api/ingest-verify-result`) `[IMPLEMENTOVANÉ VO VLNE 0]`
- `GET /api/ingest-verify` (`surebet/cdp_gateway/gateway.py`) vracia najviac 5 lístkov na povolenú stránku. Obsahujú `request_id`, `fixture_id`, `market_ids`, `selection_ids`, `force_fresh`, `deadline_at` a pri Niké aj `generation`.
- `POST /api/ingest-verify-result` prijíma výsledok z `createVerifyPoller()` a budí čakajúcu bránu. Kladný ACK sám osebe nie je dôkaz: stále sa vyžaduje správna generácia a presný trh a výber z pozorovania od odoslania lístka.
- Po ACK prenáša dáta do OddsStore najviac jedno vlákno na stránku. ACK prijaté počas prenosu obslúži ďalší spoločný prechod. Každý lístok má vlastný termín a vlastnú kontrolu dôkazu.
- V CDP Gateway plynie `deadline_ms` od vstupu do obsluhy POST. Čakanie na zámky, rovnakú rozbehnutú požiadavku aj prenos do OddsStore sa počíta do `elapsed_ms`. Čas čakania sa nepripočíta k `deadline_at`. Ak prvý volajúci nestihol odoslať lístok, čakateľ s vlastným zvyšným rozpočtom môže overenie prevziať.
- Pri vypršaní termínu vracia brána HTTP 200 so `status=timeout` bez potvrdených trhov. Pole `error` rozlišuje `gateway_deadline_exceeded` (pred odoslaním), `inflight_deadline_exceeded` (čakanie na rovnaký dôkaz), `verify_deadline_exceeded` (čakanie na zberač) a `pump_deadline_exceeded` (spracovanie po ACK). Vypršanie pred odoslaním nespustí cooldown. Prijaté dáta sa spracujú aj po odpovedi, ale spätne ju nemenia. Zastavenie celého procesu napríklad pri GC môže oneskoriť aj odoslanie timeoutu.
- Ak sa klient odpojí pri zápise hotovej odpovede POST refresh (`BrokenPipeError`, `ConnectionResetError`), brána zapíše `refresh_client_disconnected` s portom klienta, stavom revalidácie a `elapsed_ms`. Stav popisuje výsledok práce, nie doručenie odpovede. Odpojenie nespúšťa ďalšie overenie.

### 4. Sémantika polí a tok revalidácie
```text
Scanner objaví kandidáta (TTL <= 300 s; pri anomálii napr. favourite_disagreement >= 20 pp nastaví force_fresh=True)
  -> pre každú nohu skontroluje: nevyžaduje force_fresh/anomália nové potvrdenie A je market_confirmed_at <= 15 s?
     -> ÁNO: "fresh_enough" bez sieťovej požiadavky!
     -> NIE (vrátane anomálie aj pri veku < 15 s!): cooldown check -> POST /odds/v1/refresh (force_fresh=True pri anomálii)
  -> kolektor (v rámci toho istého AdaptiveRate rozpočtu; pri ACCESS_STOP ihneď source_unavailable) vykoná cielený fetch
     (in-flight dedup zlúči súbežné požiadavky rovnakého kľúča)
  -> odpoveď musí obsahovať potvrdenie žiadaných market_ids/selection_ids (matched_markets/matched_selections)
  -> Scanner zavolá pump() a PREPOČÍTA arbitráž z reálnych aktualizovaných pozorovaní (nestačí len status="refreshed"!)
  -> publication.validate() overí identitu, orientáciu, settlement, čerstvosť (<= 30 s / 15 s), staleSister a anomálie
  -> VERIFIED publikácia len ak prešli VŠETKY nohy; inak ostáva AWAITING_VERIFICATION / PROVISIONAL.
```
- **Anomália nikdy neobchádza čerstvé potvrdenie:** `RefreshCoordinator` pri `req.requires_new_source_confirmation` (`force_fresh=True` alebo neprázdne `anomaly_reasons`) odovzdá natívnu požiadavku adaptéru. Spoločný dopyt možno použiť iba pred odoslaním. Každý čakateľ overuje svoj výber, identitu a čas.
- **Natívne C4:** voliteľné `receipt` v `surebet-refresh-result/1` nesie zdroj, čas odpovede a odtlačky požadovaných trhov/výberov vrátane identity, stavu, ceny, roly a časov. Odtlačok zahŕňa kanonický titul e-športu podľa `identity.esport_game` a obmedzenia C1 (`srl`, `reschedule_pending`, `min_multiple`). Samotné metadáta sa v dôkaze neposielajú.
- Producent, vzdialený Scanner, Inspector aj každý čakateľ overia pôvodnú identitu a zhodu dôkazu s vlastným OddsStore. Chýbajúci alebo nezhodný dôkaz vrátane starého odtlačku bez titulu e-športu nestačí. Pri chybe prenosu zostáva dotknutá cena nedostupná aj v ďalších cykloch až do prijatia zodpovedajúceho alebo novšieho pozorovania. `receipt` pri chybe slúži iba na zadržanie ceny. CDP používa vlastný dôkaz brány.
- `receipt.cells` dokazuje iba požadované ciele. Voliteľné `receipt.scope` nesie úplnosť a po trhoch režim (`full`, `partial`, `retained`, `closed`), ID a odtlačky ponúk bez časov. Slúži výlučne na zadržanie rozporných cien aj mimo požiadavky. Vynechanie je dôkazom odstránenia iba pri úplnom detaile. Nezmeneným výberom ostáva pôvodný čas; posun času trhu ich nepotvrdzuje. Limit je 8 192 riadkov pre `cells`, 8 192 trhov a výberov spolu pre `scope` a 1 MiB pre celý dôkaz. Prekročenie vráti `error: receipt_too_large` bez skrátenia zoznamu. Pri aktualizácii nasadiť najprv producenta: starý formát bez `scope` chráni len vyžiadané ciele.
- **Adresovanie výberov (zmena na integračnej vetve Stake, ešte nie produkcia):** neprázdne `selection_ids` vyžaduje presne jeden rôzny `market_id`. ID výberu môže byť lokálne pre každú inštanciu trhu. Pre viac trhov s konkrétnymi výbermi poslať samostatné požiadavky podľa trhu; nejednoznačná požiadavka skončí `selection_ids_require_one_market` bez prístupu k zdroju. Samotné `market_ids` bez výberov naďalej podporujú viac trhov.

### 5. Ochrana rozpočtu a prevencia slučiek
- **Jediný rozpočet:** Každý refresh prechádza cez ten istý `AdaptiveRate` / `PoliteHTTP` a rešpektuje `ACCESS-STOP`, `BLOCKED`, `BACKOFF` aj `Retry-After`.
- **Anti-starvation:** Refresh + boost čerpajú max `hot_share` (konfigurovateľné, predvolene `0.25`).
- **Anti-loop & Deduplikácia:** `RefreshCoordinator` vynucuje cooldown na ne-vynútené opakovania a in-flight deduplikáciu súbežných požiadaviek; Scanner má max `1` revalidačné kolo na kandidáta a strop `max_per_scan`.
### 6. Správanie pri zlyhaní (fail-closed)
- Ak **ktorákoľvek** požadovaná stávkovka vráti `timeout`, `rate_limited`, `source_unavailable`, `unsupported` alebo `error`, Scanner **nesmie** označiť príležitosť ako `VERIFIED`.
- Ak `source_state` je `ACCESS_STOP` / `BLOCKED` / `DISABLED`, server okamžite vráti `source_unavailable` (< 5 ms) bez čakania na deadline a bez pokusu o pripojenie.

### 7. Požiadavky na kompatibilitu
- `POST /odds/v1/boost` naďalej prijíma pôvodný tvar `{"bookmaker", "fixtures"}` bez `items`.
- `cdp_gateway/gateway.py` dopĺňa `POST /odds/v1/boost` aj `POST /odds/v1/refresh` (doteraz vracal 404).
- Adaptér, ktorý nepodporuje single-fixture refresh (napr. pasívny stream bez detail endpointu), vracia `status="unsupported"` (alebo vráti `fresh_enough`, ak stream čerstvo potvrdil trh).

### 8. Vlastník implementácie
- **Shared Core & Integration:** `wire.py`, `RemoteAdapter`, `cdp_gateway/gateway.py`, `runtime.py`, JS `plan.mjs` verify-bridge.
- **Matching & Arbitrage:** orchestrácia revalidácie v Scanneri (`main.py` `_verify_ingest`) a `publication.py` brána.
- **Bookmaker workstreamy (Fortuna, Niké, Tipos):** implementácia single-fixture `refresh(fixture_id, market_ids, deadline)` metódy v adaptéri (Tipos už má `GetWebStandardEventExt`, Fortuna má `fixture/{fid}/markets`, Niké má `boxes/extended/sport-event-id`).

### 9. Očakávané moduly a súbory
- `surebet/ingestion/wire.py`, `surebet/ingestion/adapter.py`, `surebet/ingestion/runtime.py`
- `surebet/cdp_gateway/gateway.py`, `tools/bet365-cdp/plan.mjs`
- `surebet/main.py`, `surebet/publication.py`

### 10. Povinné konformančné testy (offline)
- `test_refresh_short_circuits_when_fresh_enough`: 0 upstream requestov ak `age <= 15 s`.
- `test_refresh_deduplicates_concurrent_requests`: 5 paralelných požiadaviek na rovnaký `fixture_id` = 1 upstream fetch.
- `test_refresh_never_bypasses_access_stop_or_backoff`: v stave `ACCESS_STOP` vráti okamžite `source_unavailable`, 0 upstream requestov.
- `test_refresh_timeout_blocks_verified_publication`: ak noha B nestihne `deadline_ms`, `publication.validate()` zamietne.
- `test_refresh_anti_loop_cooldown`: opakovaný kandidát v rámci 15 s nespustí ďalšiu revalidáciu.

---

## C5. Capability-Based Acquisition & Parallel Worker Pool kontrakt

### 1. Účel
Zdieľaný behaviorálny kontrakt pre viacvrstvový a paralelný zber bez vnucovania rovnakej akvizičnej stratégie všetkým stávkovkám:
- **Fortuna:** bulk overview (typovaný batch 50) + individuálne plné detaily (2+ workery),
- **Niké:** paralelný worker pool pre individuálne detaily (`K = min(8, ceil(rate))`) + ne-dátumové listovanie,
- **Tipos:** rýchla filtrovaná vrstva klasifikovaných `GameIds` + pomalá plná vrstva (všetky športy/GameIds) + `GetWebStandardEventExt` na cielený refresh.

### 2. Producent a konzument
- **Zdieľané knižnice `[IMPLEMENTOVANÉ VO VLNE 0]`:** `surebet/ingestion/transport/pool.py` (Python: `SourceCapabilities`, `PacedWorkerPool`, `merge_partial_and_authoritative`), `tools/bet365-cdp/pool.mjs` (`createWorkerPool`), `tools/bet365-cdp/blocked.mjs` (`createBlockedTracker`).
- **Konzumenti (Vlna 1):** Fortuna, Niké a Tipos (offline). Zvyšné adaptéry sa teraz nemigrujú.

### 3. Rozhranie a dátová schéma `[IMPLEMENTOVANÉ VO VLNE 0]`
```python
@dataclass(frozen=True)
class SourceCapabilities:
    transport: Literal["native_http", "cdp_browser", "extension_ws"]
    layers: tuple[str, ...]               # napr. ("discovery", "fast_overview", "full_detail")
    supports_parallel_workers: bool       # max_in_flight > 1
    max_workers_technical: int            # napr. Fortuna 4, Niké 8, Tipos 1–2
    supports_single_fixture_refresh: bool # pre C4 POST /odds/v1/refresh
    supports_market_subset_refresh: bool  # napr. Fortuna side_overview / Tipos GameIds
    supports_live_push: bool
```
**Kontrakt zdieľaného Worker Poolu (Python `PacedWorkerPool` / JS `createWorkerPool`):**
- `submit(key, layer, priority, deadline, fn)` — s **in-flight deduplikáciou podľa `key`** (`(layer, fixture_id)`).
- Všetci workeri zdieľajú **jediný** `AdaptiveRate` (C6) pre celú stávkovku: pred každým HTTP/fetch volaním zavolajú `rate.acquire(layer, deadline)`.
- `max_workers` obmedzuje iba súbežnosť (prekrytie RTT latencie), **nikdy nenásobí RPS rozpočet**.
- `cancel(key)` / `deadline` timeout: zruší čakajúcu položku vo fronte bez vyčerpania tokenu.

### 4. Sémantika ochrany pred out-of-order a parciálnymi odpoveďami (zovšeobecnenie Fortuna `7187405`)
Každá odpoveď nesie `request_started_at` (čas štartu požiadavky) a `authoritative: bool`:
1. **Autoritatívna plná odpoveď (`authoritative=True`, napr. detail / full offer):** smie nahradiť trhy iba ak jej `request_started_at >= market.last_authoritative_started_at`. Ak medzitým dobehol novší čiastočný prehľad (`partial.request_started_at > detail.request_started_at`), **zachovajú sa iba trhy potvrdené týmto novším prehľadom** — staršie prehľadové trhy sa neprenášajú.
2. **Čiastočná odpoveď (`authoritative=False`, napr. side overview / fast `GameIds`):** je **striktne aditívna**. Aktualizuje iba vrátené trhy a ich vlastné `confirmed_at`. Nikdy nemaže nevrátené trhy a nikdy nepredlžuje `fixture.confirmed_at` ani `confirmed_at` ostatných trhov.
3. **Neskorý 404 / fallback:** starší 404 (s `request_started_at < last_success_started_at`) nesmie nastaviť cooldown ani zmazať novší úspešný detail.
4. **Prioritizácia vrstiev v spoločnom plánovači:** `publish_verify (C4)` > `discovery (ak overdue)` > `initial_detail` > `fast_layer / overlap_high (C3)` > `full_detail` > `background_unmatched` (s garantovaným podielom min 15 % na zabránenie hladovaniu).

### 5. Životný cyklus
- Štart poolu pri `Adapter.start()`, čisté zastavenie (drain/cancel) pri `Adapter.stop()` do 5 s (bez blokovania systemd `TimeoutStopSec`).
- Pri prechode `AdaptiveRate` do `BACKOFF` alebo `ACCESS_STOP` pool okamžite zastaví odosielanie nových úloh zo všetkých vrstiev naraz.

### 6. Správanie pri zlyhaní
- Výnimka v jednom workerovi nesmie zhodiť pool; zaznamená sa do telemetrie vrstvy a odovzdá sa `AdaptiveRate`.
- Ak je pool plný (fronta nad limitom), zahadzujú sa len najnižšie prioritné background položky (nie `publish_verify` ani `discovery`).

### 7. Požiadavky na kompatibilitu
- Fungujúce kolektory (SynotTip, DOXXbet, Stake) netreba v tejto fáze prepisovať — prejdú na pool len keď sa budú meniť. Niké (`M1`), Fortuna a Tipos (dvojvrstvový návrh) použijú tento kontrakt priamo.

### 8. Vlastník implementácie
- **Shared Core & Integration:** `surebet/ingestion/transport/pool.py`, `tools/bet365-cdp/pool.mjs`, `tools/bet365-cdp/blocked.mjs` (odstránenie 5× copy-paste `blockedUntil`).
- **Bookmaker workstreamy:** deklarácia `CAPABILITIES`, konfigurácia vrstiev a napojenie vlastných fetch funkcií.

### 9. Očakávané moduly a súbory
- `surebet/ingestion/transport/pool.py` `[NOVÉ]`
- `tools/bet365-cdp/pool.mjs` `[NOVÉ]`
- `tools/bet365-cdp/blocked.mjs` `[NOVÉ]`

### 10. Povinné konformančné testy (offline)
- `test_worker_pool_concurrency_never_multiplies_rps_budget`: 8 workerov pri rozpočte 4 RPS nesmie prekročiť 4 req/s (plus max 1 povolený burst).
- `test_in_flight_dedup_collapses_duplicate_fixture_requests`.
- `test_out_of_order_partial_and_detail_merge_preserves_newer_confirmed_at`: regresný test modelu `7187405` pre Fortunu aj dvojvrstvový Tipos.
- `test_late_404_cannot_poison_newer_detail`.

---

## C6. Zdieľaný adaptívny regulátor tempa (`AdaptiveRate`)

### 1. Účel
Jednotný behaviorálny kontrakt pre Python (`surebet/ingestion/transport/rate.py`) a JS (`tools/bet365-cdp/adaptive-rate.mjs`), ktorý nájde udržateľný pracovný bod v rámci povoleného rozpočtu stávkovky bez prekrývajúcich sa duplicitných limiterov.

### 2. Producent a konzument
- **Zdieľané implementácie:** `surebet/ingestion/transport/rate.py` `[ROZŠÍRENIE]`, `tools/bet365-cdp/adaptive-rate.mjs` `[ROZŠÍRENIE]`.
- **Konzumenti:** `PoliteHTTP`, všetky natívne adaptéry, všetky JS kolektory, Inspector (`rates.py`).

### 3. Rozhranie a dátová schéma `[IMPLEMENTOVANÉ VO VLNE 0]`
Päťstupňové oddelenie autorizácie, konfigurácie a naučeného stavu (`surebet/source_budgets.json` + `surebet/bookmaker_config.py` + `surebet/ingestion/transport/rate.py` + `tools/bet365-cdp/bookmaker-config.mjs`):
1. **Autorizácia zdroja (`source_budgets.json`):**
   - **Fortuna (`fortuna`) a Niké (`nike`):** `authorization_kind = "operator_attested_unrestricted"` (`authorized_budget_rps = null` — operátor potvrdil e-mailovú autorizáciu bez objemového limitu; v kóde aj dokumentácii je to zaznamenané ako *operátorom atestovaná autorizácia*, nie nezávisle overený e-mailový dôkaz).
   - Rozpočet určuje záznam každého zdroja v `source_budgets.json`. Aktuálna blokácia zdroja má vždy prednosť. Chýbajúci číselný limit autorizácie neruší ostatné stropy.
2. **Operátorský strop:** `desired_max_rps` centrálnej konfigurácie nie je vynútené tempo.
3. **Technický strop (`technical_max_rps`):** Fortuna a Niké 20, Tipos, SYNOTtip, Stake a Tipsport 10, MonacoBet 1 požiadavka/s. Platí najnižší z dostupných stropov vrátane operátorského a autorizačného.
4. **Naučené adaptívne tempo (`AdaptiveRate.current` v `rate_state.json`):** regulátor sám hľadá udržateľný pracovný bod a nikdy nevynucuje okamžitý beh na 20 req/s (štartuje na `initial_rps`, zachováva pacing, backoff, `Retry-After`, `ACCESS-STOP` a host safety).
5. **Skutočne namerané tempo (`observed_rps` v telemetrii):** merané v oknách `AdaptiveRate.stats()`.
- **Upozornenie pre Vlnu 0 a Vlnu 1:** Žiadne vyššie tempo sa **neaktivuje** v produkcii ani v živých testoch; aktívne obmedzenia prístupu (napr. Tipos `ACCESS-STOP`, Tipsport 429, Chance 403) majú vždy absolútnu prednosť pred autorizáciou.
- **Cross-runtime vektorové testy `[IMPLEMENTOVANÉ VO VLNE 0]`:** `surebet/ingestion/fixtures/adaptive_rate_vectors.json` overený proti Python `transport/rate.py` aj JS `adaptive-rate.mjs` (4 deterministické scenáre: rast, brzda na 3 transient chyby, `Retry-After`, prázdne okno pri blokácii).

### 4. Sémantika správania
- **Jediný limiter v `PoliteHTTP`:** Odstrániť paralelné zdvojovanie starého `RateLimiter` + `PoliteHTTP.adaptive` vedľa `AdaptiveRate`. `PoliteHTTP` deleguje všetko tempo aj backoff na `AdaptiveRate`.
- **Rast:** Okno `window_sec` (900 s), ≥ 20 vzoriek, `success >= 0.98`, `utilization >= 0.80`, `pressure_ratio >= 0.50` v 2 po sebe nasledujúcich oknách → krok `min(effective_ceiling_rps, current * 1.15, current + 0.5)`. Bez autorizovaného priestoru nad `initial_rps` tempo nikdy nerastie.
- **Brzda:** `streak >= 3` transient chýb alebo `transient_ratio >= 0.05` alebo `p95 > max(baseline * 1.8, baseline + 150 ms)` → `current = max(floor_rps, current * 0.75)`, exponenciálny backoff `min(300, 5 * 2^(strikes - 1))` (max 8 strikes).
- **Učenie na minime:** Pri pomalom okne so 100 % úspešnosťou a `p95_ms * current_rps <= 1000` aktualizuje CDP a natívny Tipos PREMATCH referenciu `0,8 × baseline + 0,2 × p95`. V tomto okne tempo nerastie. CDP dokončí bežnú pauzu a nasledujúce okno počíta až od jej konca; Tipos pri tejto latencii zachováva pôvodné tempo bez pauzy. Chyby, odmietnutie a `Retry-After` majú prednosť.
- **Meranie:** Latencia požiadavky používa presný p50/p95 z aktuálneho okna (poradie `ceil(p × počet vzoriek)`, od 1). Histogram ostáva iba pre čakanie vo fronte. Pauza sa nepočíta do využitia. Predĺženie pauzy transportom zachová počet chýb aj merania. Na minime Tipos PREMATCH pri p95 nad intervalom požiadaviek brzdí aj bez predchádzajúcej referencie.
- **`Retry-After`:** Hlavička (sekundy aj HTTP-date) má vždy prednosť pred lokálnym backoffom.
- **Browser background traffic:** JS `traffic.mjs` (CDP `Network.requestWillBeSent`) účtuje aj požiadavky vygenerované samotnou stránkou proti tej istej doméne do metriky `background_rps`; ak `background_rps > 0.2 * effective_ceiling_rps`, `AdaptiveRate` zníži dostupnú kvótu pre aktívny zber (`effective_collector_rps = max(floor_rps, effective_ceiling_rps - background_rps)`).

### 5. Životný cyklus
- Pri štarte načíta `rate_state.json`; ak `saved.current > effective_ceiling_rps`, okamžite ho oreže na `effective_ceiling_rps` (nikdy neprekročí strop po znížení konfigurácie).
- Pri zlyhaní `401`/`403`/`407`/challenge/`3xx(redirects=False)` sa regulátor **neučí** — okamžite spúšťa terminálny `ACCESS_STOP` / `BLOCKED` (C11).

### 6. Správanie pri zlyhaní
- Poškodený `rate_state.json` → bezpečný fallback na `initial_rps = min(initial_rps, effective_ceiling_rps)` s varovaním v logu; nikdy nesmie otvoriť strop.

### 7. Požiadavky na kompatibilitu
- Číta existujúce `native_rate.json` aj `<site>-state.json` (`adaptive_rate` blok) bez straty naučenej `baseline_ms` a `strikes`.
- Inspector `rates.py` číta rovnakú schému `surebet-native-rates/1` s doplnenými poľami `authorized_budget_rps`, `operator_desired_max_rps`, `effective_ceiling_rps`.

### 8. Vlastník implementácie
- **Shared Core & Integration** (`rate.py`, `adaptive-rate.mjs`, `http.py`, `inspector/rates.py`).

### 9. Očakávané moduly a súbory
- `surebet/ingestion/transport/rate.py`
- `surebet/ingestion/transport/http.py`
- `tools/bet365-cdp/adaptive-rate.mjs`
- `surebet/inspector/rates.py`

### 10. Povinné konformančné testy (offline)
- **Zdieľaná testovacia vektorová sada (JSON fixture)** spustená proti Python `rate.py` aj JS `adaptive-rate.mjs` (bitovo zhodné rozhodnutia pre tie isté sekvencie úspechov/chýb/latencií/Retry-After).
- `test_operator_desired_20rps_clamped_by_authorized_budget`: pri `authorized=4`, `desired=20` nesmie `effective_ceiling` ani `current` prekročiť `4.0`.
- `test_browser_background_traffic_reduces_collector_headroom`.
- `test_terminal_403_triggers_stop_not_adaptive_learning`.

---

## C7. Centralizovaná konfigurácia bookmakerov

### 1. Účel
Eliminovať 6 fragmentovaných zdrojov konfigurácie (`config.py`, `*.env`, `scanner-sources.env`, `sources.conf`, `automat/prematch/config.json`, 7-vrstvové systemd drop-iny) jedným autoritatívnym operátorským modelom, oddeleným od tajomstiev, zdrojových rozpočtov a naučeného runtime stavu.

### 2. Producent a konzument
- **Autoritatívny zdroj:** Operátor upravuje `/etc/surebet-server/bookmakers.json` (schema `surebet-bookmakers-config/1`), oddelený od `surebet/source_budgets.json` (autorizácie a technické stropy), tajomstiev (`proxy_secrets.env`) a naučeného runtime stavu.
- **Konzumenti `[IMPLEMENTOVANÉ VO VLNE 0]`:** `surebet/bookmaker_config.py` (Python) a `tools/bet365-cdp/bookmaker-config.mjs` (Node) — s plným legacy fallbackom bez nastavenia `SUREBET_BOOKMAKERS_CONFIG` a s fail-closed validáciou schémy a zákazu inline proxy hesiel (`user:pass@`).

### 3. Rozhranie a dátová schéma `[IMPLEMENTOVANÉ VO VLNE 0]`
```json
{
  "schema": "surebet-bookmakers-config/1",
  "defaults": {
    "freshness": {
      "prematch_policy_mode": "legacy",
      "candidate_ttl_sec": 300,
      "publish_fresh_without_reval_sec": 15,
      "publish_max_age_sec": 30,
      "refresh_target_sec": {"lt_1h": 30, "h1_6": 60, "h6_24": 120, "gt_24h": 180, "unmatched_bg": 240}
    },
    "adaptive_rate": {
      "window_sec": 900,
      "margin": 1.0
    },
    "revalidation": {
      "enabled": true,
      "deadline_ms": 4000,
      "cooldown_sec": 15,
      "max_per_scan": 5,
      "hot_share": 0.25
    },
    "overlap_priority": {
      "enabled": true,
      "ttl_sec": 180,
      "background_reserve_share": 0.15
    },
    "outage_alert": {
      "enabled": true,
      "threshold_sec": 600,
      "repeat_sec": 3600,
      "suppress_on_access_stop": true,
      "suppress_on_disabled": true,
      "channels": []
    },
    "srl_exclusion": {
      "enabled": true
    },
    "proxy": {
      "mode": "direct"
    }
  },
  "bookmakers": {
    "fortuna": {
      "enabled": true,
      "mode": "native",
      "desired_max_rps": 20.0,
      "initial_rps": 4.0,
      "workers": 2,
      "proxy": {"mode": "direct"},
      "capabilities_override": {"side_batch": 50, "side_type_cap": 64}
    },
    "nike": {
      "enabled": true,
      "mode": "cdp",
      "desired_max_rps": 20.0,
      "initial_rps": 3.0,
      "workers": 6,
      "adaptive_rate": {"margin": 1.1},
      "proxy": {"mode": "direct"}
    },
    "tipos": {
      "enabled": false,
      "mode": "native",
      "desired_max_rps": 2.0,
      "initial_rps": 1.0,
      "workers": 1,
      "proxy": {"mode": "direct"}
    }
  }
}
```

**Prísne oddelenie štyroch druhov súborov:**
1. **Operátorská konfigurácia** (`/etc/surebet-server/bookmakers.json`) — čo operátor chce (zapnutie, `desired_max_rps`, TTL, workers, proxy, outage, SRL).
2. **Dokumentované zdrojové rozpočty a obmedzenia** (`surebet/source_budgets.json` v repozitári, zmena len v Git s auditným dôkazom) — `authorized_budget_rps`, povolené režimy, zakázané akcie. Operátor ich v `bookmakers.json` nemôže obísť.
3. **Tajomstvá** (`/etc/surebet-server/secrets.env`, `/etc/surebet-server/proxy_secrets.env`, práva `0600`) — tokeny, proxy credentials; odkazované iba cez `credentials_ref`.
4. **Naučený runtime stav a stop markery** (`/var/lib/surebet-server/...`: `rate_state.json`, `sites.json`, `ACCESS-STOP`, `match_registry.sqlite3`) — nikdy neprepisuje operátorskú konfiguráciu.

### 4. Precedencia a globálne vs per-bookmaker hodnoty
- Režim zberu určuje `bookmakers.<key>.mode`, inak `INFO.collector_mode`. Na štart
  adaptéra vyžaduje `permits_adapter()` rozpočet a povolenie aj v legacy režime.
  `reference_only` v ňom dovoľuje len čítanie explicitného vzdialeného exportu.
- **Globálne defaulty (`defaults`):** PREMATCH TTL a 3-stupňová čerstvosť, revalidačná politika, overlap priority parametre, outage alert prahy, SRL exclusion (vždy `true`), default proxy (`direct`), okno adaptivity (900 s).
- **Per-bookmaker overrides (`bookmakers.<key>`):** `enabled`, `desired_max_rps`, `initial_rps`, `workers`, `proxy`, `adaptive_rate.margin`, source-specific `capabilities_override`.
- **Autoritatívna precedencia (od najsilnejšej po najslabšiu):**
  1. Tvrdé bezpečnostné obmedzenia (`ACCESS-STOP` / `sites.json` denial / `source_budgets.json` `authorized_budget_rps` — nemožno prebiť konfiguráciou!)
  2. `bookmakers.json` `bookmakers.<key>` override
  3. `bookmakers.json` `defaults`
  4. Legacy fallback (len počas migrácie, ak `SUREBET_BOOKMAKERS_CONFIG` nie je nastavený): systemd env / `automat/prematch/config.json` / `surebet/config.py` defaulty.
- **Zákaz rozporov:** Ak je `bookmakers.json` prítomný a súčasne existujú zastarané konfliktné env premenné (napr. `FORTUNA_PREMATCH_MAX_RPS` alebo `nike_hard_max_rps`), loader zapíše jasné varovanie `config_deprecated_env_ignored` a použije výlučne `bookmakers.json` (žiadne tiché prepisovanie na 4 miestach).

### 5. Migračná stratégia (postupná, bez výpadku)
1. **Fáza 1:** Implementovať `surebet/bookmaker_config.py` + `tools/bet365-cdp/bookmaker-config.mjs` s plným fallbackom na legacy env/`config.json`.
2. **Fáza 2:** Pridať `surebetctl config export-current` (vygeneruje návrh `bookmakers.json` z dnešných env/`config.json` na kontrolu) a `surebetctl config validate`.
3. **Fáza 3:** Postupne prepínať služby (Fortuna → Niké/Gateway/Automat → Tipos → Scanner/Inspector) na `SUREBET_BOOKMAKERS_CONFIG=/etc/surebet-server/bookmakers.json` a **odstraňovať** prekryvné systemd drop-iny.
4. **Fáza 4:** Po overení odstrániť duplicitné `*_INITIAL_RPS`/`*_ADAPTIVE_CEILING_RPS`/`*_HARD_MAX_RPS` premenné z env šablón.

### 6. Správanie pri zlyhaní (fail-closed)
- Neplatný JSON, neznámy kľúč v schéme, záporný rate alebo `enabled=true` bez existujúceho `source_budgets` záznamu → služba **odmietne štart** s jasnou chybou (`SystemExit(2)`), nikdy nepadne potichu na nebezpečný default.

### 7. Požiadavky na kompatibilitu
- Bez nastavenia `SUREBET_BOOKMAKERS_CONFIG` existujúce služby aj všetky dnešné testy bežia bez zmeny.

### 8. Vlastník implementácie
- **Shared Core & Integration** (`surebet/bookmaker_config.py`, `surebet/source_budgets.json`, `tools/bet365-cdp/bookmaker-config.mjs`, `deploy/bin/surebetctl`).

### 9. Očakávané moduly a súbory
- `surebet/bookmaker_config.py` `[NOVÉ]`
- `surebet/source_budgets.json` `[NOVÉ]`
- `tools/bet365-cdp/bookmaker-config.mjs` `[NOVÉ]`
- `surebet/config.py` (tenký wrapper čítajúci `bookmaker_config`)

### 10. Povinné konformančné testy (offline)
- `test_python_and_js_resolve_identical_effective_config`: rovnaký `bookmakers.json` + `source_budgets.json` dá identické efektívne hodnoty v Pythone aj Node.
- `test_invalid_schema_fails_closed_at_startup`.
- `test_legacy_fallback_preserves_existing_defaults_when_config_absent`.
- `test_deprecated_env_warns_and_does_not_override_authoritative_json`.

---

## C8. Nezávislá per-bookmaker proxy a transportná konfigurácia

### 1. Účel
Umožniť každej stávkovke nezávisle používať priame spojenie (`direct`), autorizované HTTP proxy (`http`) alebo SOCKS5 proxy (`socks5`) s prísnou izoláciou, fail-closed správaním a ochranou tajomstiev. **Proxy slúži výlučne na autorizované sieťové smerovanie, nikdy na obchádzanie geo-obmedzení, blokácií, 403/429 ani `ACCESS-STOP`.**

### 2. Producent a konzument
- **Konfigurácia:** `bookmakers.json` `bookmakers.<key>.proxy` (C7) + `/etc/surebet-server/proxy_secrets.env` (`0600`).
- **Konzumenti:** `surebet/ingestion/transport/http.py` (`PoliteHTTP` pre Python), `tools/bet365-cdp/cdp.mjs` + `main.mjs` + `deploy/bin/surebet-browser` (pre browser/CDP).

### 3. Rozhranie a dátová schéma `[NOVÉ]`
```json
// V bookmakers.<key>.proxy (NIKDY neobsahuje heslo ani user:pass v URL!)
{
  "mode": "direct" | "http" | "socks5",
  "host": "proxy.example.internal",
  "port": 1080,
  "credentials_ref": "PROXY_AUTH_NIKE",   // kľúč v proxy_secrets.env (formát user:pass) alebo null
  "remote_dns": true,                     // pre socks5 -> socks5h:// (DNS cez proxy)
  "tls_verify": true,                     // default true; false zakázané bez explicitného test flagu
  "connect_timeout_sec": 10.0,
  "pool_maxsize": 8,
  "telemetry_label": "proxy-sk-auth-1"    // bezpečný názov pre metriky/logy (bez host/port/hesla)
}
```
- **Python `PoliteHTTP`:** vlastná `requests.Session()` na každý adaptér s `session.trust_env = False` (zabraňuje zdedeniu globálnych `HTTP_PROXY`/`HTTPS_PROXY` env premenných!), explicitným `session.proxies = {"http": url, "https": url}` (`socks5h://` pri `remote_dns=true`, vyžaduje `PySocks` / `requests[socks]` ak je `socks5` zvolený) a vlastným `HTTPAdapter(pool_connections=..., pool_maxsize=...)`.
- **Browser / CDP izolácia (KRITICKÉ — dnes 6 stávkoviek zdieľa jedno Chromium `:9223`):**
  - Zdieľaný browser bez per-context proxy by presmeroval VŠETKY stávkovky naraz.
  - Povolené sú len dva izolované režimy pre CDP stávkovku s `mode != "direct"`:
    1. **Primárny (preferovaný):** dedikovaný Chromium proces (`surebet-server-browser@<site>.service` na vlastnom CDP porte a profile s `--proxy-server=...` a `--host-resolver-rules` pri SOCKS5) — plná izolácia DNS, cookies, connection poolu aj RAM/pádov.
    2. **Alternatívny (len pre HTTP proxy bez auth alebo s CDP `Fetch.authRequired`):** izolovaný `Target.createBrowserContext({ proxyServer })` v rámci Chromia — **len ak** je overené, že iné karty v default kontexte ostávajú `direct` a SOCKS5 + auth je podporovaný (Chromium natívne nepodporuje SOCKS5 auth v `--proxy-server` ani v `createBrowserContext`; v takom prípade je povinný lokálny autorizovaný forwarder alebo HTTP proxy — fail-closed pri štarte!).

### 4. Sémantika bezpečnosti a telemetrie
- **Redakcia tajomstiev:** Všetky logy, výnimky (`requests.exceptions.ProxyError` často obsahuje URL s `user:pass`!), `/api/status`, `ingest_status.json` aj `surebet-ro` exporty musia prejsť funkciou `redact_proxy_url()` — vždy zobrazujú len `telemetry_label` alebo `mode://***@host:port`.
- **Fail-closed smerovanie:** Ak je `mode in ("http", "socks5")` a proxy zlyhá (timeout, 407, connection refused, chýbajúci `credentials_ref`, chýbajúci `PySocks`), požiadavka **zlyhá ako transportná chyba** — **nikdy** nesmie ticho spadnúť na `direct`! HTTP 407 = terminálny stav `BLOCKED/auth_required` (ako 401/403).
- **Zachovanie ochrán:** Proxy nijako nemení `authorized_budget_rps`, `AdaptiveRate`, `ACCESS-STOP` ani `sites.json` denial. Viac proxy pre jednu stávkovku (rotácia IP) je v schéme **úmyselne nepodporované** (iba jeden objekt `proxy` na stávkovku).
- **Telemetrická atribúcia:** `surebet-traffic/1` a `ingest_status.json` nesú polia `transport_mode` (`direct|http|socks5`) a `transport_label` (`telemetry_label`).

### 5. Životný cyklus
- Validácia proxy konfigurácie pri štarte (prítomnosť `credentials_ref` v `proxy_secrets.env`, dostupnosť `socks` závislosti ak `mode == "socks5"`). Zlyhanie validácie = proces neštartuje.
- Zmena proxy vyžaduje reštart daného zberača (a prípadného dedikovaného browser profilu), aby nezostali otvorené staré pooled spojenia.

### 6. Správanie pri zlyhaní
- Nedostupná proxy → chyba pripojenia, `AdaptiveRate` backoff a po 10 min outage alert (C11); **0 priamych paketov na stávkovku**.
- Chýbajúce heslo pre `credentials_ref` → fail-closed pri štarte.

### 7. Požiadavky na kompatibilitu
- Predvolene `mode: "direct"` pre všetky stávkovky; žiadne proxy sa v tejto fáze nekonfigurujú ani netestujú proti reálnym cieľom.

### 8. Vlastník implementácie
- **Shared Core & Integration** (`surebet/ingestion/transport/proxy.py` `[NOVÉ]`, `http.py`, `tools/bet365-cdp/cdp.mjs`, `deploy/bin/surebet-browser`).

### 9. Očakávané moduly a súbory
- `surebet/ingestion/transport/proxy.py` `[NOVÉ]`
- `surebet/ingestion/transport/http.py`
- `tools/bet365-cdp/cdp.mjs`, `tools/bet365-cdp/main.mjs`

### 10. Povinné konformančné testy (offline, proti lokálnemu loopback stubu)
- `test_proxy_fail_closed_no_direct_fallback`: lokálny stub cieľového servera na loopbacku + mŕtvy proxy port → cieľový stub prijme **0 požiadaviek**.
- `test_proxy_trust_env_false_isolation`: nastavený env `HTTP_PROXY` neovplyvní adaptér s `mode="direct"`.
- `test_proxy_credentials_never_appear_in_logs_exceptions_or_status`: overenie redakcie pri úspechu aj pri `ProxyError` / 407.
- `test_cdp_browser_context_isolation`: v lokálnom mocku overiť, že proxy kontext knihy A neovplyvní knihu B na `direct`.
- `test_socks5_with_auth_in_chromium_fails_closed_at_startup`.

---

## C9. Zdieľaná validácia príbuzných feedov (`staleSister`)

### 1. Účel
Detegovať pravdepodobne zatuhnuté alebo oneskorené ceny u stávkovky na základe novšej ceny u dôkazom podloženej príbuznej stávkovky (prvý pár: `Tipos ↔ Synottip`, zdieľajúce platformu eTIPOS), bez hardcodovania algoritmu pre každý pár a bez zámeny rozdielu cien za automatický dôkaz chyby.

### 2. Producent a konzument
- **Implementácia a vlastníctvo:** **Matching & Arbitrage** (`surebet/sister_feeds.py` `[NOVÉ]`), volané z `surebet/arbitrage.py` / `surebet/publication.py` a zobrazované v `surebet/inspector/arb.py`.
- **Kolektory** tento mechanizmus **nesmú** duplikovať.

### 3. Rozhranie a dátová schéma `[NOVÉ]`
```python
@dataclass(frozen=True)
class SisterFeedRelation:
    relation_id: str                     # napr. "etipos_platform_sk"
    books: tuple[str, ...]               # napr. ("Tipos", "Synottip")
    evidence_ref: str                    # odkaz na doložený výskum (napr. "Tipos/COMPARISON.md §9.1")
    market_families: frozenset[str]      # napr. {"winner", "double_chance", "draw_no_bet", "totals", "handicap", "btts"}
    min_lead_sec: float = 10.0           # sestra musí mať novší confirmed_at aspoň o 10 s
    max_sister_age_sec: float = 120.0    # sestra sama musí byť čerstvá
    price_ratio_threshold: float = 1.05  # napr. leg.price > sister.price * 1.05 (kalibrovateľné)
    min_prob_diff: float = 0.03          # minimálny rozdiel implikovanej pravdepodobnosti
    action: Literal["shadow_log", "require_revalidation", "downgrade_provisional"] = "require_revalidation"

@dataclass(frozen=True)
class SisterCheckResult:
    triggered: bool
    relation_id: str | None
    sister_book: str | None
    leg_price: float | None
    sister_price: float | None
    leg_confirmed_at: float | None
    sister_confirmed_at: float | None
    reason: str | None                   # "sister_newer_lower_price" | "sister_market_suspended" | None
```

### 4. Sémantika a podmienky uplatnenia
Kontrola sa spustí **iba** ak sú splnené všetky štyri podmienky naraz:
1. **Overená identita zápasu aj trhu:** obe stávkovky sú v tej istej overenej skupine udalostí (`resolve_verified` alebo schválená kotva) a ide o presne zhodný kanonický kľúč trhu a výsledku (`market_key`, `outcome`, rovnaká čiara/obdobie/rozsah).
2. **Aplikovateľná rodina trhov:** rodina je v `relation.market_families`.
3. **Časové zarovnanie:** sestra má novší per-market `confirmed_at` minimálne o `min_lead_sec` (`sister.confirmed_at >= leg.confirmed_at + min_lead_sec`) a sama nie je staršia než `max_sister_age_sec`.
4. **Dôkaz cenového rozporu alebo pozastavenia:** `leg.price > sister.price * price_ratio_threshold` a rozdiel pravdepodobnosti `>= min_prob_diff`, ALEBO sestra má rovnaký trh novšie označený `suspended`/`closed`.

**Kľúčová zásada:** Samotný rozdiel cien **nie je dôkazom** zatuhnutia ani neplatnej arbitráže (príbuzné platformy môžu mať odlišnú maržu alebo lokálnu úpravu). Preto akcia `require_revalidation` vyvolá cielený `POST /odds/v1/refresh` (C4) na podozrivú nohu:
- ak čerstvá revalidácia potvrdí pôvodnú cenu (`confirmed_at >= sister.confirmed_at`) → arbitráž prechádza ďalej do `publication.validate()`, diagnostika zapíše `sister_diverged_confirmed`;
- ak revalidácia vráti novú nižšiu cenu / pozastavenie / timeout → príležitosť sa prepočíta alebo degraduje na `PROVISIONAL` (`stale_sister_unconfirmed`) a **nie je** publikovaná ako `VERIFIED`.
- Zapisuje sa ako štruktúrovaný signál vedľa `surebet/consistency.py` (leave-one-out medián) a pri opakovanom anomálnom rozpore smie otvoriť záznam v Review Queue kategórie `odds_anomaly` (C10).

### 5. Životný cyklus
- Vzťahy sú deklaratívne v `surebet/sister_feeds.py` (žiadne ad-hoc `if book == "Tipos"` v `arbitrage.py`).
- Štartuje v režime `shadow_log` na offline replayi (dáta 28.–30. 11.) na kalibráciu prahov; potom prechod na `require_revalidation`.

### 6. Správanie pri zlyhaní
- Ak sestra chýba, je `ACCESS_STOP` alebo má staršie dáta než kontrolovaná noha → kontrola vráti `triggered=False` (nesmie blokovať zdravú stávkovku kvôli vypnutej sestre).

### 7. Požiadavky na kompatibilitu
- Nezávislé od `book_family()` (ktoré bráni arbitráži *medzi* Tiposom a Synottipom). `staleSister` chráni arbitráž napr. `Tipos × Fortuna`, keď Synottip už ukazuje zmenu.

### 8. Vlastník implementácie
- **Matching & Arbitrage**.

### 9. Očakávané moduly a súbory
- `surebet/sister_feeds.py` `[NOVÉ]`
- Integrácia v `surebet/arbitrage.py`, `surebet/publication.py`, `surebet/inspector/arb.py`

### 10. Povinné konformančné testy (offline)
- `test_sister_newer_lower_price_triggers_revalidation_not_blind_reject`.
- `test_confirmed_revalidation_overrides_sister_disagreement`: odlišná ale čerstvo potvrdená cena je platná.
- `test_older_or_missing_sister_does_not_block_arb`.
- `test_unverified_event_identity_never_triggers_sister_check`.

---

## C10. Zdieľaná Review Queue a XLSX Export/Import

### 1. Účel
Jeden spoločný systém ručnej kontroly v Inspectore pre **tri kategórie**:
1. `identity` — nerozlíšené mapovania účastníkov, súťaží a zápasov (z Matching & Identity),
2. `market_classification` — neznáme typy trhov, nejednoznačné mapovania, rozdiely v pravidlách vyhodnotenia, podozrivá klasifikácia (z adaptérov / `evidence.py` / `bridge.py`),
3. `odds_anomaly` — podozrivé kurzy, nesúhlas favorita (`favourite_disagreement_pp >= 20.0` no-vig po pretrvávajúcej/nevyriešenej revalidácii), zlé priradenie čiar, opakované `staleSister` / `ladderBreak` anomálie (z `arbitrage.py` / `consistency.py` / `publication.py`). **Nesúhlas favorita nikdy nespôsobuje trvalé automatické zamietnutie ani maximálny strop ROI** — slúži na dodatočné overenie a kuráciu pretrvávajúcich anomálií.
### 2. Producent a konzument
- **Vlastník úložiska, API, UI a XLSX:** **Matching & Arbitrage** (rozšírenie `surebet/match_store.py` + `surebet/inspector/`).
- **Producenti záznamov (submitters):** Matching/Scanner, `consistency.py`/`sister_feeds.py`, `bridge.py`/`evidence.py`, a voliteľne akýkoľvek adaptér cez jednotné submit rozhranie.
- **Konzument:** Operátor cez Inspector UI a XLSX export/import workflow.

### 3. Rozhranie a dátová schéma `[ROZŠÍRENIE + NOVÉ]`

#### 3a. Rozšírený záznam `review_item` (SQLite migrácia v `surebet/match_store.py`)
```json
{
  "review_id": "rev_sha256_16hex",
  "revision": 3,
  "category": "identity" | "market_classification" | "odds_anomaly",
  "dedup_key": "cat:book:sport:native_event:native_market:reason",
  "bookmaker": "FortunaSK",
  "source": "prematch",
  "sport_raw": "Basketbal",
  "sport": "basketball",
  "competition_raw": "NBA",
  "native_event_id": "fx_12345",
  "native_market_id": "mkt_99",
  "native_type_id": "UFO_BASK_2WAY",
  "raw_names": {"event": "Lakers - Celtics", "market": "Víťaz vrátane predĺženia"},
  "raw_excerpt": {"summary": "max 2 KB ohraničený výrez — NIKDY celý payload"},
  "canonical_mapping": {"canonical_event_id": null, "current_semantics": null},
  "observed_odds": {"home": 1.85, "away": 1.95},
  "confirmed_at": 1764883200.0,
  "proposed_correction": {"action": "map_market_semantics", "payload": {"family": "winner", "way": 2, "scope": "overtime"}},
  "evidence": {"reason_codes": ["unclassified_high_volume"], "occurrences": 412, "impact_score": 87.5},
  "state": "open" | "in_review" | "resolved" | "rejected" | "superseded" | "quarantined",
  "created_at": 1764800000.0,
  "updated_at": 1764883200.0,
  "history": [{"rev": 1, "at": 1764800000.0, "by": "system", "state": "open", "note": "..."}]
}
```

#### 3b. Spoločné Submit rozhranie pre adaptéry a engine `[NOVÉ]`
- In-process (Python): `ReviewQueue.submit(record: ReviewSubmission) -> str` (vracia `review_id`; deduplikuje podľa `dedup_key`, zvyšuje `occurrences` a `impact_score`, neukladá opakované surové payloady > 2 KB).
- Z externých kolektorov / CLI: `POST /api/review/submit` (v Inspectore, loopback + token, ohraničený rate a veľkosť tela ≤ 64 KB) alebo pasívna extrakcia v Inspectore priamo z `OddsStore` + `bridge` rejection dôvodov (preferované pre neznáme trhy — kolektory tak nepotrebujú nový sieťový kanál!).

#### 3c. Inspector HTTP API a XLSX Export/Import `[NOVÉ]`
- `GET /api/review?category=&bookmaker=&state=open&limit=200` — zoznam zoradený podľa `impact_score DESC`.
- `GET /api/review/export.xlsx?category=&bookmaker=&state=open` — stiahnutie XLSX zošita.
- `POST /api/review/import/preview` (multipart `.xlsx`, max 10 MB) — **len validácia bez zápisu**: vráti `import_token`, `dry_run_summary` (valid, skipped_unchanged, conflicts, duplicates, invalid_rows) + pri zmene `identity` aj **automatický dry-run A/B dopad** (ako Matching P8).
- `POST /api/review/import/apply` (`{"import_token": "...", "confirm": true, "idempotency_key": "..."}`) — explicitne potvrdená, **transakčná** a **idempotentná** aplikácia do `match_store.py` s audit záznamom.

**Stĺpce XLSX (spoločné pre všetky 3 kategórie + 3 hárky alebo 1 hárok podľa kategórie):**
- **Read-only kotvy (zamknuté/kontrolované pri importe):** `review_id`, `revision`, `category`, `bookmaker`, `source`, `sport`, `competition`, `native_event_id`, `native_market_id`, `raw_names`, `canonical_mapping`, `observed_odds_readonly`, `confirmed_at_utc`, `reason_codes`, `impact_score`.
- **Editovateľné operátorom:** `decision` (`approve_proposed` | `custom_mapping` | `reject` | `defer` | prázdne = nedokončené), `target_canonical_id` / `decision_payload_json`, `research_evidence` (povinné pri schválení novej identity/klasifikácie), `reviewer_note`.

### 4. Bezpečnostné a korektnostné pravidlá
- **Nedôveryhodný vstup:** XLSX sa číta **výlučne** v bezpečnom režime bez spúšťania makier a bez vyhodnocovania vzorcov (`openpyxl.load_workbook(..., read_only=True, data_only=True)` + odmietnutie `.xlsm`, externých odkazov a XML entít; pri exporte escapovanie buniek začínajúcich `=`, `+`, `-`, `@` proti CSV/Excel formula injection).
- **Čiastočné vyplnenie:** Riadky s prázdnym `decision` sa pri importe ticho preskočia (`skipped_incomplete`).
- **Detekcia konfliktov:** Ak sa `revision` v databáze zmenila od exportu, riadok skončí v `conflicts` a neaplikuje sa.
- **Zákaz falšovania kurzov:** Manuálne rozhodnutie smie upraviť **iba** identitu (`entity`/`participant_alias`/`competition_alias`/`verified_binding`/`override`), klasifikáciu/interpretáciu trhu (vytvorí návrh/zaznamenanie pravidla s dôkazom) alebo potlačenie/karanténu anomálie. **Nikdy nesmie prepísať `observed_odds` ani vyrobiť falošnú arbitráž.**

### 5. Deduplikácia, zoskupovanie, retencia a prioritizácia
- Deduplikácia na `dedup_key` (napr. rovnaký neznámy `native_type_id` na 400 zápasoch vytvorí **1** review záznam s `occurrences=400`, nie 400 riadkov!).
- Prioritizácia: `impact_score` = kombinácia počtu výskytov, počtu prekrývajúcich sa stávkoviek, blízkosti výkopu a arbitrážnej relevantnosti.
- Retencia: `resolved`/`rejected`/`superseded` 180 dní (rovnaké ako dnešné `match_store.py`), `open` neexpiruje kým je aktívne; neaktívne `open` pre skončené zápasy (kategória `odds_anomaly`) prechádzajú po 14 dňoch do `superseded`.

### 6. Správanie pri zlyhaní
- Chyba v jednom riadku počas `/import/apply` rollbackne celú transakciu (žiadny polovičný import); rovnaký `idempotency_key` vráti pôvodný výsledok bez duplicitných zápisov.

### 7. Požiadavky na kompatibilitu
- Existujúce `review_item` záznamy v `match_store.py` (v28) dostanú migráciou v29 `category = 'identity'`, `revision = 1`.
- Starý webový panel (`surebet/web.py`) aj jeho `/api/review` boli odstránené; revízie obsluhuje Inspector.

### 8. Vlastník implementácie
- **Matching & Arbitrage**.

### 9. Očakávané moduly a súbory
- `surebet/match_store.py` (migrácia v29+, CRUD + audit)
- `surebet/review_queue.py` `[NOVÉ]` (dedup, prioritizácia, submit)
- `surebet/review_xlsx.py` `[NOVÉ]` (export/import, sanitizácia, preview, apply)
- `surebet/inspector/server.py` (pripojenie cez `RouteRegistry` pridaný vo Vlne 0: `server.routes.add_get(...)` / `add_post(..., raw_body=True)` s podporou XLSX uploadov do 16 MiB) + UI karta v `surebet/inspector/static/`
### 10. Povinné konformančné testy (offline)
- `test_xlsx_roundtrip_partial_completion_and_idempotent_apply`.
- `test_xlsx_revision_conflict_blocks_overwrite`.
- `test_xlsx_formula_and_macro_sanitization_and_rejection`: bunky s `=CMD(...)`, `.xlsm` súbor odmietnutý/sanitizovaný.
- `test_review_cannot_modify_observed_odds`: pokus o prepis kurzu je odmietnutý.
- `test_dedup_collapses_400_unknown_markets_into_one_item`.

---

## C11. Zdieľané operačné stavy a Outage Alerting

### 1. Účel
Jednotná stavová mapa pre každú stávkovku naprieč natívnymi aj CDP zberačmi a jeden centrálny detektor neočakávaných výpadkov (~10 min) v Inspectore.

### 2. Producent a konzument
- **Producenti vstupných signálov:** `Health` z `OddsStore` (`connected/syncing/stale/blocked/stopped`), `gateway/sites.json`, `ACCESS-STOP` markery, `AdaptiveRate` backoff, `monitor/status.json`.
- **Konzument / autoritatívny klasifikátor stavu a alertov:** `surebet/inspector/outage.py` `[NOVÉ]` + `surebet/inspector/quality.py` `[ROZŠÍRENIE]`.

### 3. Kanonické stavy a mapovanie z existujúcich stavov `[ROZŠÍRENIE]`

| Kanonický stav | Význam | Mapovanie z dnešného kódu | Spúšťa 10-min outage alert? |
|---|---|---|---|
| `HEALTHY` | Zdroj je použiteľný, čerstvý, bez trvalých chýb (vrátane prípadu **skutočne prázdnej ponuky** — pozri nižšie) | `Health.usable=True`, `state="connected"`, `strikes==0`, nie backoff | Nie (vyvolá **recovery**, ak bol v alerte) |
| `DEGRADED` | Zdroj je použiteľný, ale má zvýšenú chybovosť, partial discovery alebo prebiehajúcu synchronizáciu/pomalú degradáciu | `state="syncing"` pri dlhšom trvaní, `usable=True` + `partial` / `transient_ratio >= 5 %` / `collection_errors > 0` | Voliteľne len pri dlhodobom trvaní (> 30 min) — default `banner_only` |
| `STALE` | Zdroj prestal dodávať platné dáta (`Health.ttl` vypršal, proces spadol, gap v seq, alebo všetky trhy expirovali napriek deklarovanej ponuke) | `state="stale"` alebo `usable=False` (bez `BACKOFF`/`BLOCKED`/`ACCESS_STOP`/`DISABLED`) | **ÁNO** po `threshold_sec = 600 s` |
| `BACKOFF` | Dočasná brzda po 429/503/Retry-After/latencii; zberač čaká a sám sa vráti po okne | `AdaptiveRate.backoff > 0` / `PoliteHTTP.paused_until > now` | **ÁNO**, ak trvá nepretržite `>= 600 s` |
| `BLOCKED` | Zdroj zamietol prístup (401/403/407/challenge/429 denial v `sites.json`), čaká na zásah človeka | `SiteStates in (denied, rate_limited, auth_required, challenge)` alebo `Health.state="blocked"` bez markeru `ACCESS-STOP` | **ÁNO** (okamžite alebo po krátkom debounce 60 s — 1× deduplikovaný alert, bez spamu) |
| `ACCESS_STOP` | Známy perzistentný fail-closed STOP súbor (`ACCESS-STOP`, napr. Tipos 302) potvrdený človekom/systémom | Existencia `SUREBET_NATIVE_STOP_FILE` (`ACCESS-STOP`) | **1× pri vzniku**, potom **potlačené** (žiadne opakované alerty) |
| `DISABLED` | Zámerne vypnuté operátorom (`bookmakers.<key>.enabled=false` alebo `sites.json == disabled`) | `sites.json == "disabled"` alebo `enabled=False` | **Nie** (vždy potlačené) |

**Rozlíšenie `STALE` vs. skutočne prázdna ponuka (`empty_offer`):**
- Zberač, ktorý úspešne dokončil discovery (`complete=True`), odosiela čerstvé `Batch.at` heartbeaty (`now - received <= Health.ttl`) a reportuje `declared.fixtures == 0` s `Health.usable=True` → stav ostáva **`HEALTHY`** s `reason_code="empty_offer"` (nie `STALE`, žiaden falošný outage alert).

### 4. Schéma stavu a alert udalosti `[NOVÉ]`
```json
{
  "bookmaker": "Tipos",
  "state": "ACCESS_STOP",
  "reason_code": "http_302_redirect_offline",
  "reason_detail": "HTTP 302 presmerovanie -> offline.etipos.sk",
  "since": 1764502080.0,
  "last_healthy_at": 1764502065.0,
  "last_batch_at": 1764502065.0,
  "empty_offer": false,
  "alert_status": "suppressed_access_stop"
}
```

### 5. Politika upozornení
- **Prvý alert:** po ~10 min (`threshold_sec = 600 s`) nepretržitého neočakávaného `STALE`/`BACKOFF`, alebo pri prvom prechode do `BLOCKED`/`ACCESS_STOP`.
- **Deduplikácia a opakovanie:** rovnaký incident (`(bookmaker, state, since)`) nepošle alert častejšie než raz za `repeat_sec = 3600 s`; pri `ACCESS_STOP` a `DISABLED` sa opakované alerty potláčajú úplne.
- **Recovery notifikácia:** pri návrate do `HEALTHY` (stabilnom aspoň 60 s proti flappingu), ak bol predtým vydaný outage alert, odošle sa jednorazová správa o obnove vrátane trvania výpadku.
- **Viditeľnosť:** všetky stavy a história incidentov sú viditeľné v Inspector `/api/ops` a `/api/outages` (UI banner + tabuľka).
- **Zákazy:** Žiadne automatické obnovovanie prístupu (žiadne auto-mazanie `ACCESS-STOP` ani auto-resume `sites.json`). Externé notifikácie (Telegram) ostávajú v tejto fáze **vypnuté** (`channels: []`); rozhranie má čistý sink hook pre budúcu aktiváciu po schválení.

### 6. Správanie pri zlyhaní
- Výpadok samotného `collection-guard` (detegovaný cez `monitor/status.json` `unit failed`) vyvolá **jeden** agregovaný host/guard outage alert namiesto 6 samostatných bookmaker alertov.

### 7. Požiadavky na kompatibilitu
- Zberače nemusia meniť svoje existujúce `Health.state` literály okamžite — mapovacia funkcia `normalize_operational_state()` v Inspectore zvládne existujúce aj nové kódy.

### 8. Vlastník implementácie
- **Shared Core & Integration** (`surebet/inspector/outage.py`, `surebet/inspector/quality.py`, `surebet/inspector/server.py`).

### 9. Očakávané moduly a súbory
- `surebet/inspector/outage.py` `[NOVÉ]`
- `surebet/inspector/quality.py`
- `surebet/inspector/server.py` (`GET /api/outages`)

### 10. Povinné konformančné testy (offline)
- `test_outage_alert_fires_after_600s_and_deduplicates`.
- `test_recovery_notification_requires_60s_healthy_stability`.
- `test_access_stop_and_disabled_suppress_repeat_alerts`.
- `test_empty_offer_with_fresh_heartbeat_is_healthy_not_stale`.
- `test_collection_guard_failure_aggregates_into_single_alert`.

---

## C12. Štandardizovaná telemetria, benchmarky a konformančná sada

### 1. Účel
Jednotný slovník metrík, jednotiek a významov pre všetky stávkovky, aby bolo možné objektívne porovnávať Fortunu, Niké, Tipos aj budúce zdroje a spúšťať rovnaké offline konformančné testy.

### 2. Producent a konzument
- **Producenti:** Natívne zberače (`ingest_status.json`), Gateway (`/api/status`), JS automat (`/__surebet_traffic`, `/__surebet_state`), Host monitor (`monitor/status.json`), Scanner (`revalidation` štatistiky).
- Gateway pri výmene zdroja počas `/api/status` načíta snímku ešte raz. Pri ďalšej výmene vráti `package.error=generation_changed`. Ak výmena zlyhá a zablokuje príjem, až do úspešnej výmeny platí `package.error=capture_blocked`. V oboch prípadoch dotknutá stránka vracia `source.state=no_data` bez dôkazov `market_review`.
- **Konzument:** Inspector (`quality.py`, `bandwidth.py`, `quality_resources.py`, `/api/telemetry/summary` `[NOVÉ]`).
- [Profily služieb v1](../tools/profiling/README.md#výstup-pre-s2): `python3 -m tools.profiling` zapisuje súkromný `index.json` (`{"version":1,"profiles":[...]}`); S2 číta súhrny CPU (`samples`), RAM a diskového I/O (`bytes`) a čakania na socket (`ns`). Prefix `offline-` označuje replay.

### 3. Štandardizovaný slovník metrík (`surebet-telemetry/1`) `[ROZŠÍRENIE]`

| Skupina | Kanonický názov metriky | Jednotka | Význam a zdroj |
|---|---|---|---|
| **Požiadavky a tempo** | `requests_total_rps` | `req/s` | Skutočné celkové tempo všetkých HTTP/fetch volaní (vrátane retry/boost/background) |
| | `requests_by_op_rps` | `dict[op, req/s]` | Rozpad podľa vrstvy/operácie (`discovery`, `overview`, `detail`, `fast_layer`, `refresh`, `background`) |
| | `rate_target_rps` / `rate_effective_ceiling_rps` / `rate_authorized_budget_rps` | `req/s` | Aktuálny cieľ `AdaptiveRate`, efektívny strop a autorizovaný rozpočet |
| | `worker_concurrency_active` / `worker_concurrency_limit` | `count` | Aktuálny a maximálny počet súbežných workerov |
| | `useful_confirmations_per_request` | `markets/req` | Počet potvrdených klasifikovaných trhov na 1 HTTP požiadavku |
| **Latencia a chyby** | `http_latency_ms` (`p50`, `p95`, `p99`) | `ms` | Percentily RTT latencie |
| | `http_errors_by_code` / `backoff_sec_total` | `count` / `s` | Počty chýb podľa HTTP kódu/kategórie a kumulatívny čas v backoffe |
| **Pokrytie (oddelené!)** | `native_sports_count`, `native_competitions_count`, `native_events_count` | `count` | Natívne zozbierané entity (plus `declared_*` z katalógu) |
| | `native_markets_count` vs `native_selections_count` | `count` | **Vždy oddelené:** počet natívnych trhov vs počet natívnych výberov |
| | `classified_markets_count` vs `classified_selections_count` | `count` | Počet trhov vs výberov so `Semantics` |
| | `eligible_markets_count` vs `eligible_selections_count` | `count` | Počet trhov vs výberov oprávnených pre výpočet arbitráže (po `bridge.py` filtroch, bez `stale`/`combo_only`/`suspended`) |
| | `filtered_srl_events_count` | `count` | Počet odfiltrovaných SRL udalostí |
| **Čerstvosť** | `market_confirmed_age_sec` (`p50`, `p95`, `p99`, `max`) | `s` | Percentily veku per-market `confirmed_at` (pre `eligible` aj pre všetky) |
| | `freshness_by_horizon` (`lt_1h`, `h1_6`, `h6_24`, `gt_24h`) | `{p50, p95, fresh_pct}` | Čerstvosť rozdelená podľa času do výkopu |
| | `discovery_latency_sec` | `s` | Čas od prvého výskytu zápasu v katalógu po prvý detail |
| | `background_refresh_interval_sec` (`p50`, `p95`) | `s` | Skutočný interval obnovy nespárovaných zápasov |
| **Prenos a zdroje** | `wire_rx_bytes_per_hour`, `wire_tx_bytes_per_hour` | `B/h` | Skutočné sieťové bajty (`surebet-traffic/1`: `socket-read` / `cdp-network`) |
| | `decoded_payload_bytes_per_hour` | `B/h` | Dekomprimovaný objem JSON (odhalí CPU tlak ako 1,38 GB/h Fortuny) |
| | `cpu_cores`, `rss_mib`, `attribution_mode` | `cores`, `MiB`, `str` | CPU a RAM z `monitor/status.json`; `attribution_mode`: `"dedicated"` (Fortuna/Tipos) vs `"shared_host_pool"` (Chromium/Automat/Gateway — reportuje sa celok + podiel bajtov/požiadaviek na knihu, nikdy sa nevymýšľa falošný per-tab RAM bez merania!) |
| **Prevádzka a revalidácia** | `operational_state`, `outage_duration_sec` | `enum`, `s` | Aktuálny stav C11 a trvanie prípadného výpadku |
| | `boost_requests_total`, `refresh_requests_total`, `refresh_outcomes` (`refreshed`/`fresh_enough`/`timeout`/`unavailable`), `refresh_latency_p95_ms` | `count`, `ms` | Štatistiky C4 boost/revalidácie |

### 4. Atribúcia zdieľaných zdrojov (Browser / Automat / Gateway)
- Pre natívne procesy (`fortuna`, `tipos`): 1:1 systemd cgroup CPU/RAM (`attribution_mode="dedicated"`).
- Pre zdieľané procesy (`browser@prematch`, `automat@prematch`, `gateway`): reportuje sa **celková** cgroup spotreba zdieľaného procesu + podiel požiadaviek/bajtov za každú stránku (`attribution_mode="shared_pool"`). Ak má stávkovka dedikovaný proxy browser (C8), prechádza automaticky na `"dedicated"`.

### 5. SQLite GIL-convoy pravidlo (záväzné pre všetky nové Inspector endpointy)
Každý nový historický endpoint v Inspectore (vrátane `/api/telemetry/*`, `/api/outages`, `/api/review/*`) **musí** agregovať v SQLite a vracať kompaktný výsledok (vzor `json_group_array` z `bandwidth.py:225` v `6776d71` a `quality.py`), nikdy neiterovať tisíce riadkov v Pythone popri CPU-ťažkých arb vláknach.

### 6. Znovupoužiteľná offline konformančná sada `[IMPLEMENTOVANÉ VO VLNE 0]`
- Python: `surebet/ingestion/tests_shared_contracts.py` (integrované do `python -m surebet.tests`, 11 konformančných scenárov pokrývajúcich C1, C2, C3, C4 wire+Gateway, C5 worker pool + out-of-order merge, C6 `AdaptiveRate` vektory, C7 central config + legacy fallback + fail-closed proxy secrets, Inspector `RouteRegistry`, C13 Deep-Link validáciu a zákaz Level 3 pre neoverené arby).
- Node/JS: `tools/bet365-cdp/test-shared-contracts.mjs` (overuje `bookmaker-config.mjs`, `pool.mjs`, `blocked.mjs`, `overlap.mjs`, `plan.mjs` `createVerifyPoller`, a tie isté 4 cross-runtime vektory `adaptive_rate_vectors.json` proti `adaptive-rate.mjs`).
- Vo Vlne 2 sa sada rozšíri o per-adapter generátor `surebet/ingestion/conformance.py` nad C8 proxy a C11 outage alertmi.

### 7. Požiadavky na kompatibilitu
- Rozširuje existujúce `ingest_status.json`, `collection-quality.sqlite` a `surebet-traffic/1` pridávaním nových kľúčov bez odstránenia starých polí (`AdaptiveRate.snapshot()` zachováva presnú legacy množinu kľúčov pri nenastavených nových metadátach).

### 8. Vlastník implementácie
- **Shared Core & Integration** (`surebet/ingestion/tests_shared_contracts.py`, `tools/bet365-cdp/test-shared-contracts.mjs`, `surebet/inspector/quality.py`, `tools/bet365-cdp/traffic.mjs`).

---

## C13. Zdieľaný kontrakt Bookmaker Deep Links (`surebet-deeplink/1`) `[IMPLEMENTOVANÉ VO VLNE 0]`

### 1. Účel
Umožniť operátorovi otvoriť presný zápas (a kde je to legitímne podporované, trh alebo predvyplnený tiket) priamo z Inspectora bez ručného vyhľadávania u stávkovky — cez **jeden spoločný kontrakt schopností**, nie tri nekompatibilné URL modely.

**Tvrdé bezpečnostné pravidlá:**
- **Žiadne podávanie, potvrdzovanie ani odosielanie stávok** (žiadny autobetter).
- **Žiadne automatizované prihlasovanie**, obchádzanie prístupových obmedzení ani simulácia nepodporovaných transakčných operácií.
- **Žiadne hádané URL** ani inzerovanie nepodporovaného prefillu; nepodporované schopnosti sú explicitne označené.
- **Povinná validácia schémy (`https`) a povolených domén stávkovky** + tvrdý zákaz prihlasovacích údajov, tokenov alebo súkromných session ID v URL.
- **Level 3 (betslip prefill) je prísne zakázaný pre neoverené arbitrážne príležitosti (`verified=False`).**

### 2. Producent a konzument
- **Kontrakt a validátor `[IMPLEMENTOVANÉ VO VLNE 0]`:** Shared Core (`surebet/ingestion/deeplink.py`, `Adapter.deep_link_capabilities()`).
- **Producenti odkazov (Vlna 1):** Jednotlivé bookmaker adaptéry (**Fortuna**, **Niké**, **Tipos — iba offline z uchovaných dôkazov**). **Tipsport je v tejto iterácii vynechaný**, kým trvá jeho obmedzenie prístupu (429).
- **Konzument / jednotné UI (Vlna 1):** Matching & Arbitrage (jedno zdieľané vykreslenie a navigácia odkazov v Inspectore pre všetky nohy arbitráže).

### 3. Rozhranie a dátová schéma (`surebet/ingestion/deeplink.py`) `[IMPLEMENTOVANÉ VO VLNE 0]`
Recykluje existujúce `Fixture.url`, `Fixture.id`, `Market.id`, `Selection.id` a voliteľné kľúče `Market.extra["market_url"]`, `Selection.extra["betslip_url"]`, `Selection.extra["betslip_params"]`:

```python
@dataclass(frozen=True, slots=True)
class DeepLinkCapabilities:
    bookmaker: str
    allowed_hosts: tuple[str, ...]        # allowlist cieľových HTTPS domén
    event_link: bool = False              # Level 1 — primárna požiadavka
    market_link: bool = False             # Level 2 — priame otvorenie trhu/výberu (ak podporované)
    betslip_prefill: bool = False         # Level 3 — predvyplnenie tiketu (nižšia priorita; NIKDY nepodáva stávku)
    betslip_supports_stake: bool = False
    required_params: tuple[str, ...] = () # zdrojové parametre potrebné pre prefill
    limitations: tuple[str, ...] = ()     # explicitný opis obmedzení / neoverených schopností

@dataclass(frozen=True, slots=True)
class DeepLinkTarget:
    schema: str = "surebet-deeplink/1"
    bookmaker: str = ""
    native_event_id: str = ""
    native_market_id: str | None = None
    native_selection_id: str | None = None
    event_url: str | None = None          # Level 1 (z Fixture.url po validácii domény a tajomstiev)
    market_url: str | None = None         # Level 2 (len ak capability.market_link=True a validované)
    betslip_url: str | None = None        # Level 3 (len ak capability.betslip_prefill=True, verified=True a validované)
    betslip_params: dict[str, Any] = ...  # zdrojové ID/parametre (prázdne pri verified=False!)
    capabilities: dict[str, Any] = ...    # serializované schopnosti + limitations
    available_level: int = 0              # 0=none, 1=event, 2=market, 3=betslip_prefill
    verified_required_for_betslip: bool = True
    blocked_reasons: tuple[str, ...] = () # napr. ("betslip_requires_verified_opportunity", "host_not_allowed")
```

### 4. Aktuálny overený základ v repozitári (k 2026-12-05, bez živých dotazov)
| Stávkovka | Povolené domény (`DEFAULT_CAPABILITIES`) | Level 1 (Event URL) | Level 2 (Market URL) | Level 3 (Betslip prefill) |
|---|---|---|---|---|
| **FortunaSK** | `ifortuna.sk`, `www.ifortuna.sk` | `Fixture.url = fx.link` existuje v `fortuna/mapping.py:728` (doplniť normalizáciu relatívnej cesty na `https://www.ifortuna.sk/...` ak treba) | Neoverené (`market_link=False`) — overiť v Fortuna handoffe bez živého testu | Neoverené (`betslip_prefill=False`) |
| **NikeSK** | `nike.sk`, `www.nike.sk` | `Fixture.url = https://www.nike.sk/tipovanie{slug}` existuje v `nike/mapping.py:564` (bez slug nesmie padať na generický root ako „event link“) | Neoverené (`market_link=False`) | Neoverené (`betslip_prefill=False`) |
| **Tipos** | `tipkurz.etipos.sk`, `www.etipos.sk`, `etipos.sk` | `Fixture.url = URL.format(id)` existuje v `tipos/mapping.py:653` (overovať výlučne offline z uchovaných dôkazov!) | Neoverené (`market_link=False`) | Neoverené (`betslip_prefill=False`) |
| **TipsportSK** | *(mimo rozsahu prvej iterácie)* | `event_link=False` — zakázané skúmať počas 429 obmedzenia | `False` | `False` |

### 5. Validácia bezpečnosti (`validate_bookmaker_url`)
- Povoľuje výhradne schému `https`, žiaden `userinfo` (`user:pass@`), žiaden podozrivý query parameter (`token`, `sid`, `session`, `auth`, `key`, `password`, `cookie`, `jwt`, `bearer`, `access_token`, `api_key`) a iba doménu v `allowed_hosts`.
- Neplatná URL sa nevystaví (`None`) a dôvod sa zapíše do `blocked_reasons`.
- Pri `verified=False` funkcia `resolve_deep_link()` **vždy** potlačí `betslip_url` aj `betslip_params` a doplní `"betslip_requires_verified_opportunity"`, zatiaľ čo Level 1 `event_url` ostáva dostupný na manuálnu kontrolu operátorom v Inspectore.

### 6. Správanie pri zlyhaní
- Chýbajúce alebo nevalidné URL → `available_level = 0`, `event_url = None`, žiadne hádané zloženie URL v Inspectore ani v adaptéri.

### 7. Požiadavky na kompatibilitu
- Plne využíva existujúce `Fixture.url` a `Quote.trace` / natívne ID; žiadne breaking zmeny v `surebet-odds/1`.

### 8. Vlastník implementácie
- **Shared Core (`surebet/ingestion/deeplink.py`):** `[IMPLEMENTOVANÉ VO VLNE 0]` — dátová schéma, validátor, resolver, `DEFAULT_CAPABILITIES`.
- **Fortuna / Niké / Tipos (Vlna 1):** naplnenie a overenie validných Level 1 URL (prípadne zdokumentovaných Level 2/3, bez živých testov pre Tipos a bez hádania) a export presných `DeepLinkCapabilities` cez `Adapter.deep_link_capabilities()`.
- **Matching & Arbitrage (Vlna 1):** zdieľané napojenie `resolve_deep_link()` do výstupu arbitrážnych nôh a jedno jednotné vykreslenie odkazov v Inspector UI (Level 1 vždy pre každú nohu s validnou URL, Level 3 len pre `VERIFIED` príležitosti).

### 9. Očakávané moduly a súbory
- `surebet/ingestion/deeplink.py` `[IMPLEMENTOVANÉ VO VLNE 0]`
- `surebet/ingestion/adapter.py` (`deep_link_capabilities()`) `[IMPLEMENTOVANÉ VO VLNE 0]`
- `surebet/bookmakers/{fortuna,nike,tipos}/mapping.py` a `adapter.py` (Vlna 1)
- `surebet/inspector/arb.py` + `surebet/inspector/static/*` (Vlna 1 — Matching & Arbitrage)

### 10. Povinné konformančné testy (offline)
- Overené vo Vlne 0 (`test_c13_deep_link_validation_and_levels` v `tests_shared_contracts.py`):
  - validácia HTTPS + allowlist domén + odmietnutie `javascript:`/`http:`/cudzej domény/`user:pass@`/query tokenov (`sid`, `token`),
  - recyklácia `Fixture.url` pre Level 1 a potlačenie Level 3 `betslip_url` + `betslip_params` pri `verified=False`,
  - explicitné obmedzenia pre nepodporované schopnosti a pre `TipsportSK`.

---

## Príloha A: Stav integrácie kontraktov po Vlne 2A (`6c7f0aa`) a delty pre Vlnu 2B

### A.1 Vyriešené integračné rozhrania a CR vo Vlne 2A `[INTEGROVANÉ VO VLNE 2A]`

| Kontrakt | Konkrétne rozhranie / zmena v `integration/wave2a-shared-core` (`6c7f0aa`) | Overenie |
|---|---|---|
| **C1 (`surebet-odds/1`)** | `Event.esport_game` v `surebet/models.py`; `bridge.native_event()` propaguje kanonické `identity.esport_game(fx.competition, fx.extra)` (napr. `"cs2"` → `"cs"`) do `matcher.py`, `match_store.py`, `inspector/confidence.py`. Hot-path `contract.py` + `bridge.py` optimalizovaný (`_as_map()`, jedno `_availability_at()`). | `wave2a_integration_tests.py` (Scenár 1) |
| **C3 (`surebet-overlap/1`)** | `OverlapConsumer` v `surebet/ingestion/overlap.py` podporuje lokálny JSON súbor aj loopback HTTP URL (`GET /api/overlap/v1`, len `127.0.0.1`/`localhost`/`::1`, timeout 2 s, 4 MiB strop) + `default_overlap_consumer()` (`SUREBET_OVERLAP_FILE` / `SUREBET_OVERLAP_URL`). Napojené v `inspector/__main__.py`, `cdp_gateway/__main__.py` (`--overlap-file`, `--overlap-url`), `fortuna/adapter.py` a `tipos/adapter.py`. | `wave2a_integration_tests.py` (Scenár 2) |
| **C4 (Refresh & Verify)** | `tools/bet365-cdp/main.mjs` odovzdáva `api` do `nikeLoop()` → `NikeCollector.attachVerifyPoller(api)` aktívne polluje `/api/ingest-verify`. `TiposAdapter.refresh()` overený fail-closed pri `ACCESS-STOP` (0 sieťových pokusov). | `test-nike.mjs`, `wave2a_integration_tests.py` (Scenár 5) |
| **C5 (Blocked status)** | `tools/bet365-cdp/blocked.mjs`: `classifyResponseStatus()` a `reportBlocked()` normalizujú HTTP kódy na numerické `int` (`401`/`403`/`407`/`429`) a `'challenge'` ako reťazec — jednotne medzi `cdp_gateway/gateway.py`, `nike.mjs` a `test-shared-contracts.mjs`. | `test-shared-contracts.mjs`, `test-nike.mjs` |
| **C6–C7 (Config & Rate)** | `PoliteHTTP.__init__` (`surebet/ingestion/transport/http.py`) prijíma `rate_authorization_kind`, `rate_operator_desired_max_rps`, `rate_technical_max_rps` a predáva ich do `AdaptiveRate` (iba pri aktívnej centrálnej konfigurácii; zachováva legacy snapshot kľúče). `source_budgets.json` + `bookmaker_config.py` evidujú Tipos `proxy_authorization_kind: "operator_attested_proxy_authorized"` pri zachovaní `active_restriction: "ACCESS-STOP"`. `tipos/adapter.py:build()` číta `capabilities_override` (`fast_cycle_sec`, `page`, `exclude_srl`). | `wave2a_integration_tests.py` (Scenáre 3, 5), `ingestion.tests` |
| **C10 (Review Queue)** | `Adapter.review_evidence()` (`surebet/ingestion/adapter.py`), `TiposAdapter.review_evidence()`, zdieľané `submit_adapter_review_evidence()` (`surebet/review_queue.py`) na zápis neklasifikovaných trhov do `market_classification` Review Queue; `surebet/inspector/server.py` servuje aj `/review.js` popri `/api/review/ui.js`. | `wave2a_integration_tests.py` (Scenár 4), `wave1_matching_tests.py` |
| **Regresná sada** | `surebet/tests.py` spúšťa `wave1_matching_tests.run()` aj `wave2a_integration_tests.run()`. | Python 3.11 + 3.14 + Node 22 |

### A.2 Rozhrania dokončené vo Vlne 2B `[INTEGROVANÉ VO VLNE 2B]` (`integration/wave2b-shared-core`)

| Kontrakt | Implementované rozhranie / súbory | Overenie (offline) |
|---|---|---|
| **C4 (E2E Revalidation)** | `surebet/inspector/revalidator.py` (`ArbRevalidator`: stavy `detected`/`refreshing`/`confirmed`/`invalidated`, per-leg coalescing, `fresh_enough` skratka, 15 s cooldown slučiek, prepočet profitu po refreshi), `surebet/inspector/hub.py` (`Hub.refresh_market` → `POST /odds/v1/refresh` + okamžitý `_pull`), `surebet/ingestion/runtime.py` (`Runner.refresh`), `surebet/main.py` (`_verify_ingest` s `force_fresh=True` a post-refresh cooldownom), Inspector API `POST /api/arb/revalidate` + UI tlačidlo „Overiť kurzy“. | `wave2b_integration_tests.py` (`test_1`), `fortuna.tests` |
| **C10 (Incorrect Match & Evidence Sync)** | `ArbSearch.report_incorrect_match()` + `POST /api/arb/incorrect-match` + tlačidlo „Incorrect match“ na každej karte v `app.js`: uloží prípad do `ReviewQueue` (`category="identity"`), zapíše `MatchStore.add_override("pair", pair_key, "different")` a okamžite zneplatní príležitosť. `match_store.observe_cross_book_events()` preskakuje zamietnuté páry (blokuje okamžité znovuvytvorenie auto-učením bez zásahu do iných mapovaní). `review_queue.sync_ops_review_evidence()` + `POST /api/review/ingest-evidence` + `market_review` v statusoch Fortuny, Niké a Tiposu. | `wave2b_integration_tests.py` (`test_2`) vrátane XLSX export/edit/preview/apply |
| **C2 / Settlement & ROI ≥ 20 %** | `surebet/inspector/arb.py`: 3-stavové `settlement_status` (`compatible`/`unknown`/`incompatible`), `settlement_warning` (`"Potentially incompatible settlement rules"` pre `unknown`, viditeľné s `actionable=False`), `settlement_warning_reason`. `surebet/ingestion/freshness.py` (`high_roi_review_threshold_pct=20.0`) + `surebet/consistency.py` (`requires_review=True`, dôvod `"high_roi_review"` oddelený od 20 pp nesúhlasu favorita) → automatický zápis do `odds_anomaly` Review Queue + vynútená revalidácia (`force_fresh=True`). | `wave2b_integration_tests.py` (`test_1`) |
| **Nike 1X2/DC konzistencia** | `surebet/bookmakers/nike/mapping.py`: stupňované `_dc_1x2_divergence` — mierna odchýlka 4–8 pp necháva trhy `OPEN` s príznakmi `dc_1x2_warning=True` a `needs_revalidation=True` (spúšťa cielenú revalidáciu v `ArbRevalidator`); hrubý vnútorný rozpor (> 8 pp alebo intra-book self-arb < 0.99) pozastaví staršiu polovicu (`SUSPENDED`, `dc_1x2_contradiction=True`). | `wave2b_integration_tests.py` (`test_3`), `nike.tests` |
| **C8 (Fail-closed Per-Bookmaker Proxy)** | Python: `surebet/ingestion/transport/proxy.py` (`ProxyConfigStore`: `proxies.json` 0644 + `proxy_secrets.json` 0600, `ResolvedProxy`, `apply_proxy_to_session` s `trust_env=False`, `test_proxy_connection` bez dopytov na stávkovky, `redact_proxy_text`, `/api/proxies`, `/api/proxies/save`, `/api/proxies/test`), napojené v `PoliteHTTP`, `FortunaAdapter`, `TiposAdapter`. Node/CDP: `tools/bet365-cdp/proxy.mjs` + `cdp.mjs` + `main.mjs` (`Target.createBrowserContext({proxyServer})` + `Fetch.authRequired`, fail-closed bez fallbacku na priamu kartu). Inspector UI: `#/proxy` (`surebet/inspector/static/proxy.js`). Tipos: zaznamenané operátorom poskytnuté e-mailové oprávnenie (`operator_attested_proxy_authorized`) pri zachovaní `ACCESS-STOP`. | `wave2b_integration_tests.py` (`test_4`), `tools/bet365-cdp/test-proxy.mjs` |
| **C11 (Inspector-only Outage Notifications)** | `surebet/inspector/outages.py` (`OutageMonitor`: stavy `HEALTHY`/`DEGRADED`/`STALE`/`BACKOFF`/`BLOCKED`/`ACCESS_STOP`/`DISABLED`, 600 s prah, deduplikácia, trvalý `ACCESS-STOP` bez spamu, recovery s trvaním, perzistencia `outages.json`, `/api/outages`, `/api/outages/ack`), horná lišta `#outage-bar` v Inspector UI; **žiadny Telegram**. | `wave2b_integration_tests.py` (`test_5`) |
| **C3 (Oprava Overlap publikovania)** | Oprava Wave 1 defektu v `surebet/inspector/arb.py` (`comp.sbs` → `active_sbs`, `p.groups` → `_DiagOverlapGroup` z `inp.phases`), takže `OverlapProducer` reálne publikuje `surebet-overlap/1`. | `wave2b_integration_tests.py` (`test_1`, `test_6`) |

### A.3 Odložené mimo Wave 2B
- CLI nástroj `surebetctl config` a samostatný agregačný endpoint `/api/telemetry/summary` (C12) — odložené do post-deploy iterácie po nasadení a overení Wave 2B na produkčnom Inspectore.
- Aktivácia `unified_300s` TTL a 20 RPS v produkcii, manuálne overenie/odstránenie Tipos `ACCESS-STOP` po konfigurácii proxy a podpora `socks5h` v Python prostredí (`PySocks` nie je nainštalovaný v `requirements.txt` — pre `socks5h` sa fail-closed zastaví, kým nebude doplnený `PySocks`, zatiaľ čo `http`/`https` proxy funguje priamo).

---

## C14. Trvalá ohraničená 14-dňová história RAM (`memory.durable` v `surebet-host-status/1`)

### 1. Účel
Nízko-latenčná `history.json` monitora sa prepisuje celá pri každom polle a rotovala po ~50 min
(200 vzoriek × 15 s / 256 KiB). C14 pridáva **append-only** trvalú históriu per-service RAM
s retention 14 dní pre trendové analýzy, reserve warning a detekciu udržaného rastu.

### 2. Producent a konzument
- **Producent:** `surebet/server/monitor.py` (`--ram-history-dir`, predvolene `<history parent>/ram-history/`).
- **Konzument UI:** Inspector `admin.js`/`admin_model.js` číta `memory.durable` zo status.json.
- **Konzument telemetry:** `ram_history.read_reader_history()` pre backend reader counters.

### 3. Úložisko: streamy a stropy
| Stream | Cadencia | Obsah |
|---|---|---|
| host | 5 s | MemAvailable MB, CPU/mem PSI some avg10 |
| svc | 15 s | MemoryCurrent + cgroup memory.stat anon + MainPID per služba |
| rss | 60 s | úplné súčty RSS a PSS za službu len pri novom meraní |
| readers | pri zmene | reader counters, dedup na zápise podľa (role, at, pid) |

| Parameter | Hodnota |
|---|---|
| Retention | 14 × 24 h; pri čítaní aj mazaní končí denný súbor nasledujúcou lokálnou polnocou (aj po 23 či 25 h) |
| Max denný súbor | 16 MiB (kontrola PRED appendom) |
| Max adresár | 256 MiB (izolovaný 32-service workload: 15.14 MiB/deň → ~212 MiB/14 dní; závisí od dĺžky mien) |
| Súbory | 0600, `O_NOFOLLOW`, `lstat` kontrola (žiadny symlink) |
| Preagregácia | stream riadok po riadku, nikdy celý raw do RAM |
| Zápis | NDJSON pod neblokujúcim zámkom súboru; pri krátkom zápise jeden pokus dopísať zvyšok. Ďalší zápis oddelí neukončený riadok znakom LF započítaným do stropu súboru. |

**Cadencie:** `--interval` (15 s) = full collect; `--host-interval` (5 s) = lacné host vzorky
medzi full collectmi (na full ticku sa preskočí – žiadny duplicit). `--interval 0` = one-shot.

### 4. `memory.durable` v status.json
- `ranges`: preagregované 1h (max 12 bodov/5-min), 6h (max 24/15-min), 24h (max 24/1-h)
- `reserve`: `level` (ok/warn/critical/unknown), `headroom_mb`, `available_mb`, `baseline_mb`,
  `trend` (stable/falling/rising), `stale`. **Reserve = headroom nad `MIN_AVAILABLE_GIB × 1024` MB**
  (8 GiB = 8192 MB). `critical` = pod prahom, `warn` = headroom < 1 GiB. Čerstvý pri každom
  full statuse (nie 240 s cache). Guard sa nemodifikuje.
- `growth`: udržaný rast per (služba, MainPID) – online akumulátor O(1) pamäť, reset pri
  PID zmene/medzere/chýbajúcom PID, filter voči live MainPID. Missing data ≠ growth.
- `incomplete` (host/svc/rss/readers): zlyhanie zápisu sa hlási aspoň v najbližšom súhrne
  a až do úspešného zápisu príslušného streamu. Pri štarte sa rovnako hlási chýbajúci LF
  na konci jeho najnovšieho súboru. Príznak neoveruje úplnosť celej histórie.
- `oldest_at`/`newest_at`: z filtrovaného streamu

`memory.process_totals` vzniká pred orezaním náhľadu `processes` (40 PID na službu,
240 spolu). Monitor raz prejde `/proc` (do 4 000 PID), overí členstvo aj po čítaní
a priradí každý proces najhlbšej jednoznačnej sledovanej cgroup vrátane vnorených
procesov Chromium. Po `smaps_rollup` číta `Threads` po skupinách od potomkov k rodičom,
znova overí identitu a členstvo a porovná počet vlákien s `pids.current` vrátane potomkov.
Ak je dostupný len skorší `TasksCurrent`, `Threads` číta už pri `smaps_rollup`.
Pri strate `pids.current` po odklade možno voči `TasksCurrent` preukázať len jedno vlákno na PID.
Pri medzere v členstve sú oba súčty neznáme. Z `smaps_rollup` sa sčíta každá
metrika osobitne, iba pri úplnom pokrytí. `VmRSS` môže nahradiť RSS; PSS môže chýbať
pre oprávnenia monitora (`smaps_denied`). `rss_partial` signalizuje chýbajúce meranie.
Zmena `MainPID` zneplatní držanú vzorku. RSS môže zdieľané stránky započítať viackrát,
PSS delí ich veľkosť medzi procesy.

### 5. reader-memory.json (C14a)
Monitor číta `<state_dir>/<role>/reader-memory.json` pre `role` ∈ {`inspector`, `scanner`}.
Kanonická cesta: `/var/lib/surebet-server/<role>/reader-memory.json` (zdieľaný state root
s monitorom). Reader strana zapisuje cez `reader_memory.default_output_path(role)`
– nikdy do source checkout.

- Count polia (`fixtures`, `markets`, `selections`, `vector_pairs`, `vector_fixtures`,
  `allocated_blocks`) môžu byť `null` – nikdy sa nekoerčujú na nulu; bool/NaN/inf/huge int = `null`.
- `arena_*` polia sú vždy `null` (žiadne bezpečné verejné CPython API pre arena štatistiky).
- Platnosť: `at` ≤ 150 s, nie v budúcnosti, `pid` = `MainPID` bežiacej jednotky.
  Bez platného aktívneho MainPID sa vzorka zamietne. Bool `version` sa zamietne.
- Dedup na zápise podľa (role, at, pid). Žiadne raw reader metriky v UI.

### Diagnostika servera

Obsidian `#server` používa iba operátorský `GET /api/resources` bez parametrov (`no-store`).
Inspector aj preview kontrolujú Host a prípadný Origin. HTTP obsluha číta hotový súhrn.
Časy sú v sekundách od epochy, `_mb` v MiB, `_bps` v bajtoch/s. Neznáma hodnota je `null`.

- `state` a `monitor_state` rozlišujú `fresh`, `stale`, `unavailable`. Zber každých 15 s,
  platnosť 45 s. `current` kombinuje lokálny `--host-status` (RAM, disk) s `/proc`
  (CPU, sieť bez `lo`, I/O zariadenia so stavom monitora). Rezerva = dostupná RAM mínus
  prah C14. Pri starom monitore sa rezerva a `services` skryjú. `drift` porovná iba
  preukázané revízie (`MainPID`, cgroup jednotky, pripnutý `PYTHONPATH`, `REVISION`).
- V `services` je `memory_mb` hodnota cgroup. `rss_mb`, `pss_mb`, `rss_pids`,
  `pss_pids` a `pids` vyjadrujú súčty a pokrytie stromu. Po 60 s od merania sa
  skryjú (`pss_expires_at`). Starší formát bez súčtov poskytuje len stav PSS.
- `http_sources`: za každý zdroj PREMATCH z registra jedno okno `[since, at]`
  od neskoršieho z časov štartu merača a `at − 60 s`. `responses` je počet pozorovaných
  odpovedí so statusom 200–599, `http_403` a `http_429` sú počty príslušných kódov.
  Opakované čítania sa nesčítavajú. Nula je platná iba v okne s odpoveďami.
  Po 60 s od `at` (`expires_at`), pri prázdnom alebo poškodenom okne, strate vzoriek
  z kruhového zásobníka, starom formáte alebo nejednoznačnom pôvode sú počty `null`.
  Bez čerstvého monitora sa zoznam skryje.
  - Monitor overí `MainPID` aktívnej jednotky a režim z registra. Čas okna kontroluje
    po načítaní daného súboru a na konci čítania všetkých okien (`http_checked_at`).
    Inspector kontroluje tento čas po načítaní statusu; v staršom formáte používa
    čas hosta. Zápis počas merania neposúva platnosť hosta, stráže ani procesov.
  - Pri `native` monitor číta
    z `ingest_status.json` iba `metrics.http_window` klienta `PoliteHTTP` pre PREMATCH.
    Ráta sa výsledný HTTP status pri dokončení požiadavky. Pauzy, výnimky bez odpovede,
    uložené chyby a STOP sa nepočítajú.
  - Pri `cdp` číta `http_windows` z lokálneho `status.json` automatu (atómová
    výmena súboru s právami `0600`). Ráta sa prvá
    spárovaná sieťová `Network.responseReceived` na HTTP(S) požiadavku karty, aj pri
    neskoršom prerušení prenosu. Zahŕňa externé zdroje karty; vynecháva cache,
    service worker, vnorené ciele, samostatné presmerovania a prenosy mimo merača.
    Počet sám osebe nedokazuje odmietnutie stávkovkou. Samostatné lokálne
    [počty prázdnych detailov Niké](bookmakers/nike/INTEGRATION.md#prázdne-detaily-v-automate)
    v `budgets.nike.empty_details` a [plných pokusov SYNOTtip](bookmakers/synottip/INTEGRATION.md#plné-pokusy-v-automate)
    v `budgets.synottip.full_attempts` slúžia iba agentom. Monitor ich nepreberá do histórie HTTP.
- `series`: posledná vzorka v pevných intervaloch 1/3/10 min do 1/6/24 h, max. 271 bodov.
  Po reštarte sa doplní iba využitie CPU. I/O a sieť potrebujú dve nové vzorky, preto
  môžu chýbať aj v 24 h grafe. Súčet rozhraní bez `lo` môže cez virtuálne rozhrania
  započítať rovnaký prenos viackrát.
- `ram`: krátke okná C14 a raz za 15 min susedný `ram-history/host-*.ndjson` pre 48 h
  (48 × 1 h) a 14 dní (56 × 6 h). Priemer, minimum a počet vzoriek RAM; PSI `some avg10`
  meria čas čakania úloh na CPU, využitie jadier je samostatná metrika. Dlhé okná končia
  v `ram_history_at`. `max_gap_s` je najdlhší odstup meraní RAM vrátane prechodu z predošlého
  úseku a okrajov okna. UI hlási neúplnosť pri `incomplete.host`, chýbajúcom úseku,
  neznámom pokrytí alebo odstupe nad 10 s (dva plánované intervaly). Počet vzoriek je skutočný.
- `backup`: `BackupMonitor` raz za minútu číta súkromný `--bettracker-backups` (max. 1 024
  položiek, DB do 64 MiB). `published/count` sú potvrdenia pri vzniku ku všetkým prítomným DB,
  `published_days` rôzne dni v Bratislave. `missing_databases` počíta chýbajúce DB podľa
  súkromných `.meta.json` alebo `.sha256` (bez odkazov, raz za DB). Archív ostáva `partial`
  aj po overení poslednej dostupnej DB. Jej `latest_at` vychádza z manifestu, metadát alebo
  mtime. `latest_stale` (vek nad 36 h) platí aj pri `partial`. `retention_unit=days`: aj bez premennej
  `BETTRACKER_BACKUP_RETENTION` sa uchováva najnovšia overená kópia z každého z posledných
  troch rôznych dní so zálohou (`Europe/Bratislava`). Pri rozpore nastavení je retencia neznáma.
- `verify_status` (`ok/failed/unknown/stale`) a `checked_at` pochádzajú zo samostatnej
  kontroly `verify_latest_backup` pri štarte, každú hodinu a po zmene (odstup min. 5 min).
  Proces dostane cestu cez stdin, vracia iba návratový kód. Obnova prebieha v súkromnom
  dočasnom adresári mimo archívu (20 s, 10 s CPU, Linux 256 MiB adresného priestoru).
  Výsledok platí iba pri zhode kandidáta a nezmenenej identite adresára, DB, manifestov,
  metadát a sprievodných súborov pred aj po kontrole. Zmena alebo limit → neznámy stav;
  inventúra staršia ako 90 s alebo kontrola staršia ako 1 h 90 s → neaktuálny výsledok.
  Na jednu inštanciu Inspectora beží najviac jeden proces tejto kontroly. GET ani obnova
  karty ho nespúšťajú. Aj pri štarte môže čítanie, hashovanie a dočasná kópia zaťažiť disk
  súbežne so zápisom zálohy alebo kontrolou pripravenosti. Počas publikácie či rotácie môže
  overenie dočasne zlyhať. Po dokončení zápisu skontroluj nový výsledok a čas; pri trvalej
  chybe zachovaj archív na diagnostiku. Kontrola nič nezapisuje do archívu a nerozhoduje
  o povolení stávok.
- `SUREBET_PROFILES_DIR`: absolútny súkromný adresár mimo Gitu (0700, súbory 0600,
  vlastník procesu, bez odkazov). Voliteľný UTF-8 `index.json` v1 do 1 MiB, najviac
  24 najnovších profilov. Každú minútu sa znova preverí identita a prístup k súborom.
  Z lokálnych SVG do 2 MB sa prenesie iba číselná geometria (2 048 rámcov na profil,
  4 096 spolu), povolené názvy a známy typ merania. Skryté názvy zachovajú poradie
  a hodnotu. Pri vyčerpaní spoločného limitu ostanú hodnoty dostupné bez grafu.
  `offline-` označuje replay. Prefix `synthetic Gateway export · ` sa uznáva iba pri offline
  I/O Gateway so známou hlavičkou súboru alebo čakania na soket. Neznámy pôvod sa nezverejní.
  HTML sa nečíta. Panel nespúšťa profilovanie.

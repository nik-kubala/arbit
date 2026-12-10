# SYNOTtip PREMATCH: čo priniesol commit 42bf404 a čo rozhodnúť ďalej

**Záver:** `42bf404` zlepšuje dôveryhodnosť kurzov, nie preukázanú rýchlosť ich získavania. Nezaviedol nový endpoint, rýchlu vrstvu podľa prekryvu ani aktívne overenie ceny. F2 má dôvody zostať porovnávacím základom, nie byť vyhlásené za optimum. Ďalší návrh je porovnať F2 s úzkou rýchlou vrstvou **pri zachovaní rovnakej úplnej ponuky a rozpočtu**.

## 1. Architektúra pred zmenami

Katalóg `GetWebStandardCategories` objavoval športy. `GetWebStandardEvents` vracal po stránkach zápasy súťaží aj ich trhy. Zberač spájal známe `GameIds`, hlavné trhy a typy objavené v `AvailableGames`. Dekódoval natívne zápasy, trhy, čiary a výbery; až následne ich klasifikoval. `GetWebStandardEventExt` bol dostupný pre jeden zápas, nie povinný pre každý zápas.

Základom bolo úplné kolo kategórie. Voliteľné F2 ho striedalo s kolom pre blízke termíny (`From/To`). Filtrované kolo nebolo dôkazom zmiznutia zápasu. Adaptívne tempo, obmedzená obnova relácie pri 401, prístupové stopky a export cez gateway existovali pred commitom. Nešlo o stavbu zberača od nuly.

## 2. Architektúra po zmenách

Cesta dát ostala **stránka ponuky → dekódovanie → `CaptureSource` → `OddsStore` → Scanner / Inspector**. Zmenila sa najmä odpoveď na otázky: *Kedy bol tento konkrétny trh naposledy v odpovedi? Môže táto dávka niečo odstrániť? Je výber ešte v ponuke?* V zjednotenom režime má trh 300 s od vlastného potvrdenia; legacy režim ostal na 360 s. Tých 300 s nie je lehota pre publikovanie tipu – tam platí prísnejšia kontrola.

Release bol pri poslednom overení pripravený na `proxmox2`, nie aktivovaný. Automat mal zapnuté iba Niké. Nasledujúce čísla preto nie sú výsledky nového produkčného zberu.

## 3. Čo sa zmenilo a prečo

| Rozhodnutie | Praktický prínos | Cena alebo hranica dôkazu |
|---|---|---|
| **Zber:** strop pre SYNOTtip najviac 1 požiadavka/s; F2 počíta rezervu voči 300 s | Nižší nastavený limit ostáva záväzný. Ak na úplné kolo nie je rezerva, plán neuprednostní filter. | Môže ubudnúť rýchlych kôl. Strop nie je povolenie ani namerané optimálne tempo. |
| **Spracovanie dát:** vlastná časová pečiatka každého vráteného trhu namiesto odvodenia veku zo zápasu | Užší zoznam neomladí starú cenu z detailu. Suspendovaný alebo expirovaný výber nestačí na overenie. | Počet použiteľných kurzov môže klesnúť bez zmeny reálnej čerstvosti. Aj nezmenená cena s novým potvrdením môže vyžadovať prenos tela zápasu vnútri systému. |
| **Spracovanie dát:** oddelenie členstva v kategórii, údajov o zápase a autority nad trhmi | Starší detail nevráti pôvodný výkop; oneskorená stránka nevzkriesi odstránený zápas. Prechod do LIVE vyradí PREMATCH kópiu. | Pri medzere alebo nejasnej úplnosti sa radšej čaká na dôkaz alebo expiráciu. Regresie ukazujú správne poradie, nie frekvenciu týchto situácií v ostrej prevádzke. |
| **Shared Core:** pasívna revalidácia C4 namiesto úspechu odvodeného z potvrdenia fronty | Pri vynútenom overení musí po začatí žiadosti prísť nové dôveryhodné pozorovanie požadovaného trhu a ponúkaného výberu. Každý čakateľ má vlastnú lehotu. | Nečaká sa nutne na koniec kola: stačí príslušná stránka. Ak nepríde včas, tip neprejde. Výber je zámerne bezpečný: aktívny dopyt spotrebuje slot a pre tento server nebola doložená povolená trasa. |
| **Shared Core:** dôkazy o neklasifikovaných trhoch cez skutočný status Inspectora do Review Queue a XLSX | Operátor vidí natívny prípad na posúdenie; ohraničená vzorka prežije aj príliš veľký status. Netreba druhú frontu. | Vzorka nie je úplný súpis neznámych trhov. Nepridáva klasifikáciu sama. |
| **Transport:** proxy prihlasovacie údaje len pri výzve proxy, nie cieľového webu | Odstraňuje riziko odovzdania údajov nesprávnej strane; nemení výber trás. | Bez prínosu pre rýchlosť alebo pokrytie. Overené lokálnymi scenármi, nie zmenou produkčnej proxy. |

Matching, kontroly sesterských feedov, pravidlá vyhodnotenia, high-ROI workflow, XLSX a hlásenia výpadkov sú spoločné mechanizmy, nie nové optimalizácie zberu v tomto commite. Spoločný plán vie uviesť prekrývajúce sa zápasy. Zberač podľa nich nezačal posielať ďalšie požiadavky: zoznam je stránkovaný podľa kategórie, nie podľa našich identít, a prednosť jedného detailu má náklady pre úplné kolo.

## 4. Čo zostalo nezmenené a prečo

**Bulk pred detailmi:** v historickej vzorke 923 zápasov sa počet vrátených trhov zhodoval s `DetailCount`; porovnania štyroch detailov podporili použitie širokého zoznamu. Požiadavka na každý detail by v tejto situácii znovu prenášala už získané dáta. Nevýhoda širokej stránky je veľké opakované telo. `DetailCount` dokladá počet, nie identitu každej čiary ani čerstvosť ceny po zachytení.

**F2 pred neoverenou náhradou:** zachováva nezávislé úplné kolo a dá sa vypnúť pre konkrétnu kategóriu. Nasledujúce výsledky sú spred `42bf404`, nie jeho zisk:

| Historický dôkaz | Výsledok | Čo nedokazuje |
|---|---|---|
| Dve prvé futbalové stránky po 100 zápasov, rovnakých 163 `GameIds`, bez kompresie; jedna s 24 h filtrom | 2 862 648 → 2 394 213 B (−16,36 %); 3 606 → 691 ms | Nie celé kolo, 72 h hranica, ostatné športy ani stabilné zrýchlenie. Stránky nemali rovnakú množinu zápasov. |
| Offline model, 899 odpovedí / 829,8 MB | −29,1 % objemu; zachovaných 37 962 z 38 119 pozorovaných cenových zmien; p95 intervalu obnovy vzdialených zápasov 52 → 135 s | Model vynecháva pozorovania; nejde o namerané GB/h ani o záruku, že vynechaná zmena nebola dôležitá. |

## 5. Čo sme prevzali od Mira

Jeho `synottip.js` bol najmä **nezávislou referenciou**, nie novým transportom. Potvrdil praktický význam výberu typov cez `GameIds`, čítanie `AvailableGames`, posun o počet vrátených zápasov a čas pozorovania po stránkach. Prvé tri už naša implementácia mala. Princíp času stránky sme dotiahli na konkrétny trh pri spájaní rôzne širokých odpovedí. Jeho filtre pozastavených výberov a rozlíšenie polovičných čiar boli užitočné ako kontrolné prípady, nie ako doklad pravidiel vyhodnotenia.

## 6. Čo sme od Mira neprevzali a prečo

- **Pevných osem športov a výber iba známych rodín.** Znižujú objem, ale vynechaný šport či natívny trh potom nevieme preskúmať. Úzky výber má zmysel ako doplnková vrstva, nie ako celý zdroj.
- **Predvolené stránky po 500, limit šiestich strán a pevné pauzy.** Pri úzkom výbere môžu fungovať; náš historický široký futbalový zoznam s 500 zápasmi mal 16,5 MB. Stop po limite strán nie je dôkazom úplnosti. Ponechali sme adaptívne tempo a kontrolu deklarovaného počtu na uzatváracej stránke.
- **Automatický preklad podobného názvu alebo odvodený odkaz na zápas.** Názov nepreukazuje, či výsledok zahŕňa predĺženie, komu patrí tímová čiara alebo ako sa vyhodnotí remíza. Pre nové kombinácie chýbal doklad pravidiel; syntetická URL zase nie je overený deep link. Ani jedno sme nevyhlásili za funkčné.
- **Prenos prístupu z Mirovej relácie.** To, že jeho aplikácia zbiera dáta, nepreukazuje oprávnenie pre náš server. Jeho reláciu, konfiguráciu ani infraštruktúru nepotrebujeme meniť.

## 7. Zostávajúce slabiny

Na piatich uložených zápasoch bolo 417 natívnych trhov, 151 klasifikovaných a 1 310 výberov. Samostatné prehratie štyroch detailov zo staged release prešlo od prijatia až po 13 návrhov v SQLite a export XLSX. To dokazuje funkčnosť integrácie, **nie podiel klasifikácie celej ponuky**.

F2 zvýhodňuje čas do začiatku zápasu, nie hodnotu trhu pre arbitráž. Široká stránka stále opakuje údaje. Nový typ objavený v katalógu nemusí byť hneď v prvom úplnom zbere. Pasívna revalidácia môže premeškať krátku príležitosť. Prísnejšia expirácia problém ukáže, ale nový kurz nezíska. Pri poslednej produkčnej kontrole bolo `accepted=0`; zlepšenie aktuálnosti, rozsahu, GB/h, CPU, pamäte ani úspešnosti revalidácie preto **nebolo zmerané**.

## 8. Odporúčané ďalšie zlepšenia podľa priority

| Priorita | Čo zmeniť a prečo | Opora, nevýhoda a podmienka |
|---|---|---|
| 1 | Získať od poskytovateľa podmienky pre podporovaný PREMATCH feed. Uprednostniť dokumentované delty, kompresiu či dávku konkrétnych ID, **ak ich ponúka**. | To by riešilo prenášané bajty pri zdroji. Ani Mirova implementácia, ani doterajšie meranie nedokladajú taký endpoint. Lokálna deduplikácia nezmenší odpoveď už prenesenú po sieti. Pri deltách treba vedieť obnoviť plný stav po medzere. |
| 2 | Offline porovnať tri rozvrhy: plné kolá, súčasné F2 a **rýchle úzke `GameIds` + pomalšie úplné kolá**. Rozhodnúť po športoch, nie jedným prepínačom. | Miro ukazuje praktický úzky výber, naša vzorka hodnotu širokého. Ako pri Fortune musí byť úzka odpoveď iba doplnková: nič mimo nej nemaže ani nepotvrdzuje. Ďalšia vrstva môže preniesť rovnaké zápasy dvakrát; z archívu neodvodzovať presnú veľkosť hypotetickej odpovede. |
| 3 | V rýchlej vrstve zvýhodniť **už plánovanú** kategóriu podľa počtu overených prekryvov, veku klasifikovaných trhov a termínu úplného kola. Rezervovať rozpočet pre športy bez prekryvu. | Shared Core už poskytuje signál; netreba nový matching. Zmena poradia môže pomôcť aj bez ďalšieho dopytu. Riedky prekryv na veľkej stránke však neprinesie úmernú úsporu. Nové typy z `AvailableGames` naďalej zaradiť do úplnej vrstvy; do rýchlej až po klasifikácii. |
| 4 | Aktívnu revalidáciu doplniť len cez výslovne povolený detail alebo dávku ID. Zlúčiť súbežné žiadosti o ten istý zápas, ale každému kandidátovi ponechať vlastnú lehotu a výbery. | Detail existuje; nie je doložená možnosť vyžiadať jediný trh ani lacnejší prenos na potvrdenie. Kratšie čakanie môže stáť celý detail za tip, ktorý už zanikol. Vyhradiť pevný podiel povolených slotov; pri preťažení tip nepotvrdiť. |
| 5 | Z Review Queue vybrať rodiny s najväčším počtom reálnych prekryvov. Pridať iba pravidlá s doloženým športom, periódou, stranou, čiarou a vyhodnotením. | Hokejové tímové totals ukázali, prečo nestačí preniesť futbalovú orientáciu. To zvýši užitočné pokrytie bez ďalšieho zberu; manuálne doloženie stojí čas. Neznáma kompatibilita patrí do diagnostiky, preukázaná nekompatibilita nie medzi overené tipy. |
| 6 | Oddelene vyhodnotiť CPU dekódovania, veľkosť interných dávok, pamäť a čakanie na sieť. Porovnať kompaktnejší prenos potvrdenia **konkrétneho trhu**, ak telá zápasov dominujú. Súbeh zatiaľ ponechať na jednom dopyte. | Poučenie z Niké: obnova zoznamu nesmie predĺžiť život nesúvisiacemu trhu. Kompaktnejší interný formát pomôže iba za gateway. Obmedzený súbeh zvažovať až pri dokumentovanom povolení a preukázanom čakaní na odozvu; pri tom istom strope req/s nemusí pomôcť a zvýši špičky pamäte aj riziko oneskorených stránok. |

**Ako vybrať víťaza:** porovnať pri rovnakom limite, športoch a časovom horizonte. Uviesť počet športov, súťaží, zápasov, natívnych aj klasifikovaných trhov a výberov; p50/p95 veku klasifikovaných trhov; podiel expirovaných zo všetkých porovnateľných trhov; čas medzi úplnými kolami; úspešné revalidácie zo všetkých žiadostí; req/s, GB/h, CPU a pamäť. Osobitne sledovať zápasy s prekryvom a bez neho. Ak stratégia vyhrá iba tým, že prestane zbierať pomalé trhy, nevyhrala.

## 9. Rozhodnutia pred implementáciou

1. **Zdroj:** máme zdokumentovaný povolený feed, trasu, tempo a prípadný súbeh pre `proxmox2`? Bez nich odporúčam iba offline návrh a klasifikačnú prácu.
2. **Cieľ:** je prioritou nižší p95 vek klasifikovaných prekryvov, úspech revalidácií alebo menej GB/h? Odporúčam prvý cieľ s dvoma pevnými podmienkami: nezmenšiť natívne pokrytie a nezvyšovať povolené tempo.
3. **Prvý experiment:** schváliť porovnanie úzkej rýchlej vrstvy proti F2, nie plošnú výmenu F2. Vopred určiť najdlhší prijateľný interval úplného kola a prípustnú expiráciu mimo prekryvu.
4. **Revalidácia a klasifikácia:** rozhodnúť, aký podiel slotov smie spotrebovať aktívne potvrdenie a kto schvaľuje dôkazy vyhodnotenia. Kým nie je odpoveď, ponechať pasívne C4 a nejasné trhy v Review Queue.

**Podklady:** [commit 42bf404](https://github.com/miroslavmacko9-dev/surebet-scanner/commit/42bf404949c1e2d38edfb85230a4999ff49944e1); Mirova referencia `assets/surebettester/src/providers/browser/synottip.js:20–35,132–165,272–332`; v našom balíku `surebet/bookmakers/synottip/INTEGRATION.md` (bulk a F2), `VERIFICATION.md:145–176,203–207` (meranie, model a replay) a `COVERAGE.md` (semantika). Prevádzkové revízie a rollback sú v [README](README.md). Táto správa vychádza z existujúcich dôkazov, bez nových testov a dopytov na stávkovku.

## Následný offline experiment: rozsah, náklady a kadencia

**Jeden zápas áno, jeden trh nedoložený.** V archíve `synottip-coverage-20261129/probe1/probe.log` sú štyri úspešné detaily: tenis 2 957 znakov tela / 34 ms, basketbal 12 010 / 30 ms, hokej 15 288 / 29 ms, futbal 15 260 / 41 ms. Sú to historické hodnoty `len` a `ms`, nie dnešné SLA. V každej zo štyroch odpovedí je jediný žiadaný `EventID`. Na opätovné potvrdenie jedného izolovaného zápasu je to menšia doložená odpoveď ako široká stránka príslušnej kategórie; ak už stránka s požadovaným výberom prichádza sama, najlacnejšia je bez dodatočného dopytu. Selektívny detail, cenová delta ani lacnejší endpoint pre jediný výber nie sú preukázané. `GameIds` označujú typy trhov.

Klient pozná podmienený detail `NoChange`. Ten neobsahuje požadovaný trh, cenu ani stav výberu, preto v tejto úlohe nie je samostatným dôkazom čerstvej ceny. Prítomnosť mobilného rozhrania vo frontende rovnako nepreukazuje menšiu odpoveď. Cudzí alebo viacnásobný detail teraz vstup odmietne skôr, než zmení stav jediného zápasu.

**Prečo historicky stúpol p95 z 52,39 na 135,03 s:** zo 899 stránok vyšlo 800 zápasov s termínom ≥3 dni. Pôvodný model pre ne vynechal každé druhé pozorovanie bez ohľadu na šport alebo počet trhov. 527 z nich bol futbal; na dotknutých zápasoch bolo 203 natívnych typov. Nejde o dôkaz chyby regulátora ani o p95 veku trhu. Pri <24 h ostal p95 intervalu 52,39 s, pri 1–3 dňoch 52,52 s. Presné natívne ID a výskyt typov vypíše `cadence_audit`.

**Klasifikácia:** vo štyroch detailoch vedie medzi neklasifikovanými basketbalový typ 183 (9 čiar), potom hokejové typy 27 a 28 (po 5). To je poradie podľa výskytu, nie podľa medzistávkového prekryvu. Chýbajú doklady pre započítanie predĺženia, resp. orientáciu tímu. Nové pravidlá sme nezaviedli.

### Rovnaký vstup a rozpočet: A/B/C (offline)

Prvé úplne dostránkované kolo každej z 26 kategórií bolo zmrazené. Každý variant dostal **2 100 slotov za 2 100 s** (1 req/s), zahrievanie 300 s, potom vzorku veku každých 5 s. Zápasy po štarte sa neobnovujú. Model nepredstiera nové historické ceny: simuluje okamžitú odpoveď a opätovné potvrdenie trhov statickej ponuky. B strieda úplné a 72-hodinové kolo len pre 22 kategórií bez zamietnutej projekcie v uloženom validačnom reporte; nejde o emulátor produkčnej latencie, chýb ani regulátora. C má každý piaty slot dostupný na detail; inak pokračuje v plnom kole. Do výberu vstupuje len časovo platná potvrdená identita s kompatibilnou rodinou a klasifikovaným trhom. O poradí rozhoduje spoločný plánovač podľa veku, cieľového intervalu a kandidáta. Nepoužívame nový matcher.

S časom tohto záznamu nemáme zosúladený historický `surebet-overlap/1`. **Osem prioritných ID je hypotetická záťaž** v spoločnom formáte. `--overlap FILE` umožní použiť skutočnú uloženú snímku. Údaje z 29. novembra neprehlasujeme za dôkaz identity 1. decembra. Počas A/B/C neboli požiadavky od arbitrážnych kandidátov, aby bol rozpočet porovnateľný; obsluha kandidátov sa testuje samostatne.

| Metrika | A: plné | B: F2 | C: plné + detail |
|---|---:|---:|---:|
| Pridelenie slotov | 2 100 plných | 1 285 plných + 815 filtrovaných | 1 683 plných + 417 detailov |
| Vek všetkých trhov p50/90/95/99 (s) | 19/34/36/37 | 24/57/64/69 | 24/43/45/47 |
| Vek prioritných p50/90/95/99 (s) | 19/34/36/37 | 25/59/65/69 | 15/38/43/47 |
| Vek neprioritných p95 (s) | 36 | 64 | 45 |
| Vek klasifikovaných p95 (s) | 36 | 65 | 45 |
| Interval všetkých trhov p50/90/95 (s) | 38/38/38 | 38/71/71 | 47/48/48 |
| Odhad MB/h (desiatkové) | 3 384 | 2 579 | 2 733 |
| CPU simulácie po načítaní (s) | 0,37 | 0,35 | 0,34 |

| Horizont | A: p95 vek / interval (s) | B | C |
|---|---:|---:|---:|
| <24 h | 36 / 38 | 34 / 38 | 45 / 48 |
| 1–3 dni | 36 / 38 | 33 / 38 | 45 / 48 |
| ≥3 dni | 36 / 38 | 67 / 71 | 45 / 48 |

Všetky tri stratégie dosiahli tú istú zaznamenanú ponuku: 1 957 zápasov, 136 191 trhov, 496 931 výberov, 51 680 trhov so sémantikou. Pri 42 zápasoch počet trhov nebol potvrdený zhodou s `DetailCount`; úplnosť celého webu netvrdíme. Klasifikovaný trh nie je automaticky publikovateľná arbitráž. Po zahriatí 0 % pozorovaní trhu po TTL 300 s vo všetkých troch modeloch. Najmenej 44 kompletných kôl každej kategórie pri C. Prenos filtrovaných strán a detailov je odhad (podiel veľkosti udalostí), nie zachytené bajty týchto hypotetických odpovedí. Peak RSS celého replayu na macOS 331 MiB, nie spotreba zberača v produkcii.

**Rozhodnutie:** C znižuje prioritný p95 oproti F2 (65 → 43 s) aj vzdialený interval, ale za vyšší prenos; oproti A je prioritný p95 horší (36 → 43 s) a oproti F2 sú blízke zápasy pomalšie. Nepovýšiť C na predvolenú stratégiu; chýba overený prekryv z tej istej epochy, dynamická ponuka a doba obsluhy na povolenom vstupe. Žiadne nasadenie.

Reprodukcia: `python -m surebet.bookmakers.synottip.budget_replay "$RUN" --validated "$EVIDENCE/f2-retained-category-check.json"`, kde `EVIDENCE` je adresár `synottip-bandwidth-20261201` a `RUN="$EVIDENCE/cdp/run1"`.

**C4 (iba offline).** `node tools/bet365-cdp/synottip-replay-slots.mjs` vygeneruje sloty cez spoločný AdaptiveRate s virtuálnymi hodinami. `python -m surebet.bookmakers.synottip.revalidation_replay --slots-file SLOTS.json` spotrebuje tie isté sloty; nevytvára druhý regulátor. Rezerva v demonštračnom scenári je 50 %, nevyužitá časť je k dispozícii druhej vrstve. Z 30 slotov bolo 21 pre pozadie, 1 pre detail a 8 bez práce. Dvaja čakatelia na trh `478806894` zdieľali jeden detail: čerstvé pozorovanie potvrdilo výber dlhšiemu po 2,667 s, krátky skončil po 1,200 s bez potvrdenia. Toto nie je prepočet ani potvrdenie viacnohej arbitráže. Aktívny transport nie je zapojený a produkčná C4 ostáva pasívna. Na skutočný cutover treba povolený dátový vstup, časovo zosúladené signály prekryvu a overenie celého prepočtu Scannerom.

Samostatný offline prepočet v Inspectore s tromi výbermi 1X2: po jednom cielenom detaile potvrdil kurzy 3,30 / 3 / 3 (+3,125 %), ale zamietol 2,40 / 3 / 3 (−7,692 %). ID sú z archívu, druhá stávkovka a ceny modelové. Nie je to dôkaz živej arbitráže.

# Tipsport SK PREMATCH

**Produkcia, 8. 12. 2026 00:03:** brána aj automat `2afa641`, Scanner `0b7aa6c` (presná revalidácia), Inspector `ea0db46` (neoverené zápasy aj kolidujúce alternatívy na ručné posúdenie), nástroj `surebetctl` `70e3848`. Pridanie do Review Queue neoveruje zápas. Presné revízie, merania a návrat každej služby: `surebet/bookmakers/tipsport/{VERIFICATION,INTEGRATION}.md`; dôkazy v `~/Projekty/surebet-scanner-evidence/tipsport-optimization-20261207/`. Historické porovnanie transportov je v susednom adresári `tipsport-prematch-20261206`.

## Aktuálny transport (od 6. 12. 2026 22:24)

- **Príčina pôvodného 401:** anonymná natívna požiadavka nemala serverovú reláciu. Telo odpovede: `errorCode: SESSION_DOES_NOT_EXIST` („Session (JSESSIONID/TOKEN) 'null'/'null' not valid“). Nebol to limit tempa, trasa ani blokovanie IP.
- **Zber:** `fetch` z izolovanej karty `/kurzy` v existujúcom `browser@prematch`, skripty stránky vypnuté (bez WebSocketu a vlastných pollov stránky), priama trasa (`proxies.json`: `tipsport.enabled=false`, `mode=direct`). Reláciu (`JSESSIONID`) vydá dokument `/kurzy`; zberač kontroluje iba jej prítomnosť, hodnoty cookies neprenáša ani neloguje.
- **Rozpočet:** jeden AdaptiveRate, jeden pracovník, `initial_rps: 0.5`, `desired_max_rps: 10`. O 21:40 merané 0,591 req/s. Aplikačný limit prišiel pred nasadením pri 0,760 a 0,704 req/s. Udržateľné maximum nie je známe.
- **Chyby:** vypršaná preukázateľne platná relácia → nová karta. `API_RATE_LIMIT_REACHED` → pauza aspoň 60 s alebo dlhší `Retry-After`, tempo na 75 %, naučený strop na 90 % predchádzajúceho tempa. Tretí samostatný limit za hodinu, iný 429 alebo výzva či zákaz → STOP. Obnovuje operátor až po odstránení príčiny.
- **Proxy:** karta cez proxy (E) fungovala, no nič nepridáva; natívny klient cez proxy bez relácie dostal výzvu Cloudflare (C). Proxy sa preto nepoužíva a nikdy sa nekombinuje s cookies z prehliadača.
- **Prenos:** čitateľ s `mc=1` dostane potvrdenie konkrétneho trhu bez celého zápasu. V dvoch produkčných oknách po 180,5 s kleslo množstvo JSON na čitateľa z 98,76 na 11,58 MB/min. Cena či zmena ponuky ide hneď; TTL sa nezmenilo.
- **Čo dokazuje overenie ceny:** o 23:49 vrátil Tipsport nový čas pre `8860101 / 2309397382 / 2801307946`, Scanner kurz 2,05 prevzal a celú príležitosť prepočítal. V druhom prípade pri prekročení 4 s príležitosť zadržal. Protiľahlá noha a identita boli v oboch kontrolovaných skúškach simulované; žiadna produkčná väzba identity, stávka ani upozornenie nevznikli.
- **Stav zdrojov:** od 22:02 beží `surebetctl` z `70e3848`. Pri oddelenej ceste k venv a ku kódu zachoval na izolovanej kópii stavu všetky cudzie polia aj generácie; živý stav sa nezmenil. `df4ed90` ani `b15871d` nepoužívať na zápis. Identita Tipsportu voči iným zdrojom ostáva bez nezávislého overenia; aktuálny kurz nie je dôkaz rovnakého zápasu.
- **Návrat:** `INTEGRATION.md` → „Prevádzka na proxmox2 a návrat“, záloha štyroch jednotiek `/root/backup-ws2-market-confirm-20261207-204436/`. Vrátiť iba vlastné drop-iny po kontrole novších vydaní; neobnovovať staré generácie, zákazy ani naučené tempo.

## Historické podklady (Wave 2B, do 6. 12. 2026 – nahradené sekciou vyššie)

Východisko `d78cf4944d0e8b9da7dc88b7f37f09ce837693e5` obsahuje Shared Core `21c7e87`. [Výskum](RESEARCH.md) je historický dôkaz, nie dnešný test prístupu. Pracovná vetva `feat/tipsport-wave2b` nemení produkciu ani Mirov systém.

## Pôvodný návrh transportu a rozpočtu (historické)

Chrome ostáva existujúcim rozhraním pre schválený vstup, nie náhradnou trasou pri odmietnutí. Miro má merané výsledky z browser REST, nie z natívneho HTTP či PREMATCH streamu. Zo záznamov nevyplýva ekvivalentná autorizovaná Python relácia, nevyhnutné cookies, CSRF, opakované použitie konkrétneho spojenia ani kompresný pomer v3. Natívny klient, kopírovanie hlavičiek, rotácia trás a presmerovanie na sesterskú značku nie sú riešenie. Streaming nepoužívame na dôkaz čerstvosti.

`surebet/bookmakers/tipsport/bookmakers.offline.json` je vypnutý príklad: cieľ najviac **10 req/s**, štart 0,5 req/s, jeden pracovník a jedna spoločná kapacita. Cieľ operátora nie je povolenie od Tipsportu ani namerané udržateľné tempo. Zdrojový rozpočet nemá potvrdený limit poskytovateľa; pri tomto stave sa neotvorí ani karta. Historická 429 nie je dnešný limit. Nový zákaz spracuje spoločná brána; automat nesmie nájsť náhradnú trasu. Pri chybe konfigurácie neaktivovať proxy a nemažte markery.

## Ako tečú ceny

1. `POST v2/offer` objavuje športy, súťaže, zápasy, pohľady a ďalšie strany. Jedna platná karta nepreukazuje pokrytie iného športu. SRL/simulácie sú výnimkou; neznámy šport či typ trhu nie.
2. `POST v3/offer` žiada jeden `matchView` pre viac športov. Je to rýchla, **aditívna** cesta: len explicitná bunka môže potvrdiť svoj výber. Ostatné vypadnú až po svojej lehote alebo po autoritatívnej zmene. Pohľady bez výnosu sa kontrolujú pomalšie; historických 62 prázdnych mapovaní dvoch hráčskych pohľadov neurčuje príčinu.
3. `GET v3/matches/{id}?fromResults=false` dopĺňa štruktúru a overuje nohu, ktorú pohľad nedoložil. Pozadie má vlastný podiel kapacity. Počet športov alebo počet tabuliek nie je dôvod na vyradenie z kontraktu.

Pre prioritu sa používajú natívne ID zo spoločného signálu prekryvu, nie ďalší matcher. Plánovanie nemení identitu, settlement ani oprávnenie na publikovanie. `matchId → eventId → oppId` je adresa ceny; `oppNumber`, názov pohľadu ani poradové číslo tabuľky ju nenahrádzajú. Pri požadovanej kontrole sa overí príslušnosť k trhu, cena, dostupnosť, čas štartu získavania, prijatie dát bránou a lehota. Chýbajúci cieľ vo filtrovanom pohľade nie je záporným dôkazom.

**300 s je maximálny vek kandidáta**, nie záruka obnovy každej ceny ani lehota na publikovanie. Časy buniek patria konkrétnym pozorovaniam. Natívne rodiny, boxy, výbery a pôvodné názvy ostávajú zachované aj bez pravidla. V zaznamenanom hádzanárskom detaile bolo 14 trhov a 40 výberov; spoločný export poznal význam 4 trhov a 12 kurzov. Sporný rozsah predĺženia, vratky, tímové a hráčske podmienky sa nedomýšľajú. Review Queue dostáva reprezentatívne natívne údaje. Neurčitý settlement patrí do viditeľného varovania `Potentially incompatible settlement rules`, nie medzi akčné tipy.

## Čo ukázal replay

| Porovnanie | Zistenie | Čo z toho nevyplýva |
|---|---:|---|
| Natívne ID v archívnych v2 prehľadoch / úplnom v3 detaile, dva futbalové zápasy | 40/413 a 40/391 výberov | Nie je to výsledok `v3/offer`. |
| Dva rovnaké detaily `8485447` s odstupom 558 s | zhodná cena 413/413 spoločných výberov | Nezmenená cena nie je dôkaz kontinuity medzi snímkami. |
| Miro, historická štatistika | mapované riadky pri 40/42 pohľadoch | Nemáme porovnateľné v3 telá ani bajty na drôte. Víťazstvo v3 nad detailom nemožno vyhlásiť. |

`python -m surebet.bookmakers.tipsport.replay_eval surebet/bookmakers/tipsport/fixtures/replay` oddeľuje skutočné a syntetické dáta. Re-serializované JSON v offline nástroji, dekódované UTF-8 v zberači, vnútorný prenos CDP a upstream wire sú rôzne veličiny. Dostupná bunka nie je automaticky výpočtovo oprávnená. Živé req/s, produkčná expirácia, CPU/RSS a úspora wire bajtov v tejto vetve nemajú meranie.

## Čo treba zlúčiť pred produkciou

| Rozhranie | Potrebná spoločná zmena a overiteľné kritérium |
|---|---|
| Gateway, aktívne C4 | ACK zberača iba zobudí čakateľa. Pravidlo pre pasívny vstup zo SYNOTtip `42bf404` treba uplatniť aj na aktívny: zdravý prúd, budúci otvorený zápas, presná dvojica trh/výber, ponúkaná cena, vlastná neexpirovaná dôveryhodná pečiatka a pri `force` nové pozorovanie po štarte požiadavky. Pod tým istým zámkom skontrolovať deadline; neprijať text namiesto JSON boolean. |
| C4 súbeh | `ingestion/refresh.py:368–415` zdieľa výsledok podľa zápasu. Zdieľať prácu možno, nie verdikt. Overiť každý cieľ zvlášť, pre jeho stream, čas a lehotu. Súbežné žiadosti o dva rôzne výbery v tom istom zápase: ak prišiel len jeden, druhý nesmie uspieť. |
| Publikácia | Ostrá cesta `main._verify_ingest` po povinnom neúspešnom refreshi nesmie odoslať starý tip. `inspector/revalidator.py` nesmie zdieľať dôkaz medzi inými výbermi alebo režimami force; výsledok staršieho pokusu nesmie prepísať novší. `inspector/arb.py` nesmie ukázať vklad/akčnosť počas povinnej kontroly. Overiť aj nové ceny po úspešnom poole `/changes` a prepočet celej príležitosti. |
| Review Queue | Integrovať už existujúci čítač `ops[].summary.sites.tipsport.package.market_review` zo SYNOTtip `42bf404`, vrátane uchovania dôkazu pri skrátení statusu. Nepísať druhú frontu. Overiť od Gateway po Inspector a SQLite. |
| Konfigurácia a proxy | Spoločný `bookmaker-config.mjs` musí vyžadovať skutočný boolean `enabled`, nie `Boolean("false")`. `proxy.mjs` musí rozlíšiť chýbajúci/poškodený **konfigurovaný** súbor od platnej priamej trasy a odmietnuť navigáciu. Zo SYNOTtip prevziať aj obmedzenie prihlasovacích údajov iba na výzvu proxy. Povolenie pre Tipos sa neprenáša. |

## Koordinované nasadenie a návrat

Najprv integrovať zdrojové vetvy do samostatného kandidáta so spoločnými opravami vyššie. Bez zmeny služieb spustiť lokálny replay aj súbeh rôznych cieľov. Až po explicitnom súhlase s dátovým vstupom, trasou, režimom a limitom zmerať jednu reprezentatívnu vzorku v3 spolu s detailmi rovnakých zápasov a existujúcim wire metrom. Potom rozhodnúť, ktoré pohľady zaradiť do rýchlej rotácie. Ak chýba dôkaz prístupu alebo presnej revalidácie, ponechať Tipsport vypnutý. Nie je potrebné meniť produkčné `current` ani resetovať stav Gateway.

Pre prípadný návrat po budúcom schválenom cutovere zaznamenať pôvodné revízie a drop-iny konkrétnych služieb. Zastaviť iba nový vstup Tipsportu a obnoviť dotknuté pripnutia; nerestartovať ostatné zberače a nerollbackovať celý stack. Neaktívna vetva sama žiadny produkčný rollback nepotrebuje.

### Overenie záznamu 429 na `proxmox2` (5. 12.)

Gateway uchováva `rate_limited`, pôvod hlásenia `automat:prematch`, čas zápisu **25. 11. 2026 20:09:12.157 UTC**. Dňa 5. 12. bol PREMATCH automat zastavený: zobrazená 429 nebola odpoveďou na nový dopyt. V zachovanom journale brány ani automatu nie je pôvodná odpoveď; URL, operácia, hlavičky, `Retry-After`, použitá trasa a pôvodca odpovede sa už nedajú spoľahlivo určiť. Samotné uplynutie lokálnej pauzy nedokazuje obnovený prístup.

Vydanie `d92c231` má navyše statické `surebet/source_budgets.json → sources.tipsport.active_restriction = rate_limited_429`. Python aj JS z neho odvodia `enabled=false` bez ohľadu na operátorský prepínač. Ide o konfiguračné veto, nie druhý incident. Lokálny `tipsport-state.json` má iba `cap` a `blockedUntil` (`1795639150.045`); tieto polia neobsahujú dôkaz pôvodu odpovede.

Pre schválenú nezávislú trasu je formát odovzdania `TIPSPORT_PROXY_URL=<PROXY_URL>` v chránenom úložisku operátora, **nie** v Gite ani chate. Automat túto premennú sám nenačítava: spoločný resolver číta položku `tipsport` v `SUREBET_PROXIES_FILE`; prihlasovacie údaje patria výhradne do jej vlastnej referencie v `proxy_secrets.json` (0600). Položka `tipos` sa nepoužíva. V `d92c231` je autentifikovaná proxy pre Tipsport explicitne odmietnutá. Uloženie proxy nemení rozhodnutie brány ani neoprávňuje skúšať obísť limit; schválenie trasy, platný prístup a overený rozpočet sú samostatné podmienky. Živý proxy test neprebehol.

**6. 12., 01:21 CET – stav na serveri:** operátor už uložil samostatnú HTTP proxy pre Tipsport. V Inspectore je zapnutá, adresa, port aj poverenia sú nastavené; netreba ich posielať znova. Stav zberača je `disabled`. Podpora použitej autentifikácie a potvrdenie, že na schválenej trase možno pokračovať v zbere, sú odlišné podmienky. Kontrola iba čítala konfiguráciu a stav Inspectora; nepreukazuje nadviazanie spojenia ani dnešnú odpoveď Tipsportu.

**Následná príprava priamej trasy (6. 12.):** podľa pokynu operátora bola iba pre Tipsport vypnutá proxy (`enabled=false`); host, port, referencia na poverenia aj súbor tajomstiev ostali zachované. Gateway už incident z 25. 11. nehlási ako aktuálny: stav sa zmenil priamo z `rate_limited` na `disabled`, bez medzikroku `enabled`. V automate bol vynulovaný len expirovaný `blockedUntil` (koniec 25. 11. 20:39:10.045 UTC), `cap=0.75` ostal. Záloha pôvodných troch súborov: `/root/surebet-tipsport-incident-2l0qtc96/`. Pri návrate obnovovať len dotknuté položky, nikdy neprepísať novšie odmietnutie ani stav inej stávkovky.

Kontrola na serveri vykonala `resolveSiteProxy('tipsport')` a `assertTipsportRoute()` zo skutočného vydania `d92c231`, bez otvorenia prehliadača. Resolver vrátil `source=direct, enabled=false`; kontrola s nastaveným `SUREBET_PROXIES_FILE` tento výsledok odmietla ako fallback. Centrálne `enabled=false` a zabalené `active_restriction=rate_limited_429` zostali, automat bol neaktívny. Žiadny nový status z webu ani produkčný príjem Tipsportu týmto testom nevznikol. Vypnutie proxy neznamená odstránenie celého súboru trás; ten používajú aj iné zdroje.

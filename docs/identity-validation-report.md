# Overená identita: hranica publikovania a overenie zmien

Východisko je `fix/verified-event-identity` na `2f2015ac9fded03705237360ca03c0e59129ceed`. Táto vetva zachováva jeho opravu incidentu, nenahrádza ju všeobecným fuzzy matcherom. Vetva `feat/adaptive-bookmaker-rates` (`53342a86c5230f126e6cd07e265ec3462d2ff71b`) nie je zlúčená. Postup prípadnej integrácie je v [overenej identite](verified-event-identity.md#integrácia-s-adaptívnym-zberom-až-po-schválení).

## Čo dosvedčujú natívne dáta

Zachovaný normalizovaný export a história incidentu z 28. 11. 2026 dávajú štyri natívne ID, nie štyri nové HTTP odpovede stávkoviek. Telford – South Shields je Niké `1016241376` a Fortuna `ufo:mtch:1y3-0be`; Oxford City – Southport je Niké `1016241373` a Fortuna `ufo:mtch:1y3-0bb`. Spoločný začiatok, súťaž a podobné mená nestačili: starý matcher akceptoval skóre podobnosti strán `0.90` a `0.5556` a zastal na prvom kandidátovi. Kontrola marže problém nerieši; história obsahovala aj falošný tip s 1,12 %. Pri regresii sa porovnáva členstvo s týmito štyrmi ID a natívne nohy, nie zhoda výstupov dvoch matcherov. Samotné ID v exporte nie je pre runtime cross-book dôkazom.

## Čo sa zmenilo pri publikovaní

- Každý pokus o odoslanie znovu číta lokálny register. Dôkaz zápasu ani výsledok predchádzajúceho pokusu nemôže prežiť revokáciu ako povolenie. Stavový výpis uvádza revíziu, s ktorou matcher vytvoril rozhodnutia.
- Hlavička môže pochádzať z iného prúdu ako kurz. Pri každej vybratej nohe rozhoduje autorita jej vlastného trhu, výberu, ceny, roly, poradia a tokenu. Všetky nosiče aj skupina potrebujú spoločný doklad, nielen samostatné čiastočné zhody. Menší deadline nosiča skracuje platnosť celého tipu.
- Zmena a obnova identity medzi dvoma odbermi sa nesmú zliať do obyčajnej cenovej delty. V exporte rozlišujeme odobratie a návrat. Pri opätovnom pridaní sa zachová stopa stiahnutého trhu, aby Inspector nevybral jeho staršiu kópiu. Platí aj tiché vypršanie bez novej ceny a výpadok/návrat celého zdroja.
- `identity_valid_until` je horná hranica, nie garantovaná životnosť. Inspector pri čítaní API znovu kontroluje členov, nohy a konkurenciu. Po uplynutí lehoty prehliadač prestane ponúkať odkaz a vklad aj bez novej odpovede. Pred kliknutím kontroluje čas ešte raz.

## Čo bolo reprodukované

| Lokálny scenár | Pozorovaný výsledok |
|---|---|
| Dva prúdy s rovnakým natívnym ID, presnými menami a časom, ale nosič bez dôkazu | Pred opravou prešiel; po oprave zamietnutý. Zhodný pozitívny nosič ostal povolený. |
| Hlavičky majú spoločné doklady X a Y; prvú nohu dosvedčuje iba X, druhú iba Y | Pred opravou prešli obe kontroly; po oprave sa tip nevydal. Pridanie jedného spoločného dokladu povolí kontrolný prípad. |
| Skutočná lokálna cesta DevSource → Hub → ArbSearch pri dvoch rodinách | Hlavička FortunaSK `prematch`, jej noha `home` z `browser-prematch`, nohy Tipos `draw/away` z `prematch`: jeden aktívny tip. Po odobratí dokladu nosiča žiadny aktívny tip; pôvodný trh stále v ponuke. |
| Už načítaná stránka Inspectora po vypršaní | Pred opravou zostali tri externé odkazy a odznak overenia; po oprave bol klik zablokovaný, nezostal žiadny externý odkaz a odznak uviedol chýbajúce platné overenie. |
| Zhodné natívne čísla účastníkov v dvoch prúdoch s opačným významom | Samotné čísla nepotvrdili ani jednu dvojicu; explicitné lokálne mapy určili prehodené strany. Rozpor s nezávislou väzbou mena spojenie zamietol. |
| Natívny výkop `1800007200.0000002` verzus `1800007200.0` | Pred opravou ich Python `datetime` zlial; časový index zároveň nevrátil konkurenta, ktorého kľúč mal pôvodnú presnosť. Po oprave sa odlišné okamihy nespoja a neukotvená duplicita s rovnakým natívnym výkopom blokuje publikovanie. Skoré časovania so zlomkom z `time.time()` preto nie sú porovnateľný benchmark. |

Pôvodný profil celého porovnávacieho programu (nie čistý čas jedného skenu) zaznamenal 1 327 800 volaní `fixture_evidence`, 621 800 `native_event` a 600 `current_cohort`. Preto cache patrí odvodeným, nemenným hodnotám hlavičky v jednom scope registra, nie rozhodnutiu o publikovaní. Index účastníkov nenahrádza vyhľadanie protichodných externých a natívnych ID. Na rozdiel od settlementu či vkladov je opravovanou hranicou stále len **identita inštancie a pôvod vybraného kurzu**.

## Hranice výsledku

Lokálne prehratie nedokazuje aktuálne kurzy ani prijatie stávky. Nezávisle označený korpus môže vyčísliť presnosť a recall len vo svojej množine; stav produkčných cache meria dostupnosť dôkazov, nie pravdivé priradenie všetkých zápasov. Do produkcie sa kvôli tejto práci nepridal žiadny alias, nezapol register ani nepovolilo odosielanie. Výsledný objem tipov závisí od overených natívnych väzieb, dostupnosti oboch nôh, čerstvosti a samostatných pravidiel settlementu.

## Kde nájsť čísla a ako ich použiť

- [Nezávislé vyhodnotenie](identity-evaluation.md): rovnaké ručne označené inštancie pred a po zmene, samostatný syntetický holdout, natívne nohy, incident a hranice menovateľov.
- [Rozhodnutia resolvera](identity-resolver-decisions.md): každá zadržaná pravá dvojica, dôvod odmietnutia a dôkaz, ktorý by ho mohol odstrániť. Rozporný výkop sa nerieši toleranciou.
- [Produkčné pokrytie](identity-production-coverage.md): pasívne zachytené exporty, koľko bolo použiteľných a čo smie vstúpiť do kontrolovaného bootstrapu. Nie je to počet očakávaných tipov.
- [Výkon](identity-performance.md): lokálne porovnateľná matica 100 kníh, zmeny ceny/identity/registra/zdrojov, oddelene čas, CPU a maximálna rezidentná pamäť procesu.

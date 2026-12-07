# Samostatné tempo zberačov

Regulátor obmedzuje požiadavky jedného zdroja. Neexistuje spoločný RPS rozpočet medzi stávkovkami. Hostiteľský guard, limity paralelizmu, oddelenie režimov, `surebet-odds/1` a pravidlo „Collect all, classify few“ sa nemenia. Dostupnosť stávkovky, čerstvosť kurzu a schválený rozpočet sú tri odlišné veci.

## Hodnoty pre nasadenie

Tabuľka uvádza odporúčaný štart a strop HTTP zberu (požiadavky/s), nie nameranú skutočnú priepustnosť ani nové povolenie. Pasívne feedy zámerne nemajú RPS regulátor. Pri súbehu viacerých procesov pre rovnakú stávkovku musí prevádzkovateľ pokryť schváleným rozpočtom aj súčet jednotlivých pruhov; lokálny regulátor nie je distribuovaný.

**Pripravený PREMATCH profil `proxmox2`:** centrálne stropy Fortuna **20**, Niké **20**, Tipos **10**
požiadaviek/s. Operátor dosvedčil oprávnenie na tieto objemy; nejde o nezávislé overenie ani o
štart zberu. `/etc/surebet-server/wave2b-bookmakers.json` je nadradený legacy voľbám nižšie.
Produkcia ponecháva LIVE pruhy vypnuté. Budúce SYNOTtip, Stake a Tipsport majú technickú
rezervu 10/s, nie vyššie oprávnenie ani povolenie zberu.

| PREMATCH producent | Nastavený štart (bez uloženého stavu) | Tvrdý strop | Max. paralelizmus |
|---|---:|---:|---:|
| Fortuna natívny | 4 | 20 | 8 |
| Niké CDP | 3 | 20 | 8 |
| Tipos natívny | 1 | 10 | 10 |

### Legacy hodnoty bez centrálnej konfigurácie

| Zdroj | Štart | Tvrdý strop | Doklad a hranica |
|---|---:|---:|---|
| Fortuna natívny PREMATCH | 4 | 4 | `FORTUNA_MIN_INTERVAL=0.25`; historický priemer 3,90/s pri rozpočte 4/s. Zachovať existujúci plánovač a paralelizmus. |
| Fortuna natívny LIVE REST | 2 | 2 | Existujúci `FORTUNA_LIVE_MIN_INTERVAL=0.5`, iba ak je LIVE osobitne povolený; push aktualizácie nie sú polling. |
| Tipos natívny PREMATCH | 1 | 1 | `TIPOS_MIN_INTERVAL=1.0`; historický priemer 0,274/s a opakovaný priechod približne každých 180 s. Dávkový zber má prednosť pred zvyšovaním tempa. |
| Tipos natívny LIVE REST | 1 | 1 | Pruh má rovnaký minimálny odstup `TIPOS_MIN_INTERVAL=1.0`; `TIPOS_LIVE_SEC=3` je interval obnovy zoznamu, nie autorizačný strop. Pri PREMATCH nasadení je LIVE vypnutý. SignalR push nie je polling. |
| Niké | 1 | 1 | Prevádzková šablóna `c70b53c` obmedzila experimentálne automaty na 1/s. Pri 0,907/s zostávala veľká fronta; je to dôkaz dopytu, nie oprávnenia na vyšší strop. Referenčných 5/s nie je povolenie. |
| Stake | 1 | 1 | Existujúci kľúč `stake_rps=1` na cieľovej konfigurácii; vyššie tempo neoverené. |
| DOXXbet | 1 | 1 | Existujúci kľúč `doxx_rps=1`; ponechať vypnuté. Technický strop 1,5/s nezakladá povolenie. |
| Synottip | 1 | 1 | Existujúci kľúč `synottip_rps=1`. Príčina 401 potvrdená 29. 11. 2026: sporadické 401 backendu aj na natívne požiadavky s platným kľúčom; zberač ojedinelú 401 overenej relácie preskočí (výsledok `transient`), opakovanú rieši ohraničenou obnovou relácie (najviac 6/h, `surebet/bookmakers/synottip/INTEGRATION.md`). Odmietnutie obnovenej relácie = `auth_required`. |
| Tipsport PREMATCH | 1 | 1 | Existujúci pevný strop 1/s, od konca odpovede s rezervou; zachovať `rate_limited` po 429. Pasívny LIVE má samostatný protokol. |
| Chance | 1/3 | 1/3 | Existujúce konzervatívne tempo. HTTP 403 zostáva `denied`; v zdravom režime pomocný zdroj Tipsportu, nikdy samostatná arbitrážna identita. |
| Bet365 | — | — | Pasívne zachytávanie; navigačné brzdy nie sú HTTP RPS a nezvyšujú sa týmto regulátorom. Bet365 ostáva referencia. |

Historické browserové alternatívy Fortuny a Tiposu nepúšťaj súčasne s ich natívnym producentom. Neprenášaj historické defaulty browserového alternatívneho transportu do odporúčanej produkčnej konfigurácie. Nové nastavenie nikdy automaticky neodblokuje zdroj.

RPS sa týka požiadaviek, ktoré plánuje zberač. Samotné načítanie natívnej stránky môže vyvolať aj jej vlastnú sieťovú prevádzku, ktorú tento regulátor nemeria. Pri schvaľovaní prevádzky treba rátať aj s ňou; zdravé okno ani absencia 429 nepreukazuje oprávnenie.

## Browserová konfigurácia a spätná väzba

V existujúcom `automat/prematch/config.json` používaj prefix `nike`, `stake`, `doxx`, `synottip`, `tipsport`, `chance`, `fortuna` alebo `tipos`. `${site}_rps` zostane východiskom a tvrdým stropom bez explicitného `${site}_hard_max_rps`; ten povoľuje len operátor podľa preukázaných podmienok zdroja. `${site}_initial_rps` určuje štart, `${site}_adaptive_ceiling_rps` počiatočný prevádzkový strop a `${site}_rate_window_sec` okno (60–3600 s, predvolene 900 s). Znížený konfiguračný strop oreže aj uložený stav; nulový tvrdý strop nevydá žiadne HTTP povolenie.

Pre Niké bez centrálnej konfigurácie je predvolená rezerva `nike_margin=1.1`. Centrálna
konfigurácia odvodí tvrdý strop z minima oprávnenia, želaného stropu a technického stropu.
Pre schválené tempo Niké používa `margin=1.0`, teda pri 20/s minimálne 50 ms medzi štartmi.

Pri reštarte má uložený `adaptive_rate.ceiling` prednosť pred konfiguračným `adaptive_ceiling_rps`.
Naučené `current` ani `ceiling` sa zvýšením konfigurácie samy od seba nezvýšia. Horná hranica rastu aj
strop použitý pri orezaní uloženého tempa je `hard_max_rps` (pri SYNOTtipe technicky najviac 10/s).
Pred zvýšením nad produkčné 1/s treba preukázať vyšší povolený rozpočet; `adaptive_ceiling_rps = 5`
sama osebe tvrdý strop nezmení. Reset uloženého stavu na zmenu tvrdého stropu netreba.

Browserová implementácia `tools/bet365-cdp/adaptive-rate.mjs` využije ďalšiu schválenú kapacitu len pri zdravých odpovediach a užitočnej práci po termíne. Vyžaduje ≥20 vzoriek, ≥98 % úspešnosť, ≥80 % využitie a pretrvávajúce meškanie aspoň v polovici vzoriek. Po dvoch zdravých oknách zvýši tempo najviac o 15 % a 0,5/s za krok; ak treba, posunie aj prevádzkový strop. Pri splnených cieľoch alebo nedostatočnom využití nerastie. Tri po sebe idúce prechodné chyby, ≥5 % prechodných chýb v dostatočnej vzorke či skok p95 latencie znižujú tempo. `Retry-After` pri prechodnom obmedzení má prednosť pred kratšou lokálnou pauzou. Po pauze sa pracuje pomalšie; obnova sa riadi zdravím, dopytom a intervalom medzi korekciami.

S predvoleným 15-minútovým oknom je prvé rozhodnutie o raste nad štartom najskôr po približne 30 minútach reprezentatívnej prevádzky. Pokles reaguje aj v priebehu okna. `current_rps` je nastavené tempo, nie záruka priepustnosti; pomalá odozva, sériový transport alebo nedostatok práce ho môžu podliezť.

Obmedzenia prístupu sú mimo učenia. Browserové HTTP 401/403/407/429 a explicitné výzvy sa naďalej zapisujú lokálne a do brány. Produkčný natívny STOP marker ostáva nezávislý od adaptívneho stavu. Reštart ani vypršanie `Retry-After` nevymaže trvalý zákaz. Bežná prechodná brzda, tempo a krátka história prežijú reštart v stavovom adresári zdroja. Stav neobsahuje údaje relácie.

## Natívna konfigurácia

Natívne služby používajú existujúci `PoliteHTTP`. Explicitné `*_INITIAL_RPS`, `*_ADAPTIVE_CEILING_RPS`, `*_HARD_MAX_RPS` a `*_RATE_WINDOW_SEC` patria do konfigurácie jednotlivých služieb. Prefix je `FORTUNA` alebo `TIPOS` pre PREMATCH, `FORTUNA_LIVE` alebo `TIPOS_LIVE` pre ich HTTP LIVE pruh. Bez nového tvrdého maxima sa pôvodný medzipožiadavkový odstup interpretuje ako schválený strop. Stav `FORTUNA_RATE_STATE` a `TIPOS_RATE_STATE` predvolene smeruje do `native_rate.json` v samostatnom pracovnom adresári služby.

Bez explicitného obalu sa zachová pôvodné natívne spomalenie a návrat k pôvodnému odstupu; navyše regulátor môže pribrzdiť po skoku latencie. Explicitné hodnoty RPS musia byť konečné a aspoň `0.05`; nulový natívny limit nenahrádza vypnutie služby. Pri explicitnom obale platí rovnaký rozhodovací princíp ako v browseri. `429` je v nasadených natívnych službách so STOP markerom terminálna udalosť; pri natívnom klientovi bez markera sa rešpektuje `Retry-After` a lokálna brzda.

Fortuna naďalej prideľuje prácu existujúcim plánovačom detailov a batch prehľadu. Tipos naďalej obnovuje celé ponuky po športoch a kvôli adaptácii nezakladá nové detailové požiadavky. Pokles tempa, ktorý vedie k prekročeniu TTL, mení dostupnosť kurzu; sám osebe nepredlžuje jeho potvrdenie.

## Čítanie metrík a bezpečná zmena rozpočtu

V prevádzkovom pohľade Inspectora a `/api/ops` porovnaj `initial_rps`, `current_rps`, `adaptive_ceiling_rps` a `hard_max_rps` so skutočným `observed_rps`, úspešnosťou, latenciou p50/p95, počtom požiadaviek objavovanie/obnova a prácou po termíne. Latencia požiadavky je čas od odoslania po prijaté hlavičky odpovede (TTFB) bez prenosu a parsovania tela; čakanie vo fronte na rozpočet nie je latencia zdroja a ide zvlášť ako `queue_wait_ms` (`request_latency_ms`/`queue_wait_ms` majú rovnaký význam v natívnom aj browserovom regulátore). Do latenčného učenia patria len reálne úspešné odpovede 2xx bez presmerovaného reťazca; chybové a presmerované odpovede majú plnú diagnostiku a stavovú spätnú väzbu, latenciu netrénujú. Rozdelenie veku cien je oddelené od latencie HTTP a času doručenia dávky; nezahŕňa neoverený čas hypotetických aktualizácií. Pasívny zdroj alebo nedostatočná história nemajú fiktívnu nulu namiesto neznámej hodnoty.

Pred vyšším stropom zdokumentuj oprávnenie pre konkrétny transport aj režim, rozpočet, riziká a STOP podmienky. Použi uložené dáta a deterministickú simuláciu na porovnanie termínov obnovy, užitočných kurzov na požiadavku a pokrytia. Pri reálnom overení treba samostatný súhlas. Vyššie tempo nezaručí úplnú čerstvosť; pri strope rozhoduje efektivita dávok, plánovanie obnovy a množstvo dostupnej ponuky. HTTP 200 ani čerstvá čiastočná odpoveď nesmú potvrdiť výber alebo trh, ktorý v odpovedi chýbal.

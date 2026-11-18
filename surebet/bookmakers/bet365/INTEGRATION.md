# Bet365 – integrácia

Adaptér: `surebet/bookmakers/bet365/` · identita a rodina `Bet365` · web https://www.bet365.com

Stav: implementácia pasívneho zberu; produkčná prevádzka **NEOVERENÁ**. Vstupy a výsledky vykonaných kontrol sú v [VERIFICATION.md](VERIFICATION.md).

## Čo adaptér zbiera

Verejné natívne odpovede pohľadov, ktoré používateľ otvorí v bežnom Chrome: katalóg, súťaže, ponuku a detaily PREMATCH aj LIVE. Športy a trhy sa nefiltrujú podľa zoznamu podporovaných významov. Nepomenované, virtuálne a neklasifikované ponuky zostávajú v kontrakte s pôvodnými atribútmi. Konfiguračné dáta, grafy a prázdne cenové placeholdery nie sú samostatné stávkové ponuky.

Toto nie je automatický prehľadávač celého webu. Zber otvoreného detailu neznamená pokrytie ostatných detailov ani všetkých športov; `Coverage.complete=None`. Konkrétne počty a odmietnutia obsahuje [COVERAGE.md](COVERAGE.md).

## Objavovanie zápasov a trhov

Záznamy dokladajú koreňový športový katalóg `CL`, hokejové menu `/contentdata/splashcontentapi/competitions`, výber súťaže `/changecompetition`, zoznamy `/upcomingmatches` a ponuku `/contentdata/matchmarketscontentapi/markets`. Detail je v `/contentdata/matchbettingcontentapi/coupon` a jeho variantoch `/partial`. Zber zachováva aj ostatné verejné natívne odpovede `contentapi`; nepridáva vlastné požiadavky ani stránkovanie.

Hokejové menu má 33 položiek vrátane Virtual Ice Hockey; nie je to dôkaz 33 zozbieraných reálnych hokejových súťaží. Koniec celosvetovej enumerácie ani úplnosť detailov nie sú doložené. Nové a zrušené objekty v konkrétnom WS pohľade spracúva jeho natívny strom; samostatné HTTP pohľady ostávajú forenznými snímkami.

## Transport a protokoly

Samostatné Chrome rozšírenie používa iba `Network.enable` a `Network.getResponseBody`. Zachytáva verejné HTTP telá a prijaté cenové správy hlavného `premws-*.365lpodds.com/zap/` socketu. Nečíta cookies, hlavičky ani odchádzajúce autentifikačné/subscription dáta; nevytvára Bet365 požiadavky, login ani stávky. Pomocné publisher/chat/config kanály nie sú zdrojom kurzov. Pri 401/403/429 zastaví zachytávanie danej karty bez retry voči webu.

Lokálny prenos `bet365-capture/1` má identitu inštalácie, inštancie workeru, karty, generácie navigácie, fyzického socketu a sekvenciu. Receiver potvrdzuje konkrétnu dávku; retry tej istej dávky neobnovuje čas kurzu. Sekvencia zberu nie je upstream verzia Bet365. Receiver počúva predvolene iba na `127.0.0.1:8771`, kontroluje Host a extension Origin; `--extension-id` dovolí pripustiť iba konkrétne vlastné rozšírenie. Nie je určený na verejné vystavenie do internetu.

Ochranné limity sú vypísané v `/status` a `Coverage.gaps`. Prekročenie fronty alebo strata HTTP tela znamenajú viditeľnú medzeru a zneplatnenie, nie tiché orezanie cien.

## Úvodný stav a priebežné aktualizácie

Natívne rámce používajú `F`, `U`, `I`, `D` a identity `IT`; opakované `MA.ID` nie sú unikátne kľúče. `F` nahradí strom konkrétneho topicu. Čiastočné `U` zachová nezmenené atribúty, `I` vloží objekt a `D` odstráni objekt aj potomkov. Neznámy tvar, chýbajúci cieľ alebo porušenie poradia znamenajú nepoužiteľný stav, nie odhad opravy.

HTTP kupón v dodanom PREMATCH zázname vracia rovnaké staršie ceny aj po obnove. Všetky HTTP ceny sú preto v oddelenom zdroji s `Health.usable=False`. Použiteľný PREMATCH potrebuje v rovnakej karte a generácii HTTP identitu/význam a natívne potvrdenie `PM<FI>-<selection>` s presne zhodnými identitami výberu a dostupnosti. Samotná HTTP odpoveď, heartbeat `__time` ani opakované odoslanie zachytenej dávky cenu nepotvrdia.

Cenové potvrdenie platí najviac 30 sekúnd a PREMATCH najneskôr do známeho začiatku zápasu. Kontakt zberača platí 15 sekúnd. Navigácia, odpojenie, medzera, chybná správa alebo ticho neudržiavajú posledné ceny ako použiteľné. Nový socket potrebuje vlastnú celú snímku; stará snímka zachytená pred stratou nesmie stav obnoviť. Rozšírenie samo neobnovuje kartu ani nevyvoláva nové subscription.

Príjem prirodzenej PREMATCH cenovej `U` správy v skutočnom behu zostáva **NEOVERENÝ**. Záznam dokladá `PM F` a opakované celé snímky, nie spoľahlivý nepretržitý PREMATCH feed. Bez nového cenového potvrdenia ponuka po 30 sekundách zanikne, aj keď socket stále žije.

## Prečo táto stratégia

Zvolený je samostatný lokálny browser collector → štandardný `/odds/v1` → `RemoteAdapter`. Existujúci všeobecný DOM/JSON zberač nemá potrebnú natívnu identitu ani stratové ohraničenie. Polling HTTP by obnovoval čas preukázateľne cachovaných cien. Vlastný Zap klient, obnovovacia slučka a umelé subscriptions nemajú potrebné protokolové ani prevádzkové dôkazy a nie sú implementované.

Verejný web sa podarilo otvoriť, ale jeho cenové sockety v skúšanom prehliadači zanikali bez cenových správ. Príčina nebola zistená; neoznačujeme to za dokázaný geoblok ani zákaz. Preto je implementácia založená na používateľových záznamoch a lokálnom overení, nie na úspešnom živom zbere webu.

## Znovupoužité spoločné komponenty

`BatchBuilder`, `OddsStore`, `wire.respond` a `RemoteAdapter` zostávajú spoločnou hranicou. `HubExport` publikuje štandardný export, scanner používa existujúce `INGEST_REMOTE`. Zap strom, native mapovanie a browser capture sú špecifické pre Bet365; nepridávajú pravidlá do enginu ani bridge.

Výnimka v `surebet/main.py` zabezpečuje iba selektívne vlastníctvo Bet365: pri aktívnom adaptéri sa nevytvárajú staré PulseScore Bet365 zdroje a jeho kurzy neprepisuje starý DOM/hybrid/verifikátor. Tipsport aj ostatní poskytovatelia ostávajú na pôvodných cestách. Všeobecná expirácia a bezpečnostné kontroly ingestovaných kurzov ostávajú aktívne.

## Mapovanie na kontrakt

`Fixture.id` používa natívnu identitu zápasu; odlišné cenové `FI` aliasy sa zachovávajú pri výberoch. Hokejové riadky s nadradeným `OI` sa nezlievajú podľa prvého `MA.FI`. Trhy zachovávajú natívne skupiny, riadky/varianty a `IT`; výbery zachovávajú natívne ID aj surové verejné atribúty. Kurz vzniká iba zo zlomkového `OD`; `DO` zostáva pôvodným atribútom, nie druhým zdrojom ceny ani kontrolou. Základom `confirmed_at` je zachytenie konkrétnej natívnej ceny, nie čas mapovania či HTTP exportu.
Šport určuje natívna trieda `CL` alebo explicitné pole `CL`, nie kanál `C1`. Zápis `A @ B` znamená hosťujúci tím pred domácim. Kombinované BetBoost ponuky majú výber s pôvodným `BI` a spoločnou cenou z `CO`; komponenty ostávajú v dôkazoch a samostatných neklasifikovaných riadkoch. Ich samostatná stávkovateľnosť nie je doložená.
Poradie riadkov pri vložení alebo presune zodpovedá rodičovi v natívnom strome; odstránenie `CO` odstráni aj jeho výbery. Nejednoznačné `IT` v jednej téme alebo naprieč témami zneplatní príslušné snímky namiesto náhodnej aplikácie delty.

Význam sa prideľuje iba doloženým presným kombináciám. Pre bežný futbalový trojcestný výsledok sú dôkazom [pravidlá výsledku zápasu](https://help.bet365.com/s/en/sportsrules/soccer/result-event-half-time), natívna identita trhu a explicitné poradie výberov. Neštandardné formáty, virtuálne športy, rozšírené ceny a nepreukázané časti zostávajú neklasifikované. [Hokejové pravidlá](https://help.bet365.com/s/en/sportsrules/ice-hockey) obsahujú výnimky pre konkrétne súťaže; samotná dvojica nepomenovaných stĺpcov nedokazuje výsledok vrátane predĺženia. Presný overený rozsah určuje mapovanie a report odmietnutí, nie názov športu.

LIVE detail v dodaných dátach nemá spoľahlivý čas začiatku. `TU` nie je kickoff; čas sa nevymýšľa. Taký zápas zostáva v kontrakte, ale bridge ho správne odmietne s dôvodom chýbajúceho začiatku.

## Konfigurácia, spustenie, testy

1. Z koreňa projektu spusti receiver:

   ```bash
   venv/bin/python -m surebet.bookmakers.bet365.receiver
   ```

2. V bežnom Chrome otvor `chrome://extensions`, zapni vývojársky režim a načítaj rozbalené `surebet/bookmakers/bet365/chrome_extension`. Voliteľne receiver reštartuj s `--extension-id <ID-vlastného-rozšírenia>`.
3. Ručne otvor verejný Bet365 pohľad. V popupe rozšírenia explicitne zapni zber príslušnej karty; potom ju raz ručne obnov, aby sa zachytil jej vlastný úvodný HTTP aj WS stav. Pri ukončení zber explicitne vypni. Zachytávanie nie je prísľub čerstvých arbitrážnych cien.
4. V scannerovom `.env` pridaj `bet365` k existujúcemu `BOOKMAKERS`, napríklad `BOOKMAKERS=fortuna,bet365`. Na tom istom počítači stačí predvolená adresa; explicitná konfigurácia je `INGEST_REMOTE=bet365=http://127.0.0.1:8771`. Existujúce položky iných adaptérov zachovaj. Reštartuj scanner, nespúšťaj druhý scanner so spoločným PulseScore kľúčom.
5. Receiver a scanner na rozdielnych strojoch prepoj dôveryhodným SSH tunelom; loopback receiver nevystavuj zmenou listen adresy na verejný port. Napríklad `ssh -N -L 8771:127.0.0.1:8771 <používateľ>@<počítač-s-Chrome>` spustené na stroji scanneru sprístupní jeho lokálny port collectorovi.

Offline kontroly:

```bash
venv/bin/python -m surebet.bookmakers.bet365.tests
venv/bin/python -m surebet.ingestion evidence bet365
venv/bin/python -m surebet.tests
venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py bet365
```

## Ladenie

`http://127.0.0.1:8771/status` ukazuje generáciu, kontakt, počty pozorovaných a natívnych zápasov, zneplatnenia a medzery. `/odds/v1/sources` je spoločný export so zdrojovým zdravím a pokrytím. Scanner zapisuje `ingest_status.json`; `venv/bin/python -m surebet.ingestion status` a `venv/bin/python -m surebet.ingestion explain bet365 <natívne-ID>` rozlišujú zber od prijatia trhov do arbitráže.

`unconfirmed_http` je zámerne nepoužiteľná forenzná ponuka. `capture_silence`, `capture_sequence_gap`, `invalid_native_ws`, `socket_closed` a `expired` neznamenajú nulové kurzy na webe, ale nedostatok platného dôkazu v tomto zberači. Po reštarte receivera/rozšírenia alebo strate zberu ručne obnov zachytávanú kartu; nepreberaj starú snímku len pre obnovenie zeleného stavu.

## Známe obmedzenia

Nie je overená živá prevádzka, úplný katalóg športov, automatická enumerácia ani dlhodobá kapacita webu. Použiteľný rozsah je menší než zozbieraná ponuka: nepreukázané významy, chybná dostupnosť a chýbajúca identita/čas zostávajú mimo arbitráže. HTTP nie je čerstvostný fallback. Prirodzené PREMATCH cenové aktualizácie a spoľahlivá obnova zo skutočného nového socketu vyžadujú ďalší záznam z bežného Chrome. Syntetický replay ani localhost mock nie sú dôkazmi kapacity Bet365.

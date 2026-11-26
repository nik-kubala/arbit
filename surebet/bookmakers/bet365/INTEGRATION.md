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

LIVE snímky (`OVInPlay`, `InPlay`) nemajú `MG`, preto sa natívny typ trhu berie z `MA.ID` hlavičky trhu, ktorá deklaruje počet stĺpcov `CN`; hlavička stĺpca (`MA` s číselným ID a bez `CN`, napr. `ID=1;NA=Singapur`) je meno výsledku, nie typ. Riadky výsledkov v LIVE nenesú kódy rolí (`N2`) ani pole obdobia/rozsahu, takže LIVE trhy ostávajú bez sémantiky aj s doloženým typom `1777`/`1778`; dôvod je v `KNOWN_UNMAPPED` a v `COVERAGE.md`.

## Konfigurácia, spustenie, testy

### Vývoj / jeden počítač

1. Z koreňa projektu spusti receiver:

   ```bash
   venv/bin/python -m surebet.bookmakers.bet365.receiver
   ```

2. V bežnom Chrome otvor `chrome://extensions`, zapni vývojársky režim a načítaj rozbalené `surebet/bookmakers/bet365/chrome_extension`. Voliteľne receiver reštartuj s `--extension-id <ID-vlastného-rozšírenia>`.
3. Ručne otvor verejný Bet365 pohľad. V popupe rozšírenia explicitne zapni zber príslušnej karty; potom ju raz ručne obnov, aby sa zachytil jej vlastný úvodný HTTP aj WS stav. Pri ukončení zber explicitne vypni. Zachytávanie nie je prísľub čerstvých arbitrážnych cien.
4. V scannerovom `.env` pridaj `bet365` k existujúcemu `BOOKMAKERS`, napríklad `BOOKMAKERS=fortuna,bet365`. Na tom istom počítači stačí predvolená adresa; **bez** `INGEST_REMOTE=bet365=…` adaptér zámerne zlyhá (`SystemExit`), aby sa omylom nepoužil neoverený localhost receiver. Explicitná konfigurácia je `INGEST_REMOTE=bet365=http://127.0.0.1:8771`. Existujúce položky iných adaptérov zachovaj. Reštartuj scanner, nespúšťaj druhý scanner so spoločným PulseScore kľúčom.
5. Receiver a scanner na rozdielnych strojoch prepoj dôveryhodným SSH tunelom; loopback receiver nevystavuj zmenou listen adresy na verejný port. Napríklad `ssh -N -L 8771:127.0.0.1:8771 <používateľ>@<počítač-s-Chrome>` spustené na stroji scanneru sprístupní jeho lokálny port collectorovi.

### Server (systemd, Xvfb, vlastný profil)

Receiver nepotrebuje PulseScore ani žiadny serverový plán. Na serveri beží ako samostatná jednotka
a `--extension-id` dostáva **vždy** – jednotka ho nevynechá, ani keď je ID prázdne:

```bash
/opt/surebet-server/current/venv/bin/python -m surebet.bookmakers.bet365.receiver \
    --host 127.0.0.1 --port 8771 --extension-id "$BET365_EXT_ID"
```

`BET365_EXT_ID` je povinný vstup: `surebet-release` ho generuje do `/etc/surebet-server/extensions.env`
a jednotka ho načíta cez `EnvironmentFile`. Keď premenná chýba alebo je prázdna, systemd ju nahradí prázdnym
argumentom (`${…}` sa v `ExecStart` nikdy nevynechá) a receiver skončí s
`error: neplatné ID Chrome rozšírenia` skôr, než otvorí port – štart zlyhá (fail closed), príjem sa
neotvorí pre ľubovoľné rozšírenie. Rovnako zlyhá `--extension-id` bez hodnoty
(`error: argument --extension-id: expected one argument`).

`--extension-id` je voliteľný len pri ručnom ladení v `INTEGRATION.md` → „Vývoj / jeden počítač“: bez neho
receiver prijme dávky z hocijakého `chrome-extension://<a-p>{32}` pôvodu a do logu vypíše varovanie
(`Príjem z ľubovoľného Chrome rozšírenia`). Preto ho serverová jednotka nikdy nevynecháva.

- `INGEST_LOCK_DIR=/var/lib/surebet-server/locks` (z `bet365-receiver.env`). Receiver pri štarte volá
  `locks.hold("Bet365", "live")` a `locks.hold("Bet365", "prematch")` – vyrába oba zdroje. Druhá kópia na tom
  istom stroji skončí `SystemExit` s PID držiteľa ešte pred otvorením portu (`flock` na
  `<stávkovka>-<režim>.lock`). Jednotka nemá `RestartPreventExitStatus`, preto opakovaný reštart zastaví až
  `StartLimitBurst=5` / `StartLimitIntervalSec=120`; jadro zámok uvoľní pri páde procesu, takže bežný reštart
  nič neblokuje.
- `SIGTERM`/`SIGINT` ukončí HTTP server korektne (`server.shutdown()`), takže `systemctl stop` nezanechá port.
- Chromium: dedikovaný profil `/var/lib/surebet-server/profiles/bet365`, CDP `127.0.0.1:9222`, beží pod Xvfb
  na `:91` (`surebet-server-browser@bet365.service`, env `browser-bet365.env`). Rozšírenie sa načítava cez
  `--load-extension=/opt/surebet-server/extensions/bet365-zap` (`deploy/bin/surebet-browser`, Debian
  balík `chromium`, spúšťaný priamo cez `/usr/lib/chromium/chromium` bez wrappera `/usr/bin/chromium`, ktorý
  pridáva prázdne `--load-extension=`; ten ešte podporuje `--load-extension`, značkový Chrome 137+ nie).
- **ID rozbaleného rozšírenia** je deterministické: Chromium počíta `sha256(absolútna cesta k adresáru
  rozšírenia)`, prvých 32 hex znakov prevedie na `a`–`p`. Preto musí byť adresár stabilný (nie
  `releases/<rev>/…`). `deploy/bin/surebet-release` ho počíta a zapisuje do
  `/etc/surebet-server/extensions.env` (`BET365_EXT_ID`; receiver ho číta cez `EnvironmentFile`, kým
  `browser-bet365.env` používa priamo cestu `BROWSER_EXTENSION`); ručný výpočet:

  ```bash
  python3 -c "import hashlib,sys; h=hashlib.sha256(sys.argv[1].encode()).hexdigest()[:32]; \
  print(''.join(chr(ord('a')+int(c,16)) for c in h))" /opt/surebet-server/extensions/bet365-zap
  ```

- **Prihlásenie a prístup:** manuálne, cez VNC tunel (`surebetctl vnc bet365 on`, potom
  `ssh -N -L 5901:127.0.0.1:5901 …`). Automat ani receiver sa neprihlasujú, neobchádzajú challenge ani
  neopakujú po 403/429.
- Automat `node main.mjs` (`surebet-server-automat-bet365.service`, `SUREBET_NAME=bet365`,
  `config.json`: `sites:["bet365"]`, `standalone:true`) si plán zostavuje sám (`StandalonePlanner`); serverový
  plán nepotrebuje. Jeho DOM riadky idú do brány `127.0.0.1:8780` len ako **telemetria**
  (`telemetry.bet365_dom`), nikdy sa necenia ani neexportujú do `/odds/v1`. Odmietnutie prístupu z DOM cesty
  (`/__surebet_blocked`) brána uloží trvalo a automat Bet365 ďalej nič nenavštevuje.
- Zdrojom cien je výhradne Zap rozšírenie → receiver `8771` → `/odds/v1`. PulseScore sa v tejto ceste
  nepoužíva: `BOOKMAKERS=bet365` + `INGEST_REMOTE=bet365=http://127.0.0.1:8771` nahradí staré
  `pulsescore:bet365` a `ext:bet365`.
- **Zber sa zapína raz – automatickým režimom rozšírenia.** Rozšírenie pripája `chrome.debugger` ku
  konkrétnej karte (`tabs` v `background.js`). Na serveri operátor raz cez VNC zapne v popupe
  „Automatický režim (server)“ (`chrome.storage.local.auto`), a tým je nastavenie hotové natrvalo – prežije
  reštart prehliadača aj reštart profilu:
  - pri štarte service workera rozšírenie prejde už otvorené karty (`sweep`), potom sa pripája na
    `chrome.tabs.onCreated` aj `onUpdated` (už pri `loading`), takže každá nová alebo recyklovaná karta
    automatu sa začne zbierať sama;
  - pripája sa len na adresy, ktoré prejdú `allowedPage()` (`https://www.bet365.com` a lokálny
    `/bet365-mock`); iné karty necháva na pokoji a nič na nich nerobí (žiadne navigácie, reloady ani
    vlastné požiadavky);
  - **adresa kariet automatu:** `core.mjs` má `ORIGIN` konfigurovateľný cez `SUREBET_BET365_ORIGIN`
    (povolené sú len hosty z `HOSTS`); server nastaví `https://www.bet365.com`, takže karty automatu
    spadnú do `allowedPage()` a zber je autonómny. Bez tejto premennej automat naviguje na
    `www.365365104.com`, ktoré `allowedPage()` neprijme – vtedy treba samostatnú kartu na
    `www.bet365.com` a zber nie je autonómny;
  - **odmietnutie prístupu je trvalé:** po `401/403/429` (HTTP aj WS) alebo po blokácii z DOM cesty sa
    karta odpojí, dôvod sa uloží do `chrome.storage.local.autoBlock` a auto režim sa **znova nepripája** –
    ani na nových kartách, ani po reštarte. Blokáciu zruší len operátor vypnutím a zapnutím auto režimu
    v popupe (popup pritom zobrazí výstrahu);
  - ručné vypnutie zberu v popupe (`toggle`) sa rešpektuje do zatvorenia karty – auto režim ju hneď
    znova nezapne; zoznam je v `chrome.storage.local.off`, takže platí aj po reštarte service workera.
    Nová karta (recyklácia) sa pripojí normálne; prepnutie auto režimu zoznam vyčistí;
  - externé odpojenie debuggera (`chrome.debugger.onDetach`, napr. otvorené DevTools) sa pri tej istej
    adrese znova neskúša, aby nevznikla slučka pripájania; skúsi sa až po zmene adresy. Zlyhanie
    `Network.enable` sa tiež nevyhodnocuje ako blokácia – karta sa odpojí bez trvalého zákazu a ďalšie
    karty auto režim skúša ďalej;
  - vypnutie auto režimu odpojí všetky automaticky zberané karty (ručne zapnuté karty necháva);
  - `chrome.tabs.onRemoved` pošle `stop`, receiver zneplatní ceny a export skončí `usable=false`
    s dôvodom `stop` (fail closed, žiadne staré kurzy). Pri recyklácii karty automatom sa nová karta
    pripojí sama. Ukončený zber zároveň **uvoľní kontext karty** (v `HubSource.views` nezostáva),
    takže recyklácia kariet nespotrebuje limit 32 kontextov; stop sa prejaví v `/status.finished[]`
    a zdroje sa po `EXPORT_GRACE` (30 s) zahodia z `/odds/v1/sources`.
- **Súbeh dvoch debuggerov je potrebné overiť naživo.** Automat pripája svoj CDP klient priamo na
  `127.0.0.1:9222` a rozšírenie používa `chrome.debugger`; to sú dva nezávislé mechanizmy, ale nie je
  zaručené, že prehliadač dovolí oba súčasne na tej istej karte (DevTools a `chrome.debugger` sú vzájomne
  výlučné). Preto sa ponad automatom overuje ručne: `curl 127.0.0.1:9222/json/list`, pripojenie
  `chrome.debugger` a kontrola `views[].state == "connected"` vo `8771/status`. Ak sa pripájanie nedarí
  (`attach` zlyhá), test to nezachytí – je to vec live overenia na serveri.
- **Manuálne zapnutie auto režimu cez VNC** (raz, po prvom nasadení): `surebetctl vnc bet365 on`,
  `ssh -N -L 5901:127.0.0.1:5901 …`, v prehliadači otvoriť `www.bet365.com`, prihlásiť sa, kliknúť na ikonu
  rozšírenia a zaškrtnúť „Automatický režim (server)“. V popupe sa potom karty označujú „(auto)“.
- Zdravie Zap cesty sa overuje cez `curl 127.0.0.1:8771/status` (`views[].state` = `connected`,
  `contact_age`, `pm_fixtures`, `live_fixtures`). `connected` so starým `contact_age` znamená ticho, nie
  čerstvé kurzy.
- Jednotky: `surebet-server-browser@bet365.service`, `surebet-server-automat-bet365.service`,
  `surebet-server-bet365-receiver.service`; spoločný `surebet-server.target`.

Offline kontroly:

```bash
venv/bin/python -m surebet.bookmakers.bet365.tests
venv/bin/python -m surebet.bookmakers.bet365.tests_hub
venv/bin/python -m surebet.bookmakers.bet365.tests_zap
venv/bin/python -m surebet.bookmakers.bet365.tests_cutover
venv/bin/python -m surebet.bookmakers.bet365.tests_receiver
(cd surebet/bookmakers/bet365/chrome_extension && node --test test-auto.mjs)
venv/bin/python -m surebet.ingestion evidence bet365
venv/bin/python -m surebet.tests
venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py bet365 --inspector <worktree-s-Inspectorom>
```

## Ladenie

`http://127.0.0.1:8771/status` ukazuje generáciu, kontakt, počty pozorovaných a natívnych zápasov, zneplatnenia a medzery. Ukončené zbery už v `views[]` nie sú (uvoľnili kontext karty); drží ich `finished[]` s `state` = `stop`/`blocked` a vekom, aby operátor videl, prečo zber skončil. `/odds/v1/sources` je spoločný export so zdrojovým zdravím a pokrytím; uvoľnený zber z neho po `EXPORT_GRACE` (30 s) zmizne (predtým ešte raz pošle `removed` pre všetky zápasy, aby scanner nezachoval staré kurzy). Scanner zapisuje `ingest_status.json`; `venv/bin/python -m surebet.ingestion status` a `venv/bin/python -m surebet.ingestion explain bet365 <natívne-ID>` rozlišujú zber od prijatia trhov do arbitráže.

`unconfirmed_http` je zámerne nepoužiteľná forenzná ponuka. `capture_silence`, `capture_sequence_gap`, `invalid_native_ws`, `socket_closed` a `expired` neznamenajú nulové kurzy na webe, ale nedostatok platného dôkazu v tomto zberači. Vlastné dôvody majú aj `blocked` (odmietnutie prístupu – brána ani automat sa už nepokúšajú), `stop` (zber vypnutý operátorom alebo debugger odpojený) a `waiting_snapshot` (pripojené, prvá snímka ešte neprišla). Zdroj sa vždy exportuje ako `usable=false` s príčinou v `Health.reason`; prázdny a zelený stav neexistuje. Po reštarte receivera/rozšírenia alebo strate zberu ručne obnov zachytávanú kartu; nepreberaj starú snímku len pre obnovenie zeleného stavu.

## Známe obmedzenia

Nie je overená živá prevádzka, úplný katalóg športov, automatická enumerácia ani dlhodobá kapacita webu. Použiteľný rozsah je menší než zozbieraná ponuka: nepreukázané významy, chybná dostupnosť a chýbajúca identita/čas zostávajú mimo arbitráže. HTTP nie je čerstvostný fallback. Prirodzené PREMATCH cenové aktualizácie a spoľahlivá obnova zo skutočného nového socketu vyžadujú ďalší záznam z bežného Chrome. Syntetický replay ani localhost mock nie sú dôkazmi kapacity Bet365. Auto režim rozšírenia je overený len logickým testom s atrapou `chrome` API (`test-auto.mjs`); súbeh `chrome.debugger` s CDP klientom automatu, skutočné Zap rámce a recyklácia kariet automatu vyžadujú live overenie na serveri.

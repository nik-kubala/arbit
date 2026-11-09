# Tipsport.sk LIVE – známe problémy, obmedzenia a nepotvrdené predpoklady

Stav k 9. 11. 2026. Zdroje faktov sú v [tipsport-observations.md](tipsport-observations.md). Keď sa
niečo overí alebo vyvráti, uprav tento súbor a pridaj záznam do observations.

Základný REST zber `/kurzy` s rozšírením 0.2.0 potvrdil používateľ v bežnom Chrome.
Neskorší filtrovaný záznam potvrdil aj florbalovú a ešportovú schému vrátane prázdnych buniek;
oprava parsera je overená replayom týchto odpovedí. Nepotvrdzuje to priebežné aktualizácie
ani úplnosť nenačítaných stránok. Rozsah dôkazu je v zisteniach 32–34 v observations.

## Rozsah overenia na reálnej stránke

| Funkcia | Stav overenia |
|---|---|
| Sieťový výpadok WebSocketu (Wi-Fi, DevTools Offline) | len E2E proti napodobenine; na Tipsporte netestované (vypnutie Wi-Fi by prerušilo aj reláciu agenta) |
| Auto-resync (automatické obnovenie karty) | len E2E proti napodobenine; na Tipsporte predvolene vypnutý a nezapnutý |
| SPA navigácia, klientské odhlásenie namespace, binárne live udalosti | lokálne E2E; s 0.1.2 sú na reálnej stránke overené snapshoty a LE/LMEG, nie tieto konkrétne protokolové vetvy |
| Neočakávaný reštart service workera počas CONNECTED | netestované; manuálne obnovenie rozšírenia a nová inštancia 0.1.2 sú pozorované, receiver vyžiadal snapshot |
| Skutočný LIVE surebet TipsportSK × iná stávkovka | nepozorovaný; provider a filtrovanie sú overené testami a smoke testom |
| Trhy okrem hlavného „Zápas“ | parser ich zachová; do scannera idú len potvrdené winner mapovania, nie neoverené totals |
| Skutočná florbalová ponuka `/kurzy/florbal-14` | záznam aj zhoda prijatých výberov overené: 8 zápasov / 16 trhov / 40 výberov; všeobecná úplnosť a aktualizácie neoverené |
| Ešportová ponuka a súťaž | HTTP 200 odpovede zachytené; parser zachová skutočné cenové bunky v replayi; používateľ následne s 0.2.1 potvrdil fungovanie športových kariet, nie globálnu úplnosť či kontinuitu |
| Detailové podstránky s `/co-sa-tipuje` | nový reálny záznam MOUZ – G2 Esports potvrdil 0.2.1 a dve detailové HTTP 200 odpovede: 16 tabuliek / 45 eventov / 116 kurzov; pôvodný florbalový detail v staršom zázname chýba |
| Varianty kombinovaných detailových trhov | v MOUZ detaile boli všetky prijaté, ale panel ich radil podľa `eventId` medzi nesúvisiace trhy; opravené zoskupenie overené v Chrome pre všetkých 16 tabuliek aj filter trhu; nejde o potvrdenú kontinuitu |
| Merací režim kapacity 0.3.0, UO/LM filtre, odmietnutý WS, monitor a report | offline fixtures a localhost Chrome E2E; skutočná kapacita, kontinuita vedľajších trhov a T1–T4 na Tipsporte zatiaľ nezmerané |
| Automatický LIVE experiment 0.4.1 | localhost regresie aj reálny archív Hoffenheim – Schalke: prehľad bez MID/ODDS, 210 číselných detail-only zmien a nulové UO, výsledok NO_SUBSCRIPTION; nie univerzálny záver pre ostatné kanály alebo športy (zistenie 45) |
| Ručný LIVE LMJPID 0.4.2 | reálny Tjen – Linette: natívnych 12 LM verzií 94–105 v otvorenom detaile vytvorilo celý kontrolný stav; po zatvorení detailu tenisový prehľad bez cieľového LMJPID/MID, NO_SUBSCRIPTION; nie univerzálny záver pre iné stránky (zistenie 47) |
| PRE-MATCH športový MID/ODDS | reálny Reco – Carboni: namespace ACK aj JOIN_ROOM ODDS doložené, 140 cien a ich dostupnosť bez zmeny, 0 športových UO; AMBIGUOUS_NO_CHANGES, nie potvrdenie pokrytia detail-only trhov (zistenie 47) |

## Obmedzenia

- **Treba otvorenú live časť Tipsportu.** Na úvodnej stránke stránka LE/LMEG neodoberá. Karta musí ostať
  otvorená a lišta „ladí tento prehliadač“ nezrušená (zrušenie vypne sledovanie, zapne sa v popupe).
- **Prvé načítanie môže uniknúť.** Ak sa rozšírenie pripojí ku karte až po REST požiadavkách, chýba
  snapshot a stav je STALE, kým sa karta neobnoví (F5, tlačidlo v popupe alebo auto-resync).
- **Obnova vždy potrebuje snapshot zo stránky.** Po reštarte receivera alebo rozšírenia, pri stratenom
  `seq` a pri medzere vo verziách treba nové načítanie stránky. Rozšírenie samo nič nesťahuje.
- **Auto-resync obnoví kartu**, a to môže prerušiť rozpracovaný tiket na tej istej karte. Na sledovanie
  používaj samostatnú kartu, alebo nechaj auto-resync vypnutý (predvolené).
- **Súbežne sa sledujú viaceré karty.** LIVE a predzápasové prehľady sa pripájajú automaticky;
  detail `/kurzy/zapas/…` vyžaduje explicitný výber. Každá karta má vlastné seq, generáciu
  navigácie a stav; pridanie detailu neodpojí ostatné. Prvé načítanie pred výberom treba obnoviť.
- **Na detailových podstránkach treba rozšírenie 0.2.1.** Pôvodná koncová URL podmienka
  nerozpoznala `/kurzy/zapas/<názov>/<id>/co-sa-tipuje` a zahadzovala detailové odpovede.
  Výber sa zachová pri podstránke toho istého zápasu, nie pri prechode na iný zápas.
  Nová generácia však nepreberá staré kurzy; pri opätovnom použití dát stránky treba manuálny reload.
- **Adresa karty neurčuje šport ani REST zdroj kurzu.** TOP môže obsahovať iné športy
  než otvorená športová stránka. Prehľad oddeľuje TOP od natívnej ponuky a detailu,
  zobrazuje pôvod každého trhu a filtruje šport podľa prijatých dát. Samotný spoločný
  počet zápasov nepreukazuje načítanie vybraného športu ani celej ponuky.
- **Stav LIVE nie je stav celého receivera.** Hlavný `status` v `/status` a začiatok
  terminálového logu patria LIVE. Samotné `/kurzy` môže správne poskytovať
  `prematch.status: SNAPSHOT_ONLY`, aj keď LIVE hlási DISCONNECTED. Popup pri
  nesledovanom LIVE zobrazuje „nesleduje sa“ a kontakt rozšírenia uvádza samostatne.
- **PRE-MATCH je iba REST SNAPSHOT_ONLY.** Nový záznam hádzanej potvrdil schému ponuky športu,
  súťaží a detailu, nie však predzápasové kurzové aktualizácie, fázu ani všeobecnú úplnosť trhov.
  Snímky sa zobrazujú na `/prematch`, vždy majú `usable: false` a nepoužívajú sa na arbitráž.
  Katalóg obsahuje objavené kategórie, nie dôkaz načítania ich kompletnej ponuky.
  Potvrdené schémy a zostávajúce neistoty opisuje
  [tipsport-prematch-discovery.md](tipsport-prematch-discovery.md).
- **Receiver počúva len na 127.0.0.1.** Scanner na Linux serveri sa k nemu nedostane. LIVE Tipsport SK
  funguje len so scannerom na tom istom Macu (`preset mac`). Bezpečný prenos na server (napr. SSH
  tunel) nie je implementovaný.
- **Po (opätovnom) pripojení je stav STALE**, kým LE aj LMEG nedostanú nadväzujúcu verziu. V tichom
  období (málo zmien) to môže trvať dlhšie.
- **Mapovanie trhov pre scanner je zámerne úzke** (`h2h`, `h2h_regtime`).
  Totals, handicapy, polčasy, sety, gamy a ďalšie trhy sa nemapujú bez potvrdených pravidiel.
- **LM/LSCBE/JOIN_ROOM nie sú vstup scannera.** Meranie môže počítať ich názvy a žiadosti,
  obsahy iba UO/LM vybraných ID a ich natívne LM REST snímky. Nie je to nový obchodný feed.
  `LEDC` sa ignoruje. JSON Patch `test` a nová operácia v LIVE parseri stav zneplatnia.
- **Binárne Socket.IO udalosti** sa nedekódujú. Relevantná live binárna hlavička vyvolá sanitizovanú
  chybu a STALE; jej payload ani prílohy sa neposielajú. Viac argumentov LE/LMEG odmietne parser.
- **Fronta rozšírenia** drží max. 3000 neodoslaných správ. Pri dlhšie nedostupnom receiveri sa najstaršie
  zahodia, receiver uvidí medzeru v `seq` a vyžiada snapshot.
- **Meranie nepreukazuje úplné pokrytie servera.** Rozpoznaná LM snímka pokrýva iba svoje bunky.
  Samotný JOIN_ROOM, otvorený socket, skórová udalosť ani ping nepotvrdzujú všetky kurzové zmeny.
  Bez kontrolnej snímky je drift neznámy; aj kontrola môže prehliadnuť zmenu a návrat medzi snímkami.
  Merací dekóder prijíma pozorovaný natívny `LM {patch, version}` a oddelené LM REST baseline/kontroly.
  Nie je to vstup scannera ani dôkaz všetkých trhov, športov alebo budúcej kontinuity.
  Neznámy websocketový tvar zostane v dôkazoch ako `UNKNOWN`, bez vymyslených cien.
- **Metriky majú rozsah.** Počty zápasov a vek dát v monitore sú z vybranej LIVE vetvy,
  predzápasové namespaces sa merajú nezávisle. Zdrojové počty sa pri zániku karty/reštarte môžu znížiť.
  RAM/CPU z `ps` sú agregát Chrome a procesu receivera, nie samostatný profil rozšírenia.
  Ukážkový mock report preto nie je benchmark produkcie ani číselný limit Tipsportu.
- **T1–T4 zostávajú pasívne.** Auto-resync vypni; pri 403/429, odmietnutom WS alebo degradácii
  test pozastav a ulož okolnosti. Žiadne priame požiadavky ani rotátor.
  [Postup T1–T4](tipsport-capacity-test.md). Výslovne spustený automat 0.3.2 je výnimka iba
  pre jeden odkaz a vlastné natívne karty; nie automatické prechádzanie ponuky.
- **PRE-MATCH športová karta zatiaľ nemá dokázané všetky detailné aktualizácie.**
  Experiment od 0.3.1 (automat od 0.3.2, oprava dôkazov 0.3.3) zachytáva celé natívne detaily a porovnáva ich s UO iba z konkrétnej
  športovej karty po fyzickom zatvorení detailu. Iné zdroje a správy po konci intervalu
  sú vylúčené. Nula zmien je nejednoznačná, nie dôkaz úplnosti.
  Medzera medzi ukončením a kontrolným REST môže pridať cenový pohyb: nesúlad sám
  nedatuje stratu odberu. Reálny výsledok zostáva otvorený; socket retention ani rotátor
  nie sú implementované. [Postup a hranice dôkazu](tipsport-prematch-sport-experiment.md).
- **LIVE nie je dôkaz PRE-MATCH.** Automat 0.4.1 prijme LIVE odkaz a meria vlastný LIVE prehľad.
  Potrebuje zápas už začatý, prítomný v jeho vlastných LE/LMEG dátach a neskončený do konca merania.
  Pri skončení sa zastaví bez náhrady. Úplná LM REST snímka je nutná; websocketové LM ani skóre
  nie sú dôkazom MID/UO pre detail-only trhy. Žiadne socket retention, ďalšie zápasy ani priame REST.
  [Postup LIVE](tipsport-capacity-test.md). Prvý reálny výsledok (zistenie 45) je negatívny pre
  MID/UO prehľadu jedného zápasu; všeobecná úplnosť ostatných kanálov zostáva otvorená.
  Otvorené LIVE detaily v tomto archíve pripájali `LMJPID…`/`F_MATCH…`, nie MID/ODDS.
- **Úvodná zmena LIVE cesty nie je hotová snímka.** Pri prechode `/live` na športovú URL sa
  generácia zmení a rozčítané REST odpovede sa musia zahodiť. V 0.4.0 automat ďalej čakal na
  pôvodnú identitu; mohol mať LE zápasy, ale žiadne LMEG kurzy. 0.4.1 pred registráciou raz
  nahradí prípravný prehľad čistou kartou na pozorovanej URL. Bez jej vlastných celých LE/LMEG
  sa meranie nespustí; ďalšiu zmenu ani 403/429 neopakuje. Reálna príčina chýbajúcej konkrétnej
  REST odpovede nie je spätne doložená HAR, mechanizmus straty a oprava sú reprodukované lokálne.
- **Prázdny tok UO sám neznamená chýbajúci odber.** Report 0.3.3 rozlišuje prijatý MID connect,
  odoslanú ODDS žiadosť a prijaté UO po konkrétnych socketoch. Bez doloženého zberu celej
  navigácie, handshake a bezstratového merania zostáva neprítomnosť metadát `UNKNOWN`,
  nie `NO_SUBSCRIPTION`. Počiatočné connect/JOIN sa počas tichého okna nemusia opakovať.
- **Dostupnosť nie je odvodená z ceny.** Detailové `active`, chýbajúci kurz, zmiznutie a nová bunka
  sa porovnávajú osobitne. Syntetická UO ukážka s `active` nie je dôkazom reálnej schémy takých
  aktualizácií na Tipsporte; nepozorovaný príznak sa nedopĺňa odhadom.
- **Zdieľaj súbor, nie localhost URL.** Nový `report.json` obsahuje aj pôvodné sanitizované dôkazy
  a dá sa nezávisle vyhodnotiť bez bežiaceho receivera. Starému JSONu chýbajúce dáta spätne
  nepribudnú. Dočasné artefakty si na archív stiahni.
- **Automat potrebuje Chrome aj receiver bez prerušenia.** Popup môže byť zatvorený, ale
  uspatie, reštart, zánik zdroja alebo strata merania nie sú podporované pokračovanie testu.
  PRE-MATCH zápas musí byť aj v zachytenej TOP/offer ponuke športovej karty; LIVE v dátach vlastného
  hlavného prehľadu s explicitným `not_started:false` a bez konca. Inak automat skončí už počas prípravy,
  bez baseline, intervalu či kontrolného detailu. Príprava/kontrola má časový limit; URL ani ceny
  nedopĺňajú odhadom. Načítanie stránok je navyše k 15 minútam. Súbory ostanú v dočasnom adresári;
  ich localhost prehliadač je viazaný na beh receivera. Na archív ich treba uložiť.

## Nepotvrdené predpoklady (hypotézy)

- **Aktuálnosť bez zmien:** ak spojenie žije (ping každých 25 s) a nepríde patch, kurzy sa nezmenili.
  Predpokladá sa, že server posiela každú zmenu odoberaného zoznamu. Overené je len to, že verzie idú súvisle.
- **Význam `target_closed` na tej istej karte** (pravdepodobne výmena procesu pri načítaní stránky).
- **`LEDC`** je signál na obnovu zoznamu a katalógu. Pozorované je len časovanie.
- **Reset verzií** (napr. reštart servera Tipsportu) nebol pozorovaný. Staršie verzie sa ignorujú ako
  `outdated`. Pokles verzií sa automaticky neinterpretuje ako nový epoch; po reálnom potvrdení resetu
  treba reštartovať receiver a získať nové snapshoty. Po reconnecte dovtedy ostáva STALE.
- **Futbal `ASIAN_TOTAL_WHOLE_MATCH_GOALS` = 90 min** je pre tento endpoint nepotvrdené.
  Pri pohárových zápasoch s predĺžením hrozí rozdiel, preto bolo mapovanie totals do scannera odstránené.
- **`WINNER_3W_2W_2W_3U` s remízou = riadny čas** (remíza existuje len v riadnom čase). Dvojcestný
  variant pri hokeji a basketbale sa nemapuje, lebo nie je jasné, či zahŕňa predĺženie.
- **`dateClosed`** sa pri live rovná začiatku zápasu, nepoužíva sa. **`oddChange.id`** má neznámy význam.
  **`expectedOppCount`** v katalógu nesedí s počtom buniek. Zhoda `id` skupiny katalógu so `superSportId` je len pozorovaná.
- **Prípona namespace `Isk`** má neznámy význam. Smeruje sa podľa názvu udalosti.

## Prevádzkové a právne riziká

- **Obchodné podmienky Tipsportu** (VOP) k automatizovanému spracovaniu údajov sa nepodarilo overiť.
  `robots.txt` nezakazuje `/rest/` ani `/live`, to však nie je súhlas. Riešenie len číta dáta, ktoré
  stránka posiela do prehliadača používateľa. Nerobí vlastné požiadavky, neobchádza ochranu a
  neautomatizuje prihlásenie ani stávky. Používanie na arbitráž môže viesť k obmedzeniu účtu.
- **Oprávnený zdroj:** ak Tipsport ponúka oficiálne API alebo dátový feed (partnerský alebo licencovaný),
  dá sa napojiť cez to isté rozhranie `TipsportFeedSource`. Dodá REST snapshoty a udalosti LE/LMEG,
  prípadne ekvivalentné dáta mapované na `SnapshotMessage`/`FeedMessage`. Zvyšok (verzie, stav, scanner)
  ostane bez zmeny.
- **Záznamy `--record`** obsahujú len filtrované dáta ponuky. Pred zdieľaním ich skontroluj a ukladaj mimo repozitára.

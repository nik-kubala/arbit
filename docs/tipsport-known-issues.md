# Tipsport.sk LIVE – známe problémy, obmedzenia a nepotvrdené predpoklady

Stav k 5. 11. 2026. Zdroje faktov sú v [tipsport-observations.md](tipsport-observations.md). Keď sa
niečo overí alebo vyvráti, uprav tento súbor a pridaj záznam do observations.

## Neoverené na reálnej stránke

| Funkcia | Stav overenia |
|---|---|
| Sieťový výpadok WebSocketu (Wi-Fi, DevTools Offline) | len E2E proti napodobenine; na Tipsporte netestované (vypnutie Wi-Fi by prerušilo aj reláciu agenta) |
| Auto-resync (automatické obnovenie karty) | len E2E proti napodobenine; na Tipsporte predvolene vypnutý a nezapnutý |
| SPA navigácia, klientské odhlásenie namespace, binárne live udalosti | lokálne E2E; s 0.1.2 sú na reálnej stránke overené snapshoty a LE/LMEG, nie tieto konkrétne protokolové vetvy |
| Neočakávaný reštart service workera počas CONNECTED | netestované; manuálne obnovenie rozšírenia a nová inštancia 0.1.2 sú pozorované, receiver vyžiadal snapshot |
| Skutočný LIVE surebet TipsportSK × iná stávkovka | nepozorovaný; provider a filtrovanie sú overené testami a smoke testom |
| Trhy okrem hlavného „Zápas“ | parser ich zachová; do scannera idú len potvrdené winner mapovania, nie neoverené totals |

## Obmedzenia

- **Treba otvorenú live časť Tipsportu.** Na úvodnej stránke stránka LE/LMEG neodoberá. Karta musí ostať
  otvorená a lišta „ladí tento prehliadač“ nezrušená (zrušenie vypne sledovanie, zapne sa v popupe).
- **Prvé načítanie môže uniknúť.** Ak sa rozšírenie pripojí ku karte až po REST požiadavkách, chýba
  snapshot a stav je STALE, kým sa karta neobnoví (F5, tlačidlo v popupe alebo auto-resync).
- **Obnova vždy potrebuje snapshot zo stránky.** Po reštarte receivera alebo rozšírenia, pri stratenom
  `seq` a pri medzere vo verziách treba nové načítanie stránky. Rozšírenie samo nič nesťahuje.
- **Auto-resync obnoví kartu**, a to môže prerušiť rozpracovaný tiket na tej istej karte. Na sledovanie
  používaj samostatnú kartu, alebo nechaj auto-resync vypnutý (predvolené).
- **Sleduje sa len jedna karta** (aktívna alebo prvá). Inú vyberie tlačidlo „Sledovať aktívnu kartu“.
- **Receiver počúva len na 127.0.0.1.** Scanner na Linux serveri sa k nemu nedostane. LIVE Tipsport SK
  funguje len so scannerom na tom istom Macu (`preset mac`). Bezpečný prenos na server (napr. SSH
  tunel) nie je implementovaný.
- **Po (opätovnom) pripojení je stav STALE**, kým LE aj LMEG nedostanú nadväzujúcu verziu. V tichom
  období (málo zmien) to môže trvať dlhšie.
- **Mapovanie trhov pre scanner je zámerne úzke** (`h2h`, `h2h_regtime`).
  Totals, handicapy, polčasy, sety, gamy a ďalšie trhy sa nemapujú bez potvrdených pravidiel.
- **Nepodporované:** udalosti `LM` (detail zápasu, `/rest/offer/v3/live/matches/{id}/patches`), `LSCBE`,
  `JOIN_ROOM`. `LEDC` sa ignoruje. JSON Patch `test` a akákoľvek nová operácia stav zneplatní (bezpečne).
- **Binárne Socket.IO udalosti** sa nedekódujú. Relevantná live binárna hlavička vyvolá sanitizovanú
  chybu a STALE; jej payload ani prílohy sa neposielajú. Viac argumentov LE/LMEG odmietne parser.
- **Fronta rozšírenia** drží max. 3000 neodoslaných správ. Pri dlhšie nedostupnom receiveri sa najstaršie
  zahodia, receiver uvidí medzeru v `seq` a vyžiada snapshot.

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

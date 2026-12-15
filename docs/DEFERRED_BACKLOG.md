# Odložené úlohy PREMATCH

R6 uzavreté 14. 12. 2026 na `release/proxmox2-r6-20261214` (`aab943ca08a13e397d63be1ad3fbba9d5967f6e3`). Čísla sú historické merania, nie aktuálny stav. Tento zoznam nie je súhlas s nasadením.

Ďalšie položky dopĺňaj ako **ID · oblasť · názov — stav**, potom dôkaz a dôvod odkladu, ďalší krok a zdroj. `HOLD` = neaktivovať bez vyriešenia prekážky. `OVERIŤ` = chýba meranie. `NÁPAD` = nevyskúšané.

Lokálne dôkazy sú mimo Gitu v `/Users/nkubala/Projekty/surebet-scanner-evidence/`. Skratky priečinkov: `R2/` = `r2-1213-1804/`, `R3/` = `r3-1213-1929/`, `R4/` = `r4-1213-2149/`, `R5/` = `r5-1213-2259/`, `R6/` = `r6-1214-0015/`, `R7/` = `r7-1214-1030/`. Staršie patche sú podklady, nie vydania pripravené na nasadenie.

## Výkon a pamäť

### I01 · Inspector · Dlhé pauzy GC — HOLD
R6G: GC 24,82 % vzoriek s držaným GIL, 7 sérií nad 500 ms za 90 s, max. 1 192 ms. R6M znížil počet sledovaných objektov z 1 283 745 na 697 023, ale porušil zdieľanie metadát pri kopírovaní. V teplom replayi ostalo 11 plných GC.

**Ďalej:** až v samostatnom kole vyskúšať offline natívne nemenné bloky mimo Python GC. Overiť `min_multiple`, kópie, cykly, všetky hranice TTL a zhodu histórie, identity a arbitráží. Merať aj RSS a pauzy, nie iba počet objektov. Oddelenie výpočtu do procesu je samostatný nevyskúšaný variant s nákladmi na RAM a prenos. Bez zmeny prahov GC. `R6/resources-g-live.json`, `R6/scalar-M-hold.json`.

### I02 · Inspector / Scanner · Opätovné použitie projekcie v bridge.py — OVERIŤ
V R6B malo všetkých 255 nových projekcií z 822 kľúčov odmietnutie `no_offered_selection`. **Inspector už od R6C** obmedzuje platnosť projekcie cez `_Export.until` aj podľa odmietnutých trhov. Scanner zostal na R6B; neprenášať celý súbor naslepo.

**Ďalej:** zmerať zvyšné prepočty v oboch čítačoch. Na presnej verzii Scannera porovnať ohraničené použitie projekcie pre `no_offered_selection` aj `combo_only`; pri rovnosti TTL pôvodný dôvod, až potom `stale`. Skontrolovať revalidáciu aj staré snímky. `R6/resources-b.md`, `R6/resources-c.md`, `R6/slot-G2.json`.

### G01 · Gateway · Rast RSS a CPU — NASADENÉ R7, dlhodobý trend OVERIŤ
Pred reštartom 5 028 MiB RSS, z toho 3 398 MiB voľných v 47 arénach glibc. Osem základov vektorov nie je neobmedzená história epoch. R7 `4ee9eac2dc97` obmedzuje iba Gateway na dve arény a skracuje výpočet stavu pod zámkom. Replay zachoval export aj 7 309 záznamov. CPU výpočtu prehľadu 16 → 10 ms nie je CPU celej služby.

**Ďalej:** pri dlhom behu nech vlastník porovná trend RSS, `MemAvailable`, p95, GC a zaťaženie pri podobnom inventári. Po reštarte sa detail Tipsportu dopĺňa postupne, stav `healthy` sám neznamená úplný návrat. Ďalšie zmeny dekódovania a GC nie sú schválené. `R7/resources.md`, `R7/resources-gates.json`.

## Čerstvosť overených trhov

### P2-01 · Niké / Stake · Priorita prekrytia — HOLD
Offline R7: Niké pri 9,543/s zlepšilo p95 overených 98,10 → 93,47 s, ale celá ponuka 190,85 → 203,61 s. Pri 5/s overené 196,87 → 259,19 s. Stake pri 2 117 slotoch zlepšil overené 73,33 → 61,41 s za cenu 9 → 159 prekročení TTL mimo overenej kohorty. Ani jeden patch nie je súčasťou R7. GraphQL batching zostáva vypnutý.

**Ďalej:** Niké oddeliť `incDue` od ochrany hranice 270 s, otestovať neúplné odpovede a udržať prioritu `active_arb`. Stake najskôr zmerať úplnosť stránok a latenciu. Podmienka zostáva nulový nárast expirácií nad 300 s aj pri zníženej rýchlosti. `R7/nike.md`, `R7/stake.md`.

### T01 · Tipsport · Vedľajšie trhy a TTL — HOLD
Za 313 s vypadlo na TTL 450/2 611 výberov: `1h_dc` 111, `2h_dc` 102, `2h_h2h` 102, `dc` 135. Hlavný `h2h` nestratil nič. Obnovilo sa 36/36 verified výberov, iba 6 bolo na konci do 30 s. R4b meralo interval požiadaviek, nie vek cien.

**Ďalej:** porovnať pomer prehľadov a detailov na reálnom pláne vrátane chýbajúcich športov. Počítať aj vypadnuté kľúče, nie iba p95 preživších. `R6/tipsport-post.md`, `R4/tipsport.md`, `R4/tipsport.patch`.

### T02 · Tipsport · REST + Socket.IO — OVERIŤ
Archív ukázal 215/215 zhodných zmien, ale len päť rámcov jedného zápasu. Čakanie na REST nie je dôkaz náskoku ani úplnosti push dát.

**Ďalej:** porovnať presné ID a časy na viacerých zápasoch vrátane suspendovania, odstránenia a obnovy spojenia. Zmerať, koľko zmien príde pred REST; pri medzere vyžadovať úplnú synchronizáciu. `R3/tipsport.md`.

### T03 · Tipsport / identita · Tri neoverené skupiny — OVERIŤ
Z piatich skupín prešli dve. `8290483`, `8290484`, `8388738` zostali diagnostické. Prekážky: ďalšie referencie Stake a rozdelenie do starších skupín. Nejde o chybu importu 69 rozhodnutí a 149 väzieb.

**Ďalej:** pre každý zápas porovnať celú skupinu, identifikátory, orientáciu a výkop s nezávislým zdrojom. Konflikty vrátiť do Review Queue; neopakovať import, nevytvárať globálne aliasy ani neobnovovať expirované dôkazy. `R6/tipsport-post.md`, `R6/tipsport-proof.json`, `R6/fx-local.json`.

## Staršie experimenty a nápady

### S01 · Stake · Ohraničené dávky GraphQL — HOLD
Oracle R2: (1) pomalé dávky môžu opakovane zabrzdiť celý zdroj, (2) nové discovery môže zneplatniť pripravenú dávku, (3) `useful` ráta aj neklasifikované trhy. Váženie iba klasifikovaných v modeli zhoršilo p95 a zvýšilo počet POST zo 133 na 268.

**Ďalej:** porovnať samostatné požiadavky s dvojicami FULL. Otestovať latenciu a pauzy, výmenu člena počas letu, čiastočné odpovede a výnos pre verified aj pozadie. Nezapínať bez vyriešenia všetkých troch rizík a nového Oracle aj nezávislého review. `R2/stake-oracle.md`, `R2/stake.md`.

### F01 · Fortuna · Overenie STOMP push — OVERIŤ
Štyri spojenia s HTTP 101 a témy v klientovi, ale žiadna prijatá trhová delta. Globálne správy o zápasoch nepotvrdzujú ceny.

**Ďalej:** v podporovanej PREMATCH relácii porovnať zmeny konkrétneho trhu s REST vrátane DELETE, verzií a obnovy po výpadku. Bez dôkazu úplnosti ponechať REST. `R2/fortuna.md`.

### TP01 · Tipos · Rozpor poskytovateľa 229/230 — OVERIŤ
Zápas `3042148`: stránka opakovane vrátila 229 unikátnych ID pri deklarovaných 230. Nie je dokázané, že aj Ext vrátil 229 alebo že trh `440302047` zanikol. HTTP úspech opravu nepotvrdzuje.

**Ďalej:** pri ďalšom výskyte spojiť `last_repair` s rovnakým zápasom a časom stránky. Porovnať počty a množiny ID bulk/Ext, duplicity, chýbajúce ID a dôvod odmietnutia. Nedopĺňať chýbajúcu cenu starým kurzom. `R5/tipos.md`, `R5/tipos2.md`, `R5/tipos2.patch`.

### SY01 · SYNOTtip · Zlučovanie zoznamov Top150 — HOLD
Model znížil počet zoznamov z 33 na 30, ale podiel verified do 30 s klesol zo 17,04 % na 16,95 %. Menej volaní samo osebe nestačí.

**Ďalej:** pri zmene ponuky porovnať úplnosť stránok a vek na rovnakom inventári pri nezmenenom rozpočte. `R2/synottip.md`.

### M01 · MonacoBet · Hlavičky zmien ako podnet na detail — NÁPAD
Klient pozná PREMATCH hlavičky `matchId/tmstmp`, nie potvrdenie ceny. Skúšaná cesta SSE vrátila HTML namiesto streamu. LIVE kanál nie je náhrada.

**Ďalej:** najprv doložiť podporovaný PREMATCH endpoint. Až potom offline porovnať radenie detailov podľa signálu s bežnou rotáciou pri rovnakom rozpočte. Samotná hlavička nesmie obnoviť TTL. `R2/monacobet.md`.

## Lokálna obsluha a upozornenia

### B01 · Ručná kontrola a BetTracker — HOTOVO R7, prihlásené relácie OVERIŤ
Izolovaný trvalý profil Google Chrome, HUD a prenos do formulára bez zápisu prešli lokálne. Na verejných stránkach Stake a Tipsport dokument HTTP 200, ale následné požiadavky 403. Bez obchádzania; prístup v účte musí overiť vlastník podporovaným spôsobom. Pre MonacoBet chýba doložená trasa a identita tiketu; len ručné hľadanie. `R7/mac-tests.json`.

### N01 · Telegram PREMATCH — doručenie potvrdené vlastníkom
Ručné upozornenia fungujú. Deduplikácia v procese trvá 60 minút. Výnimka vyžaduje nové potvrdenie každej nohy po poslednej úspešnej správe, platný vklad a rast prepočítanej ROI aspoň o 3 percentuálne body. Anonymné počítadlá nie sú potvrdením doručenia konkrétnej karty. R12: neúspešný pokus nie je „overené“, pri presnej zmene pečiatky sa čerstvý dôkaz nestratí. Staré záznamy nemeníme.

### B02 · Dva profily a lokálna proxy — HOTOVO R9, súkromné nastavenie vlastníkom
Dve okná s HUD a studený štart Chrome overené s lokálnou autentifikačnou proxy bez finančných zápisov. Po nastavení súkromného `proxy.json` vypnúť FoxyProxy. Platí obmedzenie B01. `r9-1214-1240/proxy6-gate.json`.

### V01 · Pravidlá vyhodnotenia — dve úrovne R12, celková garancia HOLD
Zo 316 epizód R9 má 143 doloženú zhodu pri dohraní. V 128 z nich sa líši odklad, v 15 ho nevieme porovnať. Ani jedna nemá plnú garanciu. Ďalej doložiť osobitné pravidlá pre prerušenie, vlastné góly pri tímových súčtoch TIPOS, ázijský vs. bežný handicap a remízu bez predĺženia. Hodnotenia z `arb_feedback.sqlite3` sú podklad na kontrolu, nie zmeny pravidiel. `r12-1215-0750/settlement.md`.

### TP02 · Tipos · Stav po vypnutí — OVERIŤ
Priorita revalidácie nasadená. Po `stop()` môže adaptér v pamäti hlásiť ACCESS-STOP namiesto STOPPED. Nezapisuje zákaz na disk. Pred použitím stavu po ukončení pracovníkov oddeliť príznak zatvárania. `r9-1214-1240/tipos-reval.md`.

## R10 · 14. 12. 2026 · kontrola po nasadení

- **Niké a Stake — overiť pri ďalšom prirodzenom výpadku.** Gateway skracuje čakanie plánu za radom uploadov. Nezvyšovať lehoty platnosti plánu. Párovať BrokenPipe, odvolanie generácie, prvý nový export a nuly v Scanneri. Niké čaká na potvrdenie konkrétneho detailu po prijatí bránou. Neúplný priechod nesmie hromadne vymazať udalosti. Úplná absencia pozastaví export, ďalšie overenie nesmie predĺžiť čas starej ceny. Kontrola pôvodného Saratova po nasadení nebola možná.
- **SYNOTtip — upravené v R11.** Po dvoch päťminútových pauzách R10 nastalo 167 núl. Jediný regulátor teraz porovnáva čas futbalových strán, ostatných zoznamov a detailov s vlastnou referenciou. Pri chýbajúcej triede ostáva spoločný prah. Brzdy pri spomalení, obmedzení a chybách ostávajú. R11: 379 meraní za 901 s, `healthy_recovery` 0,437 → 0,503 pož./s, 0 núl z 383 načítaní. Neznamená to trvalé zrýchlenie. **OVERIŤ:** trieda s menej než 20 meraniami za okno sa nepreučí ani na minime. Pri opakovanej brzde porovnať podiel a p95 jednotlivých tried. `r11-1214-1935/synottip.md`, `r11-1214-1935/after-946.json`.
- **Tipos — C4.** Spoločný dopyt iba pred odoslaním, dôkaz musí sedieť pre každý výber. Na inom basketbalovom zápase prešli štyri súbežné overenia polčasu a štvrtiny. Sledovať obsadenosť a dôvody odmietnutia, nie rozširovať pravidlá vyhodnotenia.
- **Scanner — nové epizódy.** `revalidation.post_refresh_legs` je posledné meranie s časom, nie záruka trvania ceny. Neziskovosť uzavrie epizódu až po úplnom prepočte. Timeout a starý dôkaz ponechajú kandidáta čakajúceho, kým nezmizne. `scan_combination_absent` bez dôkazu o konkrétnej príčine. Staré karty sa nemenia.
- **Inspector — otvorené.** Údržba je pred odberom vstupu. Prvý studený prepočet po reštarte dosiahol 16,575 s do kontroly, z toho výpočet 12,031 s. Sledovať pomalé `Arb seq=` v journale; v ďalšom kole rozdeliť výpočet a export od GC. Z historickej dvojice časov 16:41 sa nedajú spätne určiť jednotlivé podiely.

## R12 · 15. 12. 2026 · po nasadení

- **Gateway / Automat.** Súbežné požiadavky o plán zdieľajú výpočet a pôvodný čas. Po výmene generácie sa starý plán nepoužije. Výpadok plánu po úspešnom zbere Tipsportu bez aktívnej brzdy sa nepočíta ako zlyhanie štartu. Pri návrate núl Niké/Stake rozlíšiť oneskorenie `ingest-wanted`, `ingest-verify` a `refresh`. V dvoch 165 s oknách p95 plánu 15,006 → 0,766 s, predčasné ukončenia 10 → 0. Nočné maximum RSS starého procesu 2 656 MiB s `MALLOC_ARENA_MAX=2`; studený proces nie je dlhodobé porovnanie.
- **SYNOTtip — STOP.** O 07:57:15 po opätovnom otvorení dokumentu HTTP 302 a `denied` v Gateway. Nie je to brzda latencie. Bez kontroly príčiny a výslovnej obnovy operátorom nepokračovať.
- **Tipsport / identita.** Po štarte 08:38–08:39 bolo 827 exportovaných, 388 v diagnostickom prekrytí, 0 overených. Pôvodných 69 zápasov malo iba prehľad bez ID tímov. Neopakovať import, nedosádzať staré ID. Pri prirodzenom detaile porovnať ID a prepojenie 8325360 a 8388737. Tri nové návrhy sú v súkromnom XLSX `tipsport-owner-review-next.xlsx` mimo Git; pred rozhodnutím skontrolovať účastníkov, súťaž, čas a aktuálnosť.
- **MonacoBet / profil a HUD — HOLD.** Portálová trasa na konkrétny zápas nie je doložená. `matchCode` nie je ID zápasu, skupina nie je detail a tiket v cudzom rámci nemožno potvrdiť z hlavného dokumentu. Vyžiadať dôkaz kanonickej adresy a jednoznačnej väzby `id + bc:sv + tt` na viditeľnú cenu v tikete. Dovtedy vyhľadať ručne. Šesť existujúcich profilov a proxy bez zmeny.
- **MonacoBet / obnova.** Pri ďalšom prirodzenom zlyhaní odlíšiť chýbajúci alebo starší detail, nedostupný výber a chybu prenosu. Z pôvodného `adapter_refresh_false` sa podtyp spätne neurčí. Dôkazy R12 mimo repozitára: `r12-1215-0750/{monacobet,monacobet-hud,tipsport-after,tipsport-overlap,identity-next,resources-after}.md`.

## R13 · 15. 12. 2026 · kontrola po doplnení detailov

- **SYNOTtip.** Jediná sonda o 10:49:56 dostala HTTP 200 bez `Location`. Súhrnný príznak HTML nerozlíšil bežné pole hesla od výzvy či údržby. Nie je to dôkaz aktuálneho zákazu ani čistého dokumentu. Pri ďalšej povolenej kontrole zaznamenať jednotlivé príznaky oddelene, nie telo. Automat pri 302 naďalej zastaví zber bez nasledovania cieľa. Zapisuje schému, povolený hostiteľ a najviac šesť častí cesty. Neznáme názvy a parametre maskuje, query a fragment vynechá.
- **Tipsport / T03.** 2 905 úspešných odpovedí detailu nie je počet unikátnych zápasov. O 10:47 prešlo exportom 69/69 budúcich zápasov s presnými ID. Z nich iba päť malo dôkaz pre konkrétnu zostavu zdrojov. Chýbal SYNOTtip a MonacoBet malo nové ID. Pri 8325360 a 8388737 stačila v prehratí každá z týchto zmien samostatne na stratu overenia. Zo 16 vysoko hodnotených kandidátov nemal ani jeden obe väzby účastníkov a súťaž. Neuvoľňovať pravidlá ani nedopĺňať historické ID. Nové zostavy overiť podľa aktuálnych hlavičiek. `tipsport-owner-r13-NEIMPORTOVAT.xlsx` je pracovný zošit, nie import do Review Queue.
- **Telegram / N01.** Na pasívnu kontrolu čítať `GET /api/ops` → `telegram`, nie `/api/arb`. Počítadlá sú za aktuálny proces Inspectora, nie história jednotlivých správ. Bez odosielateľa je hodnota `null`.

Dôkazy mimo Git: `r13-1215-1045/{one-document.txt,synottip.md,tipsport.md,identity-replay.txt}`.

## R14 · 15. 12. 2026 · obnova SYNOTtipu a kurz na stránke

- **SYNOTtip obnovený.** Jediný GET o 11:08:23 vrátil HTTP 200 bez presmerovania. Z piatich samostatných príznakov bol prítomný iba prihlasovací vstup. Samotný názov konfiguračného kľúča `recaptchaSiteKey` nie je výzva. Operátorská obnova sa týkala iba pôvodného záznamu generácie 8. Po obnove 7/7 zdravých, Scanner 96 861 kurzov SYNOTtipu v jednej vzorke. Príčina pôvodného 302 zostáva neznáma. Pri ďalšom STOP neobnovovať automaticky.
- **Niké a Tipos.** HUD odlišuje kurz na stránke od potvrdeného tiketu. Pri handicapoch a súčtoch výber pridáva používateľ ručne. Pri nejednoznačnom riadku kurz nepotvrdzovať. Overené na offline DOM v Chrome; pri odlišnej štruktúre živej stránky získať anonymizovanú ukážku príslušnej sekcie. Platnosť návrhu Inspectora sa čítaním ceny nepredlžuje.
- **Lokálny helper.** `GET /status` na `127.0.0.1:18791` je pasívny, vyžaduje presný pôvod `http://127.0.0.1:18790`. Neotvára profily ani nekontroluje dostupnosť stávkoviek.
- **Gateway · sledovať `refresh`.** Po obnove zberu sa od 11:10:41 objavili nové `BrokenPipeError` pri odoslaní výsledku `POST /odds/v1/refresh` (`surebet/cdp_gateway/gateway.py:1535`), nie pri čítaní plánu. Časová súvislosť nedokazuje príčinu. Pred zásahom porovnať čas ukončenia klienta s trvaním revalidácie. Gateway sa v R14 nemenila.

## R15 · 15. 12. 2026 · hosťovský tiket a časový limit Gateway

- **Niké a Tipos.** Ručné hľadanie z R14 už nie je potrebné pri presnej zhode podporovaného handicapu, súčtu alebo výsledku. V čistom Chrome prešlo 6/6 pridaní na prázdny tiket vrátane Tiposu `3059335cxx1350`, Handicap 0:3. Hosťovský pokus má HUD aj bez alokácie. Vlastný profil a dvojokno zostávajú iba na kontrolu. Pri nejasnom výsledku neklikať druhýkrát. Podanie je vždy ručné.
- **Načítanie Tiposu.** Detail je platný. Hosť v R14 nepoužil konfiguráciu proxy profilu. Pôvodný proces nezanechal záznam, ktorý by rozlíšil príčinu konkrétneho prázdneho okna. Pri opakovaní odlíšiť chybu navigácie od neidentifikovaného trhu. Na tichom tuneli skončil hosť s `navigation_timeout` a uvoľnil okno aj bez zásahu používateľa.
- **Gateway.** Na pôvodnom procese 58 výnimiek POST vrátane prvých 14 bez možnosti spätne určiť jednotlivých klientov. Zo siedmich neskorších priradených odpojení Inspectora bolo šesť Niké a jedno SYNOTtip. Jediný časový rozpočet teraz zahŕňa smerovanie, čakanie na zberač aj následný prenos údajov. Pri ďalšom `refresh_client_disconnected` porovnať port, `elapsed_ms`, fázu a pauzy GC. Zastavenie celého procesu môže oneskoriť aj odpoveď s timeoutom. Studené RSS neporovnávať s dlhodobým maximom.
- **Kontrola po nasadení.** Za 94 s pasívneho merania žiadna chyba zápisu Gateway, ale ani jeden rozpoznaný POST refresh. Na oddelenom loopback porte s nasadeným kódom na `proxmox2` a simulovaným zberačom pri rozpočte 1 s prišiel HTTP 200 `timeout` za 1,003 s, bez potvrdených trhov. Dve skoré odpojenia pri GET v Inspectore (`server.py:530`) nepatria do tejto vetvy. Pri ďalšom prirodzenom výskyte zistiť cestu GET bez citlivých parametrov.
- **Rozdiel vydaní.** Gateway beží na `57cdee2a2f9b` nad svojím pôvodným kódom. Spoločná vetva od `07616479aad1` naďalej obsahuje odlišný kľúč pre nútené požiadavky natívneho Tiposu. Pri obnove neprenášať celý strom spoločnej vetvy cez aktívne verzie jednotlivých služieb.

Dôkazy mimo Git: `r15-1215-1143/{resources,resources-disconnect,resources-after}.md`, snímky čistých tiketov a `release.json`.

## R16 · 15. 12. 2026 · ručná príprava

- Fortuna čaká na úplnú ponuku na odkaze udalosti. Tipsport čaká na pripravené vyhľadávanie a jednoznačný výsledok. Oneskorenie a zámeny sú pokryté v čistom prehliadači; bez stopy z pôvodných pokusov nemožno určiť, prečo práve tretí uspel. Pri ďalšom prirodzenom pokuse odlíšiť navigáciu, návrhy, ponuku a odmietnutie, bez opakovania kliknutia.
- Overiť dostupnosť storna na konkrétnom prijatom tikete. Nepovažovať cashout za vrátenie vkladu. Skontrolovať najmä kratšie okno MonacoBetu, aktuálnu linku SYNOTtipu a individuálne limity. Stake nepoužívať zo SR.
- Fáza B je iba návrh. Pred akýmkoľvek pilotom samostatné schválenie, izolácia od zberu, rozpočet RAM, obnova zo zálohy a spoľahlivé rozlíšenie prijatia, storna a vrátenia peňazí podľa ID. Neopakovať neisté podanie.

Dôkazy mimo Git: `r16-1215-1517/{storno.md,storno.json,blueprint.md,release.json}`.

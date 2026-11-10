# Hybrid Fortuna, DOXXbet a Tipsport

Pôvodne vetva `codex/hybrid-fortuna-tipsport` (rozšírenie 1.16.1). **Stav 10. 11. 2026: kód je v `main`, na serveri
je vypnutý (`HYBRID_ENABLED=0`).** Aktualizácia vetvou `feature/hybrid-aktualny`:

- **DOXXbet** je na PulseScore (`doxxbet-sk`, limit 3 req/s, rovnaká schéma ako `fortuna-sk`). Parser `parse_doxxbet`
  (`providers/fortuna_pulsescore.py`) dáva identitu `DOXXbet` ako zber z Chrome. Hybrid ho vyberá rovnako ako Fortunu
  (čerstvé PS do 120 s, inak novší Chrome); plán pre rozšírenie má `doxxbet_fresh` a karta doxxbet.sk čerstvé zápasy preskočí.
  Mimo hybridu: `doxxbet-sk` v `PULSESCORE_BOOKS` nahradí DOXX z Chrome (rovnako ako `fortuna-sk` Fortunu).
- **Niké nie je na PulseScore** (slugy nike/nike-sk/nikesk/nikeone dávajú 401 ako neexistujúci zdroj) – ostáva len z Chrome
  a hybrid sa ho nedotýka.
- **Tipsport žiadosti podľa blízkosti k surebetu:** 10/min sa už neminie naslepo (najstaršie prvé); `apply(priority=_closeness)`
  najprv žiada zápasy s najlepším možným ziskom, rovnako ako `_tipsport_near` mimo hybridu.
- Rozšírenie: `needsChrome` platí pre Fortunu aj DOXXbet. Testy: `test_hybrid` (DOXX výber, Niké nedotknuté, priorita),
  `test_fortuna_pulsescore` (DOXX parser, továreň), `extension/test-hybrid.mjs`.

- **Tipsport tempo (10. 11., na pokyn používateľa – účty má všade):** `HYBRID_TIPSPORT_PER_MIN` 10 -> 45 a nový `HYBRID_TIPSPORT_PER_SCAN` (5 nových
  žiadostí za sken, bolo 1). Strop v Chrome ostáva ~1 požiadavka/s na kartu tipsport.sk, po 403/429 zber stojí 30 min. Návrat: 10 a 1.
- **Doplňanie starých kurzov z PulseScore (10. 11., vetva `feature/hybrid-doplnanie`):** server pri Fortune a DOXXbete nájde zápasy, ktorých PS kurzy
  sú staršie ako `HYBRID_PS_MAX_AGE_SEC`, zoradí ich podľa blízkosti k surebetu (`_closeness`, potom čas začiatku) a pošle rozšíreniu v pláne
  (`fortuna_fill`, `doxxbet_fill`, max. `HYBRID_FILL_FORTUNA`=120 / `HYBRID_FILL_DOXX`=50, interval `HYBRID_FILL_SEC`=60). Karta spustí `fillLoop`
  (každé 2 s, max. 20 detailov naraz, pace/strop stávkovky ostáva) a obnoví detail zápasu; hybrid potom staré PS trhy nahradí novším Chrome.
  Plán platí 30 s (server ho posiela každých ~15 s). DOXXbet z Chrome má základ zápasov len na dnes a zajtra (GetOfferList TD/TM), vzdialenejšie
  zápasy DOXXbetu tak Chrome nedoplní. Panel: karta Hybrid ukazuje počet doplňaných zápasov; diagnostika podľa stávkovky ukáže, či staré trhy ubúdajú.
  Návrat: `HYBRID_FILL_FORTUNA=0`, `HYBRID_FILL_DOXX=0`.
- **Hybrid v tieni (`HYBRID_SHADOW=1`, `surebet/hybrid_shadow.py`):** ostrý sken sa nemení (Fortuna/DOXXbet idú z Chrome, nič sa
  neposiela a Chrome plán sa nemení). Server navyše sťahuje `fortuna-sk` a `doxxbet-sk` z PulseScore (vlastné limity), ich udalosti
  ostrý sken nevidí a raz za `HYBRID_SHADOW_EVERY_SEC` (60 s) sa z rovnakých dát spočíta aj hybrid (`hybrid.apply(dry=True)`).
  Do `hybrid_shadow.jsonl` ide: počet surebetov ostrý vs. hybrid, surebety len v hybride / len v ostrom, vek kurzov Fortuna/DOXXbet/Tipsport.
  Súhrn: panel GET `/api/hybrid-shadow?hours=6`, v logu každých 10 min „Hybrid tieň“. Tieň vytvára aj skutočné žiadosti na čerstvý Tipsport detail
  (až `HYBRID_TIPSPORT_PER_MIN` za cyklus, podľa blízkosti k surebetu), aby sa dalo zmerať aj zlepšenie Tipsportu; plán pre Chrome a štatistiky hybridu sa nemenia.
  Ostrý sken tieto detaily využije už teraz cez `_tipsport_overlay` (čerstvé dáta z tipsport.sk ≤ 45 s). Vypnutie: `HYBRID_SHADOW=0`.
- `surebet/tests.py`: 3 staré testy používali dvojcestný futbalový výsledok (od 13:37 sa futbal počíta len ako 1/X/2) – upravené;
  ďalší test (opätovné poslanie po zlyhanej úprave správy, ~riadok 620) stále padá a sada sa tam zastaví – treba doriešiť zvlášť.

Pôvodný text nižšie (vetva, nasadenie) je historický; aktuálny postup zapnutia je rovnaký (`HYBRID_ENABLED=1`).

## Ako sa vyberá zdroj

Fortuna má stále identitu `FortunaSK`; Tipsport.sk a Tipsport.cz sa v tomto režime na základe
požiadavky používateľa spracúvajú pod jednou existujúcou identitou `TipsportCZ` (v paneli Tipsport).
Pôvod dát je zvlášť `pulsescore` alebo `chrome`, nesmie vytvoriť ďalšiu stávkovku ani surebet sám proti sebe.

Výber prebieha pre celý trh jednej stávkovky, nie podľa najvyššej ceny jednotlivých výberov:

1. PulseScore do 120 s má prednosť.
2. Ak je PulseScore starý/chýba a Chrome poskytol novšie použiteľné dáta, vezme sa Chrome.
3. Chrome pre zápasy do 32 h: maximálne 120 s. Pre vzdialenejšie: maximálne 360 s, aby dáta prežili
   päťminútový obnovovací cyklus. Aj v tomto okne musí byť Chrome novší než dostupný PulseScore.
4. Ak nie je čerstvá náhrada, existujúce PulseScore dáta sa automaticky neblokujú. Diagnostika ukáže
   `stale_fallback`; pôvodné vekové/Bet365 filtre ostávajú. Tipy s nečerstvým Tipsportom ďalej prechádzajú
   pôvodným overením vrátane existujúceho upozornenia pri nedostupnosti. Čerstvý Tipsport sa znova
   neoveruje len pre rozdiel CZ/SK. Nejde o záruku, že české a slovenské ceny sa nikdy nelíšia.
5. Čerstvá odpoveď Tipsportu s uzamknutým trhom odstraňuje staré výsledky. Starší Chrome trh sa
   nevracia, ak v novšom PulseScore už nie je. Cache providerov sa výberom nemení.

## Čo zbiera Chrome

**Fortuna:** zoznam fixture ID do 7 dní ostáva na objavovanie zápasov. Server posiela ID s čerstvým
PulseScore; ich prehľady a detaily Chrome vynechá vrátane hot slučky. Staré alebo v PulseScore chýbajúce
zápasy zbiera ako doteraz, s prioritou blízkych a malými vzdialenými dávkami. Po strate aktuálneho
plánu (30 s) sa obnoví bežný zber. Toto je zámerná záloha, nie čítanie iba vzdialených zápasov podľa dátumu.

**Tipsport:** nevykonáva sa plošný crawl účtu. Scanner používa známe ID z PulseScore a existujúceho
slovenského odkazu, pre staré zápasy žiada konkrétny detail cez existujúce `/api/ingest-verify`.
Najviac jedna nová hybridná žiadosť za sken a predvolene 10/min. Chrome Tipsport má tempo najviac
približne 1 požiadavka za 1,1 s aj pri všeobecnom nastavení 10/s. Pôvodné overenia samotných tipov sú
samostatný mechanizmus a môžu pridať požiadavky. Bez aktívnej karty Tipsportu sa nové hybridné žiadosti nevytvárajú.

Žiadosti sa otáčajú podľa posledného vyžiadania a času zápasu. Pri veľkom množstve starých zápasov
sa rozpočet môže vyčerpať; nejde o zrkadlenie celej ponuky každú minútu. Úplne neznáme Tipsport ID,
ktoré nikdy nebolo v PulseScore/uloženej ponuke, tento režim sám neobjaví.

Parser Tipsportu používa existujúce podporované trhy, navyše opravený tenisový názov `Víťaz zápasu`.
Hokejový trojcestný výsledok a pomenované góly/handicap v zápase sa mapujú do riadneho času;
nejasný dvojcestný hokejový výsledok sa neprekrýva. Volejbal/tenis: výsledok zápasu. Nové setové,
gamové alebo bodové trhy Tipsportu sa týmto nepridávajú.

## Aktivácia po schválení main

- Nasadiť túto vetvu až na výslovný pokyn používateľa; zostáva pôvodné pravidlo branch -> test -> main.
- Najprv aktualizovať existujúce rozšírenie na 1.16.1 a obnoviť karty Fortuny a Tipsportu.
- V paneli nastaviť MAX_HOURS_AHEAD=168 a HYBRID_ENABLED=1; zachovať ostatné nastavenia a tokeny.
- Potrebné sú `extension` v PROVIDERS, existujúci PULSESCORE_KEY a otvorené karty oboch stávkoviek.
  Režim automaticky zapojí PulseScore Fortunu aj Tipsport a ponechá vlastný Fortuna ExtensionFeed.
  Priamy Python Fortuna provider sa nepoužíva súbežne. Niké/DOXXbet a LIVE sa týmto neprepínajú.
- Predvolené prahy: HYBRID_PS_MAX_AGE_SEC=120, HYBRID_CHROME_MAX_AGE_SEC=120,
  HYBRID_CHROME_FAR_MAX_AGE_SEC=360, HYBRID_TIPSPORT_PER_MIN=10. Nastaviteľné v paneli.
- Prehľad ukáže počet použitých trhov z oboch zdrojov, staré náhrady a minútové hybridné žiadosti Tipsportu.

Návrat: HYBRID_ENABLED=0. Predchádzajúce PULSESCORE_BOOKS ostáva nezmenené; ak obsahuje `fortuna-sk`,
použije sa čisto PulseScore Fortuna podľa pôvodného prepínača. Ak tam nie je, vráti sa vlastná Fortuna.

## Overenie a otvorené obmedzenia

Prešlo 37 testov: `python -m unittest surebet.test_audit surebet.test_hybrid surebet.test_horizon surebet.test_fortuna_pulsescore`.
Prešli aj `python -m surebet.tests`, demo `python -m surebet.main --demo --once`,
`node extension/test-audit.mjs`, `node extension/test-hybrid.mjs`, `node extension/test-horizon.mjs` a kontrola syntaxe JavaScriptu panela.
Pokryté: výber nižšej/novšej ceny, celé trhy bez miešania prenosov, chýbajúce/staré zdroje, uzamknuté trhy,
prehodené strany a handicap, ochrana pred nesprávnymi menami, minútový rozpočet a obnova pri výpadku plánu.

Fortuna: PulseScore aj priame verejné API HTTP 200. Pri prehratí skutočnej dvojice snímok zápasu
Politehnica Timisoara – CSM Resita z 9. 11. približne 12:24 Europe/Bratislava mal PulseScore vek 172,9 s.
Hybrid použil 12 Chrome trhov a ponechal jeden trh PulseScore bez priamej náhrady s označením stale_fallback.
Nie je to dlhodobé meranie zlepšenia ani živé nasadenie scannera.

Tipsport: jeden testovací request PulseScore vrátil HTTP 429, preto nebol opakovaný a scanner na serveri
nebol zastavený. Na test štruktúry sa použila už zachytená slovenská futbalová odpoveď Stockport – Tranmere
a jedna priama čítacia odpoveď v Chrome pre tenis Svajda Trevor – Rehberg Max Hans. Tá odhalila, že
pôvodný trim zahadzoval `Víťaz zápasu`; oprava je v serveri aj rozšírení. Toto overuje parser a replay,
nie celý živý reťazec PulseScore -> plán -> Chrome -> server -> Telegram. Ten ešte treba odmerať
v skúšobnej prevádzke po schválení nasadenia, bez paralelného prekračovania API limitu.

Budúce Niké a DOXXbet: pravidlo voľby zdroja je oddelené od adaptérov, ale ich pripojenie potrebuje
skutočnú schému PulseScore, zhodné ID/mapovanie trhov a vlastné testy. Nie sú v hybride zapnuté.

## Dodatočné overenie Tipsportu 9. 11. 2026, približne 12:39

Serverový log potvrdil úspešné existujúce kolá PulseScore (302 zápasov, vrátane 55 futbalových,
149 tenisových, 6 volejbalových, 32 esports a 30 hokejových v blízkom kole). Samostatné dodatočné
volanie PS opäť vrátilo 429, preto nebolo opakované a scanner sa nezastavoval.

Otvoril sa slovenský zápas Stockport – Tranmere, ID 8716217. Pred otvorením mala uložená odpoveď
čas 11:36:28 UTC. Test začal 11:38:57.261 UTC a nová odpoveď bola na serveri uložená 11:39:00.717 UTC:
približne 3,456 s od začatia navigácie, vrátane načítania stránky a uploadu. Nie je to samostatná latencia API.
Odpoveď prišla cez skutočné Chrome rozšírenie do existujúceho /api/ingest, nie priamym zápisom testu.

Stránka žiadala variant `ticketBuilderId=1`; následné čítanie štandardného detailu bez tohto parametra
potvrdilo zhodu všetkých 6 kontrolovaných cien: 1/X/2 = 1,34 / 4,59 / 6,67 a 1X/12/X2 = 1,04 / 1,15 / 2,77.
Z odpovede vznikol regresný test výberu: so simulovaným čerstvým PS sa ponechá PS, so simulovaným
starým PS sa použijú skutočné doručené slovenské ceny. PS čas a cena v regresii sú kontrolované vstupy,
nie údaje úspešne načítané počas tohto živého testu.

Overený je preto bežiaci prísun PS podľa logu, reálny prenos Chrome -> server a spracovanie doručenej
odpovede lokálnym hybridom. Celý nový hybrid na produkčnom serveri, jeho plánovanie stale requestov
a doručenie až po Telegram ešte živým testom overené neboli; main, serverový kód a nastavenia zostali bez zmeny.

## Kontrola chýb po implementácii

Dodatočná kontrola a regresie sú v [audit-hybridu-2026-11-09.md](audit-hybridu-2026-11-09.md).
Ochrana pred oneskoreným uploadom potrebuje server tejto vetvy aj rozšírenie 1.16.1. Starší klient
bez `captured_at` ostáva kompatibilný, ale jeho čas sa stále odvodzuje od prijatia serverom.

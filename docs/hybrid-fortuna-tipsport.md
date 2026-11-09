# Hybrid Fortuna a Tipsport

Vetva `codex/hybrid-fortuna-tipsport`, rozšírenie 1.16.0. Nadväzuje na sedemdňový horizont
a voliteľný adaptér Fortuna(SK). Na server ani main zatiaľ nenasadené, predvolene HYBRID_ENABLED=0.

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
- Najprv aktualizovať existujúce rozšírenie na 1.16.0 a obnoviť karty Fortuny a Tipsportu.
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

Prešlo 26 testov: `python -m unittest surebet.test_hybrid surebet.test_horizon surebet.test_fortuna_pulsescore`.
Prešli aj `python -m surebet.tests`, demo `python -m surebet.main --demo --once`,
`node extension/test-hybrid.mjs`, `node extension/test-horizon.mjs` a kontrola syntaxe JavaScriptu panela.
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

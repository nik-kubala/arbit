Aktuálny automat 1.19.0: pozri [bet365-auto.md](bet365-auto.md). Nasleduje história pôvodného pilotu.

# Bet365 Chrome + PulseScore – pilot

Vetva `codex/bet365-chrome-hybrid`, základ main `80f254f`, rozšírenie 1.18.2.
Predvolene vypnuté (`BET365_CHROME_HYBRID=0`). Do main nezlúčené. Používateľ schválil živý pilot nasadený z tejto vetvy 9.11.2026.

## Rozsah tejto verzie

Pasívne číta zobrazené kurzy **otvoreného a viditeľného slovenského futbalového PREMATCH detailu**
Bet365. Podporuje celý zápas: 1/X/2, góly nad/pod s jednou čiarou x.5 (do 10) a hlavný/alternatívny ázijský handicap ±x.5 (do 10).
Nečítajú sa polčasy, rohy, Bet Builder, trojcestný handicap, LIVE ani ostatné športy. Zatvorené alebo zbalené
trhy bez vykreslených cien sa nepoužijú. Kontext tímov musí potvrdzovať aj rozbalený trh 1/X/2 alebo dvojica pomenovaných stĺpcov ázijského handicapu;
bez nich sa nepoužijú ceny, aby sa pri navigácii nezamenil starý obsah za nový zápas. Žiadny plošný crawl, automatické otváranie detailov,
priame API požiadavky ani vlastné WebSocket odbery zatiaľ nevznikajú. Takto sa neobnoví celá ponuka Bet365.

Bežný web bol overený bez prihlásenia na `www.365365104.com` (doména existujúcich odkazov scannera).
`www.bet365.com` odmietol spojenie; uvedený je v allowliste, ale jeho rozloženie ani dostupnosť overené neboli.
Selektory sú závislé od aktuálneho DOM, nie od stabilného oficiálneho API. Zmena rozloženia alebo jazyka
môže zastaviť zber. Pri 403/429, CAPTCHA alebo geoblokácii sa ochrana neobchádza.

## Výber zdroja

- Bet365 zostáva jedna stávkovka. Netvorí sa druhý provider, proti ktorému by počítal surebet.
- Existujúci PulseScore poskytuje kontext: ID v odkaze E…, oba názvy tímov, šport, čas začiatku a trh.
  Bez tohto kontextu sa Chrome trh nepoužije. Overí sa aj zobrazený deň/mesiac/čas v Europe/Bratislava.
  Iné časové pásmo nastavené na stránke sa musí najprv overiť; žiadny odhad alebo automatické prehodenie tímov.
- Ak má celý PS trh čerstvé posledné ceny do 120 s, zostane PS. Inak sa vezme celý novší kompletný
  Chrome trh do 120 s, aj pri nižšej cene. Neberú sa najvyššie ceny naprieč prenosmi.
- Čas Chrome je prvé pozorovanie alebo zmena cien **daného trhu**. Opakované čítanie nezmeneného DOM
  čas neposúva; zmena v inom trhu ho tiež neomladí. Po 120 s vypadne, aj keby boli ceny stále správne. Od 1.18.2 sa overený viditeľný detail po 90 s naozaj znovu načíta; nový dokument musí znova poskytnúť platné ceny.
  Nejde o potvrdenie živého pripojenia alebo úplnosti všetkých cenových zmien.
- Pri chýbajúcom/neplatnom/starom Chrome ostáva PS podľa existujúcich filtrov. PS môže byť naďalej starý;
  pilot nesľubuje čerstvú cenu tam, kde nemá náhradu.
- Pri Chrome cene sa odstráni starý PS odkaz na predvyplnený tiket. Ostáva odkaz na zápas.
  Pôvodné vekové a porovnávacie filtre Bet365 aj nastavenia overovania ostávajú aktívne.

## Prenos a aktivácia po kontrole PR

1. Aktualizovať server z main až po schválenom zlúčení. Zachovať nastavenia a tajné kľúče.
2. Aktualizovať existujúce rozšírenie na 1.18.2, obnoviť vybraný detail Bet365.
3. V paneli nastaviť `BET365_CHROME_HYBRID=1`. Potrebné sú `extension`, `bet365` alebo `bet365detail`
   v PROVIDERS a PULSESCORE_KEY. V rozšírení musí byť zapnutý automatický zber.
4. Ponechať vybraný futbalový detail viditeľný. Nič nepridávať do tiketu. Serverový plán musí byť do 30 s;
   bez plánu sa nové dáta neposielajú. Chrome nesmie používať falošne starý alebo budúci plán.
5. Panel Prehľad ukáže kartu Bet365 Chrome pilot: použité Chrome trhy, prednosť PS a odmietnuté zápasy.
6. Návrat: `BET365_CHROME_HYBRID=0` a reštart scannera. Existujúci PulseScore zber ostáva.

Prenos využíva existujúci tokenom chránený gzip `/api/ingest`. Ukladá sa len whitelist ID/názvov/dátumu
trhov/cien/časov; žiadne HTML, telo požiadavky, query parametre, cookies, hlavičky alebo údaje účtu.
Provider cache sa nemení. Čítajú sa iba zlúčené kópie udalostí.

## Dôkazy a testy 9.11.2026

Reálny detail FC Iberia 1999 – FC Gagra, E204071639, začiatok 9 nov 17:00, v slovenskom UI:
1/X/2 = 1.45 / 4.20 / 5.75; nad/pod 2.5 = 1.70 / 2.10. Sanitizovaná vzorka je
`surebet/fixtures/bet365-dom-football.json`. Obsahuje iba verejné kurzy, názvy a verejnú URL.
Vek/kurzy PS v regresiách sú simulované, nie súbežné živé meranie PS a Chrome.

- 53 cielených Python testov vrátane 16 nových Bet365 regresií prešlo na Python 3.11.18 aj 3.14.10.
- `python -m surebet.tests` vrátane Tipsport feedu prešlo na oboch verziách; HTTP testy sú lokálne mocky.
- Izolované demo bez štyroch Telegram premenných prešlo na oboch verziách.
- `extension/test-bet365-dom.mjs`, `tests.mjs`, `test-audit.mjs`, `test-hybrid.mjs` a `test-horizon.mjs`
  prešli v izolovanom Node runtime. Nový DOM test používa simulované uzly podľa overenej vzorky.
- Test gzip cez Flask test client → súbor → hybrid overuje autorizáciu, ceny a odstránenie nepotrebných polí.
- Opravená je aj predvolená hodnota boolov panela: 0/1 namiesto True/False, aby uloženie numerických volieb nezlyhalo.

**Zatiaľ neoverené:** inštalovaný nový content script → reálny produkčný ingest → scanner → Telegram,
prirodzená zmena/uzamknutie ceny v čase, iné zápasy/športy/jazyky a výkon pri viacerých kartách.
Automatické obnovovanie veľkého množstva starých PS zápasov potrebuje ďalšiu prácu a meranie;
táto pilotná verzia ho nenahrádza. Na plný scraper treba overiť natívne dátové odpovede a aktualizácie,
nie iba rozširovať odhady z obrazovky.

## Doplnenie handicapu

Overené 9.11.2026 približne 16:23 Europe/Bratislava na otvorenom detaile Mushuc Runa – Delfin SC,
E202806120 (9 nov 19:00), karta Ázijské stávky → Alternatívne stávky - Ázijský hendikep.
Verejná vzorka je v `surebet/fixtures/bet365-dom-handicap.json`; neobsahuje účet ani hlavičky.

| Handicap domácich | Cena domácich | Handicap hostí | Cena hostí |
|---|---:|---|---:|
| −2,5 | 6,400 | +2,5 | 1,115 |
| −1,5 | 3,000 | +1,5 | 1,375 |
| −0,5 | 1,675 | +0,5 | 2,150 |
| +0,5 | 1,160 | −0,5 | 5,250 |

Hlavný trh mal delenú čiaru −0,5/−1,0 a +0,5/+1,0; preskočí sa. Preskakujú sa aj celé čiary,
štvrťové čiary, polčasy a rohy. Kľúč `ah_-0.5` vždy znamená domácich −0,5 / hostí +0,5. Stĺpce sa
priraďujú podľa oboch názvov a páry podľa opačných hodnôt; samotné poradie riadkov nerozhoduje.
Rovnaký úplný pár v hlavnom a alternatívnom trhu sa použije iba raz; rozdielne ceny rovnakej čiary
v tej istej snímke sa odmietnu ako nejednoznačné. Nový test overuje aj uzamknutú stranu a chýbajúci pár
na simulovaných DOM uzloch. Skutočné priebežné zamknutie počas živého testu pozorované nebolo.

Rozšírenie musí mať otvorený a rozbalený príslušný trh. Ostatné obmedzenia pilotu sa nemenia.

## Oprava 1.18.2: detail po dvoch minútach mizol

1.18.1 v živom teste prevzal 3 AH trhy Botosani – Otelul, ale potom nezmenené DOM ceny expirovali bez obnovy stránky. 1.18.2 obnovuje overený otvorený viditeľný detail po 90 s a otvorí iba nadpis alternatívneho ázijského handicapu. Vypnutý zber, starý/vypnutý plán, skrytá, offline alebo neznáma stránka obnovu nespustia. Čerstvosť pôvodného DOM sa stále neposúva. Nejde o automatický prechod celej ponuky. Popis a popup teraz Bet365 aj toto obmedzenie uvádzajú.

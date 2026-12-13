# Stake PREMATCH: integrácia do Shared Core

**Rozhodnutie o transporte:** ponechať Chrome. Overená cesta v Mirovom zdroji je `fetch` v kontexte stránky: rovnaký pôvod, `POST /_api/v1/graphql`, JSON `{query, variables}`, hlavičky `Content-Type` a `Accept: application/json`. To nie je dôkaz, že rovnaká požiadavka z Pythonu funguje bez relácie prehliadača. Mirov príklad nevyžaduje prihlásenie; môže však využiť stav existujúcej karty. Nie je doložené, ktoré cookies, CSRF, krajina či jazyk by boli nutné pre natívny klient, ako dlho by relácia platila, ani či by vrátila rovnaké trhy. Nepreberáme cookies z prehliadača a po zamietnutí nemeníme transport ani trasu. Natívny klient sa nezavádza iba na základe existencie endpointu.

Existujúci Python HTTP transport podporuje opätovné použitie spojenia; kompatibilita so Stake nebola preukázaná. Historické počítadlá našej karty namerali približne 10,8 : 1 medzi dekódovanými a prenesenými telami celej skupiny API odpovedí. Nie je to dôkaz konkrétneho kodeku, `keep-alive` ani výkonu natívneho HTTP. Rozbor verzií a zdrojové odkazy sú v [RESEARCH.md](RESEARCH.md); tento dokument ho nenahrádza.

## Konfigurácia bez aktivácie

Pri spoločnom vydaní vložiť pod **`bookmakers.stake`** existujúcej centrálnej konfigurácie (`SUREBET_BOOKMAKERS_CONFIG`); nie je to náhrada celého súboru. Existujúcu trasu `proxy` zachovať.

```json
{
  "enabled": false,
  "mode": "cdp",
  "desired_max_rps": 10,
  "initial_rps": 1,
  "workers": 2,
  "freshness": {"prematch_policy_mode": "unified_300s", "candidate_ttl_sec": 300}
}
```

`desired_max_rps` nie je cieľ, ktorý sa musí dosiahnuť. Rozhoduje spoločný rozpočet, jeho autorizovaný a technický strop a aktuálna hodnota `AdaptiveRate`. Bez čitateľného centrálneho rozpočtu zberač používa bezpečný strop 1/s. Workery nemajú samostatné rozpočty. Zmena proxy nesmie slúžiť na obnovu odmietnutého prístupu.

## Zber a overenie tipu

* **Pozadie:** sedem doložených bežných športov a dynamické ešporty → `slugSport.tournamentList` → stránky po 50 zápasoch → všetky vrátené skupiny, šablóny, trhy aj výsledky, nielen víťaz. SRL/simulácie sú vylúčené. Limity strán a vnorených polí sú medzery pokrytia; bez deklarovaného celkového počtu nejde o 100 %. Čiastočný detail nesmie zmazať súrodencov.
* **Interval pozadia v `unified_300s`:** pri úplnom jednostránkovom prechode bez overeného prekrytia alebo boostu môže počet otvorených trhov s aktívnou cenou skrátiť cieľ: 1–16 trhov → 120 s, 64 → 60 s, od 114 → 45 s. Kratší cieľ podľa štartu má prednosť (do hodiny 30 s). Ide o plánovanie, nie záruku veku ani predĺženie platnosti. Neúplný prechod, nulová výťažnosť alebo chýbajúci čas celého turnaja tento prepočet nezapnú.
* **Rýchla vrstva:** spoločný signál prekrytia a príležitostí podľa natívnych ID, vek pozorovania a rezerva pre zápasy mimo prekrytia. Rovnaký pool a `AdaptiveRate` obsluhujú aj `slugFixture(fixture:$f)`: jeden zápas podľa uloženého slugu, nie celý turnaj. Užší serverový dotaz na jeden kurz nie je doložený.
* **Publikovanie:** `fixture.id → market.extId → outcome.extId` musí zodpovedať otvorenej ponuke; podobná cena nestačí. Nová hlavička neobnovuje trhy. TTL 300 s slúži na nájdenie kandidáta; Inspector znovu skontroluje presný výber, podmienky publikovania, high-ROI pravidlo a prepočíta zisk. Samotné HTTP 200 ani potvrdenie prijatia zberačom nie sú cenovým dôkazom.
* **Význam:** archivované mapy rozlišujú napr. futbalový výsledok/DC, BTTS, polčas, hokej s OT/bez OT a vybrané setové trhy. Neznámy špecifikátor, neurčitá orientácia, celé alebo štvrťové čiary nepridávajú nový dôkaz settlementu. Natívny trh je viditeľný aj bez klasifikácie; nejednoznačnosti patria do Review Queue/XLSX. Bez kurzových pravidiel Stake zostáva varovanie pri porovnaní. Inspector ponúka len odkaz na doložený zápas, nie trh ani vyplnený tiket.

## Čo sleduje obsluha

Oddelene merať GraphQL operácie, ostatné HTTP vlastnej stránky, WS rámce/bajty, frontu, obsadenosť workerov a výsledky revalidácie. V Inspectore porovnať natívne/klasifikované/použiteľné trhy, počty expirovaných a vek vlastného potvrdenia (p50/p90/p95/p99). CPU vlákna renderera ani jeho JS heap nie sú CPU/RSS celého prehliadača. Chýbajúci údaj neznamená nulu.

HTTP požiadavka zachytená na vlastnej karte čaká na spoločný permit **pred odoslaním**, či ju vytvorila stránka, objavovanie alebo revalidácia. WS rámce sú samostatná veličina, nie GraphQL operácie. Meranie jednej CDP relácie nie je meranie celého procesu Chrome. Pred živým povolením preveriť prípadné samostatné workery či cudzie rámce; ak sa ich prenos nedá priradiť a zahrnúť do rozpočtu, zber neaktivovať.

`disabled` je **príkaz**, nie dôkaz. Vlastník odvolá oprávnenie na upload, zastaví prácu a zavrie výlučne svoj target a BrowserContext. Až potvrdený zánik zdrojov je STOP; pri výpadku CDP, chýbajúcom potvrdení alebo neúplnom zatvorení je potrebný zásah obsluhy. Nezatvárať celý zdieľaný Chrome. Vlastná trasa používa spoločný kľúč `bookmakers.stake.proxy`, odkaz na poverenia `credentials_ref`; pri chybe sa nepoužije priame pripojenie.

**Dôkaz STOP na localhoste:** skutočný Chrome, nezávislé počítadlá na mock serveri. V každom z ôsmich scenárov (vrátane rozbehnutého HTTP, čakajúcej fronty, načítavania stránky, otvoreného WS a reštartu) bolo počas najmenej 180 s po vypnutí **0 požiadaviek a 0 WS rámcov**. Cudzia karta ostala otvorená. Odmietnutá bola aj oneskorená odpoveď starej karty po výmene za novú s tým istým číslom generácie.

**Replay, nie produkčné meranie:** v archíve 853 zápasov zo štyroch športov bolo 19 998 trhov. Pri 400 modelovaných požiadavkách starý plán pozoroval 8 919 rôznych trhov a nový 19 998. Medián veku medzi pozorovanými trhmi klesol z 321 na 68 s, p95 stúpol z 327 na 434 s. Starý plán nepozoroval väčšinu trhov. Menovatele nie sú rovnaké; výsledok nedokazuje živú čerstvosť ani možnosť pokryť všetky trhy do 300 s.

## Pred spoločným nasadením

Integračným základom je `d78cf49`, oprava po Vlne 2B. Stake, SYNOTtip a Tipsport treba najprv spojiť do samostatnej integračnej vetvy. V spoločnom výsledku skontrolovať register zdrojov, proxy, rozpočty a vlastníctvo kariet; spustiť offline sady každého zdroja a localhost scenár vypnutia. Samotný push nie je povolenie zapnúť zber. Na živé overenie treba zvlášť schválenú trasu, povolené tempo, časové okno a kritériá zastavenia.

Pri návrate na predchádzajúce vydanie najprv zakázať Stake a overiť ukončenie jeho zdrojov aj nulový externý prenos. Starý zberač neaktivovať ako záložnú cestu. Zachovať ACCESS-STOP, stav adaptívneho tempa aj konfiguráciu ostatných stávkoviek. Neobnovovať staré ceny z cache. Nasadenie ani návrat sa v tejto úlohe nevykonávajú.

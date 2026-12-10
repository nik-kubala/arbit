# SYNOTtip PREMATCH

**Prevádzkový stav, 5. 12. 2026:** `proxmox2` má SYNOTtip v adresári zdrojov brány, nie v aktívnych stránkach automatu. Stav brány bol `silent`, bez jediného prijatého uploadu. Toto nie je prázdna ponuka stávkovky. Interný rozpočet 1 req/s nie je oprávnenie na prístup. Po predchádzajúcom odmietnutí sa zber nezapína bez potvrdenej trasy a limitov od poskytovateľa alebo licencovaného feedu.

## Dáta, úplnosť a čerstvosť

Referenčný surebettester využíva stránkované hromadné ponuky (protobuf v obálke JSON); nie je potrebný dopyt na každý zápas. Jeho pevný zoznam ôsmich športov a výber iba rozpoznaných trhov nepreberáme. Náš adaptér zachováva všetky prijaté športy, súťaže, zápasy, trhy a výbery. Z katalógu pochádzajú športy; `AvailableGames`, hlavné typy zo stránky a doložené typy určujú rozsah ďalšej dávky. `DetailCount` počíta jednotlivé čiary, nie skupiny.

Plná dávka smie vyradiť chýbajúci zápas iba po súvislom stránkovaní, záverečnej kratšej stránke a zhode počtu unikátnych ID s deklarovaným počtom. Medzera ani filtrovaná dávka F2 nie sú dôkazom odstránenia. F2 je doplnok plnej rotácie, nie náhrada natívneho pokrytia. Historické limity, časové okná a rozdiely medzi športmi sú v `surebet/bookmakers/synottip/INTEGRATION.md` a `VERIFICATION.md` v repozitári. Dnešné pokrytie sa z nich nedá odvodiť.

V zjednotenom režime trh expiruje po 300 s od svojho potvrdenia. Čiastočný zoznam obnoví iba vrátené trhy; pri novšej úplnej snímke môžu chýbajúce trhy zaniknúť. Dôkaz prechodu do LIVE ruší PREMATCH kópiu. Novší termín preloženého zápasu môže obnoviť ponuku, stará odpoveď nie.

Kandidátska TTL nie je potvrdenie príležitosti. C4 pri vynútenej revalidácii čaká na nové potvrdenie konkrétneho trhu a požadovaného výberu v bežnom vstupe. Neposiela požiadavku stávkovke. Pri vypršaní lehoty nepotvrdí publikáciu. Bez overeného povoleného vstupu nemožno zmerať podiel úspešných revalidácií ani prínos aktívneho plánovania podľa prekryvu.

## Shared Core a konfigurácia

`CaptureSource → BatchBuilder → OddsStore → /odds/v1 → Scanner / Inspector`. Identitu zápasu, matching, kontrolu sesterského feedu, kompatibilitu vyhodnotenia, high-ROI review, XLSX a hlásenia výpadkov vlastní Shared Core. Neoverený natívny trh nie je klasifikovaný iba preto, že má podobný názov alebo kurz. Priamy PREMATCH odkaz ani predvyplnenie tiketu nie sú doložené; LIVE a automatické podávanie stávok nie sú súčasťou integrácie.

**Offline dôkaz:** 5 uložených zápasov, 417 natívnych trhov, 151 klasifikovaných, 1 310 výberov. Pri samostatnom prehratí štyroch detailov cez gateway → Inspector → SQLite vzniklo 13 návrhov, ktoré sa podarilo exportovať do XLSX. Nemožno z toho odvodiť dnešnú ponuku ani mieru úspešnosti v produkcii.

Prevádzkový súbor automatu: `/var/lib/surebet-server/automat/prematch/config-wave2b.json`; pri meraní `sites=[nike]`, `synottip_rps=1`. Spoločná per-bookmaker konfigurácia trás: `SUREBET_PROXIES_FILE`. Povolenie pre Tipos sa nevzťahuje na SYNOTtip. Pri zmene trasy nesmie vzniknúť náhradný prístup po odmietnutí. Prístupové stopky, `Retry-After`, host guard a rozhodnutia operátora sa zachovávajú. Prihlasovacie údaje nepatria do dokumentácie, repozitára ani výziev cieľového webu.

## Revízie a návrat

Pri kontrole pred prípravou: gateway `d78cf49`, automat a scanner `21c7e87`, Inspector `3284649`. Vetva `feat/synottip-wave2b` vychádza z gateway revízie po Wave 2B. Neaktivovať spoločný `current` a nevracať celý stack: služby sú pripnuté samostatne a Stake sa vyvíja nezávisle. Neaktívny staged balík nevyžaduje rollback: bežiace služby ani databázy sa nemenia. Pred neskorším povoleným cutoverom znovu skontrolovať efektívne `ExecStart`, drop-iny a host guard; pre návrat obnoviť iba predchádzajúci drop-in dotknutej služby.

**Stav 5. 12. 2026:** [commit `42bf404`](https://github.com/miroslavmacko9-dev/surebet-scanner/commit/42bf404949c1e2d38edfb85230a4999ff49944e1) je nahraný na vetve a pripravený v `/opt/surebet-server/releases/42bf404949c1e2d38edfb85230a4999ff49944e1`. Nie je aktívny. Izolovaný replay z tohto adresára na proxmox2 zopakoval výsledok gateway → SQLite → XLSX. `current` ani PID gateway, automatu, scannera, Inspectora a guardu sa nezmenili. Reálny zdroj ostal `silent`, bez jedinej prijatej dávky.

Lokálne prešla celá sada na Python 3.11 a 3.14, izolované demo bez Telegramu a Node testy plánovača a proxy. Na aktiváciu a meranie pokrytia, čerstvosti, prenosu a spotreby je potrebný zdokumentovaný povolený dátový vstup, trasa a limit pre tento server. Interný strop 1 req/s nie je takým oprávnením.

**Následný offline experiment (bez nasadenia):** šablóna automatu požaduje hornú hranicu 10 req/s, počiatočné tempo ostáva 1 req/s. Deklarované technické maximum zdroja je 10, ale interný rozpočet a pevný limit tejto trasy sú 1 req/s. `AdaptiveRate` rešpektuje nižší limit aj nižšie naučené tempo. Bez povoleného vstupu nie je dôvod na žiadnu požiadavku. Porovnanie plných kôl, F2 a dvojvrstvového plánu aj obmedzenia revalidácie sú v [RESEARCH.md](RESEARCH.md). Produkčný algoritmus táto simulácia neprepína.

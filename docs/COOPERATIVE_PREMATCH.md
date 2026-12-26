# Kooperatívny PREMATCH · protokol `coop/1`

Pre operátorov a agentov. Predvolene vypnuté. Bez parametra alebo s `enabled: false`
sa `python -m surebet.coop` ukončí bez otvorenia portu. Kit nespúšťa zberače,
prehliadač, prihlasovanie, BetTracker ani exekúciu. Zostávajú lokálne na každom stroji
vrátane výberu stávkoviek pre automatické stávkovanie. LIVE a automatické prihlásenie ostávajú vypnuté.

## Rozdelenie práce

- `proxmox2` je jediná autorita. `mac-mini` má prednosť pri hromadnom zbere aj overovaní.
  Na rôznych stávkovkách môžu súčasne pracovať rôzne uzly. V jednej stávkovke drží
  celý PREMATCH jeden uzol, vrátane Tipsportu. Výber požiadaviek, priorita overenia,
  AdaptiveRate a backoff zostávajú v existujúcom zberači.
- Správa o stave každých 250 ms obnovuje prenájom na 3 s. Rozhoduje vek posledného
  úspešného prenosu; Mac má výhodu 2 s. Pri oneskorení 8 s alebo po strate prenájmu
  s oneskorením aspoň 2 s sa pracovník stiahne na 15 s.
  Kým zálohe chýba lokálna definícia otvoreného trhu, môže dostať zber na doplnenie katalógu
  (preferencia do 10 s, ďalší pokus po 300 s pre rovnaký odtlačok zápasu a trhu).
  Nový trh má vlastný pokus. Evidencia je obmedzená na 4 096 čakajúcich a 20 000 posledných pokusov.
  Nový držiteľ čaká na koniec prenájmu. Dostupnosť požadovaného detailu v tomto čase nie je zaručená.
- Po štarte je autorita 21 s zatvorená. Pri výpadku autority nepovoľuje žiadny uzol
  nové požiadavky. Automatická voľba druhej autority by pri rozdelení siete umožnila
  dvojité čerpanie rozpočtu. Zálohovanie sa týka zberačov, vyžaduje dostupnú autoritu.
- Po lokálnom čakaní musí každý kontrolovaný HTTP štart dostať samostatné povolenie
  cez privátny UNIX socket do 150 ms. Autorita uplatní nižší z účinných stropov
  držiteľa a miestnej konfigurácie, odstup štartov a rezervu na doručenie (kĺzavé
  okno 1,15 s podľa monotónnych hodín). Pri výmene držiteľa počítadlá ostanú. Zamietnuté povolenie môže znížiť
  priepustnosť. Natívny klient nesleduje presmerovania a pri úspechu aj 404 znova overí pôvodný
  prenájom. Už odoslanú požiadavku nemožno vziať späť. Zákazy a backoff platia aj pri neskorej odpovedi.
  CDP pokrýva požiadavky
  kontrolované `createBudgetPermit`; nezaručuje zachytenie iných procesov ani WebSocketov.

## Hranica siete

Jeden TCP rámec v každom smere: 4 bajty dĺžky v sieťovom poradí, 32 bajtov
HMAC-SHA256 a presné UTF-8 bajty JSON. Najviac 128 KiB vrátane podpisu,
16 obslúh, 0,5 s na výmenu. Vstup podpisuje `coop/1/request` + JSON
`{op,body,at,nonce}`; odpoveď `coop/1/reply` + binárny SHA-256 vstupu bez dĺžky
+ JSON odpovede. Časy sú unixové sekundy. Čerstvý náhodný `nonce` (32 hex),
odchýlka do 0,5 s, najviac 8192 nonce za 2 s. Neplatný rámec zavrie spojenie.
Jediný vzdialený klient je Mac; identitu neurčuje telo. Šifrovanie zabezpečuje VPN.

| Operácia | Povolené polia `body` | Odpoveď |
|---|---|---|
| `lease` | `book, instance, status` (`ready/offline/stop`), `lag_ms, ceiling` | `fence: null` alebo `fence, since, until, seq` a prípadne `verify` |
| `permit`, `valid` | `book, fence` | `ok` (iba `permit` spotrebuje rozpočet) |
| `ingest` | `book, fence, seq, ticket, rows` | `ok` |
| `withdraw` | `book, fence, seq, fixtures` (1–64 odtlačkov zápasov) | `ok` |
| `pull` | `book, fence` (prvýkrát `null`), `after` | `fence: null` alebo `fence, since, until, seq, changes` |
| `verify` | `book, fence, ticket` | `ok` znamená zaradenie do frontu |

`seq` rastie po jednom pre oba druhy zmien v rámci prenájmu. Pri vyradení zápasu,
zmene identity alebo strate otvoreného trhu sa stiahne predchádzajúci zápas bez
predĺženia platnosti zvyšku prúdu. `rows` obsahuje 1–64 trhov
`{fixture,market,start,at,ttl,open,cells}` s najviac 64 výbermi `{id,price,at}`.
Identifikátory sú 128-bitové odtlačky BLAKE2s lokálnej identity vrátane významu a orientácie.
Názvy, URL, `extra`, surové odpovede, súkromné údaje a voľný text sa medzi uzlami neposielajú.
Neznámy trh zostane v samostatnom OddsStore bez klasifikácie. Použiteľný význam vyžaduje
zhodu s lokálnou šablónou. Otvorený trh vyžaduje vlastné potvrdenie a dôkaz pre každý
výber po povolení, vek pod 15 s a pod vlastným TTL. Čiastočný návrat nemusí stačiť.
Tipsport používa čas začiatku požiadavky; starý záznam bez tejto kotvy nepotvrdí výber.

Mac s lokálnym exportom číta každých 250 ms posledný súvislý úsek prijatých zmien
(do 128 zmien a 120 KiB na stávkovku). `changes` obsahuje `{seq,ticket,rows}` alebo `{seq,fixtures}`.
`since` je čas prvého povolenia a `until` platnosť zdroja pri poslednej dávke cien. Samotné
čítanie, stiahnutie ani heartbeat platnosť nepredĺžia. Po medzere alebo zmene prenájmu Mac zahodí
starý stav; chýbajúce trhy čakajú na nový dôkaz. Pri chybe spojenia sa lokálna kópia zneplatní.
Každý uzol používa vlastný katalóg a `OddsStore`. Zápas objavený iba na zálohe potrebuje na Macu
lokálnu šablónu po jeho návrate.

Lokálny `POST /odds/v1/refresh` používa `RefreshCoordinator`. Pre nový dôkaz treba
jeden trh a konkrétne výbery. Požiadavka Macu a pokyn držiteľovi používajú rovnaký lístok
`{id,fixture,market,selections,deadline}`: náhodné ID, odtlačky a termín. Najviac 32 čakajúcich overení.
Držiteľ zavolá svoj lokálny refresh s `force_fresh`, načíta zmeny a vráti označený
trh. Úspech vyžaduje nové povolenie, zhodu ceny, roly a času výberu s lokálnym potvrdením C4,
zápis do miestneho úložiska a platný prenájom. Publikácia a vyhodnotenie pravidiel zostávajú v existujúcom toku.

## Príprava a návrat

1. Pre oba uzly priprav mimo Git kópiu `tools/coop-macos/coop.example.json`. Nastav `node` na
   `mac-mini` alebo `proxmox2`. Do schválenia nechaj `enabled: false`.
   Absolútne cesty, súkromný `state` (0700), `key_file` (32 náhodných binárnych
   bajtov výlučne pre tento pár) a odlišný `wire_key_file` pre miestny export
   (ASCII, aspoň 16 znakov). Oba súbory vlastní proces, režim 0600. Miestny kľúč sa
   medzi strojmi nekopíruje. Musí súhlasiť s miestnym `INGEST_REMOTE_TOKEN` producentov aj čítačov.
2. `interface`: tunel `utunN` na macOS, `tailscaleN` alebo `wgN` na Linuxe.
   `local` a `peer`: presné IPv4 tunela v rovnakom rozsahu Tailscale alebo RFC1918,
   na druhom stroji opačne. `port`: spoločný TCP port ≥1024. ACL povoľ iba tento pár.
   Vyžaduje sa synchronizácia hodín a väzba socketu na tunel. Na `proxmox2` nastav
   `export_port` na samostatný lokálny port. Pre druhý Scanner nastav samostatný `export_port`
   aj na Macu; `null` na Macu znamená iba zber bez miestneho kooperatívneho exportu.
3. Použi skutočné `bookmakers_file`, `sites_file`, `denials_file` a `approval_file`
   miestneho guardu (na serveri `/run/surebet-server/live-approved`). Chýbajúci vstup
   blokuje zber. Pre každý povolený kľúč registra nastav `sources` s portom lokálneho
   producenta, prúdom `prematch` alebo `prematch-cdp` (Tipsport) a cestou k markeru
   STOP. Oba uzly potrebujú verziu exportu s [voľbou `coop_health=1`](SHARED_CONTRACTS.md);
   neurčité `unusable` staršieho producenta blokuje zber. Over miestne povolenie revalidácie.
   MonacoBet a Chance sú vylúčené. Hlásený STOP sa uloží do `state/<book>.stop`
   a nevykoná sa automatická obnova. Pri súčasnom výpadku spojenia a novom zákaze
   na vzdialenom stroji nemožno garantovať doručenie zákazu; pred obnovou skontroluj oba uzly.
4. Kit vyžaduje úplný checkout vrátane `surebet/coop`. Po samostatnom schválení
   aktivácie musí každý zúčastnený producent dostať `SUREBET_COOP_SOCKET` s absolútnou
   cestou `state/permit.sock`; natívny aj totožné `SUREBET_NATIVE_STOP_FILE`.
   Vylúč paralelné nezapojené zberače. Prispôsob cesty v `tools/coop-macos/sk.arbit.prematch-coop.plist`;
   šablóna LaunchAgentu je zakázaná a bez automatického reštartu. Pred aktiváciou
   skontroluj `plutil -lint` a schválené nastavenia na oboch uzloch.
5. Až po schválení nastav `enabled: true`, spusti `python -m surebet.coop <súkromná-konfigurácia>`
   najprv na proxmox2, potom na Macu (pri použití LaunchAgentu povoľ šablónu a spusti ju manuálne).
   Spusti zapojených producentov. Pre Scanner a Inspector na každom stroji nastav daný kľúč
   v `INGEST_REMOTE` výlučne na `http://127.0.0.1:<export_port>` a `INGEST_REQUIRE_REMOTE=1`.
   Producent používa svoj pôvodný lokálny export. Na oboch čítačoch over čerstvé natívne výbery
   aj presnú revalidáciu. Zber sa nesmie rozbehnúť bez platného guardu.
6. Návrat: zastav oba zapojené zberače, potom koordináciu. Po vypršaní prenájmu obnov
   pôvodný export a odstráň voľbu socketu iba u jediného pôvodného producenta.
   Zachovaj zákazy, guard, naučené tempo aj históriu.

Offline z dočasného adresára s `PYTHONPATH` na koreň: `python -m unittest surebet.coop.tests surebet.coop.tests_pair`,
`python -m surebet.coop.simulation`. Pre Node: `node --test <repo>/tools/bet365-cdp/test-coop-permit.mjs`.

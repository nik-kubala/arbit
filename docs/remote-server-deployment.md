# Remote-server nasadenie zberačov (Debian 13, `surebet-server`)

Návod na samostatný Linux server, na ktorom bežia zberače kurzov, scanner a Inspector bez MacBooku.
Vetva: `feat/remote-server-deployment` (ďalšie súvisiace vetvy `feat/remote-server-*`).

> Stav dôkazov: všetko tu je **implementované a offline overené** (testy, mocky, kontajner Debian trixie),
> ale **nič z toho ešte nebežalo na skutočnom serveri ani proti skutočným stávkovkám**. Čo treba overiť
> naživo, je v časti [Živé overenie](#čo-treba-overiť-naživo). Trial `surebet-trial-*` z
> `docs/fortuna-tipos-linux.md` ostáva nedotknutý; nový strom má vlastné cesty, používateľa a jednotky.

Pre `proxmox2` po migrácii platí postup [Ručná prevádzka](#ručná-prevádzka-na-proxmox2).
Nižšie uvedené pôvodné príkazy k celému targetu ho nenahrádzajú.

## Architektúra

```mermaid
flowchart LR
  subgraph prehliadače [Xvfb + Chromium, každý vlastný profil]
    B1[browser@bet365<br/>CDP 9222 + Zap rozšírenie]
    B2[browser@prematch<br/>CDP 9223]
    B3[browser@tipsport-live<br/>bez CDP, feed rozšírenie]
  end
  A1[automat@bet365<br/>node main.mjs] -- CDP --> B1
  A2[automat@prematch<br/>node main.mjs] -- CDP --> B2
  B1 -- Zap rámce --> R1[bet365-receiver :8771]
  A1 -- DOM telemetria / odmietnutie --> G
  A2 -- odpovede stávkoviek --> G[cdp_gateway :8780]
  B3 -- LE/LMEG --> R2[tipsport-receiver :8765]
  F[fortuna :8770] & T[tipos :8772] & R1 & R2 & G -- /odds/v1 --> S[scanner]
  F & T & R1 & R2 & G -- /odds/v1 + /api/status --> I[Inspector :8790]
  M[monitor] -- status.json --> I
```

| Rola | Jednotka | Port (len 127.0.0.1) | Stávkovka / zdroj |
|---|---|---|---|
| Fortuna (natívne, bez zmeny) | `surebet-server-fortuna` | 8770 | `Fortuna` |
| Tipos (natívne, bez zmeny) | `surebet-server-tipos` | 8772 | `Tipos` |
| Bet365 prehliadač | `xvfb@bet365`, `browser@bet365` | CDP 9222, VNC 5901, displej :91 | – |
| Bet365 automat (navigácia) | `automat@bet365` | – | DOM = len telemetria |
| Bet365 príjem Zap | `surebet-server-bet365-receiver` | 8771 | `Bet365` LIVE + PREMATCH |
| PREMATCH prehliadač | `xvfb@prematch`, `browser@prematch` | CDP 9223, VNC 5902, :92 | – |
| PREMATCH automat | `automat@prematch` | – | Niké, DOXXbet, Tipsport, Synottip, Stake, (Chance) |
| CDP brána | `surebet-server-gateway` | 8780 | `NikeSK`, `DOXXbet`, `TipsportSK/prematch-cdp`, `Synottip`, `Stake` |
| Tipsport LIVE prehliadač | `xvfb@tipsport-live`, `browser@tipsport-live` | bez CDP, VNC 5903, :93 | – |
| Tipsport LIVE príjem | `surebet-server-tipsport-receiver` | 8765 | `TipsportSK/live` |
| Scanner | `surebet-server-scanner` | – | číta všetkých cez `/odds/v1` |
| Inspector | `surebet-server-inspector` | 8790 | prehľad + záložka **Prevádzka** |
| Monitor CPU/RAM | `surebet-server-monitor` | – | `/var/lib/surebet-server/monitor/status.json` |
| Upratovanie | `surebet-server-housekeeping.timer` | – | dumpy a logy automatov, rotácia append-only súborov služieb |
| VNC na požiadanie | `surebet-server-vnc@<inštancia>` | 5901–5903 | – |
| Firewall (voliteľný) | `surebet-server-firewall` | – | loopback porty len root + služba |

Jednotky (okrem `vnc@`) majú `PartOf=` a `WantedBy=surebet-server.target`: `surebetctl stop|start|restart`
pôsobí na celý strom. Poradie: `xvfb@ → browser@ → automat@` a brána pred automatom (`After=`), receivery a
brána pred scannerom a Inspectorom. Závislosti sú `Wants=` + `Upholds=` (nie `Requires=`): po páde Xvfb ho
prehliadač drží v behu a sám sa reštartuje (`Restart=always` – Chromium po strate X skončí kódom 0), po páde
prehliadača či brány automat beží ďalej, znova sa pripojí a `Upholds=` prehliadač spustí. S `Requires=` ostal
prehliadač po páde Xvfb dole (overené na serveri, `systemctl kill --signal=SIGKILL`). Ručne zastavený prehliadač
automat hneď znova spustí – zastavuj celú trojicu (`surebetctl disable …`) alebo target. Každá služba má
pripravenosť `ExecStartPost=surebet-wait …` (X socket, CDP `/json/version`, HTTP `/healthz`,
`/status`), takže závislá služba sa nespustí skôr. Fortuna/Tipos aj brána preto čakajú na
neautentifikovaný `GET /healthz` (readiness), nie na `/odds/v1/sources` – ten by s `INGEST_REMOTE_TOKEN`
vrátil 403 a systemd by zabil funkčný zberač. Receivery (`bet365`, `tipsport-live`) majú `/status`
bez tokenu (kontroluje sa iba `Host`).

### Prečo práve takto (overené voči kódu)

- **Natívne Fortuna/Tipos ostávajú, ako sú** (`python -m surebet.ingestion serve`, ten istý príkaz ako v triale).
- **Zber ostatných stávkoviek = existujúci Node/CDP automat z `main`** (`tools/bet365-cdp/main.mjs`).
  Nepísali sme nové scrapery: automat dostal iba izolovaný dátový adresár (`SUREBET_DATA_DIR`,
  `SUREBET_CONFIG`), `collect_all` (bez orezávania odpovedí), rešpektovanie `plan.disabled`, hlásenie
  401/407/challenge a 413 ako chybu. Pôvodný panelový endpoint `/api/ingest` nahrádza
  **CDP brána** (`surebet/cdp_gateway`), ktorá rovnaké volania prijme, smeruje ich podľa hostiteľa do
  balíčkov `surebet/bookmakers/<kľúč>/cdp_source.py` a exportuje kontrakt `surebet-odds/1` na `/odds/v1`.
- **Bet365 má vlastný profil**: prihlásenie, `standalone` plánovač a Zap rozšírenie; v histórii 4 okná
  ≈ 3 jadrá (docs/bet365-cdp.md). Kurzy Bet365 berieme **len zo Zap rámcov** cez receiver 8771
  (nie z DOM, nie z PulseScore). DOM odpovede automatu brána iba počíta (telemetria) a z
  `__surebet_blocked` ukladá odmietnutie. Automat naviguje na `https://www.bet365.com`
  (`SUREBET_BET365_ORIGIN` v `automat-bet365.env`; predvolene by išiel na `www.365365104.com`, kde
  rozšírenie nezbiera) a rozšírenie má **automatický režim**: operátor ho raz zapne v popup okne
  (uloží sa v profile), potom sa pasívny zber sám pripojí ku každej Bet365 karte, aj po recyklácii
  kariet automatu. Po 401/403/429 alebo blokácii sa automaticky znova nepripojí, kým ho operátor
  ručne nevypne a nezapne.
- **Ostatné PREMATCH stránky zdieľajú jeden profil 9223**: jeden automat, pravidlá tempa sú v
  zberačoch (≤ 1 req/s na stránku). Šablóna `deploy/automat/prematch.json` to vynucuje explicitne
  (`nike_rps`, `doxx_rps`, `stake_rps`, `synottip_rps` = 1); Tipsport má v kóde pevný strop 1 req/s,
  Chance 1/3 req/s. **Existujúci** `automat/prematch/config.json` sa pri nasadení neprepisuje, takže
  bez týchto kľúčov platia predvolené hodnoty zberačov (Niké 5, DOXXbet 1,2, Stake 2, Synottip 5 req/s)
  – pri aktualizácii ich doplň ručne, nasadenie tempo samo nezníži. Ak sa ukáže nespoľahlivosť, druhý
  profil = ďalšia inštancia `browser@/automat@` s vlastným `browser-<meno>.env` a `automat-<meno>.env`.
- **Tipsport LIVE**: tretí profil bez CDP portu (rozšírenie číta pasívne cez `chrome.debugger`
  otvorenú kartu `/live`), receiver 8765. PREMATCH Tipsportu ide cez bránu ako zdroj `prematch-cdp`;
  receiver vlastný PREMATCH exportuje ako nepoužiteľný, takže nevznikajú dvaja aktívni producenti.
- **Xvfb + headed Chromium** (Debian balík `chromium`, ktorý stále podporuje `--load-extension`;
  značkový Chrome 137+ ho zrušil). X server má MIT cookie (`/var/lib/surebet-server/x11/<inštancia>.xauth`),
  žiadne `-ac` ani TCP.
- **systemd, nie Docker**: trial už dokázal model (UMask, NoNewPrivileges, env 0600), prehliadač
  potrebuje vlastný sandbox (Docker by ho vypol alebo vyžadoval privilegovaný kontajner).

## Rozloženie na serveri

| Cesta | Vlastník | Obsah |
|---|---|---|
| `/opt/surebet-server/releases/<rev>/` | root, len na čítanie | kód z `git archive`, vlastný `venv/`, `REVISION`, `pip-freeze.txt` |
| `/opt/surebet-server/current` → `releases/<rev>` | root | aktívna verzia (atómový symlink) |
| `/opt/surebet-server/previous` | root | rev na rollback |
| `/opt/surebet-server/node/current` | root | Node 22.21.1 (SHA256 pin v `install.sh`) |
| `/etc/surebet-server/*.env` | root 0600 | konfigurácia rolí (šablóny z `deploy/env`, nikdy sa neprepisujú) |
| `/etc/surebet-server/secrets.env` | root 0600 | `CDP_INGEST_TOKEN` = `SUREBET_TOKEN` (vygenerované raz) |
| `/etc/surebet-server/sources.conf` | root | zapnuté zdroje (jeden na riadok) – prežije reštart aj nasadenie |
| `/etc/surebet-server/scanner-sources.env` | root | generuje `surebetctl` (`BOOKMAKERS`, `INGEST_REMOTE`) |
| `/etc/surebet-server/extensions.env` | root | ID rozbalených rozšírení (`BET365_EXT_ID`, `TIPSPORT_EXT_ID`) |
| `/var/lib/surebet-server/` | `surebet-server` 0700 | stav: `gateway/sites.json`, `locks/`, `profiles/<inštancia>/`, `automat/<meno>/`, `inspector/history`, `monitor/`, `fortuna/`, `tipos/`, `scanner/`, `x11/`, `vnc/` |
| `/opt/surebet-server/extensions/` | root 0755 | kópie rozšírení z aktívnej verzie (stabilná cesta = stabilné ID); mimo stavu služby, lebo Chromium ich načíta s prihlásením |

Kód je root-owned a služby ho nemôžu meniť (`ProtectSystem=strict`, zapisovať smú len svoj
`ReadWritePaths`). Profily prehliadačov obsahujú prihlásenie – sú to tajomstvá.

## Inštalácia (root, idempotentná)

Lokálne (Mac, v tomto worktree) pripraví balík a vypíše presné príkazy; **server nekontaktuje**:

```bash
deploy/deploy.sh            # alebo deploy/deploy.sh <commit>; necommitnuté zmeny v balíku nie sú
```

Na serveri (prvýkrát):

```bash
scp /tmp/surebet-server-<rev>.tgz root@<server>:/root/
ssh root@<server>
sha256sum /root/surebet-server-<rev>.tgz          # porovnaj s výpisom deploy.sh
mkdir -p /root/surebet-src && tar -xzf /root/surebet-server-<rev>.tgz -C /root/surebet-src
bash /root/surebet-src/deploy/install.sh --firewall  # apt balíky, používateľ, adresáre, Node, šablóny
bash /root/surebet-src/deploy/bin/surebet-release deploy <rev> /root/surebet-server-<rev>.tgz
```

`install.sh` voľby: `--skip-apt` (balíky už sú), `--skip-node` (bez automatov), `--firewall`
(pripraví `/etc/surebet-server/firewall.nft`; aktivuje sa až `systemctl enable --now surebet-server-firewall`).
Opakované spustenie nemení existujúce `.env`, `secrets.env`, `sources.conf` ani profily.

Balíky: `python3 python3-venv chromium xvfb xauth x11vnc fonts-liberation fonts-dejavu-core curl
ca-certificates xz-utils nftables`. Python ≥ 3.11 (Debian 13 má 3.13).

## Nasadenie, aktualizácia, rollback

```bash
surebet-release deploy <rev> <balík.tgz>   # build do releases/.build-<rev>, venv, compileall,
                                           # node --check, offline testy ako surebet-server → aktivácia
surebet-release deploy <rev> <tgz> --no-self-test   # len núdzovo
surebet-release releases                   # zoznam, * = current
surebet-release rollback                   # na /opt/surebet-server/previous
surebet-release rollback <rev>             # na konkrétnu verziu
surebetctl deploy|rollback|releases …      # to isté cez surebetctl
```

Aktivácia: nainštaluje jednotky z `deploy/systemd` (zmaže zastarané `surebet-server-*`), skopíruje
rozšírenia do `/opt/surebet-server/extensions` (do dočasného adresára, overí `manifest.json`, až potom
atómovo prepne; pri chybe ostane stará kópia), prepíše `extensions.env`, atómovo prepne `current`,
`daemon-reload` a reštartuje jednotky, ktoré sú `active`, a **vždy** aj tie, ktoré sú `failed` a zároveň
`enabled` (`reset-failed` pred reštartom) – takže rollback vráti aj služby, ktoré zlá verzia nechala v
`failed`, vrátane prehliadača a Xvfb (výnimky „nereštartuj“ platia len pre zdravé jednotky, inak by
prehliadač ostal dole). Keď beží `surebet-server.target`, spustí aj zapnuté (`enabled`) jednotky, ktoré
sú `inactive` – napr. ručne zastavené; po
`surebetctl stop` (target neaktívny) sa neaktívne jednotky nespúšťajú. `vnc@` (`static`, zapína ho len operátor)
sa nikdy nevzkriesi; zlyhanie jednotky, ktorá sa nereštartuje (`vnc@`, vypnutá služba), sa nemaže a
aktiváciu zastaví ako chyba (oprav ju alebo `systemctl reset-failed JEDNOTKA`). Zdravé prehliadače sa
reštartujú len keď sa zmenilo ich rozšírenie (inak ostanú prihlásené). Aktivácia skončí chybou, ak je po
5 s niektorá jednotka `failed`, nie je `active` (napr.
`Type=simple` proces spadol a jednotka je v `activating (auto-restart)`) alebo má `NRestarts` > 0 (ručný
reštart počítadlo vynuluje, takže každý automatický reštart v okne je pád); vtedy sa `prune` nespustí.
`Type=oneshot` jednotky sa v tomto kroku nekontrolujú podľa `is-active` (po úspechu sú `inactive`), ich
zlyhanie odhalí kontrola `failed`.
Neúspešný build alebo test sa neaktivuje. Ponechá posledných 5 verzií, nikdy nezmaže `current` ani
`previous`; revízia začínajúca bodkou sa odmietne (pracovné adresáre `.build-*`). Súbežné nasadenia
blokuje `flock`.

Na `proxmox2` použi `surebet-release deploy REV BALÍK --offline`. Tento režim odmietne nasadenie,
ak je zber schválený alebo beží niektorá ne-core jednotka (okrem samostatného firewallu).
Aktivácia znovu overí predpoklady a reštartuje iba core; nespustí neaktívny scanner ani zberače.
Pri prechode zo staršej verzie spusti nový `deploy/bin/surebet-release` z overeného balíka,
pretože starý príkaz `--offline` nepozná. Rollback po `surebetctl collection off`:
`surebet-release rollback --offline`. Predchádzajúca verzia nemusí mať produkčnú stráž hostiteľa;
po rollbacku ju nechaj bez schválenia zberu.

### Inspector počas aktívneho zberu

Na samostatnú aktualizáciu klienta použi skript z overeného release balíka:

```bash
./deploy/bin/surebet-release stage "$REV" "$TARBALL"
./deploy/bin/surebet-release publish-inspector-app "$REV"
./deploy/bin/surebet-release inspector-apps
```

`stage` pripraví adresár vydania, ale nezmení `current`, `previous`, jednotky ani konfiguráciu.
`publish-inspector-app` atómovo vymení iba `surebet/inspector/static/app.js` v bežiacej verzii
a uloží originál s kontrolným súčtom. Použi ho iba s klientom kompatibilným so starým API.
Na návrat klienta bez reštartu použi `./deploy/bin/surebet-release rollback-inspector-app`
(predvolene vráti klienta aktuálne bežiaceho vydania, nie vydania použitého ako zdroj).
Serverový vzorkovač vyžaduje neskoršiu aktiváciu/reštart; samotné publikovanie klienta ho **nespustí**.
Počas aktívneho zberu nepouži `deploy` ani `activate`; tie prepínajú vydanie a reštartujú jednotky.

## Konfigurácia

- Role: `/etc/surebet-server/<rola>.env` (šablóny `deploy/env/*.env.example`). Zmena = reštart danej jednotky.
- Automaty: `/var/lib/surebet-server/automat/<meno>/config.json` (predvolené `deploy/automat/*.json`
  sa skopírujú iba ak chýbajú). PREMATCH automat **musí mať `"collect_all": true`** – orezané odpovede
  balíčky odmietnu (`parse_error`). `ExecStartPre` overí `SUREBET_REQUIRE_PLAN=1` (bez neho jednotka
  odmietne štart – fail closed), JSON, neprázdne `sites` a token.
- `SUREBET_REQUIRE_PLAN=1` (v oboch `automat-*.env`): automat sa vopred hlási do režimu brány – do
  prvého platného plánu (max. 30 s starý, so zoznamom `disabled`) nezbiera **nič** a bez čerstvého
  plánu zakáže všetko. Bez premennej sa do režimu brány prepne až plánom, ktorý `disabled` obsahuje
  (starý panel sa správa ako doteraz). Miestne odmietnutia si automat pamätá v
  `automat/<meno>/denied.json`; zruší ich až plán brány postavený po tom, čo brána hlásenie naozaj
  prevzala (`accepted`/`site_disabled` v odpovedi `__surebet_blocked`), teda operátor cez
  `surebetctl resume <stránka>`. Neprevzaté hlásenie zákaz neruší ani keď stránka v `disabled` je –
  hlásenie sa doručuje ďalej a zber sa bez vedomia brány neobnoví.
- `SUREBET_BOOKMAKERS_CONFIG`: bez neho platí pôvodné rozdelenie rolí. S ním chýbajúci záznam alebo
  `enabled: false` vypína zdroj aj pri explicitnom štarte. Brána a PREMATCH automat odvodia stránky
  z povolených CDP zdrojov; Fortuna a Tipos ostávajú natívne. Perzistentné odmietnutie má stále veto.
  Konfigurácia sa číta pri štarte: najprv zastav dotknuté služby, zmeň spoločný súbor a pri najbližšom
  schválenom štarte použi rovnakú cestu pre všetky roly. `sources.conf` je inventár jednotiek a exportov,
  nie výnimka z `enabled`. `surebetctl enable` zdroj zakázaný v centrále nezapne.
  Inspector ukáže samostatne `disabled`, `blocked`, `stopped`, `unavailable`, `healthy`; blokáciu vie
  zobraziť aj z `SUREBET_SITE_STATES_FILE`, keď brána nebeží.
- **Plán nemá kruhovú závislosť.** Brána vydá platný plán (`at` + `disabled`) hneď po štarte, aj bez
  jediného zachyteného kurzu a bez scannera; `wanted`/`hot` sú len doplnok k vlastnému objavovaniu zberača
  (zoznamy športov sa čítajú bez plánu, detaily sa doplnia, keď zoznamy pribudnú). Scanner a Inspector
  bránu iba čítajú, brána od nich nič nečaká; systemd poradie je `xvfb → browser → automat` a
  `gateway → automat` (`Wants` + `After`), scanner/Inspector len `After` – žiadny cyklus. Ak brána nebeží,
  automat čaká (každú sekundu skúša, každých 30 s to zapíše do logu a `status.json`) a nič nezbiera.
  **Stake** uprednostňuje turnaje s párom v bráne; pri `collect_all` ho mimo plánu dopĺňa rotácia.
- Scanner: `scanner.env` drží bezpečné predvoľby (PulseScore vypnutý, `LIVE_ENABLED=0`, všetky
  `TELEGRAM_*` prázdne, `INGEST_REQUIRE_REMOTE=1`). PREMATCH má inkrementálne párovanie aj
  výpočet, LIVE má plný prepočet. Scanner aj Inspector používajú spoločný
  `/var/lib/surebet-server/identity/match_registry.sqlite3`. Pred zapnutím tipov vykonaj
  [inicializáciu a kontrolu registra](verified-event-identity.md#prevádzka). `BOOKMAKERS`/`INGEST_REMOTE` prepisuje
  `scanner-sources.env`. `INGEST_REQUIRE_REMOTE=1` = scanner odmietne (log + adaptér sa nespustí) každú
  stávkovku v `BOOKMAKERS`, ktorá nemá `INGEST_REMOTE` a zbierala by priamo v procese scanneru – na
  serveri tak nevznikne druhý producent popri službe `fortuna`/`tipos`.
- `INGEST_REMOTE` podporuje viac producentov jednej stávkovky oddelených `|`
  `tipsport=http://127.0.0.1:8765|http://127.0.0.1:8780`). Rovnaký zdroj (`bookmaker/source`) z dvoch
  URL scanner aj Inspector označia `duplicate_producer` a zdroj je nepoužiteľný. Vlastníctvo zdroja drží
  posledná úspešná odpoveď `/sources` daného producenta: jeho výpadok (timeout, 503) duplicitu nezruší,
  takže sa kurzy druhého producenta nevrátia do arbitráže – vyvráti ju až úspešná odpoveď bez zdroja.
- Jeden aktívny producent na stávkovku a režim: brána (`serve --state-dir /var/lib/surebet-server/gateway`),
  receivery aj in-process adaptéry držia `flock` v `INGEST_LOCK_DIR=/var/lib/surebet-server/locks`;
  názov zámku je `<Stávkovka>-<prematch|live>.lock` (napr. `TipsportSK-live.lock` drží tipsport receiver,
  `Bet365-live.lock` a `Bet365-prematch.lock` bet365 receiver). Scanner berie režimy z postaveného adaptéra
  (konfigurácia), takže `FORTUNA_LIVE=0`/`TIPOS_LIVE_SEC=0` nedrží `FortunaSK-live.lock`/`Tipos-live.lock`
  a LIVE receiver tej istej stávkovky môže bežať popri ňom. Druhý proces skončí kódom 1 a
  `StartLimitBurst` zastaví nekonečné reštarty.
- Tipsport PREMATCH: kurzy pre arbing idú **len** z brány ako zdroj `prematch-cdp`; natívny PREMATCH
  snapshot receivera 8765 je označený `usable=false`, takže nevzniká konflikt `multiple_producers`.
- `REFERENCE_ONLY_BOOKS` (predvolene `bet365`): tip s nohou Bet365 je len **predbežný**
  (`reference_only`), nikdy potvrdený – kým operátor `REFERENCE_ONLY_BOOKS` v `scanner.env` nevyprázdni.
  `PRIVATE_BOOKS` (predvolene `stake`) chodia len do súkromných chatov (`ALERT_CHAT_IDS`), nikdy do
  platenej skupiny.

## Zapnutie a vypnutie zdrojov

Želaný stav je v `/etc/surebet-server/sources.conf` a platí aj po reštarte servera.

```bash
surebetctl sources                      # čo je zapnuté
surebetctl enable fortuna tipos         # natívne (jednotka na zdroj)
surebetctl enable nike doxxbet          # stránky CDP brány (spustí aj prehliadač/automat prematch)
surebetctl enable tipsport              # Tipsport PREMATCH cez bránu
surebetctl enable chance                # doplnok Tipsportu (len s tipsport; identita TipsportSK)
surebetctl enable tipsport-live         # Tipsport LIVE profil + receiver
surebetctl enable bet365                # Bet365 profil + automat + receiver
surebetctl disable stake                # vypne a zapíše stav (odmietnutie brány ponechá)
surebetctl resume nike                  # jediná cesta z odmietnutia (denied/rate_limited/auth_required/challenge)
surebetctl apply                        # zosúladí jednotky, stavy brány a scanner-sources.env
surebetctl core on                      # monitor, Inspector, housekeeping
surebetctl scanner on|off
surebetctl start|stop|restart           # celý surebet-server.target (graceful: SIGINT/SIGTERM, TimeoutStopSec)
surebetctl status                       # jednotky + stav stránok + ingest podľa Inspectora + alarmy
surebetctl logs surebet-server-gateway.service 200
```

### Ručná prevádzka na proxmox2

Na Macu otvor serverovú konzolu:

```bash
ssh proxmox2
```

Na serveri ako root skontroluj revíziu, dostupný výkon a stav zdrojov. Kľúče tempa sú v
`/var/lib/surebet-server/automat/prematch/config.json`; pre tento host majú byť všetky štyri `1`.
Fortuna využíva existujúci rozpočet 4 HTTP požiadavky/s (minimálny odstup 0,25 s).
`FORTUNA_PREMATCH_MAX_RPS=10` je len technický strop, na `proxmox2` nastavený v
`99-zzzz-fortuna-technical-rate.conf`. Nezvyšuje adaptívne tempo ani oprávnenie na
zber. Tempo nad 4/s neaktivuj bez doloženého oprávnenia pre zdroj a režim;
pri zmene technického stropu nemaž `native_rate.json`.
Význam stropov a metriky Inspectora sú v [samostatných tempách](adaptive-bookmaker-rates.md).

```bash
surebet-release releases
surebetctl collection check
surebetctl status
python3 - <<'PY'
import json
from pathlib import Path

cfg = json.loads(Path("/var/lib/surebet-server/automat/prematch/config.json").read_text())
keys = ("nike_rps", "doxx_rps", "stake_rps", "synottip_rps")
assert cfg.get("collect_all") is True and all(cfg.get(k) == 1 for k in keys)
print({k: cfg[k] for k in keys})
PY
systemctl show surebet-server-{inspector,scanner}.service \
  -p CPUQuotaPerSecUSec -p CPUQuotaPeriodUSec -p MemoryHigh -p MemoryMax -p MemorySwapMax
```

Pri štarte zvoľ dostupný PREMATCH: Fortuna, Tipos, Niké a Stake. DOXXbet ponechaj vypnutý.
Bet365 je voliteľná referencia; automat sa pred štartom vypne, aby nepristupoval k prihláseniu bez operátora.
Chance (`denied`, 403), Synottip (`auth_required`, 401) a Tipsport (`rate_limited`, 429)
neobnovuj. Chance je len pomocný kanál Tipsportu. Príkaz `apply` zámerne vypíše existujúce odmietnutia.

Z Macu spusti všetko jedným príkazom (po kontrole vyššie):

```bash
ssh proxmox2 'surebetctl core on &&
  surebetctl disable bet365 doxxbet &&
  surebetctl collection on &&
  surebetctl apply &&
  surebetctl scanner on &&
  surebetctl status'
```

`collection on` spustí len stráž a až jej `READY=1` pustí závislé jednotky. Nedostupné systémové
metriky, voľná RAM pod 12 GiB, host CPU PSI `some avg10` aspoň 20 %, memory PSI `some avg10`
aspoň 1 % alebo nový swap-out zastavia scanner i zberače. Ak stráž vypadne alebo prestane odpovedať,
systemd ich tiež zastaví a odoberie schválenie. Stráž sa sama neobnoví. Natívny PREMATCH po 401/403/429
uloží samostatný `ACCESS-STOP` v dátach zdroja; CDP odmietnutia naďalej drží brána a automat.
Ostatné zdroje pri odmietnutí jednej stávkovky pokračujú.

`apply` už štartuje bránu, natívne collectory a CDP automat v poradí s kontrolou pripravenosti.
Tento postup nepotrebuje ručné pauzy ani obchádzanie stráže počas štartu.

Inspector číta lokálne exporty a zároveň počúva na `127.0.0.1:8791` pre autentifikovaný príjem.
Lokálne exporty natívnych zberačov (vrátane boostu) používajú root-only
`/etc/surebet-server/odds-export.env`. Tokeny vzdialených producentov Inspectora sú samostatné;
lokálne collectory ich nepotrebujú. Začiatok zberu ≠ aktuálne použiteľné kurzy; čakaj na `ingesting=True`.

**Voliteľný Bet365:** iba ak brána nehlási odmietnutie. Priprav prehliadač a receiver bez automatu:

```bash
surebetctl collection on &&
systemctl start surebet-server-bet365-receiver.service surebet-server-browser@bet365.service &&
surebetctl vnc bet365 on
```

Na Macu v druhom termináli:

```bash
ssh -o ExitOnForwardFailure=yes -N -L 127.0.0.1:15901:127.0.0.1:5901 proxmox2
```

VNC klient pripoj na `127.0.0.1:15901`. V profile Bet365 sa prihlás ručne, ak treba. V popupe
rozšírenia zapni automatický režim, iba ak nie je zastavený pre odmietnutie. Potom na serveri:

```bash
surebetctl vnc bet365 off
surebetctl enable bet365
```

Bet365 ostáva `reference_only`. Ak prihlásenie neprejde alebo brána odmietne zdroj, nespúšťaj automat.

**Voliteľný LIVE scanner:** nasledujúce zapne plný LIVE prepočet nad už dostupnými exportmi,
nie nové zberače ani vyššie tempo. V tomto stave môže mať LIVE iba Bet365; jeden referenčný zdroj
nestačí na arbitráž. Natívne Fortuna/Tipos LIVE ostávajú vypnuté a Tipsport LIVE nezapínaj pri
nevyriešenom odmietnutí. Na serveri:

```bash
d=/etc/systemd/system/surebet-server-scanner.service.d
install -d -m 0755 "$d" &&
t=$(mktemp /etc/surebet-server/.scanner-live.XXXXXX) &&
printf 'LIVE_ENABLED=1\nARB_INCREMENTAL_LIVE=0\n' > "$t" &&
chmod 0600 "$t" && mv -f "$t" /etc/surebet-server/scanner-operator-live.env &&
t=$(mktemp "$d/.live.XXXXXX") &&
printf '[Service]\nEnvironmentFile=/etc/surebet-server/scanner-operator-live.env\n' > "$t" &&
chmod 0644 "$t" && mv -f "$t" "$d/90-operator-live.conf" &&
systemctl daemon-reload &&
systemctl restart surebet-server-scanner.service
```

Návrat k PREMATCH bez LIVE:

```bash
rm -f /etc/systemd/system/surebet-server-scanner.service.d/90-operator-live.conf
systemctl daemon-reload
systemctl try-restart surebet-server-scanner.service
```

**Inspector na Macu:** v samostatnom termináli nechaj otvorený tunel a otvor
`http://127.0.0.1:18790/`. Záložka **Prevádzka** ukazuje čerstvosť, objemy a zdroje; karta
arbitráže Inspectora má vlastný výpočet, nie výstup služby scanner.

```bash
ssh -o ExitOnForwardFailure=yes -N -L 127.0.0.1:18790:127.0.0.1:8790 proxmox2
```

**Kontrola na serveri:** spusti vybrané príkazy samostatne. Staré `state.json` nie je aktuálny sken;
porovnaj čas `updated`, príležitosti čítaj oddelene od predbežných.

```bash
watch -n 15 surebetctl status
```

```bash
journalctl -f -u surebet-server-collection-guard.service -u surebet-server-scanner.service \
  -u surebet-server-fortuna.service -u surebet-server-tipos.service \
  -u surebet-server-automat@prematch.service -u surebet-server-automat@bet365.service
```

```bash
curl -fsS http://127.0.0.1:8790/api/host | python3 -m json.tool
python3 - /var/lib/surebet-server/scanner/state.json <<'PY'
import json, sys
from datetime import datetime

with open(sys.argv[1]) as f:
    data = json.load(f)
print("Posledný sken:", datetime.fromtimestamp(data["updated"]).astimezone().isoformat())
for key in ("surebets", "provisional"):
    print(key, len(data.get(key, [])))
    for item in data.get(key, [])[:10]:
        print(json.dumps(item, ensure_ascii=False))
PY
```

**Zastavenie:** nezastavuj celý target, aby ostali Inspector, monitor a housekeeping.
`collection off` odoberie schválenie a zastaví aj prehliadače a VNC; nemení zoznam zdrojov ani odmietnutia.

```bash
surebetctl collection off
surebetctl status
```

Zdroje: `fortuna tipos bet365 tipsport-live` (jednotky) a `nike doxxbet tipsport synottip stake chance`
(stránky brány). Vypnutá stránka brány ide do `plan.disabled` a automat na ňu nepošle ani jednu požiadavku.

Semantika (každá zmena beží pod jedným `flock` – `sources.conf` → stav brány → jednotky →
`scanner-sources.env` – takže súbežné `enable`/`disable` sa neprepíšu):

| Príkaz | Stránka `enabled`/`disabled`/bez záznamu | Stránka v odmietnutí (`denied`, `rate_limited`, `auth_required`, `challenge`) |
|---|---|---|
| `enable` | prepne na `enabled` | **nemení**, vypíše upozornenie a vráti kód 3 → použi `resume` |
| `disable` | prepne na `disabled` | ponechá odmietnutie (vypísané na stderr), kód 0 |
| `resume` | `enabled` = no-op; `disabled` = kód 3 → použi `enable` | prepne na `enabled` (jediná cesta) |

`enable` teda nikdy nezmaže čerstvé odmietnutie (403/429/výzva), ktoré zberač práve nahlásil.
Odmietnutie, ktoré automat doručí až po `disable`, sa zapíše aj do vypnutej stránky; neskorší
`enable` ho preto tiež nezmaže.

## Odmietnutie prístupu (403/429/challenge/prihlásenie)

Zberače rozlišujú technické chyby (timeout, 5xx, zatvorená karta → bežné opakovanie a
`Restart=on-failure`) od odmietnutia. Odmietnutie automat nahlási bráne značkou `__surebet_blocked`:

| Signál | Stav stránky | Čo sa deje |
|---|---|---|
| HTTP 403 / neznámy | `denied` | stránka v `plan.disabled`, zdroj nepoužiteľný, žiadne ďalšie požiadavky |
| HTTP 429 | `rate_limited` | to isté |
| HTTP 401/407, prihlásenie | `auth_required` | to isté |
| HTML namiesto API, výzva/CAPTCHA | `challenge` | to isté; Bet365 automat sa zastaví a čaká |

Stav sa ukladá do `/var/lib/surebet-server/gateway/sites.json` (atómovo) a platí po reštarte
služby aj servera. Zberač zapíše odmietnutie aj stránke vypnutej operátorom (`disabled`), aby ho
neskorší `enable` bez `resume` nezmazal; už zapísané odmietnutie neprepíše. Ak sa súbor nedá
zapísať, brána odmietnutie drží len v pamäti (do reštartu, aj keď operátor medzitým obnoví zálohu
bez tejto stránky) a odpovie `503 {"error": "denial_not_persisted"}` – automat si svoj miestny záznam
ponechá a hlásenie opakuje; po oprave súboru sa ďalší pokus uloží bez reštartu brány, a to prvé
podržané odmietnutie (neskoršie 429 neprepíše pôvodné 403). Nič sa neobchádza (žiadne proxy, rotácia,
rýchlejšie tempo). Návrat po ručnej kontrole (VNC):

```bash
surebetctl resume nike      # stránka brány
surebetctl resume bet365    # + reštart automat@bet365
```

## Prehliadače, profily, rozšírenia, VNC

- Profil: `/var/lib/surebet-server/profiles/<inštancia>/chromium`, `HOME` tiež v profile.
- Rozšírenia: aktívna verzia sa kopíruje do `/opt/surebet-server/extensions/{bet365-zap,tipsport-feed}`
  (`root 0755`, mimo stavu služby – strom v `/var/lib/surebet-server` by služba mohla vymeniť, hoci ho
  Chromium načíta s prihlásením);
  ID = sha256 cesty (`extensions.env`) a receivery prijímajú iba tento `Origin`. Na cieľovom serveri
  (25. 11. 2026, Chromium 156.0.8078.108 z Debianu pod Xvfb, staging) overené: service worker
  `chrome-extension://<BET365_EXT_ID>/background.js` beží s ID z `extensions.env`, Tipsport rozšírenie je
  v profile `tipsport-live` zapísané ako `location 8` (príkazový riadok) so správnou cestou; CDP aj VNC
  počúvajú iba na 127.0.0.1 (zvonku `connection refused`).
- Sandbox Chromium ostáva zapnutý. Deployed `surebet-browser` **odmietne** akýkoľvek
  `--no-sandbox`, `--disable-setuid-sandbox`, `--disable-seccomp-filter-sandbox` či
  `--disable-namespace-sandbox` v `BROWSER_EXTRA_FLAGS` (skončí kódom 1 so slovenskou hláškou), takže
  sa nedá obísť ani konfiguráciou. Na Debiane sandbox využíva neprivilegované user namespaces (SUID
  balík `chromium-sandbox` pod `NoNewPrivileges` nefunguje, preto sa neinštaluje).
  `surebet-browser` pred štartom skúsi `unshare -U true` a bez user namespaces prehliadač nespustí.
  Na serveri overené (Proxmox jadro 7.0.14-16-pve): `chrome://sandbox` v jednotke `browser@prematch` hlási
  „Layer 1 Sandbox Namespace, PID/Network namespaces Yes, Seccomp-BPF Yes – You are adequately sandboxed“.
- Zastavenie prehliadača: `ExecStop` zatvorí Chromium cez CDP `Browser.close`, ktorý uloží rozpracované
  cookies. Samotný SIGTERM ho ukončil za ~50 ms bez zápisu – cookie nastavená 3 s pred reštartom zmizla,
  po `Browser.close` ostala (overené na serveri). `tipsport-live` CDP nemá, tam platí len signál;
  po ručnom prihlásení cez VNC preto pred reštartom profilu bez CDP počkaj aspoň minútu.
- VNC na požiadanie (heslo náhodné, vypíše sa raz, počúva iba 127.0.0.1):

```bash
surebetctl vnc bet365 on            # vypíše heslo a tunel
ssh -N -L 5901:127.0.0.1:5901 root@<server>   # na Macu; potom VNC klient na localhost:5901
surebetctl vnc bet365 off
```

  S aktívnym firewallom sa na loopback porty dostane iba root a `surebet-server` – tunel teda
  otváraj ako `root@`. Bet365 prihlásenie robí iba operátor ručne cez VNC; heslá sa nikam neukladajú.
  V tom istom VNC sedení raz zapni v popup okne Bet365 rozšírenia „Automatický režim (server)“.
  Tipsport LIVE: cez VNC otvor `https://www.tipsport.sk/live` v profile `tipsport-live`.

## Monitoring

- **Inspector** `ssh -N -L 8790:127.0.0.1:8790 root@<server>` → `http://127.0.0.1:8790`, záložka
  **Prevádzka** (`/api/ops`): stav zberačov a stránok brány, PREMATCH/LIVE po stávkovkách, posledný
  úspešný zber a prijatie, vek dát, počty športov/zápasov/trhov/kurzov, odmietnuté dáta, konflikty
  producentov a CPU/RAM jednotiek z monitora (`/api/host`).
- `ingesting` = zdroj je použiteľný **a** má aspoň jeden práve platný kurz (otvorený trh, ktorý nie je po
  `max_age`, s aspoň jedným ponúkaným výsledkom). Bežiaca služba, `/healthz`, heartbeat ani prijaté zápasy
  nie sú dôkaz kurzov. `last_batch` v Prevádzke je čas poslednej dávky práve toho zdroja.
- Monitor (`surebet-host-status/1`) každých 15 s číta zo systemd `MemoryCurrent/Peak/Max`, CPU
  (% jedného jadra), stav jednotiek, disk `/var/lib/surebet-server`, záťaž hosta; alarmy pri blízkom
  `MemoryMax`, málo disku, `failed` jednotke.
- Priamo: `curl -s 127.0.0.1:8780/api/status` (brána), `python -m surebet.ingestion status`.

## Zdroje: namerané vs. odhad

Namerané (2 h PREMATCH trial na tomto serveri, 50ee906): Fortuna 719 MB špička / 16 CPU-min,
Tipos 1,5 GB / 6 CPU-min, scanner 1,2 GB / ~54 % jadra, dashboard ~2,06 GB, história 1,3 MB/min.
Historicky (Windows, docs/bet365-cdp.md): Bet365 Chrome 4 okná ≈ 3 jadrá, 3,4 → 6,6 GB za 40 min.

Služby Surebet nemajú vlastné stropy `CPUQuota`, `MemoryHigh` ani `MemoryMax`.
`CPUWeight=20` dáva výpočtovým službám nižšiu prioritu než službám s predvolenou váhou 100,
ale neobmedzuje využitie voľných jadier. `MemorySwapMax=0` bráni swapovaniu týchto služieb.
Stráž zastaví zber aj scanner pri voľnej RAM pod 12 GiB, host CPU PSI `some avg10` ≥ 20 %,
memory PSI `some avg10` ≥ 1 %, novom swap-oute alebo chybe merania. Inspector a monitor ostanú bežať.

Na `proxmox2` pri štarte PREMATCH v novembri 2026 Chromium spotrebovalo približne 10 CPU-sekúnd
za necelých 7 sekúnd. Kvóta 150 % spôsobila čakanie rendererov aj pri voľných jadrách.
Izolovaný A/B test skutočných systemd služieb s lokálnymi dátami a umelou záťažou troch kariet
zopakoval STOP pri host CPU PSI 24,57 %. Pri rovnakom teste s kvótou 300 % dosiahlo host CPU PSI
najviac 7,03 % a dáta všetkých piatich dostupných zdrojov prešli do Inspectora a scannera.
Ide o historický test pred odstránením kvót, nie o meranie reálnej prevádzky bez kvót.

**Odhad** (nie meranie) plnej prevádzky: 8–14 GB RAM a 3–4 jadrá v ustálenom stave.
Pri pridávaní zdrojov sleduj `MemoryPeak` v Prevádzke a rezervu pamäte hostiteľa.
Disk: história Inspectora ≤ 256 MB/stávkovku a 7 dní, pod 1 GB voľna sa nezapisuje;
profily prehliadačov 0,5–2 GB každý (odhad).

## Logy a disk

journald (hostiteľ `SystemMaxUse=200M`), jednotky `LogRateLimitIntervalSec=30s`/`Burst=1000`.
`housekeeping.timer` (každú hodinu): v `automat/*` maže `dumps/ shots/ record/` staršie ako 3 dni,
drží ich pod `SUREBET_AUTOMAT_LIMIT_MB` (200 MB) a rotuje `*.log` nad 20 MB. Ďalej rotuje append-only
`*.jsonl` a `*.log` v pracovných adresároch služieb (`scanner/`, `fortuna/`, `tipos/`, `gateway/`,
`receivers/*`): nad `SUREBET_JSONL_LIMIT_MB` (50 MB) premenuje na `<súbor>.1` (jedna kópia). Súbory
stavu (`sent.json`, `state.json`, `sites.json`, `ingest_status.json`, `*.lock`) sa nedotýka. Rotácia
premenovaním je bezpečná, lebo tieto zápisy otvárajú súbor v režime `a` pri každom zápise (napr.
`blocked_stats.jsonl` v `main.py`, `tips_tracking.jsonl` v `tracker.py`) – držaný deskriptor by inak
písal do zmazaného súboru. Ale `live_research.jsonl` si scanner rotuje sám pri 80 MB a Inspector
históriu drží inde (`--retain-*`).
Cache prehliadača `--disk-cache-size` 256 MB.

## Bezpečnosť

- Všetko počúva na `127.0.0.1`; brána odmietne štart bez `CDP_INGEST_TOKEN` (prehliadač navštevuje cudzie
  stránky, ktoré by inak mohli poslať falošné kurzy na localhost). `/odds/v1` mimo loopbacku iba s tokenom.
- Voliteľný nftables firewall: loopback porty 5901–5903, 8765, 8770–8772, 8780, 8790, 9222, 9223 smú
  použiť iba root a `surebet-server` (CDP port by inak dal ktorémukoľvek lokálnemu procesu ovládanie
  prihláseného prehliadača).

  Jednotka je `After=nftables.service`, `PartOf=nftables.service` a
  `ReloadPropagatedFrom=nftables.service`, takže `systemctl reload nftables` (a štart `nftables.service`)
  pravidlo znovu aplikuje (`ExecReload`). To funguje **len ak hostiteľ používa `nftables.service`**.
  Ak hostiteľský ruleset spravuje niečo iné (Proxmox `pve-firewall`/`proxmox-firewall`, Docker,
  Tailscale) a pri reloade robí `flush ruleset`, tabuľka `inet surebet_server` zmizne aj keď je naša
  oneshot jednotka `active` (systemd ju neznovu spustí). Vtedy po každom takom reloade over
  `nft list table inet surebet_server` a obnov ju `systemctl reload surebet-server-firewall` (alebo
  pravidlo vlož priamo do hostiteľského rulesetu). **Live overenie na serveri.**
- `UMask=0077`, `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`
  (X jednotky zdieľajú `/tmp` cez `JoinsNamespaceOf`; `xvfb@` si v súkromnom `/tmp` vytvorí
  `/tmp/.X11-unix` cez `ExecStartPre=!/usr/bin/install -d -m 1777 …` – `!` elevuje iba credentials,
  namespace ostáva súkromný, kým `+` by ho opustil), tajomstvá 0600, žiadne tokeny v logoch.

## Etapové testovanie na serveri

Každú etapu spúšťa až schválenie používateľa. Pri 403/429/výzve etapu zastav a zapíš okolnosti.

0. **Bez stávkoviek**: `install.sh`, `surebet-release deploy` (vrátane offline testov na serveri),
   `systemd-analyze verify /etc/systemd/system/surebet-server*`. Trial `surebet-trial-*` môže bežať ďalej:
   jeho dashboard drží 8790, preto v `inspector.env` nastav `INSPECTOR_PORT=18790` (tunel
   `ssh -N -L 18790:127.0.0.1:18790`); nové `fortuna`/`tipos` (8770/8772) v tejto etape nespúšťaj.
   Potom `surebetctl core on`, monitor alarmy. Replay bez stávkoviek:
   `python -m surebet.inspector.devsource --port 18770 --replay fortuna` (voľný port, dočasný adresár).
1. **Fortuna + Tipos** (natívne, už overené v triale): trial `surebet-trial-*` najprv zastaviť
   (dva producenti tej istej stávkovky = konflikt), potom `surebetctl enable fortuna tipos`,
   `surebetctl scanner on`; skontroluj Prevádzku (`ingesting`, vek, počty).
2. **Prehliadač bez stávkovky**: `systemctl start surebet-server-browser@prematch`, VNC, over sandbox
   (`chrome://sandbox`), CDP len na loopbacku (`ss -tlnp`).
3. **Jedna stránka brány** (napr. `nike`): `surebetctl enable nike`, sleduj `/api/status`, Prevádzku,
   odmietnuté dáta a CPU/RAM 30 min. Niké: v `status.package` porovnaj `menus_declared`/`menus_listed` a
   konce reťazcov (`ends`) – overí objav katalógu z `init-data/portal`, `limit=100` a či koreňové menu nesie
   celý šport (porovnaj počty s ligami).
4. **Ostatné PREMATCH stránky** postupne: `doxxbet`, `tipsport` (+`chance`), `synottip`, `stake`.
   Synottip: `status.package.passes` – úplné dávky so `Skip`, `pending` 0 (inak server `Top` oreže a zdroj ostane
   `complete=False`). Stake: druhá strana `fixtureList` s `offset: 50` (veľký turnaj) bez GraphQL chyby a obnova
   turnajov mimo plánu podľa `stake_all_sec`. Tipsport bulk pohľady sú v predvolenom `config.json` vypnuté
   (`"tipsport_bulk_views": []`): ich trhy zatiaľ nemajú doložený význam (do arbitráže nejdú), berú ~36 %
   rozpočtu 1 req/s a znižujú prietok detailov. Zapni najprv jeden pohľad (`["ASIAN_TOTAL_25"]`), ulož jednu
   odpoveď `POST /rest/offer/v3/offer` a over tvar (`docs` balíka tipsport, VERIFICATION.md); až potom zvyšok.
5. **Bet365**: `surebetctl enable bet365`, `surebetctl vnc bet365 on`, ručné prihlásenie, zapni
   automatický režim rozšírenia, over `curl 127.0.0.1:8771/status` (Zap rámce, PREMATCH potvrdenia)
   a že karty automatu majú v popup označenie „(auto)“. Súbeh `chrome.debugger` a cudzieho CDP klienta na
   tej istej karte je overený offline aj na serveri (Chromium 156, mock, `surebet.bookmakers.bet365.e2e_capture`);
   naživo ostáva overiť skutočnú stránku a prihlásenie.
6. **Tipsport LIVE**: `surebetctl enable tipsport-live`, VNC → `/live`, receiver `CONNECTED`.
7. **Scanner LIVE** (`LIVE_ENABLED=1` v `scanner.env`) a nakoniec Telegram (`TELEGRAM_*`), až po
   samostatnom schválení.

## Čo treba overiť naživo

Už overené na cieľovom serveri (staging 25. 11. 2026, bez stávkoviek): Chromium sandbox na Proxmox jadre,
`--load-extension` v Debian Chromium 156 na x86_64 (ID = `extensions.env`), Node v22.21.1 so SHA256 pre
`linux-x64`, jednotky systemd 257, VNC len cez SSH tunel, zotavenie po páde Xvfb/prehliadača/brány, riadené
zatvorenie prehliadača (cookies prežijú), rollback a návrat (~8 s), offline testy na serveri.
Offline (Chrome for Testing 149, mock) overený aj súbeh Zap rozšírenia s cudzím CDP klientom na tej istej
karte (`python -m surebet.bookmakers.bet365.e2e_capture`).

### Živý test 25. 11. 2026 (staging, ~60 min, všetkých 8 stávkoviek)

Namerané (Chromium 156 z balíka, revízie 63698c7 → 1f7643c počas testu):

- **Fungovalo naživo** (cesta stávkovka → zberač → surebet-odds/1 → Inspector → scanner): Fortuna,
  Tipos, Niké, DOXXbet, Synottip, Stake, Tipsport PREMATCH (`prematch-cdp`, do 429) a Tipsport LIVE
  (receiver `CONNECTED` po obnove karty). Scanner spájal udalosti medzi stávkovkami, 0 surebetov.
- **Odmietnutia, zastavené automaticky a neobnovené**: Chance 403 (po 15 s), Tipsport PREMATCH 429
  (po ~15 min pri 1 req/s; predtým ~340 ne-200 odpovedí bez známeho kódu – kód sa už zapisuje do `err`),
  Synottip 401 (po ~38 min).
- **Bet365 bez dát**: stránka sa načíta (menu), obsah ostane v načítavaní, Zap socket `socket_closed`,
  0 PREMATCH zápasov. Treba ručnú kontrolu cez VNC (prihlásenie / obmedzený obsah); nič sa neobchádza.
- **Zdroje servera nestačia na všetko naraz popri cudzích záťažiach**: CPU hostiteľa 93 % priemer,
  surebet ~1,65 jadra priemer (2,4 max), RAM surebet 9,1 GB priemer / 14,6 GB max. Swap búrky
  (Tipos na `MemoryHigh`) dvakrát spustili ochranu testu; preto `MemorySwapMax=0`, `CPUWeight=20` a vyššie
  limity Tipos/Fortuna/brány. Pri obmedzení CPU sa veľké snímky Fortuny/Tiposu serializujú desiatky
  sekúnd – scanner preto číta s 60 s timeoutom, Inspector so 120 s, `clock_skew` sa meria voči oknu
  požiadavky a rozbehnuté odpovede nedržia proces pri zastavení.
- **Niké**: plný katalóg (31 menu, 15 reťazcov) = 1018 zápasov / 58 tis. trhov, ale ~60 % trhov je po
  `max_age` (prechod je dlhší než platnosť), do arbitráže len ~40–80 zápasov.
- **Stake**: autonómna rotácia 169 turnajov; po oprave nečíselných `extId` 467 zápasov / 10 tis. trhov,
  197 zápasov pre arbitráž, 0 neúplných prechodov. Či prišla druhá strana (`offset`), stav nevykazuje – neoverené.
- **Synottip**: 4 športy, každý jedna úplná strana (< 500) – stránkovanie `Skip` sa nevyskúšalo.

Ostáva naživo: Bet365 (prihlásenie, obmedzený obsah, Zap ceny), dlhodobé správanie Tipsportu a
Synottipu pri nižšom tempe, stránkovanie Stake/Synottip nad jednu stranu, beh na serveri s vyhradeným CPU.

## Riešenie problémov

- `Address already in use` → `ss -tlnp`; cudzí proces nezabíjaj (napr. 0.0.0.0:8787 patrí inej službe).
- Druhý producent: v logu `producent už beží (PID …, zámok …)` → zastav duplicitnú jednotku. Trial
  `surebet-trial-*` zámky nepoužíva a obsadzuje porty 8770/8772/8790 (`Address already in use`) – pred
  etapou 1 ho zastav.
- Automat sa nespustí (`ExecStartPre`) → skontroluj `automat/<meno>/config.json` a `secrets.env`.
  Po upgrade z verzie bez `SUREBET_REQUIRE_PLAN` doplň do `/etc/surebet-server/automat-<meno>.env`
  `SUREBET_REQUIRE_PLAN=1` – jednotka bez neho zámerne neštartuje (zber bez plánu brány by obchádzal zákazy).
- Stránka v `denied/challenge` → VNC, kontrola, `surebetctl resume <stránka>`; neobchádzaj.
  `surebetctl enable` odmietnutie nezmaže (vráti kód 3 a povie použiť `resume`) – to je zámer.
- Po rollbacku ostala služba `failed` → nová verzia reštartuje aj `failed`+`enabled` jednotky; ak
  zlyháva na obsadenom porte, pozri `ss -tlnp` a log jednotky. `surebetctl apply` zosúladí zvyšok.
- X socket po štarte `xvfb@`: `journalctl -u surebet-server-xvfb@<inštancia>`; jednotka si vytvára
  `/tmp/.X11-unix` v súkromnom `/tmp` – ak v logu chýba, skontroluj `ExecStartPre` (`install -d`).
- `BROWSER_EXTRA_FLAGS` s `--no-sandbox` → `surebet-browser` odmietne štart (kód 1). Odstráň prepínač;
  sandbox je podmienka prevádzky.
- Pomalé stránky v prekrytých oknách → prepínače proti throttlingu sú v `surebet-browser`.
- SQLite chyba → vlastník, práva, disk; databázu nemaž.

### Overenie zberu po `d92c231`

`enabled` v operátorskom JSON, platný plán Gateway, bežiaci producent a prijaté neexpirované trhy sú štyri odlišné kontroly. Pre natívny Tipos sa overuje producent `surebet-server-tipos` a jeho PREMATCH export; nepridávať k nemu druhý CDP producent. Stav zo starého `ingest_status.json` vrátane počtu passov a tempa nie je dôkazom bežiacej služby. Rozlíšiť cieľové maximum, naučené tempo a rozdiel skutočných počítadiel za uvedený interval. Prázdny zoznam automatov v Gateway znamená, že nie je dostupný report fronty; nie že boli namerané nulové straty.

Pre Chrome overiť HTTP oproti počtám nezávislého localhost servera, osobitne pre stránku, worker, rámce, presmerovania, timer a pozadie. Počítať aj chyby. Úspech `Fetch.enable` na hlavnej karte ani nulový prenos po vypnutí nepreukazujú, že aktívny zber prechádza celý cez plánovač. WebSocket upgrade sledovať oddelene od rámcov a ich bajtov. Pri nepokrytom type prenosu nezapínať príslušný zdroj.

Tipy na diagnostiku bez ďalších požiadaviek stávkovke: lokálny Inspector `GET /api/ops`, časy súborov producenta, stav a PID príslušnej systemd jednotky, `/proc/pressure/{cpu,memory}` a `MemAvailable`. Hlásenie Tipsport `rate_limited` má trvalý čas zápisu; nie je novým HTTP výsledkom po každom načítaní Inspectora. Adresa každej schválenej proxy patrí samostatnému zdroju. Žiadny fallback na inú značku ani na direct; zmena trasy neruší zákaz. Pri guard STOP nikdy automaticky neobnovovať globálne schválenie.

**Tipos PREMATCH, 6. 12. 2026:** Statický zákaz starej verzie a živý marker sú dve rôzne veci. `ec476c298d0f` povoľuje iba osobitnú proxy Tiposu; chýbajúca, vypnutá či nečitateľná trasa zber zablokuje. Pri novom odmietnutí ponechať `ACCESS-STOP`; konfiguráciu siete ani markery automaticky nemeniť. Prvý pokus na `cd73cec` mal 33 úspešných odpovedí, no žiadny export: paralelná vetva nesprávne volala `PacedWorkerPool.submit` a `shutdown`. Pred stabilizáciou sa musí dokončiť aspoň celý prechod, overiť nové dáta aj na strane oboch čitateľov a porovnať dva časy a dve počítadlá. Prázdne okno medzi dávkami nie je nový výpadok.

Pre tento cutover sú na `ec476c298d0f` pripnuté iba `surebet-server-{tipos,scanner,inspector}` pomocou `zzzzz-tipos-worker-fix.conf`. Pôvodný Scanner aj Inspector filtrujú povolené zdroje počas štartu; samotný štart producenta ich nezmení. Fortuna, guard, Gateway a globálny symlink sa pri tomto nasadení nemenili. Konfigurácia proxy a naučené tempo ostali na pôvodnom mieste.

**Návrat k `d92c231`, ak je potrebný:** zastaviť iba `surebet-server-tipos.service`. V drop-inoch týchto troch jednotiek odstrániť *len* `zzzzz-tipos-worker-fix.conf`, pre Tipos aj skorší `zzzzz-tipos-approved-proxy.conf`; neodstraňovať `zzzz-six-source-release.conf`. Porovnať zostávajúce pripnutia so zálohami `/root/surebet-tipos-activation-ec476c298d0f/`, spustiť `systemctl daemon-reload`, skontrolovať `systemctl show -p ExecStart` a reštartovať iba Scanner a Inspector. Tipos nechať vypnutý. Nemeniť schválenie guardu, prevádzkové dáta, proxy ani nové STOP markery.

**Meranie 6. 12., približne 00:58–01:04 CET (nie SLA).** Scanner aj Inspector prijali Fortunu aj Tipos. Nasledujúce počty sú natívne dáta producenta; vek trhu je samostatná snímka Inspectora, nie vek najnovšieho zápasu.

| PREMATCH | zápasy | trhy | výbery | klasifikované trhy | vek trhu p50/p95 | skutočné tempo v meraní | adaptívny / tvrdý strop |
|---|---:|---:|---:|---:|---|---|---|
| Fortuna | 2 006 | 139 450 | 327 551 | 49 358 | 135 / 900 s | 735 štartov / 122,7 s = 5,99/s | 6,5 / 20/s |
| Tipos | 1 914 | 133 820 | 578 817 | 77 423 | 131 / 151 s | 166 / 422,7 s = 0,393/s od štartu | 1 / 10/s |

Neskôr Tipos: 4 úplné prechody, 209/209 úspešných odpovedí, rýchly cyklus vypnutý. Naučený limit netreba zvyšovať preto, že zber medzi dávkami čaká. Fortuna v snímke: 25 306 štartov, 25 270 OK, 35 nenájdených, jeden výsledok ešte nezaúčtovaný. `p95 > 300 s` vyjadruje aj expirované pozorovania; nie je povolenie ich publikovať. Niké, SYNOTtip, Stake a Tipsport sú vypnuté; žiadny produkčný Chromium proces, žiadna nová odpoveď ani použiteľné meranie percentilov týchto zdrojov.

**Rozhodnutie o Chrome: nenasadiť.** Izolované porovnanie s localhost prijímačom preukázalo 20 povolení na 20 bežných HTTP požiadaviek vrátane dvoch chýb. Po zastavení prijímania: nula povolených a nula doručených bežných HTTP. Kontrola celého prehliadača však neprešla: nadviazanie WS sa dostalo k prijímaču bez povolenia a pre všetky typy workerov chýba vynútiteľná kontrola pred prvým odoslaním. Po riadnom zatvorení vlastnej karty už testovací server ďalší prenos nepozoroval. Počítanie rámcov a odhad ich bajtov nie je počítaním HTTP ani dôkazom vynútenia limitu. Nespúšťať tieto zdroje len na základe kladného testu stránky.

Pre pokračovanie treba preukázať, že požiadavku vrátane úvodného handshake možno zastaviť **pred odoslaním** na spoločnej sieťovej hranici izolovaného zdroja a rezervovať ju práve raz v existujúcom `AdaptiveRate`. Ak transport poskytuje len počítadlo, notifikáciu po odoslaní alebo limit TCP spojení, podmienku nespĺňa. Uprednostniť podporovanú kontrolu klienta alebo schválené dátové rozhranie; neinštalovať dôveryhodnú certifikačnú autoritu a nemenit smerovanie v rámci tohto hotfixu. Dovtedy zostávajú Niké, SYNOTtip a Stake vypnuté; F2 a naučené hodnoty ostávajú zachované.

**Samostatný offline prototyp, nie produkčný transport.** Chrome s dočasným profilom smeroval na lokálnu HTTP bránu pripojenú výhradne k jednej testovacej službe na loopbacku. Jeden existujúci `AdaptiveRate` vydal 14 povolení; služba prijala rovnakých 14 ciest v rovnakom poradí vrátane chyby HTTP 503, presmerovania, iframe, časovača a požiadaviek dedicated/shared/service workera. Po zatvorení brány sa ďalšia HTTP požiadavka do služby nedostala. Pri pokusoch o WS a HTTPS videla brána dva `CONNECT`; oba odmietla bez otvorenia tunela. Prototyp teda preukazuje kontrolu nešifrovaného HTTP, **nie** počítanie požiadaviek vo vnútri TLS ani použiteľnosť pre produkciu. Nepridávať ku grantom počet tunelov ako náhradu za HTTP.

**Proxy → Tipsport:** samostatná položka Inspectora bola vytvorená neaktívna, bez odkazu na tajomstvo Tiposu. `GET /api/proxies` potvrdil obe položky; uloženie nezmenilo hodnoty tajomstiev ani konfiguráciu Tiposu. Záloha pred vytvorením: `/root/surebet-proxy-card-clcltx6f/`. Uloženie karty nie je povolenie ani test spojenia. Trasa doložená pre Tipos nedokladá povolenie Tipsportu na zber cez tú istú trasu; `429` zostáva historický záznam bez pôvodnej odpovede.

**Následná kontrola o 01:19 CET, 6. 12.** Za ~21 minút pribudlo Fortune 6 250 štartov (4,97/s, 6 242 OK, 8 nenájdených), Tiposu 315 štartov (0,25/s). Tipos dokončil 9 úplných cyklov, od štartu 438/438 OK. Počty štartov a dokončení v konkrétnom intervale nemusia byť rovnaké: časť požiadaviek už bežala na začiatku okna. Inspector: oba zdroje `healthy`, ďalšie štyri `disabled`. Vek trhov p50/p95 Fortuna 115/469 s (32 971 expirovaných), Tipos 177/211 s (0 expirovaných). Guard aj Fortuna mali pôvodné PID; CPU aj pamäťové PSI some/full avg10 boli 0,00 a `MemAvailable` 21 607 888 KiB. Nešlo o záťažový test šiestich zdrojov.

**Tipsport, 01:21 CET:** Inspector už hlási uloženú a zapnutú HTTP proxy s adresou, portom a vlastným odkazom na poverenia. Tieto údaje netreba zadávať znova. Stav zberača v `/api/ops` je naďalej `disabled`. `assertTipsportRoute()` autentifikovanú trasu odmieta pred pripojením; pri tejto kontrole neprebehol test na webe ani nový HTTP 429. Zapnutie proxy nie je zapnutie zberača.

**Tipsport, po príprave priameho testu 6. 12.:** uložená proxy je teraz vypnutá iba pre Tipsport; host, port aj poverenia zostali zachované. Stav Gateway je `disabled`, nie `rate_limited`. Pôvodný incident ostal v zálohe `/root/surebet-tipsport-incident-2l0qtc96/`. Expirovaný čas pauzy automatu je nulový, jeho `cap=0.75` sa nezmenil. Centrálne povolenie ostáva vypnuté a v nasadenom `d92c231` je stále statické `active_restriction=rate_limited_429`. Pri kontrole pred otvorením karty vrátil resolver `direct`; nasadený `assertTipsportRoute()` ho odmietol, pretože bol nastavený explicitný súbor trás. Neodstraňovať spoločný súbor a nezamieňať toto lokálne odmietnutie s HTTP odpoveďou. Počet nových požiadaviek, zápasov a trhov z testu: 0. Scanner aj Inspector ďalej prijímali Fortunu a Tipos.

### Obnova PREMATCH a stropy, 6. 12. 2026

Operátor potvrdil maximá 20 požiadaviek/s pre Fortunu a Niké a 10/s pre Tipos, SYNOTtip, Stake a Tipsport. Ide o **operator-attested** oprávnenie na PREMATCH, nie o nezávislé overenie podmienok poskytovateľa, cieľové tempo ani povolenie pokračovať po odmietnutí. Tipos ostáva na svojej proxy; pre ostatných je požadovaná priama trasa. Každý zdroj má vlastný regulátor.

**Tipos, 09:59 CET.** Centrálne `desired_max_rps` aj tvrdý strop už boli 10/s. `AdaptiveRate` obnovil zo súboru `native_rate.json` aj predošlý adaptívny strop 1/s. Pri zastavenej jednotke `surebet-server-tipos` sa v `rates.tipos.prematch` zmenilo iba `ceiling` na 10; `current=0.75`, história, spätný odstup, poverenia aj trasa ostali nezmenené. Záloha pôvodného súboru: `/root/surebet-tipos-ceiling-vdpd35kk/native_rate.json`. Reštartoval sa iba Tipos na `ec476c298d0f`. Prvých 23 odpovedí bolo úspešných (relácia, kategórie a 21 strán podujatí); nový proces hlásil 0,75/s, adaptívny aj tvrdý strop 10/s. Návrat: pri zastavenom Tipose znížiť iba aktuálne `ceiling` a podľa potreby `current` na najviac 1, nie obnovovať staré počítadlá alebo prepisovať novú pauzu. Pri `ACCESS-STOP` alebo STOP guardu zber neobnovovať.

`ceiling` v uloženom stave je **adaptívna hodnota**, nie nemenný bezpečnostný limit. Pri brzdení znovu klesne; neprepisovať ho periodicky. V simulácii skutočného regulátora pri trvalom zdravom dopyte vzrástlo tempo z 0,75 na 2/s za 3,25 hodiny a na 10/s za 11,75 simulovanej hodiny. Pri pôvodnom `ceiling=1` regulátor vie rásť tiež. Produkčný trojminútový cyklus obvykle dobehne skôr a nevytvára dopyt na také zvýšenie. Po reštarte Inspector nameral 1 904 zápasov, 132 246 trhov, 577 279 výberov, vek trhov p50/p95 55/84 s a 0 expirovaných; Scanner prijal 76 409 mapovaných trhov.

Pre `browser@prematch` sa spúšťa iba `about:blank`, bez dodatočných prepínačov a rozšírení, v oddelenom `profiles/prematch/controlled`. Starý profil mal uložené súbory service workerov aj relácií: nepreberať ho, nemať paralelne otvorené pôvodné karty a nemazať záznamy o odmietnutí. Profily ostatných jednotiek sa nemenia. Pri verziovanom nasadení overiť aj **`ExecStart` browser jednotky**: samotné prepnutie pracovného adresára automatu launcher nezmení.

**Tipsport, skutočný smoke 10:25:56 CET.** `automat@prematch` na `a23781615902` spustil anonymný natívny transport na výslovnej priamej trase, bez prehliadača; Gateway, Scanner a Inspector pri aktivácii používali `fbd41283ba55`. V centrálnej konfigurácii je Tipsport povolený. Uložená proxy ostala vypnutá so zachovanými parametrami a povereniami. Novembrové odmietnutie ostalo v archíve. **Prvý nový** `POST /rest/offer/v2/offer` skončil výzvou: `last_denial={received_at:1796549156.609,operation:discovery,status:challenge,retry_after_sec:null}`; gateway uložila `challenge` o 4 ms neskôr. Žiadne prijaté kurzy. V3 matchView, individuálne detaily a mapovanie boli preukázané iba lokálne; na serveri sa k nim zberač nedostal. Neobnovovať po časovači, neskúšať inú trasu. Vyžaduje sa vyriešenie prístupu s poskytovateľom a vedomá obnova operátorom.

**Čo sa z incidentu dá určiť.** Archívny Mirov `assets/surebettester/src/providers/browser/tipsport.js` (`tipsportPage`, `driverRequest`, `refreshAllLists`) otvára anonymnú stránku `/kurzy` v samostatnom profile, až potom z nej číta ponuku. Prvý široký v2 POST má rovnaký endpoint, metódu aj JSON ako náš `runDiscovery`; náš `a237816` ho poslal bez predchádzajúcej stránky či relácie. V incidentnom logu ani v uloženom stave nie je pôvodný HTTP kód alebo dôvod od poskytovateľa. Tento build ukladá presne rovnaké `challenge` pre odpoveď s výslovnou hlavičkou aj pre HTTP 200 s HTML. Nulová hodnota `retry_after_sec` neumožňuje spätne vylúčiť `Retry-After` pri druhej vetve. Rozdiel transportu je doložený, jeho kauzalita ani úspech CDP po obnove nie. Pred ďalším behom si od Tipsportu vyžiadať podporovaný spôsob prístupu pre tento produkčný zberač; na dohľadanie uviesť čas `09:25:56.609 UTC`, host `www.tipsport.sk`, metódu `POST` a cestu `/rest/offer/v2/offer`.

**Niké, SYNOTtip a Stake: produkcia 10:50 CET.** CDP `Fetch` sám nepokrýval handshake WebSocketu. PREMATCH teraz otvára čistý vlastný kontext, zakáže skripty pred navigáciou, zamietne nepotrebné typy požiadaviek a vyžaduje rozpočtové povolenie aj pre hlavný dokument. Overenie proti dvom lokálnym prijímačom prešlo aj v súkromnej sieťovej mennej oblasti s produkčným Chromium 156: 3 povolenia, 3 prijaté požiadavky, 0 pri zavretom rozpočte, žiadny worker ani WS handshake. Pri ôsmich scenároch životného cyklu Stake po STOP počas 180 s neprišla žiadna požiadavka ani WS rámec.

SYNOTtip navyše v konštruktore orezával hard na 1/s bez ohľadu na centrálu. Pri prvom štarte odmietol potvrdiť sieťový pacing a neotvoril kartu. Oprava potvrdzuje jeden pacing, hard 10/s z centrály a zachovala naučených 0,25/s. F2 aj jeho podmienky pre plné kolá sú nezmenené. Stake prijímal natívne trhy, ale Scanner spočiatku vyradil všetkých 284 zápasov pre `no_start`: GraphQL poslal napr. `Sun, 06 Dec 2026 13:00:00 GMT`, parser poznal len ISO. Gateway teraz spracuje aj tento formát; pri neznámom čase sa kurz stále neposunie do scannera.

| PREMATCH | Trasa | Hard / merané req/s | Inspector: zápasy / natívne trhy / výbery | Vek trhov p50 / p95 (s) | Scanner: exportované kurzy |
|---|---|---:|---:|---:|---:|
| Fortuna | priama | 20 / 6,897 | 2 001 / 153 723 / 349 929 | 139 / 285 | 133 145 |
| Niké | priama | 20 / 7,017 | 2 000 / 15 791 / 46 537 | 67 / 121 | 33 164 |
| Tipos | pôvodná proxy | 10 / 0,215 | 1 923 / 132 745 / 578 916 | 113 / 143 | 223 863 |
| SYNOTtip | priama, F2 | 10 / 0,242 | 1 667 / 115 656 / 559 296 | 49 / 65 | 145 656 |
| Stake | priama | 10 / 1,000 | 391 / 4 142 / 13 123 | 79 / 105 | 1 230 |
| Tipsport | priama, `challenge` | 10 / 0 po STOP | 0 / 0 / 0 | — | 0 |

Odber 10:48:37–10:50:29 CET; rozdiely počítadiel za interval medzi hláseniami daného zdroja (92–121 s), nie nastavené tempo. Inspector a Scanner pracujú asynchrónne, čísla nie sú spoločná dávka ani doklad úplnosti ponuky. Tipos mal v tomto okne 26/26 úspešných odpovedí, Fortuna 633/634. V poslednom hlásení mali Niké 1 764, SYNOTtip 60 a Stake 260 úspechov od štartu príslušného zberača. Vek trhov nebol nahradený vekom procesu. CPU (% jedného jadra) / RAM (MiB): Scanner 98,4 / 3 187; Inspector 105,6 / 4 306; Gateway 22,7 / 527; automat 12,5 / 141; zdieľaný PREMATCH Chrome 14,4 / 504. CPU/memory PSI avg10 2,77 % / 0 %, dostupná RAM 14,85 GiB.

**Verzie a návrat:** `automat@prematch` = `4c11e164d8ce`, Gateway = `290a769d4dab`, Scanner a Inspector = `fbd41283ba55`, launcher prehliadača = `95ab32cbb80e`, Tipos = `ec476c298d0f`. Fortuna v paralelnej správe = `9f07d0b88107`, guard = `d92c23198323` (PID 1862372 bez reštartu). Žiadna globálna aktivácia. Záloha vstupov pred zapnutím trojice je `/root/surebet-prematch-rollout-p25ar8p4`. Na izoláciu zdroja použiť `sites disable` iba pre povolený zdroj, **nie** `resume` ani obnovu celého `sites.json`: stratili by sa novšie odmietnutia. Pri návrate k starému transportu najprv zastaviť automat a nechať tri zdroje zakázané. LIVE aj Telegram ostali vypnuté.

### Kontrola po reštarte automatu, 6. 12. 2026 11:35:59 CET

Reštartovaná bola iba `surebet-server-automat@prematch.service`, PID 2364133 → 2460654. Pracovný adresár bežiaceho procesu potvrdil `e5ae480441744b9c7f50f829abd0a1398648e024`, nie iba nastavenie pre nasledujúci štart. Fortuna (PID 2319432), Tipos (2314883), guard (1862372), prehliadač, Gateway, Scanner a Inspector pri reštarte nezmenili PID. Naučené tempa ani záznamy o odmietnutí sa neprepisovali.

- **Tipsport:** plán povolený, priama trasa, hard 10/s. Reštart nezmenil `challenge` z 10:25:56.609 CET pri `POST /rest/offer/v2/offer`. Nie je to nová odpoveď po reštarte. Pôvodný záznam nerozlišuje explicitnú hlavičku výzvy od HTML namiesto JSON; presný kód ani príčinu nemožno spätne určiť. Neotvárala sa nová relácia a neskúšala sa proxy cez tento STOP. Bez potvrdeného prístupu neprebehli v3, detaily ani 15 minút produkčného zberu.
- **SYNOTtip:** už **pred reštartom** zaznamenal pôvodný PID 2364133 o 11:15:27 CET `HTTP 401 pri discovery`. Gateway uložila `auth_required` o 11:15:27.251. F2 sa nemenilo; staré trhy Inspectora nie sú nové kurzy. Obnova automatu nie je obnovou oprávnenia zdroja.
- **Niké a Stake:** po reštarte prišli nové potvrdenia na úrovni trhu. Niké: zápas `1020732909`, trh `969675175`, výber `49`, kurz 2,48 o 11:37:35.433. Stake: zápas `baaf922a-8fb8-4a78-b962-1b21f447193e`, trh s príponou `:mkt1`, výber `1`, kurz 1,61 o 11:38:26.847. Pôvodný automat pri vypnutí zavrel kartu Stake a odvolal jej generáciu.

Odber 11:36:57–11:40:02 CET (185 s; producent, Inspector a Scanner publikujú asynchrónne):

| PREMATCH | Merané req/s / hard | Inspector: zápasy / natívne trhy / výbery | Vek trhov p50 / p95 (s) | Scanner: kurzy |
|---|---:|---:|---:|---:|
| Fortuna, priama | 6,862 / 20 | 76 / 1 794 / 6 152 | 7 / 11 | 155 |
| Niké, priama | 2,752 / 20 | 1 963 / 107 871 / 268 056 | 355 / 900 | 45 745 |
| Tipos, pôvodná proxy | 0,281 / 10 | 1 933 / 132 175 / 577 591 | 57 / 83 | 223 020 |
| SYNOTtip F2, `auth_required` | 0 / 10 | 2 239 / 133 482 / 602 973 (staré) | 1 620 / 1 680 | 0 |
| Stake, priama | 0,424 / 10 | 1 149 / 27 702 / 139 271 | 227 / 1 530 | 5 614 |
| Tipsport, `challenge` | 0 / 10 | bez zdroja | — | 0 |

Niké a Stake: nárast povolených požiadaviek medzi hláseniami 578 a 89; v poslednom aplikačnom hlásení nového procesu 542 OK / 0 chýb a 93 OK / 0 chýb. Gateway prijala 588 a 77 nových dávok. Tipos mal v intervale 51 nových požiadaviek a 51 OK. SYNOTtip a Tipsport mali nula nových povolení aj dávok; všetkých 133 482 trhov SYNOTtipu už expirovalo. Exportované kurzy nie sú dôkazom čerstvosti celej ponuky Niké ani Stake; TTL kandidáta zostal 300 s.

**Fortuna:** po našom reštarte automatu ešte bežal pôvodný PID. `journalctl -u surebet-server-fortuna` ukazuje samostatné zastavenie o 11:38:18 a štart o 11:38:23, nový PID 2464900 na `9f07d0b88107`. Táto úloha na Fortunu neposlala žiadny príkaz na zmenu ani reštart. Jej počítadlá cez zmenu PID nemožno odčítať: tabuľka používa merané tempo nového procesu a ukazuje neúplné pokrytie počas plnenia. V poslednom 60-sekundovom okne producent hlásil 410 HTTP 200 a 1 HTTP 404.

Na konci odberu: CPU PSI `some avg10` 1,04 %, memory PSI 0,00 %, dostupná RAM 13,25 GiB. Zdieľaný PREMATCH Chromium 392 MiB / 5,0 % jedného jadra; automat 115 MiB / 5,4 % (CPU priemer za interval). Guard aktívny, PID 1862372; Tipos nezmenený PID 2314883. Toto meranie štyroch aktívnych zdrojov nie je 15-minútový test Tipsportu.

### Obnova SYNOTtipu pri prechode na kĺzavé okno 401

Nový automat otvára kartu až po načítaní `synottip-state.json` (pôvodné tempo a backoff) aj `synottip-auth401.json` v svojom dátovom adresári. Pri **prvom** nasadení novej politiky, kým je zdroj zastavený, vytvor druhý súbor výhradne bez prepísania (`O_CREAT|O_EXCL`, vlastník služby, 0600) s obsahom `{"version":1,"events":[],"pauseUntil":0,"last":null,"stopped":false}`. Pri ďalšom štarte ho nikdy neinicializuj nanovo. Chýbajúci či poškodený stav znamená STOP. Ak chýba aj pôvodný stav, nepredpokladaj čistú inštaláciu.

Vlastný API fetch zaznamená odpoveď 401 raz; 1–9 v posledných 300 s ponechá ostatnú riadnu prácu, desiata vyžaduje ručnú obnovu. Úspech nič nenuluje. Chybná odpoveď nič nepotvrdí. Dodrží sa `Retry-After`, odmietnutý rozsah sa ihneď neopakuje. Odmietnutie hlavného dokumentu, 403, 407, 429, presmerovanie a explicitná výzva sú oddelené ochrany. Diagnostika je v aktuálnom `collector_state.auth401`; neprenes starú stopku ako novú HTTP odpoveď. Pred jednorazovou migráciou porovnaj pôvodný riadok aj generáciu pod zámkom brány, skontroluj ostatné obmedzenia a aktívny guard. Pri zmene incidentu nepokračuj. Po návrate k staršiemu kódu drž zdroj vypnutý a zachovaj okno, naučené tempo aj históriu; nevracaj starý `sites.json`.

### Stake: kurzy prichádzajú, ale chýba prenos dát

`sites.stake.traffic.prematch` má obsahovať počítadlo prenosu najneskôr po dvoch 30-sekundových hláseniach otvorenej karty. Pri verzii `c476e06` sa hlásenie odosielalo bez generácie: Gateway ho správne zahodila ako `stale_generation`, hoci ceny z platného grantu prijímala. Automat viaže merač na grant potvrdený pred otvorením karty a s novým grantom zakladá novú epochu počítadiel. Neobchádzať kontrolu generácie na bráne. Staré neprijaté hlásenia spätne nepripisovať novému grantu; pri vyhodnotení porovnávať iba tú istú epochu.
